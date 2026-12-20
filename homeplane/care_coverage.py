"""从已有摄像头会话记录有时间依据的看护覆盖区间。"""

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections import Counter, defaultdict
from typing import NamedTuple

import httpx

from . import care_frames, care_health
from .embodied.frame_history import FRESH, VIEWS
from .embodied.care_regions import CARE_REGIONS
from .embodied.paths import reading_configuration

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 5
RECOGNITION_FRESH_SECONDS = FRESH


class Signal(NamedTuple):
    feed: str
    recognition: str
    view: str
    reason: str


UNSAMPLED = Signal("unknown", "unknown", "unknown", "unsampled")
SHUTTER = Signal("paused", "paused", "unknown", "shutter_closed")
CAPTURE_LOST = Signal("lost", "stopped", "unknown", "stream_unavailable")
CAPTURE_PREVIEW = Signal("live", "stale", "unknown", "recognition_delayed")
CAPTURE_RECOVERED = Signal("live", "running", "unknown", "view_unverified")


class CaptureGap(NamedTuple):
    start: float
    end: float
    preview_at: float | None
    category: str = "camera"


class CaptureEvidence(NamedTuple):
    completed: tuple[CaptureGap, ...]
    active: CaptureGap | None


def capture_gap(start, end, preview_at):
    if type(preview_at) not in (int, float) or not start <= preview_at <= end:
        preview_at = None
    return CaptureGap(start, end, preview_at)


def capture_evidence(session, signal, at, after):
    completed = {}
    receipts = session.get("capture_gaps")
    if isinstance(receipts, list):
        for gap in receipts:
            if not isinstance(gap, dict):
                continue
            start, end = gap.get("started_at"), gap.get("ended_at")
            if type(start) in (int, float) and type(end) in (int, float) and 0 <= start < end <= at and end > after:
                completed[start, end] = capture_gap(start, end, gap.get("preview_recovered_at"))
    started = session.get("capture_interrupted_at")
    active = None
    if (signal.recognition != "running" and type(started) in (int, float)
            and max((gap.end for gap in completed.values()), default=0) <= started <= at):
        active = capture_gap(started, at, session.get("capture_preview_at"))
    return CaptureEvidence(tuple(completed[key] for key in sorted(completed)), active)


def _fresh_stamp(session, field, at, seconds):
    if field not in session:
        return "frame_history" not in session
    stamp = session[field]
    return type(stamp) in (int, float) and 0 <= at - stamp <= seconds


def camera_signal(status, session, source_context, *, at):
    if status.get("capture_enabled") is False:
        return Signal("paused", "paused", "unknown", "policy_paused")
    if not status.get("owned") and status.get("state") in ("stopped", "restore_pending"):
        return Signal("unknown", "stopped", "unknown", "worker_stopped")
    if not status.get("owned"):
        return Signal("unknown", "unknown", "unknown", "worker_unreadable")
    if not session or session.get("source_context") != source_context:
        return Signal("unknown", "unknown", "unknown", "worker_unreadable")
    state = session.get("state")
    if state == "shutter_closed":
        return SHUTTER
    recognized = session.get("recognition") == "running" and state == "live"
    running = recognized and _fresh_stamp(session, "recognition_at", at, RECOGNITION_FRESH_SECONDS)
    preview = session.get("preview_fresh") is True and _fresh_stamp(session, "preview_at", at, 2)
    if preview or running:
        if not running:
            return Signal("live", "stale", "unknown", "recognition_delayed")
        view = session.get("view_state")
        if view in ("usable", "adjusting", "limited"):
            return Signal("live", "running", view, view)
        return Signal("live", "running", "unknown", "view_unverified")
    if recognized:
        return Signal("unknown", "stale", "unknown", "recognition_delayed")
    if state in ("stale", "unavailable"):
        stage = session.get("error_stage")
        if stage == "recognition":
            return Signal("unknown", "stale", "unknown", "recognition_delayed")
        if stage == "shutter_readback":
            return Signal("unknown", "unknown", "unknown", "worker_unreadable")
        return Signal("lost", "stopped", "unknown", "stream_stale") if state == "stale" else CAPTURE_LOST
    return Signal("unknown", "waiting", "unknown", "stream_waiting")


