"""把当天保存的看护观察、原片和镜头覆盖汇成可重读的日报。"""

import asyncio
import math
import os
import sqlite3
import time
from datetime import datetime, time as day_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .care_cry_response import attach_cry_care
from .care_cry_timeline import empty_report
from .care_incidents import group_id, group_time
from .embodied.camera_event_focus import CARE_MODEL_ROUTINE, CARE_MODEL_URGENT, CARE_TIMED_ROUTINE, important_kind
from .embodied.care_activity import MAX_TIMESTAMP_GAP, REARM_SECONDS
from .embodied.safety_storage import SafetyStorageBusy


ACTIVITY_EVIDENCE_SECONDS = 12.
ROUTINE_GAP_SECONDS = REARM_SECONDS + MAX_TIMESTAMP_GAP
REPORT_EVIDENCE_MARGIN = 2 * ACTIVITY_EVIDENCE_SECONDS + ROUTINE_GAP_SECONDS


def report_timezone(name):
    if not name:
        name = os.getenv("TZ")
    if not name:
        local = str(Path("/etc/localtime").resolve())
        _, separator, suffix = local.rpartition("/zoneinfo/")
        name = suffix if separator else "UTC"
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError):
        return ZoneInfo("UTC")


def report_observation(event):
    if event.get("status") == "test" or event.get("simulated") is True:
        return None
    kind = event.get("kind")
    if kind == "sound_review" and event.get("sound_kind") == "crying":
        kind = "crying"
    elif kind == "visual_review":
        kind = event.get("visual_kind")
    if kind not in (CARE_MODEL_ROUTINE | CARE_MODEL_URGENT | {"fall", "crying", "face_obscured", "rapid_movement"}):
        return None
    captured = event.get("captured_at")
    if type(captured) not in (float, int) or not 0 < captured < 253402300800:
        captured = event["at"]
    evidence = event.get("sound_evidence")
    sustained = isinstance(evidence, dict) and evidence.get("pattern") == "sustained_infant_cry"
    item = dict(id=event["id"], kind=kind, captured=captured, camera=event.get("camera"),
                camera_name=event.get("camera_name"),
                message=event.get("message"), review=event.get("review", "unreviewed"),
                sustained_cry=sustained, urgent=important_kind(event) is not None)
    if isinstance(event.get("care_group"), dict):
        item["care_group"] = event["care_group"]
    bounds = event.get("observation")
    if kind == "rollover" and isinstance(bounds, dict):
        start, end = bounds.get("start"), bounds.get("end")
        if all(type(value) in (int, float) and math.isfinite(value) for value in (start, end)) and 0 < end - start <= 12.:
            item["rollover"] = dict(start=start, end=end, review_id=bounds.get("review_id"))
    if kind in CARE_TIMED_ROUTINE and isinstance(bounds := event.get("care_interval"), dict):
        start, end = bounds.get("start"), bounds.get("end")
        if (all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
                and 0 < start < end < 253402300800 and end - start <= ACTIVITY_EVIDENCE_SECONDS
                and max(abs(start - captured), abs(end - captured)) <= ACTIVITY_EVIDENCE_SECONDS):
            detail = {key: bounds[key] for key in ("review_id", "view", "previous") if isinstance(bounds.get(key), str)}
            scope = [event.get("camera_source_context"), event.get("capture_session")]
            if all(isinstance(value, str) and value for value in scope):
                detail["capture_scope"] = scope
            item["routine"] = dict(detail, start=start, end=end,
                                   leading=bounds.get("leading") is True, trailing=bounds.get("trailing") is True)
    return item


