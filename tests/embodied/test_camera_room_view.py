"""以合成房间和受控云台读回验证覆盖、发送和回位后的确认。"""

import json

import cv2
import numpy as np
import pytest

from homeplane.embodied.camera_director import CameraDirector, visible_scene
from homeplane.embodied.camera_view_reference import (
    ADDITIONAL_REFERENCE_FILE, ALTERNATE_REFERENCE_FILE, REFERENCE_FILE, save_reference,
)
from homeplane.embodied.camera_view_recovery import ViewRecall
from homeplane.embodied.room_session import RoomSession


def encode(pixels):
    return cv2.imencode(".jpg", pixels)[1].tobytes()


def scene(seed=748):
    image = np.full((360, 640), 118, np.uint8)
    for x, y, light, size in np.random.default_rng(seed).integers(
            low=[10, 10, 25, 3], high=[630, 350, 230, 13], size=(440, 4)):
        cv2.circle(image, (int(x), int(y)), int(size), int(light), -1)
    return image


@pytest.mark.asyncio
async def test_native_room_child_distinguishes_textured_crop_and_recovers_real_room_overlap(tmp_path):
    whole = scene()
    # 当前画面保留足够纹理，却只覆盖参考画面的中央四分之一。
    crop = encode(cv2.resize(whole[90:270, 160:480], (640, 360)))
    wall = encode(np.full_like(whole, 130))
    partly_masked = np.roll(whole, (86, 225), axis=(0, 1))
    partly_masked[:134] = whole[:134]
    dark = encode(np.uint8(whole.astype(float) * .64))
    original = encode(whole)
    assert visible_scene(crop) and visible_scene(original) and not visible_scene(wall)
    revision = save_reference(tmp_path, 7, original)
    path = tmp_path / REFERENCE_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    anchor = path.read_bytes()
    assert b'\xff\xd8' not in anchor and set(json.loads(anchor)) == {
        'version', 'revision', 'preset', 'points', 'descriptors'}
    room = RoomSession(tmp_path)
    at = 100.
    try:
        async def feed(picture):
            nonlocal at
            for _ in range(4):
                at += .8
                assert await room.register(picture, [], at)
            evidence = room.room_coverage
            assert evidence["revision"] == revision and evidence["preset"] == 7
            return evidence

        assert (await feed(original))["state"] == "covered"
        assert (await feed(dark))["overlap"] == pytest.approx(1, abs=.02)
        partial = await feed(crop)
        assert partial["state"] == "partial" and partial["overlap"] == pytest.approx(.25, abs=.08)
        assert room.scene_visible is True
        assert (await feed(encode(partly_masked)))["state"] != "covered"
        assert (await feed(wall))["state"] == "unknown"
        room.expect_motion(at, 2)
        assert room.room_coverage is None
        assert await room.register(original, [], at + .8)
        assert room.room_coverage is None
        at += 2
        assert (await feed(original))["state"] == "covered"
        assert path.read_bytes() == anchor
        path.unlink()
        for _ in range(2):
            at += .8
            assert await room.register(original, [], at)
        assert room.room_coverage is None
    finally:
        assert await room.close()


@pytest.mark.asyncio
async def test_same_preset_alternate_recovers_coverage_without_replacing_primary(tmp_path):
    original = encode(scene())
    other_light = scene(531)
    alternate = encode(other_light)
    crop = encode(cv2.resize(other_light[90:270, 160:480], (640, 360)))
    primary_revision = save_reference(tmp_path, 7, original)
    canonical = tmp_path / REFERENCE_FILE
    backup = tmp_path / ALTERNATE_REFERENCE_FILE
    initial = canonical.read_bytes()
    room = RoomSession(tmp_path)
    at = 160.

    async def feed(picture):
        nonlocal at
        for _ in range(4):
            at += .8
            assert await room.register(picture, [], at)
        return room.room_coverage

    try:
        assert (await feed(alternate))["state"] == "unknown"
        with pytest.raises(ValueError, match="alternate_reference_wrong_preset"):
            save_reference(tmp_path, 8, alternate, alternate=True)
        assert not backup.exists()

        save_reference(tmp_path, 7, alternate, alternate=True)
        assert canonical.read_bytes() == initial
        assert backup.stat().st_mode & 0o777 == 0o600
        assert json.loads(backup.read_bytes())["primary_revision"] == primary_revision

        result = await feed(alternate)
        assert result["preset"] == 7 and result["state"] == "covered"
        assert result["overlap"] == pytest.approx(1, abs=.02)
        assert result["revision"] != primary_revision
        assert (await feed(original))["revision"] == result["revision"]
        assert (await feed(crop))["state"] == "partial"
        assert (await feed(encode(np.full_like(other_light, 127))))["state"] == "unknown"

        third = encode(scene(541))
        original_alternate = backup.read_bytes()
        save_reference(tmp_path, 7, third, additional=True)
        assert canonical.read_bytes() == initial and backup.read_bytes() == original_alternate
        assert (tmp_path / ADDITIONAL_REFERENCE_FILE).stat().st_mode & 0o777 == 0o600
        added = await feed(third)
        assert added["state"] == "covered" and added["revision"] != result["revision"]
        assert (await feed(alternate))["revision"] == added["revision"]
        assert (await feed(encode(np.full_like(other_light, 127))))["state"] == "unknown"

        new_revision = save_reference(tmp_path, 7, original)
        stale_alternate = await feed(alternate)
        assert stale_alternate["state"] == "unknown" and stale_alternate["revision"] == new_revision
        assert (await feed(third))["state"] == "unknown"
        assert (await feed(original))["state"] == "covered"
        canonical.unlink()
        assert await feed(alternate) is None
    finally:
        assert await room.close()