def interval(start, end, signal):
    return dict(start=start, end=end, **signal._asdict())


def four_way_overlap(cameras, start, end, *, field, value):
    if len({camera["id"] for camera in cameras}) != 4:
        return None, None
    edges = defaultdict(Counter, {end: Counter()})
    for camera in cameras:
        for part in camera["intervals"]:
            left, right = max(start, part["start"]), min(end, part["end"])
            if part[field] == value and left < right:
                edges[left][camera["id"]] += 1
                edges[right][camera["id"]] -= 1
    # 换源可在日报留下同一逻辑镜头的两行。交集按镜头 ID 计一次。
    active = Counter()
    previous = start
    seconds = gap = longest_gap = 0.
    for at, changed in sorted(edges.items()):
        duration = at - previous
        if len(active) == 4:
            seconds += duration
            gap = 0.
        else:
            gap += duration
            longest_gap = max(gap, longest_gap)
        active.update(changed)
        active = +active
        previous = at
    return round(seconds, 3), round(longest_gap, 3)


def area_coverage(cameras, start, end):
    result = []
    for area in CARE_REGIONS:
        edges = {}
        for camera in cameras:
            for part in camera["intervals"]:
                visibility = part.get("regions", {}).get(area)
                if visibility is None:
                    continue
                index = 0 if visibility == "visible" else 1
                edges.setdefault(part["start"], [0, 0])[index] += 1
                edges.setdefault(part["end"], [0, 0])[index] -= 1
        visible, partial, previous = 0, 0, start
        parts, seconds = [], {"usable": 0., "limited": 0., "unsampled": 0.}
        for at in sorted({end, *edges}):
            if at > previous:
                reason = "usable" if visible else "limited" if partial else "unsampled"
                seconds[reason] += at - previous
                if parts and parts[-1]["reason"] == reason:
                    parts[-1]["end"] = at
                else:
                    parts.append(dict(start=previous, end=at, reason=reason))
            delta_visible, delta_partial = edges.get(at, (0, 0))
            visible, partial = visible + delta_visible, partial + delta_partial
            previous = at
        result.append(dict(kind=area, intervals=parts, visible_seconds=round(seconds["usable"], 3),
                           limited_seconds=round(seconds["limited"], 3),
                           unverified_seconds=round(seconds["unsampled"], 3)))
    return result


