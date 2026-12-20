"""四路合成镜头共同回放采集、识别和米家遮蔽边界。"""

import pytest
from test_frame_coverage import CAMERAS, Replay

FIRST = CAMERAS[0]["id"]


def interrupt(replay, at, *, privacy=False):
    replay.now = at
    replay.wall.clear(FIRST, replay.epochs[FIRST], interrupted=not privacy, shutter_closed=privacy)


def resume(replay, at):
    replay.now = at
    replay.epochs[FIRST] = replay.wall.begin(FIRST)


def gaps(replay):
    return dict(capture_gaps=list(replay.wall.capture_gaps[FIRST]))


def timeline(day):
    assert all(c["usable_seconds"] == 5 for c in day["cameras"][1:])
    return [(p["start"], p["end"], p["reason"]) for p in day["cameras"][0]["intervals"]]


def incidents(day):
    return [(p["type"], p["started_at"], p["ended_at"]) for p in day["interruptions"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_a_single_preview_cannot_cover_the_rest_of_a_reconnect(tmp_path, recovered):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        interrupt(r, 100.25)
        resume(r, 101)
        r.publish(101, skip=True)
        for t in (102, 103, 104, 105):
            r.publish(t, absent=not recovered or t < 104)
        r.sample(105, gaps(r) if recovered else dict(
            state="connecting", recognition="waiting", preview_fresh=False,
            capture_interrupted_at=100.25, capture_preview_at=101))
        day = r.report.window(100, 105)
        assert day["cameras"][0]["feed_seconds"] == (3.25 if recovered else 2.25)
        assert timeline(day) == [
            (100, 100.25, "usable"), (100.25, 101, "stream_unavailable"),
            (101, 103, "recognition_delayed"), (103, 104 if recovered else 105, "stream_unavailable"),
        ] + ([(104, 105, "usable")] if recovered else [])
        assert incidents(day) == [("camera", 100.25, 104 if recovered else None)]
    finally:
        await r.report.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", [104.75, 105])
async def test_capture_recovery_and_next_recognition_stall_are_independent(tmp_path, recovery):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        interrupt(r, 100.25)
        resume(r, 100.75)
        r.publish(101)
        for t in (102, 103, 104):
            r.publish(t, skip=True)
        r.publish(recovery)
        r.sample(105, gaps(r))
        day = r.report.window(100, 105)
        assert incidents(day) == [("camera", 100.25, 101), ("recognition", 102.5, recovery)]
        assert day["four_way_recognizing_seconds"] == 1.75 + 105 - recovery
        alert, = r.report.faults(105, 2, finished_after=100)
        assert (alert["start"], alert["recovered_at"]) == (102.5, recovery)
    finally:
        await r.report.close()


@pytest.mark.asyncio
async def test_stale_video_before_confirmed_shutter_is_not_backdated_to_privacy(tmp_path):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        for t in range(101, 106):
            if t == 104:
                interrupt(r, 104, privacy=True)
            r.publish(t, absent=True)
        r.sample(105, dict(state="shutter_closed", recognition="waiting", recognition_at=None, preview_fresh=False))
        day = r.report.window(100, 105)
        assert timeline(day) == [(100, 101.5, "usable"), (101.5, 102, "recognition_delayed"),
                                 (102, 104, "unsampled"), (104, 105, "shutter_closed")]
        assert not incidents(day)
    finally:
        await r.report.close()


@pytest.mark.asyncio
async def test_shutter_keeps_earlier_complete_outage_and_retires_every_preview_path(tmp_path):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        interrupt(r, 100.25)
        resume(r, 101)
        r.publish(101)
        r.publish(102)
        r.now = 102.5
        r.wall.shutter_readback(FIRST, r.epochs[FIRST], closed=True)
        assert r.wall.frame(FIRST) is None
        r.publish(103)
        resume(r, 104)
        r.publish(104)
        r.publish(105)
        assert r.wall.frame(FIRST) is None and r.wall.still(FIRST) is None
        r.sample(105, dict(gaps(r), state="shutter_closed", recognition="waiting",
                           preview_fresh=False, recognition_at=None))
        day = r.report.window(100, 105)
        assert timeline(day) == [(100, 100.25, "usable"), (100.25, 101, "stream_unavailable"),
                                 (101, 102.5, "usable"), (102.5, 105, "shutter_closed")]
        assert incidents(day) == [("camera", 100.25, 101)]
    finally:
        await r.report.close()


@pytest.mark.asyncio
async def test_fresh_previews_from_several_unsuccessful_retries_survive_one_outage(tmp_path):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        interrupt(r, 100.25)
        resume(r, 101)
        r.publish(101, skip=True)
        r.now = 101.75
        r.wall.clear(FIRST, r.epochs[FIRST])
        resume(r, 102)
        r.publish(102, skip=True)
        r.publish(103)
        r.publish(104)
        r.publish(105)
        r.sample(105, gaps(r))
        day = r.report.window(100, 105)
        assert timeline(day) == [(100, 100.25, "usable"), (100.25, 101, "stream_unavailable"),
                                 (101, 101.75, "recognition_delayed"), (101.75, 102, "stream_unavailable"),
                                 (102, 103, "recognition_delayed"), (103, 105, "usable")]
        assert incidents(day) == [("camera", 100.25, 103)]
    finally:
        await r.report.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [True, False])
async def test_frame_silence_is_one_recognition_gap_only_with_a_continuous_source(tmp_path, restart):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        for t in range(101, 104):
            r.publish(t, absent=True)
        if restart:
            resume(r, 103.5)
        r.publish(104)
        r.publish(105)
        r.sample(105)
        day = r.report.window(100, 105)
        assert day["four_way_seconds"] == 2.5
        assert day["cameras"][0]["feed_seconds"] == 3
        assert day["cameras"][0]["unsampled_seconds"] == 2
        assert incidents(day) == ([] if restart else [("recognition", 101.5, 104)])
    finally:
        await r.report.close()


@pytest.mark.asyncio
async def test_shutter_stays_in_effect_until_an_actual_readback_and_then_waits_for_frames(tmp_path):
    r = Replay(tmp_path)
    try:
        r.publish(100)
        r.sample(100)
        interrupt(r, 100.5, privacy=True)
        old = r.epochs[FIRST]
        resume(r, 101)
        r.wall.shutter_readback(FIRST, old, closed=False)
        r.publish(101, absent=True)
        r.publish(102, absent=True)
        r.now = 102.5
        r.wall.shutter_readback(FIRST, r.epochs[FIRST], closed=False)
        for t in (103, 104, 105):
            r.publish(t)
        r.sample(105)
        day = r.report.window(100, 105)
        assert timeline(day) == [(100, 100.5, "usable"), (100.5, 102.5, "shutter_closed"),
                                 (102.5, 103, "unsampled"), (103, 105, "usable")]
        assert not incidents(day)
    finally:
        await r.report.close()
