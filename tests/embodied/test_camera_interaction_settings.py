"""从摄像头详情、语音所有者和设备派发边界验收逐镜头设置。"""

import asyncio
import json
import time

import httpx
import pytest
from fastapi import FastAPI

from homeplane.embodied import api, paths
from homeplane.embodied.camera_interaction import active_revision
from homeplane.embodied.home_service import HomeService
from homeplane.embodied.service import EmbodiedService
from tests.test_miloco_household_controls import House, prop


@pytest.mark.asyncio
async def test_camera_switch_persists_and_disqualifies_queued_input(tmp_path, monkeypatch):
    first, second = "cam_0000000001", "cam_0000000002"
    private = tmp_path / "cameras-private"
    private.mkdir()
    selected = dict(version=1, default_camera=first, cameras=[dict(id=first), dict(id=second)])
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
    payload = dict(device="窗帘", action="open", event_id="synthetic-old-camera-command", room="样例房间",
                   camera_input=dict(camera=first, revision=0))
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
            actual = dict(payload, event_id="synthetic-current-camera-command", camera_input=dict(camera=first, revision=2))
            reply = (await client.post(command, headers=headers, json=actual)).json()
            assert reply["acknowledged"] and len(house.controls) == 1
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await voice.close()
        await owner.close()
        await house.home_adapter.close()
        house.close()
