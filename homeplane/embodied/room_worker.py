"""Stateful native Room owner. Its private pipe never records live frames."""

import json
import os
import re
import sys
from pathlib import Path

from .media_packet import read_picture
from .room_protocol import MAX_JPEG, MAX_REPLY, MAX_REQUEST, packet


def open_room(folder, picture):
    os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"] = str(4096 * 4096)
    import cv2
    from .camera_view_reference import ViewReferenceProbe
    from .room_engine import load_room

    # 每路独立进程并行，限制单个匹配器抢占其他镜头的计算时间。
    cv2.setNumThreads(2)
    room = load_room(folder, picture)
    room.view_reference = ViewReferenceProbe(folder)
    return room


def draft(room):
    if room.registration is None:
        return None
    import numpy as np

    from .room_engine import calibration_draft, project

    result = calibration_draft(room.calibration_candidate)
    inverse = np.linalg.inv(room.registration)
    for item in result["anchors"] + result["seats"]:
        point = project(inverse, item["image"])
        if point:
            item["image"] = point
    return result


def serve(reader, writer, folder, *, factory=open_room, draft_factory=draft):
    room = None
    nonce, sequence, frame = None, 0, None
    scene_visible = False
    while True:
        raw = reader.readline(MAX_REQUEST + 1)
        if not raw or len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
            return
        try:
            request = json.loads(raw)
            if (
                not isinstance(request, dict)
                or set(request) != {"v", "nonce", "sequence", "action", "frame", "value"}
                or type(request["v"]) is not int
                or request["v"] != 2
                or type(request["sequence"]) is not int
                or request["sequence"] != sequence + 1
                or not isinstance(request["nonce"], str)
                or not re.fullmatch("[a-f0-9]{32}", request["nonce"])
                or nonce is not None
                and nonce != request["nonce"]
                or not isinstance(request["frame"], str)
                or not re.fullmatch("[a-f0-9]{32}", request["frame"])
                or not isinstance(request["value"], dict)
            ):
                return
            nonce, sequence = request["nonce"], request["sequence"]
            action, value = request["action"], request["value"]
            if action in {"open", "register"}:
                picture = read_picture(reader, value.get("jpeg_bytes"), min(MAX_JPEG, MAX_REQUEST-len(raw)))
            if action == "open" and room is None and sequence == 1 and set(value) == {"jpeg_bytes"}:
                room = factory(folder, picture)
                result = {}
            elif action == "discard" and room is not None and request["frame"] == frame and not value:
                # 已处理的迟到帧可能改过座位、手势和背景。只留进程，不留房间状态。
                room, frame, scene_visible = None, None, False
                result = {}
            elif (
                action == "register"
                and room is not None
                and set(value) == {"jpeg_bytes", "masks", "now", "motion_until", "reset"}
            ):
                if (
                    not isinstance(value["masks"], list)
                    or len(value["masks"]) > 64
                    or type(value["reset"]) is not bool
                ):
                    return
                if value["reset"]:
                    room.players.clear()
                    room.pending.clear()
                    room.holds.clear()
                    room.next_seat = 1
                if value["now"] < value["motion_until"]:
                    room.expect_motion(value["now"], value["motion_until"] - value["now"])
                # 同一帧只解码一次，遮挡判断仍然逐帧更新。
                scene_visible = room.register(picture, value["masks"], value["now"], check_visibility=True)
                frame = request["frame"]
                info = dict(room.reg_info)
                coverage = getattr(room, "room_coverage", None)
                if coverage is not None and (scene_visible or coverage["state"] == "unknown"):
                    info["room_coverage"] = coverage
                result = dict(
                    matrix=room.registration.tolist() if room.registration is not None else None,
                    info=info,
                    command_until=room.command_until,
                    visible=scene_visible,
                )
            elif (
                action == "layout"
                and room is not None
                and request["frame"] == frame
                and set(value).difference({"hands_sampled"}) == {"people", "hands", "now", "width", "height", "objects"}
                and isinstance(value.get("hands_sampled", True), bool)
            ):
                people, hands = value["people"], value["hands"]
                if (
                    not isinstance(people, list)
                    or len(people) > 16
                    or not isinstance(hands, list)
                    or len(hands) > 32
                ):
                    return
                layout = room.update(
                    b"", people, hands, value["now"], value["width"], value["height"], value["objects"], True,
                    hands_sampled=value.get("hands_sampled", True)
                )
                result = dict(layout=layout, people=people, hands=hands, draft=draft_factory(room))
                del people, hands, layout
            else:
                return
            writer.write(
                packet(
                    dict(
                        v=2,
                        nonce=nonce,
                        sequence=sequence,
                        action=action,
                        frame=request["frame"],
                        result=result,
                    ),
                    MAX_REPLY,
                )
            )
            writer.flush()
            if action == "discard":
                nonce, sequence = None, 0
            # The image is an ephemeral input, not an idle worker cache.
            if action in {"open", "register"}:
                del picture
            del raw, request, value, result
        except Exception:
            return  # Fixed parent diagnostic; never emit private native errors.


if __name__ == "__main__" and len(sys.argv) == 2:
    serve(sys.stdin.buffer, sys.stdout.buffer, Path(sys.argv[1]))
