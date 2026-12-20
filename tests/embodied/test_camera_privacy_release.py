"""隐私遮蔽后不再控制。模拟普通交接、守护接管和固件回报变化。"""

import json
from unittest.mock import AsyncMock

import pytest

from homeplane.embodied.ptz_control import CameraLease, FLAGS, restore_camera
from test_ptz_control import FakeCamera


@pytest.mark.asyncio
@pytest.mark.parametrize("same_source", [True, False])
async def test_closed_release_saves_only_native_defaults_without_sending_or_replaying(tmp_path, same_source):
    path = tmp_path / "lease.json"
    camera = FakeCamera()
    camera.source_context = "a" * 64
    original = {name: camera.values[name] for name in FLAGS}
    lease = CameraLease(camera, path)
    await lease.acquire()
    camera.values.update(camera_power=False, active_preset=2)
    camera.writes.clear()
    assert await lease.release()
    assert not camera.writes
    assert json.loads(path.read_text())["status"] == "privacy_released"
    assert await restore_camera(path=path, transport_factory=lambda _: pytest.fail("已交还的镜头不应再连接"))
    with pytest.raises(RuntimeError, match="privacy_shutter_closed"):
        await CameraLease(camera, path).acquire()
    assert not camera.writes
    if not same_source:
        camera.source_context = "b" * 64
    camera.values["camera_power"] = True
    new = CameraLease(camera, path, restore_view=False)
    await new.acquire()
    assert not camera.writes
    assert await new.release()
    assert not any(name in ("active_preset", "camera_power") for name, _ in camera.writes)
    assert {name: camera.values[name] for name in FLAGS} == (original if same_source else dict.fromkeys(FLAGS, False))


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["acquire", "release", "preset"])
async def test_stop_native_writes_when_next_read_reports_privacy(tmp_path, during):
    path = tmp_path / "lease.json"
    camera = FakeCamera()
    lease = CameraLease(camera, path, restore_view=during == "preset")
    if during != "acquire":
        await lease.acquire()
        camera.writes.clear()
        camera.values["active_preset"] = 2
    write = camera.write

    async def close_after_write(key, value):
        await write(key, value)
        camera.values["camera_power"] = False

    camera.write = close_after_write
    if during == "acquire":
        with pytest.raises(RuntimeError, match="privacy_shutter_closed"):
            await lease.acquire()
    else:
        assert await lease.release()
    assert len(camera.writes) == 1
    assert json.loads(path.read_text())["status"] == "privacy_released"


@pytest.mark.asyncio
@pytest.mark.parametrize("power", [None, 0, 1, "unknown"])
async def test_no_writes_from_unverified_privacy_state(tmp_path, power):
    path = tmp_path / "lease.json"
    camera = FakeCamera()
    lease = CameraLease(camera, path)
    await lease.acquire()
    camera.writes.clear()
    camera.values["camera_power"] = power
    assert not await lease.release()
    assert not camera.writes
    assert json.loads(path.read_text())["status"] == "restore_pending"
    camera.values["camera_power"] = False
    camera.close = AsyncMock()
    assert await restore_camera(path=path, transport_factory=lambda _: camera)
    camera.values["camera_power"] = True
    assert await lease.release()
    assert not camera.writes


@pytest.mark.asyncio
async def test_capture_shutter_receipt_wins_over_late_state_and_guardian(tmp_path):
    path = tmp_path / "lease.json"
    camera = FakeCamera()
    lease = CameraLease(camera, path)
    await lease.acquire()
    camera.writes.clear()
    camera.read = AsyncMock(side_effect=AssertionError("遮蔽回执已生效"))
    assert await lease.release(shutter_closed=True)
    assert not camera.writes
    camera.read.assert_not_awaited()
    assert lease.lock_fd is None
    assert json.loads(path.read_text())['status'] == 'privacy_released'
    assert await restore_camera(path=path, transport_factory=lambda _: pytest.fail("无需再次恢复"))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["move", "recall"])
@pytest.mark.parametrize("stage", ["before", "receipt"])
async def test_shutter_during_preset_permanently_releases_this_lease(tmp_path, operation, stage):
    camera = FakeCamera()
    path = tmp_path / "lease.json"
    lease = CameraLease(camera, path)
    await lease.acquire()
    camera.writes.clear()
    send = camera.write

    async def write(key, value):
        await send(key, value)
        camera.values["camera_power"] = False

    async def recall(preset, dispatch):
        dispatch()
        await write("active_preset", preset)

    camera.write = write
    camera.recall = recall
    camera.values["camera_power"] = stage != "before"
    with pytest.raises(RuntimeError, match="privacy_shutter_closed"):
        if operation == "move":
            await lease.move(2)
        else:
            await lease.recall(2, lambda: None)
    assert json.loads(path.read_text())["status"] == "privacy_released"
    camera.values["camera_power"] = True
    with pytest.raises(RuntimeError, match="camera_not_owned"):
        await lease.move(1)
    assert await lease.release()
    assert camera.writes == ([] if stage == "before" else [("active_preset", 2)])