def count_rollovers(events, day_start, day_end):
    grouped = []
    total = 0
    for event in sorted(events, key=lambda item: item.get("rollover", {}).get("start", item["captured"])):
        bounds = event.get("rollover")
        camera = event.get("camera")
        if not bounds or not isinstance(camera, str):
            total += day_start <= event["captured"] < day_end
            continue
        start, end = bounds["start"], bounds["end"]
        grouped = [row for row in grouped if row[1] > start]
        # 同一动作的每个视角都必须与同一段证据交叠，两次相邻翻身不会借由另一镜头串在一起。
        match = next((i for i, (left, right, seen, _) in enumerate(grouped)
                      if camera not in seen and min(right, end) - max(left, start) >= .5), None)
        if match is None:
            total += day_start <= event["captured"] < day_end
            grouped.append((start, end, {camera}, event))
        else:
            left, right, seen, primary = grouped[match]
            grouped[match] = (max(left, start), min(right, end), seen | {camera}, primary)
            event["same_rollover_as"] = primary["id"]
    return total


def count_routines(events, day_start, day_end):
    counted = {}
    windows = {}
    reviewed = {}
    available = (event for event in events if event["review"] != "false_alarm")
    for event in sorted(available, key=lambda row: (row.get("routine", {}).get("start", row["captured"]), row["id"])):
        evidence = event.get("routine")
        began = evidence["start"] if evidence else event["captured"]
        kind = event["kind"]
        if evidence and isinstance(evidence.get("view"), str) and event.get("camera"):
            scope = (kind, event["camera"], evidence["view"])
            end = evidence["end"]
            ranges = [window for window in windows.get(scope, ()) if window[1] > began]
            matches = [index for index, (left, right, _) in enumerate(ranges)
                       if min(right, end) - max(left, began) >= .5]
            predecessor = evidence.get("previous")
            previous = reviewed.get((scope, predecessor), ()) if evidence["leading"] and predecessor else ()
            continuity = [(item, began - item["routine"]["end"]) for item in previous
                          if item["routine"]["trailing"] and 0 <= began - item["routine"]["end"] <= ROUTINE_GAP_SECONDS]
            reviewed.setdefault((scope, evidence.get("review_id")), []).append(event)
            if len(matches) == 1:
                index, = matches
                left, right, earlier = ranges[index]
                ranges[index] = (max(left, began), min(right, end), earlier)
                event["same_routine_as"] = earlier["id"]
            else:
                ranges.append((began, end, event))
                if not matches and len(continuity) == 1:
                    (earlier, seconds), = continuity
                    event.update(same_routine_as=earlier["id"], routine_gap_seconds=round(seconds, 3))
            windows[scope] = ranges
        if "same_routine_as" not in event and day_start <= began < day_end:
            counted[kind] = counted.get(kind, 0) + 1
    return counted


def daily_incidents(events):
    groups = {}
    for event in events:
        groups.setdefault(group_id(event), []).append(event)
    for identifier, views in groups.items():
        first = next((event for event in views if event["id"] == identifier), views[0])
        alternates = [event for event in views if event["id"] != first["id"]]
        yield dict(first, views=alternates) if alternates else first


