"""将哭声时段和同一次采集会话中的照护证据对齐。"""

from collections import defaultdict

from .care_cry_timeline import CLOCK_TOLERANCE, seconds_in, union
from .embodied.camera_event_focus import CARE_TIMED_ROUTINE


FOLLOWUP_SECONDS = 15.


def observed_action(event, episode, spans, tail, through):
    bounds = event["routine"]
    first, last = bounds["start"], bounds["end"]
    if first >= through:
        return None
    start, end = episode["start"], episode["end"]
    if any(max(left, first) < min(right, last) for left, right in spans):
        timing = "already_active" if first < start else "during"
        delay = first - start
    elif spans[-1][1] >= end - CLOCK_TOLERANCE and end <= first < tail:
        timing = "after"
        delay = first - end
    else:
        return None
    item = dict(id=event["id"], kind=event["kind"], camera_name=event["camera_name"], at=first, timing=timing)
    if timing != "already_active":
        item["delay_seconds"] = round(delay, 3)
    return item


def attach_cry_care(episodes, routines, cameras, messages, through):
    if not episodes:
        return
    actions = defaultdict(list)
    for event in routines:
        scope = event.get("routine", {}).get("capture_scope")
        if scope and event["review"] != "false_alarm":
            actions[event["camera"], *scope].append(event)

    visible = defaultdict(list)
    for camera in cameras:
        visible[camera["id"], camera.get("source_context")].extend(
            (part["start"], part["end"]) for part in camera.get("intervals", ()) if part["reason"] == "usable"
        )

    for index, episode in enumerate(episodes):
        start, end = episode["start"], episode["end"]
        # 哭声再次出现时，后续照护和消息只关联到新的一段。
        boundary = episodes[index + 1]["start"] if index + 1 < len(episodes) else through
        tail = min(through, boundary, end + FOLLOWUP_SECONDS)
        footage = []
        evidence = []
        for camera, (context, capture, heard) in episode.pop("source_windows", {}).items():
            spans = union((max(left, start), min(right, end)) for left, right in heard)
            if not spans:
                continue
            for left, right in spans:
                for opened, closed in visible[camera, context]:
                    overlap = max(left, opened), min(right, closed)
                    if overlap[0] < overlap[1]:
                        footage.append(overlap)
            for event in actions[camera, context, capture]:
                if action := observed_action(event, episode, spans, tail, through):
                    evidence.append(action)
        care = dict(picture_seconds=round(seconds_in(footage, start, end), 3))
        if evidence:
            care["action"] = min(evidence, key=lambda item: (item["at"], item["id"]))
        # 微信的时间来自发送时间。照护发生时间仍以画面或原句为准。
        nearby = [{key: message[key] for key in ("kind", "at", "source")} for message in messages
                  if message["kind"] in CARE_TIMED_ROUTINE and start <= message["at"] < tail]
        if nearby:
            care["wechat"] = nearby
        episode["care"] = care
