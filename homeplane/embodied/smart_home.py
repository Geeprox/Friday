"""根据人体轨迹识别开合窗帘手势与注意状态。"""

import math
import secrets


class WindowGesture:
    """A paired horizontal closed-to-open movement, not a static arms-out pose."""

    def __init__(self):
        self.owner = None
        self.phase = None
        self.pending = None
        self.since = None
        self.anchor = None
        self.last = -100.0
        self.last_seen = None
        self.phase_at = None
        self.sequence = 0
        self.session = secrets.token_hex(4)
        self.public = {"pose": "unknown", "progress": 0.0, "reason": "双手先在胸前合拢，再向两侧打开"}

    def reset(self):
        self.owner = None
        self._reset_pose()
        self.last_seen = None

    def _reset_pose(self):
        self.phase = self.pending = self.since = self.anchor = self.phase_at = None

    def update(self, person, now):
        if not math.isfinite(now):
            self.reset()
            return None
        if self.last_seen is not None:
            if now <= self.last_seen:
                return None
            if now - self.last_seen > 1.0:
                self.reset()
        self.last_seen = now
        if person is None:
            self.reset()
            return None
        if self.owner != person["id"]:
            self.reset()
            self.owner = person["id"]
            self.last_seen = now
        j = person.get("joints", {})

        def q(k):
            x = j.get(k)
            return x if x and x.get("confidence", 0) >= 0.4 else None

        ls, rs, lw, rw, lh, rh = [
            q(k) for k in ("leftShoulder", "rightShoulder", "leftWrist", "rightWrist", "leftHip", "rightHip")
        ]
        if not all((ls, rs, lw, rw, lh, rh)):
            self._reset_pose()
            self.public = {"pose": "unknown", "progress": 0.0, "reason": "让双手、肩部与髋部清晰可见"}
            return None
        width = abs(ls["x"] - rs["x"])
        cy = (ls["y"] + rs["y"]) / 2
        cx = (ls["x"] + rs["x"]) / 2
        torso = (lh["y"] + rh["y"]) / 2 - cy
        if width < 0.025 or torso < 0.025:
            self._reset_pose()
            self.public = {"pose": "unknown", "progress": 0.0, "reason": "让双手、肩部与髋部清晰可见"}
            return None
        hands = sorted(((lw["x"] - cx) / width, (rw["x"] - cx) / width))
        span = hands[1] - hands[0]
        horizontal = max(abs(lw["y"] - cy), abs(rw["y"] - cy)) < torso * 0.85
        pose = (
            "open" if horizontal and span > 2.3 else "closed" if horizontal and span < 1.1 else "transition"
        )
        self.public = {"pose": pose, "span": round(span, 2), "progress": 0.0, "reason": "双臂在胸前水平开合"}
        if not horizontal:
            # 运动或遮挡前的端点不能与之后偶然出现的伸臂合成一条控制手势。
            self._reset_pose()
            return None
        if self.phase_at is not None and now - self.phase_at > 1.5:
            self._reset_pose()
        if pose == "transition":
            self.pending = None
            self.since = None
            return None
        if pose != self.pending:
            self.pending = pose
            self.since = now
        hold = 0.18 if self.phase is None else 0.06
        self.public["progress"] = round(min(1, (now - self.since) / hold), 2)
        if now - self.since < hold:
            return None
        if self.phase is None:
            self.phase = pose
            self.anchor = hands
            self.phase_at = now
            return None
        if pose == self.phase:
            self.anchor = hands
            self.phase_at = now
            return None
        outward = hands[0] < self.anchor[0] - 0.25 and hands[1] > self.anchor[1] + 0.25
        inward = hands[0] > self.anchor[0] + 0.25 and hands[1] < self.anchor[1] - 0.25
        action = "open" if pose == "open" and outward else "close" if pose == "closed" and inward else None
        if action is None:
            return None
        if now - self.last < 0.55:
            return None
        self.phase = pose
        self.anchor = hands
        self.phase_at = now
        self.last = now
        self.sequence += 1
        self.public["reason"] = "识别到打开动作" if action == "open" else "识别到合拢动作"
        return {
            "action": action,
            "person_id": person["id"],
            "id": f"window:{self.session}:{person['id']}:{self.sequence}",
        }


class Attention:
    """Experimental binocular pupil plus head gate; unresolved eyes never qualify."""

    def __init__(self):
        self.since = {}
        self.latest = {}
        self.public = []

    def update(self, people, faces, now):
        rows = []
        live = set()
        for p in people:
            live.add(p["id"])
            nose = p.get("joints", {}).get("nose")
            best = None
            if nose:
                matches = [
                    f
                    for f in faces
                    if f["box"]["x"] - 0.02 <= nose["x"] <= f["box"]["x"] + f["box"]["w"] + 0.02
                    and f["box"]["y"] - 0.02 <= nose["y"] <= f["box"]["y"] + f["box"]["h"] + 0.02
                ]
                if matches:
                    best = max(matches, key=lambda f: f.get("confidence", 0))
            fresh = bool(best and best.get("sample_age_ms", 9999) < 400)
            facing = bool(fresh and best.get("facing_candidate"))
            clear = bool(fresh and best.get("eyes_clear"))
            gazing = bool(facing and clear and best.get("gaze_candidate"))
            if gazing:
                self.since.setdefault(p["id"], now)
            else:
                self.since.pop(p["id"], None)
            stable = gazing and now - self.since[p["id"]] >= 0.4
            reason = (
                "gaze_candidate"
                if gazing
                else "eyes_not_resolved"
                if facing and not clear
                else "eyes_away"
                if facing
                else "head_not_toward"
                if fresh
                else "face_unavailable"
            )
            row = {
                "person_id": p["id"],
                "state": "gaze_candidate" if stable else "checking" if gazing else "unknown",
                "qualified": stable,
                "head_facing": facing,
                "eyes_clear": clear,
                "reason": reason,
                "method": "head_and_pupil_geometry_experimental",
                "precise_eye_gaze": False,
            }
            if best:
                row.update(
                    yaw=best.get("yaw"),
                    pitch=best.get("pitch"),
                    face_pixels=best.get("face_pixels"),
                    eyes=best.get("eyes", []),
                    gaze_source_size=best.get("gaze_source_size"),
                )
            rows.append(row)
        self.since = {k: v for k, v in self.since.items() if k in live}
        self.public = rows
        self.latest = {r["person_id"]: r for r in rows}
        return rows

    def candidate(self, preferred=None):
        qualified = [r["person_id"] for r in self.public if r["qualified"]]
        if len(qualified) != 1:
            return None
        return qualified[0] if preferred is None or qualified[0] == preferred else None