def sample(at, *, quality="partial", session="primary-room", revision="e" * 24, observed=None, **updates):
    value = dict(status="live", _local_received=at, session_id=session, tracking_current=True,
                 scene_visible=True, people=[], room_coverage=dict(at=at if observed is None else observed,
                 revision=revision, preset=7, state=quality, overlap=1 if quality == "covered" else .25))
    value.update(updates)
    return value


def ready_recall(director, *, end=14., quality="partial"):
    director.apply_mode("auto", "original")
    for at in np.arange(end - 3, end, .6).tolist():
        assert director.choose(sample(at, quality=quality), at) is None
    request = director.choose(sample(end, quality=quality), end)
    assert isinstance(request, ViewRecall)
    return request


def test_camera_uses_new_matching_frames_to_confirm_recall_and_preserves_recent_view():
    director = CameraDirector(presets=[dict(idx=7)])
    request = ready_recall(director)
    assert director.decision_current(sample(14.1), 14.1, request)
    director.reference_dispatched(14.1)
    assert director.public()["room_view"] == "verifying"
    for at, seen in [(15., 14.), (16.2, 15.5), (16.8, 16.7), (17.2, 16.7)]:
        assert director.choose(sample(at, quality="covered", observed=seen), at) is None
        assert director.public()["room_view"] == "verifying"
    director.choose(sample(17.4, quality="covered", observed=17.3), 17.4)
    assert director.public()["room_view"] == "covered"
    assert director.view_recovery.holding(36)


@pytest.mark.parametrize(("interruption", "confirmed"), [("unknown", True), ("missing", True),
    ("partial", False), ("obscured", False), ("expired", False), ("new_source", False)])
def test_two_new_room_matches_across_a_short_unmeasured_view(interruption, confirmed):
    director = CameraDirector(presets=[dict(idx=7)])
    ready_recall(director)
    director.reference_dispatched(14.1)
    director.choose(sample(16.5, quality="covered"), 16.5)
    middle = sample(17.4, quality=interruption if interruption in ("partial", "unknown") else "unknown")
    if interruption == "missing":
        middle["room_coverage"] = None
    if interruption == "obscured":
        middle["scene_visible"] = False
    if interruption == "new_source":
        middle["session_id"] = "replacement"
    director.choose(middle, 17.4)
    assert director.public()["room_view"] != "covered"
    now = 20.1 if interruption == "expired" else 18.4
    director.choose(sample(now, quality="covered"), now)
    assert director.view_recovery.holding(now) is confirmed


def test_view_recall_drops_stale_sources_and_yields_to_current_intent():
    director = CameraDirector(presets=[dict(idx=7)])
    request = ready_recall(director, quality="unknown")
    at = 14.1
    for row, context in [
        (sample(at, observed=12.), {}),
        (sample(at, session="replacement"), {}),
        (sample(at, room_view_source="replacement"), {}),
        (sample(at, revision="f" * 24), {}),
        (sample(at, people=[{"id": 1}]), {}),
        (sample(at, game={"status": "playing"}), {}),
        (sample(at, tracking_current=False), {}),
        (sample(at), {"fall_pending": True}),
        (sample(at), {"sound_cue": object()}),
        (sample(at), {"review_pending": True}),
    ]:
        assert not director.decision_current(row, at, request, **context)
    from homeplane.embodied.camera_event_focus import CameraEventFocus

    focus = CameraEventFocus("a" * 32, "face_obscured", "primary-room", 2, 14.05, 21., 1)
    assert not director.decision_current(sample(at), at, request, event_focus=focus)
    assert director.choose(sample(at), at, event_focus=focus) is None
    assert director.public()["phase"] == "event_held"
    for fresh in (21.1, 22.1, 23.1):
        assert director.choose(sample(fresh), fresh) is None
    assert isinstance(director.choose(sample(24.2), 24.2), ViewRecall)
    director.apply_mode("hold", "new")
    assert not director.decision_current(sample(at), at, request)
    assert director.choose(sample(at), at) is None


def test_reference_from_an_unavailable_preset_does_not_change_other_camera_behavior():
    director = CameraDirector(presets=[dict(idx=2)])
    director.apply_mode("auto", "original")
    for at in range(11, 16):
        assert director.choose(sample(at, quality="partial"), at) is None
    assert director.public()["room_view"] is None
    assert director.public()["view_usable"]


def test_preset_ack_without_room_coverage_keeps_state_unconfirmed_and_backs_off():
    director = CameraDirector(presets=[dict(idx=7)])
    ready_recall(director)
    director.reference_dispatched(14.)
    assert director.choose(sample(22.1), 22.1) is None
    assert director.public()["room_view"] == "unconfirmed"
    assert not director.public()["view_usable"]
    for at in np.arange(22.6, 44, .6).tolist():
        assert director.choose(sample(at), at) is None
    assert isinstance(director.choose(sample(44.), 44.), ViewRecall)
    director.reference_dispatched(44.)
    for at in np.arange(46.1, 90, .6).tolist():
        assert director.choose(sample(at), at) is None
    assert director.public()["room_view"] == "unconfirmed"
