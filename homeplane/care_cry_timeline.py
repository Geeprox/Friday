"""婴儿哭声的声音证据、观察覆盖和跨镜头汇总。"""

import asyncio
import math
import os
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import dataclass

from .embodied.camera_audio import SAMPLE_RATE
from .embodied.safety_storage import SafetyIO, SafetyStorageBusy


MAX_WINDOW_GAP = .6
CLOCK_TOLERANCE = .8
MIN_SHARED_AUDIO = .25
ANALYSIS_SECONDS = 2
MIN_PROOF_SECONDS = 2 * ANALYSIS_SECONDS


@dataclass(frozen=True)
class CryWindow:
    camera: str
    context: str
    capture: str
    epoch: int
    first_sample: int
    last_sample: int
    received_at: float
    positive: bool
    brief: bool = False


def union(spans):
    ranges = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if ranges and start <= ranges[-1][1]:
            ranges[-1] = ranges[-1][0], max(ranges[-1][1], end)
        else:
            ranges.append((start, end))
    return ranges


def seconds_in(spans, start, end):
    return sum(max(0., min(right, end) - max(left, start)) for left, right in union(spans))


def source_groups(rows):
    previous = None
    current = []

    def confirmed(group):
        if any("brief" in row.keys() and row["brief"] for row in group):
            return True
        return (sum(row["witnesses"] for row in group) >= 2
                and sum(row["last_sample"] - row["first_sample"] for row in group) >= MIN_PROOF_SECONDS * SAMPLE_RATE)

    for row in rows:
        same = previous and tuple(row[key] for key in ("camera", "context", "capture", "epoch")) == tuple(
            previous[key] for key in ("camera", "context", "capture", "epoch"))
        adjacent = (same and 0 <= row["first_sample"] - previous["last_sample"] <= MAX_WINDOW_GAP * SAMPLE_RATE
                    and -MAX_WINDOW_GAP <= row["start_at"] - previous["end_at"] <= MAX_WINDOW_GAP + .001)
        if current and (not adjacent or not row["positive"]):
            if confirmed(current):
                yield current
            current = []
        if row["positive"]:
            current.append(row)
        previous = row
    if current and confirmed(current):
        yield current


def episodes(groups):
    events = []
    for group in groups:
        spans = union((row["start_at"], row["end_at"]) for row in group)
        witness = group[0]
        events.append((spans, {witness["camera"]: (witness["context"], witness["capture"], spans)}))
    # 只有同一时间段互相听到的记录才合并。空档仍保留在观测时长之外。
    merged = []
    active = []
    for spans, sources in sorted(events, key=lambda item: item[0][0][0]):
        keep = []
        for other, heard in active:
            if other[-1][1] - spans[0][0] < MIN_SHARED_AUDIO:
                merged.append((other, heard))
                continue
            common = any(min(a[1], b[1]) - max(a[0], b[0]) >= MIN_SHARED_AUDIO for a in spans for b in other)
            if common and sources.keys().isdisjoint(heard):
                spans = union([*spans, *other])
                sources.update(heard)
            else:
                keep.append((other, heard))
        active = [*keep, (spans, sources)]
    return sorted([*merged, *active], key=lambda item: item[0][0][0])


def empty_report(state="no_audio"):
    return dict(state=state, started_count=0, observed_seconds=0, analyzed_seconds=0, episodes=[])


