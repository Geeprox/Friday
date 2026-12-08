"""本机重点事件在当前镜头视角上的停留请求。"""

from dataclasses import dataclass

CAMERA_REVIEW_HOLD_SECONDS = 30
EVENT_FOCUS_TAIL_SECONDS = 15
CARE_MODEL_BASIS = "care_model_activity"
CARE_MODEL_URGENT = {"mouth_nose_covered", "unidentified_item_added", "possible_fall"}
CARE_TIMED_ROUTINE = {"feeding", "diaper_change", "soothing"}
CARE_MODEL_ROUTINE = CARE_TIMED_ROUTINE | {"prone_posture", "rollover"}
PRIORITY = {"fall": 3, "possible_fall": 3, "face_obscured": 3, "rapid_movement": 2,
            "mouth_nose_covered": 3, "unidentified_item_added": 3}


def important_kind(event):
    if event.get("simulated") is not False or event.get("review") == "false_alarm":
        return None
    if event.get("kind") == "fall":
        return "fall"
    if event.get("kind") != "visual_review":
        return None
    kind, basis = event.get("visual_kind"), event.get("basis")
    if basis == CARE_MODEL_BASIS:
        return kind if kind in CARE_MODEL_URGENT else None
    if (kind == "possible_fall"
            or kind == "face_obscured" and basis == "two_disjoint_local_windows"
            or kind == "rapid_movement" and basis == "same_pair_rapid_window"):
        return kind
    return None


@dataclass(frozen=True)
class CameraEventFocus:
    event_id: str
    kind: str
    session: str
    view_epoch: int
    observed: float
    until: float
    revision: int
    track: str | None = None

    def public(self):
        return {"event_id": self.event_id, "kind": self.kind}
