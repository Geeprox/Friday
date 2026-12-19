"""从已有识别取样，绑定看护活动和区域证据到当前视角。"""

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

from .camera_event_focus import CAMERA_REVIEW_HOLD_SECONDS, CARE_MODEL_URGENT, EVENT_FOCUS_TAIL_SECONDS
from .care_regions import (
    CRITICAL_REGIONS,
    REGION_FRESH_SECONDS,
    REGION_SCAN_SECONDS,
    motion_regions,
    region_status,
)
from .safety_storage import SafetyIO, SafetyStorageBusy

SAMPLE_SECONDS = 1.0
MAX_TIMESTAMP_GAP = 2.5
WINDOW_SECONDS = 7.0
CRITICAL_WINDOW_SECONDS = 3.0
REARM_SECONDS = 22.0
LEAD_FRAMES = 2
MAX_FRAMES = 8 + LEAD_FRAMES
CRY_LOOKBACK_SECONDS = 5.0
CRY_LEAD_FRAMES = int(CRY_LOOKBACK_SECONDS / SAMPLE_SECONDS)
MAX_CRY_FRAMES = MAX_FRAMES - LEAD_FRAMES + CRY_LEAD_FRAMES
FEEDBACK_SECONDS = .35
VIEW_FRESH_SECONDS = 1.5


class WindowKind(IntEnum):
    # 每路每类只保留一个待写窗口，补帧替换同类快照。普通写入慢时也要立即保留哭声前画面。
    ROUTINE = 0
    CRY = 1
    CRITICAL = 2


def review_switches(path):
    try:
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        return False, False
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return False, False
    return config.get("activity_review", True) is True, config.get("scene_review", True) is True


def activity_enabled(path):
    """采集缓冲依赖活动复核设置，区域识别只取静帧。"""
    activity, _ = review_switches(path)
    return activity


