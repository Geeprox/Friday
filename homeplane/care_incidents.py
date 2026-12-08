"""重点事件的关联范围和时间窗口。"""

import json
import math
import re

from .embodied.camera_event_focus import CARE_MODEL_BASIS, CARE_MODEL_URGENT
from .embodied.care_regions import CARE_REGIONS, valid_region_box


EVENT_ID = re.compile(r"[a-f0-9]{32}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS care_incident_views (
    id TEXT PRIMARY KEY, incident TEXT NOT NULL, camera TEXT NOT NULL, kind TEXT NOT NULL,
    room TEXT NOT NULL, area TEXT NOT NULL, started REAL NOT NULL, ended REAL NOT NULL,
    geometry TEXT NOT NULL, UNIQUE(incident,camera)
);
CREATE INDEX IF NOT EXISTS care_incident_window ON care_incident_views(kind,room,area,started);
"""


def observation_scope(event):
    if event.get("basis") != CARE_MODEL_BASIS or event.get("visual_kind") not in CARE_MODEL_URGENT:
        return None
    if event.get("simulated") is not False or not isinstance(event.get("camera"), str):
        return None
    evidence = event.get("care_scope")
    if not isinstance(evidence, dict):
        return None
    start, end = evidence.get("start"), evidence.get("end")
    room, area, box, point = (evidence.get(key) for key in ("room", "area", "box", "point"))
    if (not all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
            or not 0 < start < end < 253402300800 or end - start > 12
            or not isinstance(room, str) or not room
            or area not in CARE_REGIONS or not valid_region_box(box)
            or not isinstance(point, (list, tuple)) or len(point) != 2
            or not all(type(value) in (int, float) for value in point)
            or not (box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3])):
        return None
    return evidence


def same_action_time(first_start, first_end, second_start, second_end):
    if abs(first_start - second_start) > 2 or abs(first_end - second_end) > 2:
        return False
    overlap = min(first_end, second_end) - max(first_start, second_start)
    return overlap >= max(.5, .5 * min(first_end - first_start, second_end - second_start))


def group_id(event):
    group = event.get("care_group")
    return group["id"] if isinstance(group, dict) else event["id"]


def group_time(event):
    group = event.get("care_group")
    return group["captured"] if isinstance(group, dict) else event["captured"]


def overlapping_roots(db, event, scope):
    rows = db.execute("""
        SELECT v.id,v.started,v.ended,v.geometry,o.captured FROM care_incident_views v
        JOIN care_observations o ON o.id=v.id
        WHERE v.id=v.incident AND v.kind=? AND v.room=? AND v.area=? AND v.camera<>?
          AND v.started BETWEEN ? AND ? AND ABS(v.ended-?)<=2
          AND json_extract(o.value,'$.review')<>'false_alarm'
        ORDER BY v.started,v.id
    """, (event["visual_kind"], scope["room"], scope["area"], event["camera"],
          scope["start"] - 2, scope["start"] + 2, scope["end"]))
    return [row for row in rows if same_action_time(scope["start"], scope["end"], row[1], row[2])]


def candidate_views(db, event):
    if (scope := observation_scope(event)) is None:
        return []
    result = []
    for identifier, start, _, geometry, _ in overlapping_roots(db, event, scope):
        frame = db.execute("""
            SELECT jpeg FROM safety_frames WHERE event=? AND at BETWEEN ? AND ?
            ORDER BY at LIMIT 1
        """, (identifier, start - .05, start + .05)).fetchone()
        if frame is not None:
            result.append((identifier, json.loads(geometry), frame[0]))
    return result


def link_view(db, event, matched):
    scope = observation_scope(event)
    if scope is None:
        return
    linked = []
    if matched:
        for identifier, *_bounds, captured in overlapping_roots(db, event, scope):
            if identifier not in matched:
                continue
            latest_start, first_end, seen = db.execute("""
                SELECT MAX(started),MIN(ended),MAX(camera=?) FROM care_incident_views WHERE incident=?
            """, (event["camera"], identifier)).fetchone()
            overlap = min(first_end, scope["end"]) - max(latest_start, scope["start"])
            if not seen and overlap >= .5:
                linked.append((identifier, captured))
    identifier = event["id"]
    incident, captured = linked[0] if len(linked) == 1 else (identifier, event["captured_at"])
    db.execute("INSERT INTO care_incident_views VALUES(?,?,?,?,?,?,?,?,?)", (
        identifier, incident, event["camera"], event["visual_kind"], scope["room"], scope["area"],
        scope["start"], scope["end"], json.dumps({key: scope[key] for key in ("box", "point")}),
    ))
    if incident != identifier:
        event["care_group"] = {"id": incident, "captured": captured}
