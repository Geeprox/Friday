#!/usr/bin/env python3
"""只读采样正在运行的 Friday 四路识别。"""

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from homeplane.care_coverage import RECOGNITION_FRESH_SECONDS, Signal, camera_signal, capture_evidence


@dataclass
class Lane:
    name: str
    source: str | None = None
    seconds: Counter = field(default_factory=Counter)
    latency: Counter = field(default_factory=Counter)
    frames: int | None = None
    counter_id: str | None = None
    published: int = 0
    resets: int = 0
    last_stamp: float = 0.

    def record(self, session, signal):
        frames = session.get("frames")
        if type(frames) is not int or frames < 0:
            return
        counter_id = session.get("frame_counter_id")
        previous, self.frames = self.frames, frames
        previous_id = self.counter_id
        self.counter_id = counter_id if isinstance(counter_id, str) else None
        if previous is None:
            return
        if frames < previous or previous_id != self.counter_id:
            self.resets += 1
            previous = 0
        if frames <= previous:
            return
        self.published += frames - previous
        stamp, latency = session.get("recognition_at"), session.get("latency_ms")
        if (signal.recognition == "running" and stamp > self.last_stamp
                and type(latency) in (int, float) and 0 <= latency <= 10_000):
            self.latency[math.ceil(latency)] += 1
            self.last_stamp = stamp

    def summary(self):
        measured = self.latency.total()
        missed = self.published - measured
        below = sum(count for ms, count in self.latency.items() if ms <= 1000)
        target = (self.published * 95 + 99) // 100
        rank = (measured * 95 + 99) // 100
        p95 = None
        for latency, count in sorted(self.latency.items()):
            rank -= count
            if rank <= 0:
                p95 = latency
                break
        gate = None
        if self.published and self.counter_id and not self.resets:
            if below >= target:
                gate = True
            elif below + missed < target:
                gate = False
        return dict(name=self.name, status_seconds=rounded(self.seconds), p95_ms=p95,
                    measured_publications=measured, missed_publications=missed,
                    counter_resets=self.resets, p95_at_most_1000_ms=gate)


def rounded(counter):
    return {key: round(value, 3) for key, value in counter.items()}


@dataclass(frozen=True)
class Reading:
    signal: Signal
    expires: float
    frame_counter_id: str | None
    frames: int | None
    published_at: float | None
    interrupted_at: float | None

    @classmethod
    def from_status(cls, row, signal, at, last_at):
        expires = at
        published = None
        if signal.recognition == "running":
            stamp, latency = row["recognition_at"], row.get("latency_ms")
            expires = stamp + RECOGNITION_FRESH_SECONDS
            if type(latency) in (int, float) and 0 <= latency <= RECOGNITION_FRESH_SECONDS * 1000:
                # 接收时刻与延迟来自同一帧。为延迟取整留出一毫秒。
                publication = stamp + latency / 1000 + .001
                if publication <= at:
                    published = publication
        counter, count = row.get("frame_counter_id"), row.get("frames")
        gaps = capture_evidence(row, signal, at, last_at)
        starts = [gap.start for gap in gaps.completed]
        if gaps.active is not None:
            starts.append(gaps.active.start)
        return cls(
            signal, expires,
            counter if isinstance(counter, str) and counter else None,
            count if type(count) is int and count >= 0 else None,
            published, min(starts, default=None),
        )

    def missing_interval(self, following, start, span, *, same_clock):
        expiry = self.expires
        if following.interrupted_at is not None:
            expiry = min(expiry, following.interrupted_at)
        end = max(0., min(span, expiry - start))
        resume = span
        if (same_clock and following.interrupted_at is None
                and self.signal.feed == following.signal.feed == "live"
                and self.frame_counter_id is not None
                and self.frame_counter_id == following.frame_counter_id
                and self.frames is not None and following.frames is not None
                and following.frames > self.frames and following.expires > self.expires
                and following.published_at is not None and following.published_at >= start):
            resume = min(span, following.published_at - start)
        return end, max(end, resume)


