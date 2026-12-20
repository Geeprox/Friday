"""从摄像头详情、语音所有者和设备派发边界验收逐镜头设置。"""

import asyncio
import json
import time

import httpx
import pytest
from fastapi import FastAPI

from homeplane.embodied import api, paths
from homeplane.embodied.camera_interaction import InputWindows, active_revision, current_window
from homeplane.embodied.camera_provenance import camera_source_context
from homeplane.embodied.camera_wall import CameraWall
from homeplane.embodied.home_service import HomeService
from homeplane.embodied.service import EmbodiedService
from tests.test_miloco_household_controls import House, prop


@pytest.mark.asyncio
async def test_camera_switch_persists_and_disqualifies_queued_input(tmp_path, monkeypatch):
    first, second = "cam_0000000001", "cam_0000000002"
    private = tmp_path / "cameras-private"
    private.mkdir()
    primary = dict(id=first, name="样例镜头", room="样例房间", device=dict(did="example"))
    selected = dict(version=1, default_camera=first, cameras=[primary, dict(id=second)])
    config = private / "config.json"
    config.write_text(json.dumps(selected))
    config.chmod(0o600)
    key = "synthetic-worker-" * 4
    (private / "control-key").write_text(key)
    monkeypatch.setattr(paths, "PRIVATE", private)
    monkeypatch.setattr(api, "PRIVATE", private)

    house = House(tmp_path, "curtain", [(prop("target-position", "uint8", unit="percentage", scale=[0, 100, 1]), 0)])
    owner = EmbodiedService()
    application = FastAPI()
    lock = asyncio.Lock()
    application.include_router(api.create_router(owner, house.core, lock))
    voice = HomeService(first, input_revision=lambda: active_revision(first, directory=private))
    voice.selected = voice.armed = True
    voice.last_video = time.monotonic()
    admitted_at = voice.last_video
    first_api = f"/api/embodied/cameras/{first}/interaction"
    second_api = f"/api/embodied/cameras/{second}/interaction"
    command = "/api/embodied/command"
    headers = {"X-Friday-Worker": key}
    windows = InputWindows()
    wall = CameraWall([primary], windows=windows)
    epoch = wall.begin(first)
    observed = time.monotonic()
    source = camera_source_context(primary)
    room = primary["room"]
    assert windows.claim(first, observed, "a"*64, room) is None
    assert windows.claim(first, observed, source, "其他房间") is None
    scope = dict(camera=first, revision=0, source_context=camera_source_context(primary),
                 observed_mono=observed, voice_revision=0, window=windows.claim(first, observed, source, room))
    payload = dict(device="窗帘", action="open", event_id="synthetic-old-camera-command", room="样例房间",
                   camera_input=scope)
    task = None
    try:
        await house.grant_all()
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8740", transport=httpx.ASGITransport(application)) as client:
            assert (await client.get(first_api)).json() == {"enabled": True, "revision": 0}
            assert (await client.post(command, json=payload)).status_code == 403
            assert voice.current(admitted_at, 0)
            async with lock:
                task = asyncio.create_task(client.post(command, headers=headers, json=payload))
                await asyncio.sleep(0)
                assert not task.done()
                assert (await client.post(first_api, json={"enabled": False, "expected_revision": 0})).json() == {
                    "enabled": False, "revision": 1}
                assert not voice.current(admitted_at, 0)
                assert (await client.get(second_api)).json() == {"enabled": True, "revision": 0}
                assert (await client.post(first_api, json={"enabled": True, "expected_revision": 0})).status_code == 409
                assert (await client.post(first_api, json={"enabled": True, "expected_revision": 1})).json() == {
                    "enabled": True, "revision": 2}
                assert not voice.current(admitted_at, 0)
            result = (await task).json()
            assert result["outcomes"][0]["code"] == "stale_interaction"
            assert not house.controls
            assert owner.camera_interaction_settings(first) == {"enabled": True, "revision": 2}
            assert (private / "cameras" / first / "interaction.json").stat().st_mode & 0o777 == 0o600
            scope.update(revision=2)
            async with lock:
                task = asyncio.create_task(client.post(command, headers=headers, json=dict(payload, event_id="queued")))
                await asyncio.sleep(0)
                wall.clear(first, epoch, interrupted=False)
                assert not current_window(first, scope["window"], private)
                wall.begin(first)
                assert windows.claim(first, observed, source, room) is None
                new = time.monotonic()
                token = windows.claim(first, new, source, room)
                assert token != scope["window"] and current_window(first, token, private)
            assert (await task).json()["outcomes"][0]["code"] == "stale_interaction"
            scope.update(window=token, observed_mono=new)
            for override in [dict(source_context="a"*64), dict(voice_revision=1), dict(observed_mono=new-46)]:
                rejected = await client.post(command, headers=headers, json=dict(
                    payload, event_id="stale-" + next(iter(override)), camera_input={**scope, **override}))
                assert rejected.json()["outcomes"][0]["code"] == "stale_interaction"
            assert not house.controls
            unscoped = {k:v for k,v in payload.items() if k != "camera_input"}
            assert (await client.post(command, headers=headers, json=unscoped)).status_code == 403
            assert not house.controls
            actual = dict(payload, event_id="synthetic-current-camera-command")
            reply = (await client.post(command, headers=headers, json=actual)).json()
            assert reply["acknowledged"] and len(house.controls) == 1
    finally:
        windows.retire(first)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await voice.close()
        await owner.close()
        await house.home_adapter.close()
        house.close()