class CareCoverage:
    def __init__(self, directory, *, poll=POLL_SECONDS, clock=time.time, steady=time.monotonic):
        self.poll, self.clock, self.steady = poll, clock, steady
        self.max_sample_interval = poll * 1.65
        path = directory / "care-coverage.sqlite"
        self.db = sqlite3.connect(path, timeout=0.5, check_same_thread=False)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS care_cameras (
                camera TEXT NOT NULL, source TEXT NOT NULL, name TEXT NOT NULL,
                first_at REAL NOT NULL, last_at REAL NOT NULL, retired_at REAL, PRIMARY KEY(camera, source)
            );
            CREATE TABLE IF NOT EXISTS care_coverage (
                camera TEXT NOT NULL, source TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
                feed TEXT NOT NULL, recognition TEXT NOT NULL, view TEXT NOT NULL, reason TEXT NOT NULL,
                regions TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(camera, source, start)
            );
            CREATE INDEX IF NOT EXISTS care_coverage_end ON care_coverage (camera, source, end);
            CREATE TABLE IF NOT EXISTS care_sampling_state (
                key INTEGER PRIMARY KEY, last_active_at REAL NOT NULL
            );
        """)
        self.db.executescript(care_health.SCHEMA)
        if "regions" not in {row[1] for row in self.db.execute("PRAGMA table_info(care_coverage)")}:
            with self.db:
                self.db.execute("ALTER TABLE care_coverage ADD COLUMN regions TEXT NOT NULL DEFAULT '{}'")
        self.previous = {}
        self.floor = self.db.execute("SELECT MAX(last_at) FROM care_cameras").fetchone()[0]
        self.task = None
        self.error = None

    def start(self, service, roster, admitted):
        if self.task is None:
            self.task = asyncio.create_task(self._run(service, roster, admitted), name="friday-care-coverage")

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.db.close()

    async def _run(self, service, roster, admitted):
        read_status = (getattr(service, "coverage_sample", None)
                       or getattr(service, "coverage_status", None) or service.status)
        while True:
            began = self.steady()
            try:
                if not admitted():
                    self._pause_sampling()
                else:
                    # 仅合并本次采样内的重复解析，等待状态前后仍分别核对名单。
                    with reading_configuration():
                        sources = roster()
                        try:
                            async with asyncio.timeout(self.poll / 2):
                                status = await read_status()
                        except (TimeoutError, OSError, ValueError, KeyError, RuntimeError, httpx.HTTPError):
                            status = {"owned": False, "camera_sessions": [],
                                      "capture_enabled": getattr(service, "capture_enabled", None)}
                        if not admitted():
                            self._pause_sampling()
                        elif sources and sources == roster() and isinstance(status, dict):
                            self.observe(sources, status, at=self.clock(), tick=self.steady())
                        else:
                            self.previous.clear()
                self.error = None
            except (ValueError, KeyError, TypeError, OverflowError):
                self.previous.clear()
                if self.error is None:
                    LOGGER.warning("镜头名单或覆盖回执格式异常，等待下一次采样。")
                self.error = "coverage_input_invalid"
            except (OSError, sqlite3.Error):
                self.previous.clear()
                if self.error is None:
                    LOGGER.warning("看护覆盖记录暂时无法写入，稍后重试。")
                self.error = "coverage_storage_unavailable"
            await asyncio.sleep(max(0, self.poll - (self.steady() - began)))

    def observe(self, sources, status, *, at, tick):
        sessions = {}
        rows = status.get("camera_sessions")
        for session in rows if isinstance(rows, (list, tuple)) else ():
            if isinstance(session, dict) and isinstance(session.get("camera"), str):
                camera = session["camera"]
                # 同一通道出现两份状态时，不能用最后一份覆盖前一份。
                sessions[camera] = session if camera not in sessions else None
        next_sample = {}
        signals = {}
        captures = {}
        enrolled = {(device['id'], device['source_context']) for device in sources}
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            floor = self.db.execute("SELECT MAX(last_at) FROM care_cameras").fetchone()[0]
            if floor != self.floor or floor is not None and at <= floor:
                self.previous.clear()
            if floor is not None and at <= floor:
                return
            previous = next(iter(self.previous.values()), None)
            elapsed = self._elapsed(previous, at, tick)
            current = self.db.execute('SELECT camera,source FROM care_cameras WHERE retired_at IS NULL').fetchall()
            self.db.executemany('UPDATE care_cameras SET retired_at=? WHERE camera=? AND source=?',
                                ((at, *row) for row in current if tuple(row) not in enrolled))
            for device in sources:
                key = device["id"], device["source_context"]
                session = sessions.get(device["id"]) or {}
                signal = camera_signal(status, session, key[1], at=at)
                signals[key] = (device["name"], signal)
                raw_regions = session.get("care_regions")
                regions = {name: raw_regions[name] for name in CARE_REGIONS
                           if raw_regions.get(name) in ("visible", "partial")} if (
                               signal.reason == "usable" and isinstance(raw_regions, dict)) else {}
                serialized = json.dumps(regions)
                before = self.previous.get(key)
                captures[key] = evidence = CaptureEvidence((), None)
                if status.get("owned") and session.get("source_context") == key[1]:
                    before_known = before and before[2].reason not in (
                        "policy_paused", "shutter_closed", "worker_unreadable", "worker_stopped")
                    after = before[0] if elapsed and before_known else at
                    if signal.feed != "paused":
                        evidence = capture_evidence(session, signal, at, after)
                    elif signal == SHUTTER and isinstance(history := session.get("frame_history"), dict):
                        # 遮蔽前已经完整发生和恢复的中断仍属于本次观察。
                        closed = history.get("shutter_since")
                        if type(closed) in (float, int) and after < closed <= at:
                            prior = capture_evidence(session, signal, closed, after)
                            evidence = CaptureEvidence(prior.completed, None)
                    captures[key] = evidence
                self.db.execute("""
                    INSERT INTO care_cameras VALUES (?,?,?,?,?,NULL)
                    ON CONFLICT(camera,source) DO UPDATE SET
                        name=excluded.name, last_at=excluded.last_at, retired_at=NULL
                """, (*key, device["name"], at, at))
                tracked = "frame_history" in session
                if elapsed and before:
                    if tracked or before[4]:
                        history = session.get("frame_history") if (
                            status.get("owned") and status.get("capture_enabled") is True
                            and session.get("source_context") == key[1]) else None
                        captures[key] = self._record_frames(key, before, at, signal, evidence, history)
                    else:
                        self._record_interval(key, before, at, signal, evidence)
                next_sample[key] = (at, tick, signal, serialized, tracked)
            if signals:
                enabled = status.get("capture_enabled") is True and any(
                    signal.feed != "paused" for _, signal in signals.values())
                if enabled:
                    self._record_sampling(at, floor, enrolled == {tuple(row) for row in current})
                else:
                    self._clear_sampling(floor)
                care_health.observe_faults(self.db, status, signals, at, previous[0] if previous else None,
                                          elapsed, captures)
        self.floor, self.previous = at, next_sample

    def _pause_sampling(self):
        self.previous.clear()
        with self.db:
            self._clear_sampling(self.floor)

    def _clear_sampling(self, floor):
        self.db.execute("DELETE FROM care_sampling_state WHERE key=1 AND last_active_at=?", (floor,))

    def _record_sampling(self, at, floor, same_sources):
        if same_sources and floor is not None and at - floor > self.max_sample_interval:
            expected = self.db.execute("SELECT last_active_at FROM care_sampling_state WHERE key=1").fetchone()
            if expected is not None and expected[0] == floor:
                # 前后两次记录都有采样意图。缺失的是中间的记录，镜头覆盖继续按未知计算。
                care_health.record_closed_interval(self.db, care_health.SAMPLER, care_health.SAMPLER_NAME,
                                                   "sampling", floor, at, "sampling_resumed")
        self.db.execute("""
            INSERT INTO care_sampling_state VALUES (1,?)
            ON CONFLICT(key) DO UPDATE SET last_active_at=excluded.last_active_at
        """, (at,))

    def _elapsed(self, previous, at, tick):
        if previous is None:
            return 0.
        span = at - previous[0]
        if 0 < span <= self.max_sample_interval and abs(span - (tick - previous[1])) <= 1:
            return span
        return 0.

    def _record_frames(self, key, previous, at, signal, evidence, history):
        start, _, before, _, _ = previous
        if before.feed == signal.feed == "paused" and history is None:
            self._extend(key, start, at, before, "{}")
            return evidence
        gaps = (*evidence.completed, evidence.active) if evidence.active is not None else evidence.completed
        try:
            parts = care_frames.split(history, start, at, gaps)
        except ValueError:
            self._extend(key, start, at, UNSAMPLED, "{}")
            return evidence

        interruptions = list(evidence.completed)
        active = evidence.active
        boundary = (signal.recognition == "running" and bool(history["recognition"])
                    and history["recognition"][-1][0] == at)
        for left, right, finished in care_frames.recognition_gaps(
            parts, history, previously_recognizing=before.recognition == "running" or before.reason == "recognition_delayed",
            recognized_at_end=boundary, delayed_at_end=signal.reason == "recognition_delayed",
        ):
            gap = CaptureGap(left, right, None, "recognition")
            if finished:
                interruptions.append(gap)
            elif active is None:
                active = gap
        for i, (left, right, kind, areas) in enumerate(parts):
            if kind in VIEWS:
                part = CAPTURE_RECOVERED if kind == "unknown" else Signal("live", "running", kind, kind)
            elif kind in ("preview", "restarting"):
                part = CAPTURE_PREVIEW
            elif kind == "lost":
                part = CAPTURE_LOST
            elif kind == "shutter":
                part = SHUTTER
            elif before.feed == signal.feed == "paused" and "shutter_since" not in history:
                part = before
            elif not i and before.feed not in ("live", "paused"):
                part = before
            else:
                part = UNSAMPLED
            self._extend(key, left, right, part, json.dumps(areas, sort_keys=True))
        return CaptureEvidence(tuple(sorted(interruptions, key=lambda gap: gap.start)), active)

    def _record_interval(self, key, previous, at, signal, evidence):
        cursor, _, before, regions, _ = previous
        gaps = (*evidence.completed, evidence.active) if evidence.active is not None else evidence.completed
        if before.feed == "paused" or before.reason in ("worker_unreadable", "worker_stopped"):
            gaps = ()
        for gap in gaps:
            start = max(cursor, gap.start)
            if start >= gap.end:
                continue
            if start > cursor:
                self._extend(key, cursor, start, before, regions)
            received = max(start, gap.preview_at) if gap.preview_at is not None else gap.end
            if start < received:
                self._extend(key, start, received, CAPTURE_LOST, "{}")
            if received < gap.end:
                self._extend(key, received, gap.end, CAPTURE_PREVIEW, "{}")
            cursor = gap.end
            if before.recognition != "running" and signal.recognition == "running":
                # 第一帧确认识别恢复。关键区域等下次实测状态再记。
                before, regions = CAPTURE_RECOVERED, "{}"
        if cursor < at:
            self._extend(key, cursor, at, before, regions)

    def _extend(self, key, start, end, signal, regions):
        changed = self.db.execute("""
            UPDATE care_coverage SET end=? WHERE camera=? AND source=? AND end=?
            AND feed=? AND recognition=? AND view=? AND reason=? AND regions=?
        """, (end, *key, start, *signal, regions)).rowcount
        if not changed:
            self.db.execute("""
                INSERT INTO care_coverage(camera,source,start,end,feed,recognition,view,reason,regions)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (*key, start, end, *signal, regions))

    def faults(self, now, minimum_seconds, *, finished_after=None):
        return care_health.notifications(self.db, now, now - self.max_sample_interval, minimum_seconds, finished_after)

    def window(self, start, end):
        with self.db:
            self.db.execute('BEGIN')
            return self._window(start, end)

    def _window(self, start, end):
        cameras = []
        devices = self.db.execute("""
            SELECT * FROM care_cameras WHERE first_at<=? AND (retired_at IS NULL OR retired_at>?)
            ORDER BY name,camera,first_at
        """, (end, start)).fetchall()
        for device in devices:
            ranges = self.db.execute("""
                SELECT * FROM care_coverage WHERE camera=? AND source=? AND end>? AND start<?
                ORDER BY start
            """, (device["camera"], device["source"], start, end))
            parts = []
            cursor = start
            for row in ranges:
                left, right = max(start, row["start"]), min(end, row["end"])
                if left > cursor:
                    parts.append(interval(cursor, left, UNSAMPLED))
                part = interval(left, right, Signal(row["feed"], row["recognition"], row["view"], row["reason"]))
                regions = json.loads(row["regions"])
                if regions:
                    part["regions"] = regions
                parts.append(part)
                cursor = right
            if cursor < end:
                parts.append(interval(cursor, end, UNSAMPLED))
            def seconds(predicate):
                return round(sum(part["end"] - part["start"] for part in parts if predicate(part)), 3)
            cameras.append(dict(
                id=device["camera"], name=device["name"], source_context=device["source"],
                registered_at=device["first_at"], intervals=parts,
                feed_seconds=seconds(lambda part: part["feed"] == "live"),
                recognizing_seconds=seconds(lambda part: part["recognition"] == "running"),
                usable_seconds=seconds(lambda part: part["reason"] == "usable"),
                unsampled_seconds=seconds(lambda part: part["reason"] == "unsampled"),
            ))
        usable, _ = four_way_overlap(cameras, start, end, field="reason", value="usable")
        recognizing, gap = four_way_overlap(cameras, start, end, field="recognition", value="running")
        return dict(cameras=cameras, four_way_seconds=usable, four_way_recognizing_seconds=recognizing,
                    four_way_longest_recognition_gap_seconds=gap, storage_error=self.error,
                    sample_interval_seconds=self.poll, areas=area_coverage(cameras, start, end),
                    interruptions=care_health.report_faults(self.db, start, end))