class Observation:
    def __init__(self, cameras, interval):
        self.lanes = {c["id"]: Lane(c["name"]) for c in cameras}
        if len(cameras) != 4 or len(self.lanes) != 4:
            raise ValueError("本次观测需要四台已登记的镜头")
        self.interval = interval
        self.started, self.begun = time.time(), time.monotonic()
        self.previous = (self.started, self.begun, {})
        self.elapsed = self.fresh = self.usable = self.unknown = 0.
        self.between_samples = self.gap = self.longest_gap = 0.

    def add(self, state, at, tick):
        last_at, last_tick, readings = self.previous
        span = tick - last_tick
        clock_difference = abs((at - last_at) - span)
        self.elapsed += span
        if not readings or span > self.interval * 2 or clock_difference > .25:
            self.unknown += span
            readings = {}

        current = {}
        sessions = state.get("camera_sessions")
        for identifier, lane in self.lanes.items():
            matches = [row for row in sessions if isinstance(row, dict) and row.get("camera") == identifier] if (
                isinstance(sessions, list)) else []
            session = matches[0] if len(matches) == 1 else {}
            context = session.get("source_context")
            if lane.source is None and isinstance(context, str) and context:
                lane.source = context
            if lane.source is None or context != lane.source:
                session = {}
            # 旧版状态缺少帧时间时仍能读取连接状态，无法以它证明识别新鲜度。
            row = {"recognition_at": None, "preview_at": None, **session} if session else {}
            signal = camera_signal(state, row, lane.source, at=at)
            current[identifier] = Reading.from_status(row, signal, at, last_at)
            if state.get("owned") is True:
                lane.record(row, signal)

        missing = [reading.missing_interval(current[identifier], last_at, span, same_clock=clock_difference <= .02)
                   for identifier, reading in readings.items()] or [(0., span)]
        snapshot_overlap = min(start for start, _ in missing)
        if snapshot_overlap and all(reading.signal.reason == "usable" for reading in readings.values()):
            self.usable += snapshot_overlap
        for identifier, lane in self.lanes.items():
            reading = readings.get(identifier)
            lane.seconds[reading.signal.reason if reading is not None else "unsampled"] += span

        # 任一路缺少新鲜识别的并集，就是四路共同识别的缺口。
        cursor = total_missing = 0.
        for start, end in sorted(missing):
            if end <= max(start, cursor):
                continue
            if start > cursor:
                self.gap = 0.
            duration = end - max(start, cursor)
            self.gap += duration
            self.longest_gap = max(self.longest_gap, self.gap)
            total_missing += duration
            cursor = end
        if cursor < span:
            self.gap = 0.
        joint = max(0., span - total_missing)
        self.fresh += joint
        self.between_samples += max(0., joint - snapshot_overlap)
        self.previous = at, tick, current

    def report(self, complete):
        seconds = self.elapsed
        fresh_fraction = self.fresh / seconds if seconds else 0.
        # 未采样时段仍占用预算，短测不能代表连续 30 天的表现。
        missing = max(0., seconds - self.fresh)
        budget = seconds / 10000
        met = self.fresh >= seconds - budget
        return dict(four_way_recognition_missing_seconds=round(missing, 6),
                    four_way_recognition_budget_seconds=round(budget, 6),
                    four_way_recognition_budget_remaining_seconds=round(budget - missing, 6),
                    four_way_at_least_99_99_percent=met if complete and seconds > 0 else None,
                    four_way_30d_target_met=met if complete and seconds >= 30 * 86400 else None,
                    complete=complete, started_at=datetime.fromtimestamp(self.started, UTC).isoformat(),
                    elapsed_seconds=round(seconds, 3), sample_interval_seconds=self.interval,
                    unsampled_seconds=round(self.unknown, 3),
                    four_way_recognizing_seconds=round(self.fresh, 3),
                    four_way_recognition_between_samples_seconds=round(self.between_samples, 3),
                    four_way_usable_seconds=round(self.usable, 3),
                    four_way_longest_recognition_gap_seconds=round(self.longest_gap, 3),
                    four_way_recognizing_fraction=round(fresh_fraction, 6),
                    four_way_at_least_95_percent=fresh_fraction >= .95 if complete else None,
                    four_way_at_least_99_percent=fresh_fraction >= .99 if complete else None,
                    cameras={identifier: lane.summary() for identifier, lane in self.lanes.items()})


def snapshot(path, result):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(result, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def observe(client, seconds, interval, checkpoint):
    roster = (await client.get("/api/embodied/cameras")).raise_for_status().json()["cameras"]
    run = Observation(roster, interval)
    deadline, publish = run.begun + seconds, run.begun
    complete = False
    try:
        while time.monotonic() < deadline:
            started = time.monotonic()
            try:
                async with asyncio.timeout(interval * 2):
                    state = (await client.get("/api/embodied/status", params={"coverage": "true"})).raise_for_status().json()
            except (TimeoutError, httpx.HTTPError, ValueError):
                state = {}
            tick, at = time.monotonic(), time.time()
            run.add(state if isinstance(state, dict) else {}, at, tick)
            if tick >= publish:
                checkpoint(run.report(False))
                publish = tick + 30
            await asyncio.sleep(max(0, min(started + interval, deadline) - time.monotonic()))
        run.add({}, time.time(), time.monotonic())
        complete = True
    finally:
        checkpoint(run.report(complete))
    return run.report(complete)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:8740", help="已运行的本机 Friday 控制台地址")
    parser.add_argument("--seconds", required=True, type=float, help="观测时长，单位为秒")
    parser.add_argument("--interval", default=.1, type=float, help="状态采样间隔，单位为秒")
    parser.add_argument("--output", required=True, type=Path, help="在已有目录中新建 JSON 回执")
    args = parser.parse_args()
    origin = urlsplit(args.origin)
    if (origin.scheme != "http" or origin.hostname not in {"127.0.0.1", "::1", "localhost"}
            or origin.username is not None or origin.path not in {"", "/"} or origin.query or origin.fragment):
        parser.error("请输入已有的本机控制台来源")
    if (not math.isfinite(args.seconds) or args.seconds <= 0
            or not math.isfinite(args.interval) or not .05 <= args.interval <= 5):
        parser.error("观测时长须大于零，采样间隔须在 0.05 至 5 秒之间")
    try:
        os.close(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        parser.exit(1, f"无法新建观测回执 {args.output}\n")

    async def run():
        async with httpx.AsyncClient(base_url=args.origin, timeout=5, trust_env=False) as client:
            return await observe(client, args.seconds, args.interval, lambda value: snapshot(args.output, value))

    try:
        result = asyncio.run(run())
    except KeyboardInterrupt:
        if args.output.stat().st_size == 0:
            snapshot(args.output, dict(complete=False, interrupted=True))
        parser.exit(130, f"观测已停止，回执保存在 {args.output}\n")
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        if args.output.stat().st_size == 0:
            snapshot(args.output, dict(complete=False, error=type(error).__name__))
        parser.exit(1, f"观测未完成，回执保存在 {args.output}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
