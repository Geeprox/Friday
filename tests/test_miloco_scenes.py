"""通过公开 HTTP 接口验证单一场景授权、家庭切换及未知结果。"""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from homeplane.api import create_app
from homeplane.miloco_device_access import MilocoAccess
from homeplane.miloco_devices import MilocoDevices
from homeplane.miloco_home import MilocoHome
from homeplane.simulator import Simulator


class FakeMiloco:
    def __init__(self, directory):
        self.home = "home-a"
        self.uid = "uid-a"
        self.rows = [{"scene_id": "one", "scene_name": "同名"}, {"scene_id": "two", "scene_name": "同名"}]
        self.sends = []
        self.lose_reply = False
        self.next_home = None
        config = directory / "miloco.json"
        config.write_text(json.dumps({"server": {"token": "synthetic-token"}}))
        config.chmod(0o600)
        self.settings = SimpleNamespace(
            miloco_origin="http://127.0.0.1:1810",
            miloco_config_path=config,
            path=directory / "settings.json",
            transport=httpx.MockTransport(self.serve),
        )
        self.service = MilocoDevices(self.settings)

    async def serve(self, req):
        assert req.headers["authorization"] == "Bearer synthetic-token"
        route = req.url.path.removeprefix("/api/miot/")
        if req.method == "GET" and route == "device_list":
            value = []
        elif req.method == "GET" and route == "scope/homes":
            value = [{"home_id": self.home, "in_use": True}, {"home_id": "unused", "in_use": False}]
        elif req.method == "GET" and route == "user_info":
            value = {"uid": self.uid}
        elif req.method == "GET" and route == "home":
            value = {"scenes": self.rows, "devices": []}
            if self.next_home:
                self.home, self.next_home = self.next_home, None
        elif req.method == "POST" and route in {"scenes/one/trigger", "scenes/two/trigger"}:
            self.sends.append(route)
            await asyncio.sleep(0)
            if self.lose_reply:
                raise httpx.ReadTimeout("synthetic", request=req)
            value = None
        else:
            pytest.fail("未预期的上游接口 " + route)
        return httpx.Response(200, json={"code": 0, "data": value})

    def client(self, *, read_only=False):
        root = self.settings.path.parent
        app = create_app(
            MilocoHome(self.service),
            db_path=root / "scene-tests.sqlite",
            settings_path=self.settings.path,
            console_read_only=read_only,
        )
        origin = "http://127.0.0.1:8740"
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, headers={"Origin": origin}
        )


base = "/api/home/miloco/scenes"


@pytest.mark.asyncio
async def test_scene_grant_uses_selected_home_and_single_id_even_without_devices(tmp_path):
    home = FakeMiloco(tmp_path)
    async with home.client() as client:
        catalog = (await client.get(base)).json()
        one, two = catalog["scenes"]
        assert catalog["home_id"] == "home-a" and one["id"] != two["id"] and catalog["can_grant"]
        assert catalog["create_upstream_status"] == (await client.post(base, json={})).status_code == 501
        assert not (tmp_path / "credentials").exists() and not home.sends
        binding = {"scope": catalog["scope"], "revision": one["revision"]}
        submit = {**binding, "request_id": str(uuid4())}
        # 即使同名设备恰好拥有授权，场景也没有获得运行权。
        MilocoAccess(tmp_path).grant(catalog["scope"], "one", "trigger", one["revision"], True)
        assert (await client.post(base + "/one/trigger", json=submit)).status_code == 403
        assert (await client.put(base + "/one/grant", json={**binding, "enabled": True})).is_success
        assert (
            await client.post(base + "/two/trigger", json={**submit, "revision": two["revision"]})
        ).status_code == 403
        first, second = await asyncio.gather(
            *(client.post(base + "/one/trigger", json=submit) for _ in range(2))
        )
        assert first.is_success and second.is_success
        replay = (await client.post(base + "/one/trigger", json=submit)).json()
        assert replay["status"] == "accepted" and not replay["physically_confirmed"]
        assert home.sends == ["scenes/one/trigger"]
        old = {"scene": one["id"], "revision": one["revision"], "event_id": submit["request_id"]}
        assert (await client.post("/api/embodied/scenes/run", json=old)).json() == replay
        assert (await client.put(base + "/one/grant", json={**binding, "enabled": False})).is_success
        assert (
            await client.post("/api/embodied/scenes/run", json={**old, "event_id": "new"})
        ).status_code == 403
        assert home.sends == ["scenes/one/trigger"]