class CryTimeline:
    def __init__(self, path):
        self.path = path

    def write(self, windows):
        with closing(sqlite3.connect(self.path, timeout=.5)) as db:
            os.chmod(self.path, 0o600)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cry_runs (
                    camera TEXT NOT NULL, context TEXT NOT NULL, capture TEXT NOT NULL, epoch INTEGER NOT NULL,
                    first_sample INTEGER NOT NULL, last_sample INTEGER NOT NULL,
                    start_at REAL NOT NULL, end_at REAL NOT NULL, positive INTEGER NOT NULL,
                    witness_end INTEGER NOT NULL, witnesses INTEGER NOT NULL, brief INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(camera,context,capture,epoch,first_sample)
                );
                CREATE INDEX IF NOT EXISTS cry_end ON cry_runs(end_at);
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if "brief" not in {row[1] for row in db.execute("PRAGMA table_info(cry_runs)")}:
                    db.execute("ALTER TABLE cry_runs ADD COLUMN brief INTEGER NOT NULL DEFAULT 0")
                for window in windows:
                    self._add(db, window)

    @staticmethod
    def _add(db, window):
        keys = (window.camera, window.context, window.capture, window.epoch)
        tail = db.execute("""
            SELECT * FROM cry_runs WHERE camera=? AND context=? AND capture=? AND epoch=?
            ORDER BY first_sample DESC LIMIT 1
        """, keys).fetchone()
        first, last, end = window.first_sample, window.last_sample, window.received_at
        brief = int(window.positive and window.brief and last - first == ANALYSIS_SECONDS * SAMPLE_RATE)
        if tail and last <= tail["last_sample"]:
            return
        start = end - (last - first) / SAMPLE_RATE
        if tail and first < tail["last_sample"]:
            first = tail["last_sample"]
            start = end - (last - first) / SAMPLE_RATE
        if tail and first == tail["last_sample"] and abs(tail["end_at"] - start) <= CLOCK_TOLERANCE:
            start = tail["end_at"]
            end = start + (last - first) / SAMPLE_RATE
            if tail["positive"] == window.positive:
                independent = int(window.first_sample >= tail["witness_end"])
                db.execute("""
                    UPDATE cry_runs SET last_sample=?,end_at=?,witnesses=witnesses+?,
                          witness_end=CASE WHEN ? THEN ? ELSE witness_end END,brief=MAX(brief,?)
                    WHERE camera=? AND context=? AND capture=? AND epoch=? AND first_sample=?
                """, (last, end, independent, independent, last, brief, *keys, tail["first_sample"]))
                return
        db.execute("""
            INSERT INTO cry_runs(camera,context,capture,epoch,first_sample,last_sample,start_at,end_at,
                                 positive,witness_end,witnesses,brief) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (*keys, first, last, start, end, int(window.positive), last, 1, brief))

    def report(self, start, end, *, include_sources=False):
        if not self.path.is_file():
            return empty_report()
        # 日期边界附近读出整段；只把落在报告日期内的部分计入总量。
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT * FROM cry_runs WHERE end_at>? AND start_at<?
                ORDER BY camera,context,capture,epoch,first_sample
            """, (start - 6, end + 6)).fetchall()
        analyzed = seconds_in([(row["start_at"], row["end_at"]) for row in rows], start, end)
        if not analyzed:
            return empty_report()
        found = []
        all_spans = []
        for spans, sources in episodes(source_groups(rows)):
            observed = seconds_in(spans, start, end)
            if not observed:
                continue
            begins = spans[0][0]
            ends = spans[-1][1]
            all_spans.extend(spans)
            entry = dict(start=max(start, begins), end=min(end, ends), began_before_day=begins < start,
                         continues_after_period=ends > end, observed_seconds=round(observed, 3),
                         cameras=sorted(sources))
            if include_sources:
                entry["source_windows"] = sources
            found.append(entry)
        return dict(state="observed", started_count=sum(not item["began_before_day"] for item in found),
                    observed_seconds=round(seconds_in(all_spans, start, end), 3),
                    analyzed_seconds=round(analyzed, 3), episodes=found)


class CryRecorder:
    def __init__(self, timeline):
        self.timeline = timeline
        self.io = SafetyIO(max_pending=1, thread_name_prefix="friday-cry-timeline")
        self.pending = deque(maxlen=256)
        self.task = None
        self.error = None
        self.dropped = 0

    def offer(self, window):
        if not math.isfinite(window.received_at) or window.last_sample - window.first_sample != ANALYSIS_SECONDS * SAMPLE_RATE:
            return
        if len(self.pending) == self.pending.maxlen:
            self.dropped += 1
        self.pending.append(window)
        if self.task is None:
            self.task = asyncio.create_task(self._flush(), name="friday-cry-timeline")

    async def _flush(self):
        try:
            while self.pending:
                batch = tuple(self.pending)
                try:
                    await self.io.call(self.timeline.write, batch)
                except (OSError, sqlite3.Error, SafetyStorageBusy):
                    self.error = "cry_timeline_storage"
                    return
                self.error = None
                for window in batch:
                    if self.pending and self.pending[0] is window:
                        self.pending.popleft()
        finally:
            self.task = None

    async def close(self):
        if self.task is not None:
            await self.task
        if self.pending:
            await self._flush()
        await self.io.close()