class ActivityInbox:
    def __init__(self, directory):
        self.path = directory / "care-activity.sqlite"

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=.5)) as db:
            os.chmod(self.path, 0o600)
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS care_activity (
                  id TEXT PRIMARY KEY, ended REAL NOT NULL, source TEXT NOT NULL,
                  ready_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS care_activity_time ON care_activity(ended);
                CREATE TABLE IF NOT EXISTS care_activity_frames (
                  id TEXT NOT NULL, stamp REAL NOT NULL, jpeg BLOB NOT NULL, PRIMARY KEY(id,stamp)
                );
                CREATE TABLE IF NOT EXISTS care_view_feedback (
                  view TEXT PRIMARY KEY, until_wall REAL NOT NULL,
                  event_id TEXT NOT NULL, focus_kind TEXT NOT NULL, observed_mono REAL NOT NULL,
                  rank REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS care_view_presence (
                  camera TEXT PRIMARY KEY, view TEXT NOT NULL UNIQUE, seen REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS care_view_reviews (
                  view TEXT PRIMARY KEY, observed_mono REAL NOT NULL, until_wall REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS care_view_completed (
                  view TEXT PRIMARY KEY, until_wall REAL NOT NULL, observed_mono REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS care_scene_probes (
                  camera TEXT PRIMARY KEY, token TEXT NOT NULL, view TEXT NOT NULL, stamp REAL NOT NULL,
                  due REAL NOT NULL, previous_offset REAL NOT NULL, previous_jpeg BLOB NOT NULL, latest_jpeg BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS care_scene_feedback (
                  camera TEXT PRIMARY KEY, view TEXT NOT NULL, stamp REAL NOT NULL, regions TEXT NOT NULL
                );
            """)
            if "rank" not in {row[1] for row in db.execute("PRAGMA table_info(care_view_feedback)")}:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if "rank" not in {row[1] for row in db.execute("PRAGMA table_info(care_view_feedback)")}:
                        db.execute("ALTER TABLE care_view_feedback ADD COLUMN rank REAL NOT NULL DEFAULT 0")
            if "ready_at" not in {row[1] for row in db.execute("PRAGMA table_info(care_activity)")}:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if "ready_at" not in {row[1] for row in db.execute("PRAGMA table_info(care_activity)")}:
                        db.execute("ALTER TABLE care_activity ADD COLUMN ready_at REAL NOT NULL DEFAULT 0")
            with db:
                yield db

    def save(self, source, frames, *, ready_at=0.):
        with self.connect() as db:
            # 只追加同一窗口的新证据。已交给复核的时间范围和画面保持一致。
            updated = db.execute("""
                INSERT INTO care_activity (id,ended,source,ready_at) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET ended=excluded.ended,source=excluded.source,ready_at=excluded.ready_at
                WHERE care_activity.ready_at>0 AND excluded.ended>=care_activity.ended
                  AND (excluded.ready_at=0 OR excluded.ended>care_activity.ended)
            """, (source["id"], source["ended"], json.dumps(source, ensure_ascii=False), ready_at)).rowcount
            if updated:
                db.executemany("INSERT OR IGNORE INTO care_activity_frames VALUES(?,?,?)",
                               [(source["id"], stamp, jpeg) for stamp, jpeg in frames])

    def pending(self, limit=12, *, now=None):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            now = time.time() if now is None else now
            recent = now - EVENT_FOCUS_TAIL_SECONDS
            return [json.loads(source) for source, in db.execute("""
                SELECT source FROM care_activity WHERE ready_at<=?
                ORDER BY CASE WHEN ended>=? AND json_extract(source,'$.critical')=1 THEN 0 ELSE 1 END, ended
                LIMIT ?
            """, (now, recent, limit))]

    def recording_windows(self, start, end):
        if not self.path.is_file():
            return []
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='care_activity'").fetchone():
                return []
            # 同时读取尚在取样的持久化快照和已经待领的候选。
            return db.execute("""
                SELECT json_extract(source,'$.camera'),json_extract(source,'$.camera_source_context'),
                       json_extract(source,'$.capture_session'),json_extract(source,'$.captured')
                FROM care_activity WHERE ended>?
                AND json_extract(source,'$.captured')>? AND json_extract(source,'$.captured')<?
                AND json_type(source,'$.capture_session')='text'
            """, (start, start, end)).fetchall()

    def read_ready(self, identifier, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT source FROM care_activity WHERE id=? AND ready_at<=?", (identifier, now)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE care_activity SET ready_at=0 WHERE id=? AND ready_at>0", (identifier,))
            frames = db.execute("SELECT stamp,jpeg FROM care_activity_frames WHERE id=? ORDER BY stamp",
                                (identifier,)).fetchall()
            return json.loads(row[0]), frames

    def frames(self, identifier):
        with self.connect() as db:
            return db.execute("SELECT stamp,jpeg FROM care_activity_frames WHERE id=? ORDER BY stamp",
                              (identifier,)).fetchall()

    def hold_review(self, view, observed_mono, until_wall, now):
        with self.connect() as db:
            db.execute("DELETE FROM care_view_reviews WHERE until_wall<=?", (now,))
            db.execute("""
                INSERT INTO care_view_reviews VALUES (?,?,?)
                ON CONFLICT(view) DO UPDATE SET observed_mono=excluded.observed_mono, until_wall=excluded.until_wall
                WHERE excluded.observed_mono>=care_view_reviews.observed_mono
            """, (view, observed_mono, until_wall))

    def release_review(self, view, observed_mono):
        with self.connect() as db:
            db.execute("DELETE FROM care_view_reviews WHERE view=? AND observed_mono=?", (view, observed_mono))

    def confirm_focus(self, view, event_id, kind, observed_mono, until_wall, *, now, rank=0, review_anchor=None):
        with self.connect() as db:
            if review_anchor is not None and db.execute("""
                SELECT 1 FROM care_view_reviews r JOIN care_view_presence p ON p.view=r.view
                WHERE r.view=? AND r.observed_mono=? AND r.until_wall>? AND p.seen>?
            """, (view, review_anchor, now, now - VIEW_FRESH_SECONDS)).fetchone() is None:
                return
            db.execute("DELETE FROM care_view_feedback WHERE until_wall<=?", (now,))
            db.execute("""
                INSERT INTO care_view_feedback VALUES (?,?,?,?,?,?)
                ON CONFLICT(view) DO UPDATE SET until_wall=excluded.until_wall, event_id=excluded.event_id,
                  focus_kind=excluded.focus_kind, observed_mono=excluded.observed_mono, rank=excluded.rank
                WHERE excluded.observed_mono>=care_view_feedback.observed_mono
            """, (view, until_wall, event_id, kind, observed_mono, rank))

    def publish_presence(self, rows, now):
        with self.connect() as db:
            db.execute("DELETE FROM care_view_presence WHERE seen<=?", (now - 2 * VIEW_FRESH_SECONDS,))
            db.executemany("""
                INSERT INTO care_view_presence VALUES (?,?,?)
                ON CONFLICT(camera) DO UPDATE SET view=excluded.view,seen=excluded.seen
                WHERE excluded.seen>=care_view_presence.seen
            """, rows)

    def feedback(self, tokens, now):
        if not tokens or not self.path.is_file():
            return {}, {}, {}, {}
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.35)) as db:
            tables = {name for name, in db.execute("""
                SELECT name FROM sqlite_master WHERE type='table'
                  AND name IN ('care_view_feedback','care_view_reviews')
            """)}
            if "care_view_feedback" not in tables:
                return {}, {}, {}, {}
            parameters = ",".join("?" for _ in tokens)
            # 每路摄像头在独立进程。对同一事件只承认仍有新画面的最佳视角。
            has_rank = "rank" in {row[1] for row in db.execute("PRAGMA table_info(care_view_feedback)")}
            if has_rank:
                rows = db.execute(f"""
                    SELECT f.view,f.event_id,f.focus_kind,f.observed_mono,f.until_wall FROM care_view_feedback f
                    WHERE f.view IN ({parameters}) AND f.until_wall>?
                      AND NOT EXISTS (
                        SELECT 1 FROM care_view_feedback o JOIN care_view_presence p ON p.view=o.view
                        WHERE o.event_id=f.event_id AND o.until_wall>? AND p.seen>?
                          AND (-o.rank,o.observed_mono,o.view)<(-f.rank,f.observed_mono,f.view)
                      )
                """, (*tokens, now, now, now - VIEW_FRESH_SECONDS))
            else:
                rows = db.execute(f"""
                    SELECT view,event_id,focus_kind,observed_mono,until_wall FROM care_view_feedback
                    WHERE view IN ({parameters}) AND until_wall>?
                """, (*tokens, now))
            focus = {view: (event, kind, at, until) for view, event, kind, at, until in rows}
            rows = db.execute(f"""
                SELECT view,stamp,regions FROM care_scene_feedback WHERE view IN ({parameters}) AND stamp>?
            """, (*tokens, now - REGION_FRESH_SECONDS))
            scenes = {view: (stamp, json.loads(data)) for view, stamp, data in rows}
            completed = dict(db.execute(f"""
                SELECT view,observed_mono FROM care_view_completed WHERE view IN ({parameters}) AND until_wall>?
            """, (*tokens, now)))
            holds = {}
            if "care_view_reviews" in tables:
                rows = db.execute(f"""
                    SELECT view,observed_mono,until_wall FROM care_view_reviews
                    WHERE view IN ({parameters}) AND until_wall>?
                """, (*tokens, now))
                holds = {view: (at, until) for view, at, until in rows}
            return focus, scenes, completed, holds

    def complete_activity(self, view, observed_mono, now):
        with self.connect() as db:
            db.execute("DELETE FROM care_view_reviews WHERE view=? AND observed_mono=?", (view, observed_mono))
            db.execute("DELETE FROM care_view_completed WHERE until_wall<=?", (now,))
            db.execute("""
                INSERT INTO care_view_completed VALUES (?,?,?)
                ON CONFLICT(view) DO UPDATE SET until_wall=excluded.until_wall,observed_mono=excluded.observed_mono
                WHERE excluded.observed_mono>=care_view_completed.observed_mono
            """, (view, now + EVENT_FOCUS_TAIL_SECONDS, observed_mono))

    def offer_probe(self, camera, token, view, stamp, previous_offset, previous_jpeg, latest_jpeg):
        with self.connect() as db:
            db.execute("""
                INSERT INTO care_scene_probes VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(camera) DO UPDATE SET token=excluded.token,view=excluded.view,stamp=excluded.stamp,
                  due=excluded.due,previous_offset=excluded.previous_offset,previous_jpeg=excluded.previous_jpeg,
                  latest_jpeg=excluded.latest_jpeg WHERE excluded.stamp>care_scene_probes.stamp
            """, (camera, token, view, stamp, stamp, previous_offset, previous_jpeg, latest_jpeg))

    def ready_probe(self, now):
        if not self.path.is_file():
            return None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM care_scene_probes WHERE stamp<=?", (now - REGION_FRESH_SECONDS,))
            row = db.execute("""
                SELECT * FROM care_scene_probes WHERE due<=? ORDER BY due,camera LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            camera, token, view, stamp, _, offset, first, last = row
            db.execute("UPDATE care_scene_probes SET due=? WHERE token=?", (now + 75, token))
            return dict(camera=camera, token=token, view=view, stamp=stamp, frames=[(offset, first), (0., last)])

    def resolve_probe(self, probe, regions=None, retry_at=None):
        key = (probe["camera"], probe["token"])
        with self.connect() as db:
            if retry_at is not None:
                db.execute("UPDATE care_scene_probes SET due=? WHERE camera=? AND token=?", (retry_at, *key))
                return
            changed = db.execute("DELETE FROM care_scene_probes WHERE camera=? AND token=?", key).rowcount
            if changed and regions is not None:
                db.execute("""
                    INSERT INTO care_scene_feedback VALUES (?,?,?,?)
                    ON CONFLICT(camera) DO UPDATE SET view=excluded.view,stamp=excluded.stamp,regions=excluded.regions
                """, (probe["camera"], probe["view"], probe["stamp"], json.dumps(regions, ensure_ascii=False)))

    def accept(self, identifier):
        with self.connect() as db:
            db.execute("DELETE FROM care_activity_frames WHERE id=?", (identifier,))
            db.execute("DELETE FROM care_activity WHERE id=?", (identifier,))


def pose_points(people):
    points = {}
    for person in people:
        if not isinstance(person, dict) or not isinstance(track := person.get("id"), (int, str)):
            continue
        box = person.get("box")
        if not isinstance(box, dict) or not all(
            type(box.get(key)) in (int, float) and math.isfinite(box[key]) for key in ("x", "y", "w", "h")
        ):
            continue
        points[track, "center"] = (box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)
        joints = person.get("joints")
        for name in ("leftWrist", "rightWrist"):
            wrist = joints.get(name) if isinstance(joints, dict) else None
            if (isinstance(wrist, dict) and type(wrist.get("confidence")) in (float, int)
                    and wrist["confidence"] >= .3
                    and all(type(wrist.get(axis)) in (float, int) and math.isfinite(wrist[axis]) for axis in ("x", "y"))):
                points[track, name] = (wrist["x"], wrist["y"])
    return points


@dataclass(frozen=True)
class CryRequest:
    started: float
    heard: float


@dataclass
class View:
    source: tuple
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    focus: tuple | None = None
    scene: tuple | None = None
    next_probe: float = -math.inf
    last_presence: float = -math.inf
    previous_scene_frame: tuple | None = None
    critical: bool = False
    pending_since: float = -math.inf
    completed_at: float = -math.inf
    review_hold: tuple | None = None
    last: float = -math.inf
    sample: float = -math.inf
    routine_ready: float = -math.inf
    priority_ready: dict = field(default_factory=dict)
    last_priority_motion: dict = field(default_factory=dict)
    points: dict = field(default_factory=dict)
    frames: list = field(default_factory=list)
    affected_regions: dict = field(default_factory=dict)
    recent: deque = field(default_factory=lambda: deque(maxlen=CRY_LEAD_FRAMES + 1))
    cry_request: CryRequest | None = None
    cry_followup: bool = False
    triggered: float = -math.inf
    wall_offset: float = 0.
    camera_name: str | None = None
    previous_candidate: str | None = None
    continuous_people: set = field(default_factory=set)


class CareActivity:
    def __init__(self, directory, *, clock=time.time, steady=time.monotonic):
        self.settings = directory / "care-review.json"
        self.inbox = ActivityInbox(directory)
        self.io = SafetyIO(max_pending=8, thread_name_prefix="friday-care-activity")
        self.clock, self.steady = clock, steady
        self.views, self.writes, self.pending = {}, {}, {}
        self.probes = {}
        self.reload = None
        self.reload_at = -math.inf
        self.feedback_at = -math.inf
        self.feedback_task = None
        self.enabled = False
        self.scene_enabled = False
        self.closed = False

    @classmethod
    def from_capture_environment(cls):
        path = os.environ.get("FRIDAY_CARE_RECORDING_DB")
        return cls(Path(path).parent) if path and Path(path).is_absolute() else None

    def note_cry(self, camera, source, started, heard):
        now = self.steady()
        current = self._live_view(camera, source[2], now)
        if (self.closed or current is None or current.source != source
                or not (math.isfinite(started) and started <= heard and 0 <= now - heard <= WINDOW_SECONDS)):
            return False
        current.cry_request = CryRequest(started, heard)
        if current.frames and not current.critical:
            current.cry_followup = True
        return True

    def offer(self, camera, session, context, view, name, captured, *, usable, people, jpeg):
        if self.closed:
            return
        if captured >= self.reload_at and self.reload is None:
            self.reload_at = captured + 2
            self.reload = asyncio.create_task(self.refresh(), name="friday-care-activity-settings")
        if camera in self.pending:
            self._submit(camera)
        if not (self.enabled or self.scene_enabled):
            return
        current = self.views.get(camera)
        if current and captured <= current.last:
            return
        if not usable or not re.fullmatch(r"cam_[a-f0-9]{10}", camera):
            self.retire(camera)
            return
        source = (session, context, view)
        if current and (current.source != source or captured - current.last > MAX_TIMESTAMP_GAP):
            self.retire(camera)
            current = None
        if current is None:
            current = self.views[camera] = View(source)
        current.last = captured
        if self.feedback_task is None and captured >= self.feedback_at:
            self.feedback_at = captured + FEEDBACK_SECONDS
            self.feedback_task = asyncio.create_task(self._receive_feedback(), name="friday-care-view-feedback")
        if captured - current.sample < SAMPLE_SECONDS:
            return
        current.sample = captured
        image = (isinstance(jpeg, bytes) and 4 < len(jpeg) <= 512 * 1024
                 and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9"))
        if not image:
            return
        if self.scene_enabled:
            self._offer_probe(camera, current, captured, jpeg)
        if not self.enabled:
            return
        points = pose_points(people)
        changed = {key: point for key, point in points.items()
                   if (key not in current.points and key[1] == "center")
                   or (key in current.points and math.dist(point, current.points[key]) >= .045)}
        motions = tuple(motion_regions(changed, self._current_regions(current)))
        critical_regions = {region["kind"] for region, _ in motions if region["kind"] in CRITICAL_REGIONS}
        # 重点区域分别计时。短暂停止后的新动作可以提前触发取样。
        priority_due = not (current.frames and current.critical) and any(
            captured >= current.priority_ready.get(kind, -math.inf)
            or captured - current.last_priority_motion.get(kind, -math.inf) >= CRITICAL_WINDOW_SECONDS
            for kind in critical_regions
        )
        current.last_priority_motion.update(dict.fromkeys(critical_regions, captured))
        priority_start = priority_due and WindowKind.CRITICAL not in self.pending.get(camera, {})
        if priority_start and current.frames:
            self._queue_window(camera, current, final=True)

        current.points = points
        if current.previous_candidate:
            current.continuous_people.intersection_update(track for track, joint in points if joint == "center")
            if not current.continuous_people:
                current.previous_candidate = None
        current.recent.append((captured, jpeg))
        if current.cry_request and captured - current.cry_request.heard > WINDOW_SECONDS:
            current.cry_request = None
        if not current.frames:
            wake_on_cry = bool(not priority_start and current.cry_request
                               and captured >= current.cry_request.heard
                               and WindowKind.CRY not in self.pending.get(camera, {}))
            wake_on_motion = changed and captured >= current.routine_ready and camera not in self.pending
            if not priority_start and (priority_due or not (wake_on_cry or wake_on_motion)):
                return
            earliest = captured - LEAD_FRAMES * SAMPLE_SECONDS
            if wake_on_cry:
                earliest = max(captured - CRY_LOOKBACK_SECONDS, current.cry_request.started - SAMPLE_SECONDS)
                current.cry_request = None
            current.frames.extend((stamp, frame) for stamp, frame in current.recent if earliest <= stamp < captured)
            current.triggered = captured
            current.wall_offset = self.clock() - self.steady()
            current.camera_name = name
            current.critical = priority_start
            current.cry_followup = wake_on_cry
            if priority_start:
                current.pending_since = captured
            current.affected_regions.clear()
        for region, motion in motions:
            kind = region["kind"]
            evidence = current.affected_regions.setdefault(kind, {"box": region["box"], "motion": []})
            # 区域识别已刷新时，只用同一组坐标下的动作点做几何关联。
            if evidence["box"] == region["box"]:
                evidence["motion"].extend((captured, key[0], key[1], point) for key, point in motion)
        current.frames.append((captured, jpeg))
        duration = CRITICAL_WINDOW_SECONDS if current.critical else WINDOW_SECONDS
        max_frames = MAX_CRY_FRAMES if current.cry_followup else MAX_FRAMES
        if len(current.frames) >= max_frames or captured - current.triggered >= duration:
            self._queue_window(camera, current, final=True)
        elif current.critical or current.cry_followup:
            self._queue_window(camera, current, final=False, interrupted=True)

    def _queue_window(self, camera, view, *, final, interrupted=False):
        session, context, _ = view.source
        frames = tuple((stamp + view.wall_offset, picture) for stamp, picture in view.frames)
        started, ended = frames[0][0], frames[-1][0]
        identity = hashlib.sha256(json.dumps([camera, context, session, view.token, view.triggered]).encode()).hexdigest()[:32]
        last = view.frames[-1][0]
        # 重点窗口从首次触发固定发生时间，后续补帧与中断恢复沿用同一事件。
        anchor_mono = view.triggered if view.critical else (view.triggered + last) / 2
        affected = {kind: {"box": region["box"],
                           "motion": [(stamp - anchor_mono, track, joint, point)
                                      for stamp, track, joint, point in region["motion"]]}
                    for kind, region in view.affected_regions.items()}
        candidate = dict(id=identity, camera=camera, camera_name=view.camera_name, camera_source_context=context,
                         capture_session=session, started=started, ended=ended,
                         captured=anchor_mono + view.wall_offset, anchor_mono=anchor_mono, view_token=view.token,
                         critical=view.critical, affected_regions=affected, capture_interrupted=interrupted)
        if view.previous_candidate:
            candidate["previous_candidate_id"] = view.previous_candidate
        if view.cry_followup:
            candidate["cry_followup"] = True
        # 超过正常取样期和允许的单帧间隔后，可直接复核已落盘的故障前画面。
        duration = CRITICAL_WINDOW_SECONDS if view.critical else WINDOW_SECONDS
        ready_at = 0. if final else view.triggered + view.wall_offset + duration + MAX_TIMESTAMP_GAP
        kind = WindowKind.CRITICAL if view.critical else WindowKind.CRY if view.cry_followup else WindowKind.ROUTINE
        self.pending.setdefault(camera, {})[kind] = candidate, frames, ready_at
        if final:
            view.frames.clear()
            if view.critical:
                view.priority_ready.update(dict.fromkeys(CRITICAL_REGIONS.intersection(affected), last + REARM_SECONDS))
            else:
                view.routine_ready = last + REARM_SECONDS
                # 已开的普通窗口若覆盖了足够的回应画面，沿用这份证据。
                if view.cry_followup and view.cry_request and last - view.cry_request.heard >= WINDOW_SECONDS / 2:
                    view.cry_request = None
            # 连续看到同一追踪对象时，下一次复核才有本视角内的相邻观察可比较。
            view.continuous_people = {track for track, joint in view.points if joint == "center"}
            view.previous_candidate = identity if view.continuous_people else None
        self._submit(camera)

    def _offer_probe(self, camera, view, captured, jpeg):
        previous = view.previous_scene_frame
        view.previous_scene_frame = (captured, jpeg)
        if (previous is None or captured < view.next_probe or camera in self.probes
                or not SAMPLE_SECONDS <= captured - previous[0] <= MAX_TIMESTAMP_GAP):
            return
        stamp = self.clock() - (self.steady() - captured)
        self.probes[camera] = asyncio.create_task(
            self._save_probe(camera, view, captured, stamp, previous, jpeg), name="friday-care-scene")

    async def _save_probe(self, camera, view, captured, stamp, previous, jpeg):
        try:
            await self.io.call(self.inbox.offer_probe, camera, secrets.token_hex(16), view.token, stamp,
                               previous[0] - captured, previous[1], jpeg)
            view.next_probe = captured + REGION_SCAN_SECONDS
        except (OSError, sqlite3.Error, SafetyStorageBusy):
            pass
        finally:
            self.probes.pop(camera, None)

    def _current_regions(self, view):
        if not (self.scene_enabled and view.scene and 0 <= self.steady() - view.last <= VIEW_FRESH_SECONDS):
            return []
        stamp, regions = view.scene
        return regions if 0 <= self.clock() - stamp < REGION_FRESH_SECONDS else []

    def regions(self, camera):
        view = self.views.get(camera)
        return region_status(self._current_regions(view)) if view is not None else {}

    def retire(self, camera):
        view = self.views.pop(camera, None)
        if view is not None and (view.critical or view.cry_followup) and view.frames:
            self._queue_window(camera, view, final=True, interrupted=True)

    def _live_view(self, camera, session, now):
        view = self.views.get(camera)
        if (self.enabled and view is not None and view.source[2] == session
                and 0 <= now - view.last <= VIEW_FRESH_SECONDS):
            return view
        return None

    def review_pending(self, camera, session):
        now = self.steady()
        current = self._live_view(camera, session, now)
        if not self.scene_enabled or current is None or current.completed_at >= current.pending_since:
            return False
        age = now - current.pending_since
        if 0 <= age < EVENT_FOCUS_TAIL_SECONDS:
            return True
        hold = current.review_hold
        return (0 <= age < CAMERA_REVIEW_HOLD_SECONDS and hold is not None
                and hold[0] == current.pending_since and self.clock() < hold[1])

    def confirmed_focus(self, camera, session):
        now = self.steady()
        current = self._live_view(camera, session, now)
        if current is None or not current.focus:
            return None
        event, kind, observed, until_wall = current.focus
        until = min(now + (until_wall - self.clock()), observed + CAMERA_REVIEW_HOLD_SECONDS + EVENT_FOCUS_TAIL_SECONDS)
        if kind in CARE_MODEL_URGENT and observed <= now < until:
            return event, kind, observed, until
        return None

    async def _receive_feedback(self):
        try:
            now, steady = self.clock(), self.steady()
            presence = [(camera, item) for camera, item in self.views.items()
                        if 0 <= steady - item.last <= VIEW_FRESH_SECONDS
                        and (steady - item.triggered < WINDOW_SECONDS + EVENT_FOCUS_TAIL_SECONDS
                             or steady - item.pending_since < CAMERA_REVIEW_HOLD_SECONDS + EVENT_FOCUS_TAIL_SECONDS)
                        and steady - item.last_presence >= .75]
            if presence:
                await self.io.call(self.inbox.publish_presence,
                                   [(camera, item.token, now - (steady - item.last))
                                    for camera, item in presence], now)
                for _, item in presence:
                    item.last_presence = steady
            views = {item.token: item for item in self.views.values()}
            focuses, scenes, completed, holds = await self.io.call(self.inbox.feedback, tuple(views), now)
            for token, item in views.items():
                item.focus = focuses.get(token)
                item.scene = scenes.get(token)
                item.completed_at = completed.get(token, item.completed_at)
                item.review_hold = holds.get(token)
        except (OSError, ValueError, sqlite3.Error, SafetyStorageBusy):
            pass
        finally:
            self.feedback_task = None

    async def refresh(self):
        try:
            enabled, scene_enabled = await asyncio.to_thread(review_switches, self.settings)
            if (self.enabled and not enabled) or not (enabled or scene_enabled):
                for camera in tuple(self.views):
                    self.retire(camera)
            self.enabled, self.scene_enabled = enabled, scene_enabled
        finally:
            self.reload = None

    def _submit(self, camera):
        if camera not in self.writes:
            self.writes[camera] = asyncio.create_task(self._save(camera), name="friday-care-activity")

    async def _save(self, camera):
        try:
            while snapshots := self.pending.get(camera):
                priority = max(snapshots)
                snapshot = snapshots[priority]
                candidate, frames, ready_at = snapshot
                try:
                    await self.io.call(self.inbox.save, candidate, frames, ready_at=ready_at)
                except (OSError, sqlite3.Error, SafetyStorageBusy):
                    if self.closed:
                        return
                    await asyncio.sleep(1)
                else:
                    if snapshots[priority] is snapshot:
                        del snapshots[priority]
                        if not snapshots:
                            self.pending.pop(camera)
        finally:
            self.writes.pop(camera, None)

    async def close(self):
        self.closed = True
        for camera in tuple(self.views):
            self.retire(camera)
        tasks = [task for task in (self.reload, self.feedback_task, *self.probes.values()) if task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for camera in tuple(self.pending):
            self._submit(camera)
        await asyncio.gather(*self.writes.values(), return_exceptions=True)
        await self.io.close()
