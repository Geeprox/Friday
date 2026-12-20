"""四路镜头的实际发布时刻、识别过期和未观察时段。"""

import base64

import pytest

from homeplane.care_coverage import CareCoverage
from homeplane.embodied.camera_wall import CameraWall
from homeplane.embodied.frame_history import FrameHistory, MAX_SPANS

CAMERAS = [dict(id=f"cam_{i:010x}", source_context=f"{i:064x}", name=str(i), room=str(i)) for i in range(4)]


class Replay:
    def __init__(self, directory):
        self.now = 100.
        self.report = CareCoverage(directory)
        self.wall = CameraWall(CAMERAS, clock=lambda: self.now)
        self.epochs = {row["id"]: self.wall.begin(row["id"]) for row in CAMERAS}
        self.last = {}

    def publish(self, at, *, skip=False, view="usable", latency=0., absent=False):
        self.now = at
        for i, row in enumerate(CAMERAS):
            if absent and i == 0:
                continue
            camera = row["id"]
            self.wall.offer(camera, self.epochs[camera], dict(type="frame", preview=base64.b64encode(b"\xff\xd8test\xff\xd9"), preview_at=at))
            if i or not skip:
                self.last[camera] = at - (0 if i else latency)
                self.wall.recognition_published(camera, self.epochs[camera], received_at=self.last[camera],
                                                view="usable" if i else view)

    def sample(self, at, first=None, *, duplicate=False):
        self.now = at
        rows = []
        for src in CAMERAS:
            camera = src["id"]
            row = dict(camera=camera, source_context=src["source_context"], recognition_at=self.last[camera],
                       state="live", recognition="running", view_state="usable", preview_fresh=True, preview_at=at)
            row["frame_history"] = self.wall.history[camera].snapshot(at)
            rows.append(row)
        rows[0].update(first or {})
        if duplicate:
            rows.append(dict(rows[0]))
        self.report.observe(CAMERAS, dict(owned=True, capture_enabled=True, camera_sessions=rows), at=at, tick=at)


@pytest.mark.asyncio
async def test_four_cameras_do_not_bridge_an_inference_stall_between_polls(tmp_path):
    replay = Replay(tmp_path)
    try:
        replay.publish(100, latency=.4)
        replay.sample(100)
        for second in (101, 102, 103):
            replay.publish(second, skip=True)
        replay.publish(104, view="limited")
        replay.publish(105)
        replay.sample(105)
        day = replay.report.window(100, 105)
        assert day["four_way_recognizing_seconds"] == 2.1
        assert day["four_way_longest_recognition_gap_seconds"] == 2.9
        assert day["four_way_seconds"] == 1.1
        assert [cam["feed_seconds"] for cam in day["cameras"]] == [5]*4
        assert [cam["usable_seconds"] for cam in day["cameras"]] == [1.1, 5, 5, 5]
        assert [(row["start"], row["end"], row["reason"]) for row in day["cameras"][0]["intervals"]] == [
            (100, 101.1, "usable"), (101.1, 104, "recognition_delayed"), (104, 105, "limited")]
        incident, = day["interruptions"]
        assert (incident["type"], incident["started_at"], incident["ended_at"]) == ("recognition", 101.1, 104)
        assert not replay.report.faults(105, 3, finished_after=100)
        assert len(replay.report.faults(105, 2, finished_after=100)) == 1
    finally:
        await replay.report.close()


@pytest.mark.asyncio
async def test_recovery_keeps_the_same_alert_key_across_polls(tmp_path):
    replay = Replay(tmp_path)
    try:
        for second in range(100, 116):
            replay.publish(second, skip=100 < second < 107)
            if second % 5 == 0:
                replay.sample(second, dict(recognition="waiting", recognition_at=None) if second == 105 else {})
            if second == 105:
                active, = replay.report.faults(105, 3)
                assert active["start"] == 101.5 and active["recovered_at"] is None
        recovered, = replay.report.faults(115, 5, finished_after=100)
        assert recovered == dict(active, recovered_at=107)
        assert not replay.report.faults(115, 6, finished_after=100)
        assert not replay.report.faults(115, 3, finished_after=108)
        incident, = replay.report.window(100, 115)["interruptions"]
        assert incident["ended_at"] == 107
    finally:
        await replay.report.close()