@pytest.mark.asyncio
async def test_scope_rename_remove_change_and_unknown_outcome_never_resend(tmp_path):
    home = FakeMiloco(tmp_path)
    async with home.client() as client:
        listing = (await client.get(base)).json()
        row = listing["scenes"][0]
        binding = {"scope": listing["scope"], "revision": row["revision"]}
        assert (await client.put(base + "/one/grant", json={**binding, "enabled": True})).is_success
        call = {**binding, "request_id": str(uuid4())}
        home.lose_reply = True
        for _ in range(2):
            result = (await client.post(base + "/one/trigger", json=call)).json()
            assert result["status"] == "unknown" and not result["acknowledged"]
        for field, value in [("home", "home-b"), ("uid", "uid-b")]:
            old = getattr(home, field)
            setattr(home, field, value)
            assert (
                await client.post(base + "/one/trigger", json={**call, "request_id": str(uuid4())})
            ).status_code == 409
            setattr(home, field, old)
        home.rows[0]["scene_name"] = "已更名"
        assert (await client.post(base + "/one/trigger", json=call)).status_code == 409
        home.rows.pop(0)
        assert (await client.post(base + "/one/trigger", json=call)).status_code == 409
        assert home.sends == ["scenes/one/trigger"]


@pytest.mark.asyncio
async def test_read_only_and_foreign_origin_cannot_authorize_or_run(tmp_path):
    home = FakeMiloco(tmp_path)
    async with home.client(read_only=True) as client:
        catalog = (await client.get(base)).json()
        one = catalog["scenes"][0]
        bind = {"scope": catalog["scope"], "revision": one["revision"]}
        assert not catalog["can_grant"]
        assert (await client.put(base + "/one/grant", json={**bind, "enabled": True})).status_code == 403
        assert (
            await client.post(
                "/api/embodied/scenes/run",
                json={"scene": one["id"], "revision": one["revision"], "event_id": "mock-click"},
            )
        ).status_code == 403
    async with home.client() as client:
        assert (
            await client.put(
                base + "/one/grant",
                headers={"Origin": "http://elsewhere.invalid"},
                json={**bind, "enabled": True},
            )
        ).status_code == 403
    assert not home.sends


@pytest.mark.asyncio
async def test_home_changed_during_scene_read_never_grants_or_dispatches(tmp_path):
    source = FakeMiloco(tmp_path)
    async with source.client() as client:
        current = (await client.get(base)).json()
        binding = {"scope": current["scope"], "revision": current["scenes"][0]["revision"]}
        source.next_home = "home-b"
        response = await client.put(base + "/one/grant", json={**binding, "enabled": True})
        assert response.status_code == 409 and not source.sends
        assert not (tmp_path / "credentials").exists()


@pytest.mark.asyncio
async def test_simulator_scene_alias_never_uses_household_media_service(tmp_path, monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("示例家庭不能启动真实场景服务")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)
    app = create_app(Simulator(), db_path=tmp_path / "sim.sqlite", settings_path=tmp_path / "settings.json")
    origin = "http://127.0.0.1:8740"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=origin, headers={"Origin": origin}
    ) as client:
        assert (await client.get("/api/embodied/scenes")).json()["simulated"] is True
        denied = await client.post(
            "/api/embodied/scenes/run", json={"scene": "1" * 64, "revision": "2" * 64, "event_id": "sim"}
        )
        assert denied.status_code == 409


@pytest.mark.asyncio
async def test_legacy_scene_entry_requires_active_native_source_and_valid_request():
    import warnings

    from fastapi import FastAPI
    from homeplane.embodied.api import create_router

    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(), SimpleNamespace(), asyncio.Lock()))
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message="Duplicate Operation ID")
        paths = app.openapi()["paths"]
    assert paths["/api/embodied/scenes"].keys() == {"get"}
    assert paths["/api/embodied/scenes/run"].keys() == {"post"}
    request = {"scene": "1" * 64, "revision": "2" * 64, "event_id": "sample"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/embodied/scenes")).json()["detail"] == "miloco_source_inactive"
        assert (await client.post("/api/embodied/scenes/run", json=request)).status_code == 409
        assert (await client.post("/api/embodied/scenes/run", json={**request, "extra": 1})).status_code == 422


@pytest.mark.asyncio
async def test_whole_home_pause_hides_scene_grants_and_invalidates_prepared_clicks(tmp_path):
    source = FakeMiloco(tmp_path)
    access = MilocoAccess(tmp_path)
    async with source.client() as client:
        catalog = (await client.get(base)).json()
        item = catalog["scenes"][0]
        bind = {"scope": catalog["scope"], "revision": item["revision"]}
        assert (await client.put(base + "/one/grant", json={**bind, "enabled": True})).is_success
        access.set_paused(bind["scope"], True)
        paused = (await client.get(base)).json()
        assert paused["paused"] and not paused["can_grant"] and not paused["scenes"][0]["authorized"]
        cmd = {**bind, "request_id": str(uuid4())}
        assert (await client.post(base + "/one/trigger", json=cmd)).status_code == 403
        access.set_paused(bind["scope"], False)
        assert (await client.post(base + "/one/trigger", json=cmd)).status_code == 409
        current = (await client.get(base)).json()
        assert current["scenes"][0]["authorized"] and current["scenes"][0]["revision"] != bind["revision"]
        assert not source.sends