class CareDaily:
    def __init__(self, coverage, originals, *, clock=time.time, sensing=None):
        self.coverage, self.originals, self.clock = coverage, originals, clock
        self.sensing = sensing
        self.reviews = None

    async def report(self, day, timezone):
        generated = self.clock()
        today = datetime.fromtimestamp(generated, timezone).date()
        day = day or today
        if day > today:
            raise ValueError("care_report_future_day")
        start = datetime.combine(day, day_time.min, timezone).timestamp()
        end = datetime.combine(day + timedelta(days=1), day_time.min, timezone).timestamp()
        through = max(start, min(end, generated))
        coverage = self.coverage.window(start, through)
        events = {}
        boundary_rollovers = []
        routines = {}
        observation_state = "unavailable"
        crying = empty_report("unavailable")
        if self.originals.archive.simulated():
            observation_state = "simulated"
            crying = empty_report("simulated")
        elif self.originals.recordings is not None:
            store = self.originals.recordings.store
            timeline = getattr(store, "cry_timeline", None)
            if timeline is not None:
                try:
                    crying = await self.originals.storage_io.call(timeline.report, start, through, include_sources=True)
                except (OSError, sqlite3.Error, SafetyStorageBusy, ValueError):
                    pass
            try:
                rows = await self.originals.storage_io.call(
                    store.care_observations, start - REPORT_EVIDENCE_MARGIN, through + REPORT_EVIDENCE_MARGIN)
                for event in rows:
                    stamp = event["captured"]
                    if stamp > generated:
                        continue
                    logged = event.get("routine")
                    if event["kind"] in CARE_TIMED_ROUTINE:
                        routines[event["id"]] = event
                    if start <= group_time(event) < through or (logged and logged["start"] < through and logged["end"] > start):
                        events[event["id"]] = event
                    elif (event["kind"] == "rollover" and event["review"] != "false_alarm"
                          and start - ACTIVITY_EVIDENCE_SECONDS <= stamp < through + ACTIVITY_EVIDENCE_SECONDS):
                        boundary_rollovers.append(event)
                observation_state = "recorded"
            except (OSError, sqlite3.Error, SafetyStorageBusy, ValueError):
                pass
        for original in self.originals.entries(start - 12, through + 12):
            identifier = original["event_id"]
            event = events.get(identifier)
            if event is None:
                captured = datetime.fromisoformat(original["captured_at"]).timestamp()
                event = dict(id=identifier, kind=original["kind"], camera_name=original["camera_name"],
                             captured=captured, review="unreviewed", message=original["message"])
                if original.get("care_group"):
                    event["care_group"] = original["care_group"]
                if not start <= group_time(event) < through or captured > generated:
                    continue
                events[identifier] = event
            event["original"] = original
        pending_priority_reviews = 0
        if self.reviews is not None:
            pending_priority_reviews = self.reviews.pending_priority(start, through)
            reviews = self.reviews.for_day(start - REPORT_EVIDENCE_MARGIN, through + REPORT_EVIDENCE_MARGIN)
            for identifier, event in events.items():
                evidence = event.get("rollover") or event.get("routine") or {}
                review = reviews.get(evidence.get("review_id") or identifier)
                if review is not None:
                    event["model_review"] = review
        totals = {}
        rollovers = []
        ordered = sorted(daily_incidents(events.values()), key=lambda event: (-group_time(event), event["id"]))
        for event in ordered:
            if event["review"] == "false_alarm":
                continue
            kind = event["kind"]
            if kind == "rollover":
                rollovers.append(event)
            elif kind in CARE_TIMED_ROUTINE:
                routines.setdefault(event["id"], event)
            else:
                totals[kind] = totals.get(kind, 0) + 1
        if rollovers:
            totals["rollover"] = count_rollovers([*boundary_rollovers, *rollovers], start, through)
        totals.update(count_routines(routines.values(), start, through))
        cry_candidates = [event for event in ordered if event["kind"] == "crying" and event["review"] != "false_alarm"]
        for episode in crying["episodes"]:
            match = next((event for event in cry_candidates
                          if event.get("camera") in episode["cameras"]
                          and episode["start"] <= event["captured"] <= episode["end"]), None)
            if match:
                episode["event_id"] = match["id"]
        supplemental = None
        if self.sensing is not None:
            try:
                supplemental = await asyncio.to_thread(self.sensing.snapshot, start, through)
            except (OSError, sqlite3.Error, ValueError):
                supplemental = {"storage_error": True, "sources": [], "messages": []}
        attach_cry_care(crying["episodes"], routines.values(), coverage["cameras"],
                        (supplemental or {}).get("messages", ()), through)
        for event in routines.values():
            event.get("routine", {}).pop("capture_scope", None)
        for camera in coverage["cameras"]:
            camera.pop("source_context", None)
        return dict(day=day.isoformat(), today=today.isoformat(), timezone=timezone.key,
                    start=start, end=end, through=through, generated=generated, **coverage,
                    observation_state=observation_state, counts=totals, events=ordered, crying_timeline=crying,
                    supplemental=supplemental, pending_priority_reviews=pending_priority_reviews)