@pytest.mark.asyncio
async def test_privacy_retires_epoch_without_extending_frames_or_raising_alarm(tmp_path):
    replay = Replay(tmp_path)
    camera = CAMERAS[0]["id"]
    try:
        replay.publish(100)
        replay.sample(100)
        replay.now = 100.25
        replay.wall.clear(camera, replay.epochs[camera], interrupted=False, shutter_closed=True)
        for second in range(101, 106):
            replay.publish(second)
        replay.sample(105, dict(state="shutter_closed", recognition="waiting", recognition_at=None, preview_fresh=False))
        day = replay.report.window(100, 105)
        assert day["four_way_seconds"] == .25
        assert day["cameras"][0]["intervals"][-1]["reason"] == "shutter_closed"
        assert not day["interruptions"]
        assert replay.wall.frame(camera) is None
    finally:
        await replay.report.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"source_context": "changed"}, {"frame_history": None},
    {"frame_history": dict(at=106, preview=[], recognition=[])},
    {"frame_history": dict(at=105, preview=[[100, float("nan")]], recognition=[])},
    {"frame_history": dict(at=105, preview=[], recognition=[[100, 105, "usable", {"name": "visible"}]])},
    {"frame_history": dict(at=105, preview=[[101, 105], [100, 101]], recognition=[])},
])
async def test_invalid_history_does_not_credit_stale_state_or_lose_other_cameras(tmp_path, override):
    replay = Replay(tmp_path)
    try:
        for second in range(100, 106):
            replay.publish(second)
            if second == 100:
                replay.sample(second)
        replay.sample(105, override)
        day = replay.report.window(100, 105)
        assert day["four_way_recognizing_seconds"] == 0
        assert [c["usable_seconds"] for c in day["cameras"]] == [0, 5, 5, 5]
        assert day["cameras"][0]["intervals"][0]["reason"] == "unsampled"
    finally:
        await replay.report.close()


@pytest.mark.asyncio
async def test_regions_stop_during_motion_and_resume_from_new_observation(tmp_path):
    replay = Replay(tmp_path)
    camera = CAMERAS[0]["id"]
    replay.wall.regions = lambda c: {"sleep": "visible", "identity": "visible"} if c == camera else {}
    try:
        replay.publish(100)
        replay.sample(100)
        replay.now = 100.5
        replay.wall.moving(camera)
        replay.publish(101, view="limited")
        replay.publish(102)
        replay.sample(102)
        day = replay.report.window(100, 102)
        sleep = next(a for a in day["areas"] if a["kind"] == "sleep")
        assert sleep["visible_seconds"] == .5
        assert day["four_way_recognizing_seconds"] == 2
        assert day["four_way_seconds"] == .5
        assert "identity" not in str(day)
    finally:
        await replay.report.close()


def test_history_is_bounded_and_cannot_be_rewound_by_late_or_duplicate_frames():
    history = FrameHistory()
    for number in range(2 * MAX_SPANS):
        now = number / 30 + 100
        assert history.publish(now, now - .1, "usable" if number % 2 else "limited", {})
    assert not history.publish(now, now - .1, "usable", {})
    assert not history.publish(now, now - 2, "usable", {})
    assert not history.publish(now, now + .1, "usable", {})
    assert len(history.snapshot(now)["recognition"]) == MAX_SPANS
    assert not history.snapshot(now + 15)["recognition"]
    history.show(now + 16, now + 16)
    assert not history.snapshot(now)["preview"]


@pytest.mark.asyncio
async def test_stream_restart_does_not_double_count_preview_as_recognition_failure(tmp_path):
    replay = Replay(tmp_path)
    camera = CAMERAS[0]["id"]
    try:
        replay.publish(100)
        replay.sample(100)
        replay.now = 100.5
        replay.wall.clear(camera, replay.epochs[camera], interrupted=True)
        replay.publish(101)
        replay.epochs[camera] = replay.wall.begin(camera)
        replay.publish(102, skip=True)
        replay.publish(103)
        replay.publish(104)
        replay.publish(105)
        replay.sample(105, dict(capture_gaps=list(replay.wall.capture_gaps[camera])))
        day = replay.report.window(100, 105)
        assert day["four_way_seconds"] == 2.5
        assert day["cameras"][0]["feed_seconds"] == 3.5
        fault, = day["interruptions"]
        assert (fault["type"], fault["started_at"], fault["ended_at"]) == ("camera", 100.5, 103)
    finally:
        await replay.report.close()


@pytest.mark.asyncio
async def test_duplicate_camera_and_policy_pause_do_not_invent_coverage(tmp_path):
    replay = Replay(tmp_path)
    try:
        replay.publish(100)
        replay.sample(100)
        replay.publish(101)
        replay.sample(101, duplicate=True)
        assert replay.report.window(100, 101)["four_way_seconds"] == 0
        for at in (102, 107):
            replay.report.observe(CAMERAS, dict(owned=False, capture_enabled=False, camera_sessions=None),
                                  at=at, tick=at)
        day = replay.report.window(102, 107)
        assert all(c["intervals"][0]["reason"] == "policy_paused" for c in day["cameras"])
        assert day["four_way_seconds"] == 0
    finally:
        await replay.report.close()
