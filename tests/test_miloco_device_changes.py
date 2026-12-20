"""用同一份受管组件经 ASGI 和 HTTPX 验证状态流两端。"""
from __future__ import annotations

import asyncio
import sys
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request

from integrations.miloco_recovery import friday_device_changes as bridge
from integrations.miloco_recovery.install import EVENT_VERSION, ROUTER, WITH_EVENTS, install_events
from tests.test_miloco_devices import Upstream


class StateTree:
    def __init__(self):
        self.callbacks = {}
        self.after_subscribe = None

    def subscribe(self, pattern, callback):
        self.callbacks[pattern] = callback
        if len(self.callbacks) == 2 and self.after_subscribe:
            asyncio.get_running_loop().call_soon(self.after_subscribe)
        return lambda: self.callbacks.pop(pattern)

    def change(self, suffix, value, at, did="example-vendor-17"):
        pattern = "iot/device/*/status/online" if suffix == "status/online" else "iot/device/*/prop/*"
        self.callbacks[pattern](SimpleNamespace(
            path=f"iot/device/{did}/{suffix}", new=value, at=at, source="iot_push"))


def _install_fixture(api, monkeypatch):
    tree = StateTree()
    missing = object()
    manager = SimpleNamespace(
        generation=1, aligned=True, state_store=tree, kv_repo=object(),
        miot_service=SimpleNamespace(get_miot_user_info=AsyncMock(return_value=SimpleNamespace(uid=api.uid))),
        miot_proxy=SimpleNamespace(get_devices=AsyncMock(return_value={
            api.did: SimpleNamespace(home_id=api.home), "other": SimpleNamespace(home_id="other-home")})),
    )
    manager.miot_proxy.cached_devices = manager.miot_proxy.get_devices.return_value
    manager.current_scope = lambda: manager.generation
    manager.scope_is_aligned = lambda: manager.aligned
    manager.config = SimpleNamespace(server=SimpleNamespace(token="synthetic-token"))
    monkeypatch.setitem(sys.modules, "miloco.config", SimpleNamespace(get_settings=lambda: manager.config))
    manager.denied = set()
    manager.check_denied = Mock(return_value=manager.denied)
    monkeypatch.setitem(sys.modules, "miloco.miot.filter", SimpleNamespace(
        is_home_allowed=lambda repo, h: h == api.home, denied_camera_dids=manager.check_denied,
        physical_camera_did=lambda did: did.split(":ch")[0]))
    monkeypatch.setitem(sys.modules, "miloco.state.types", SimpleNamespace(MISSING=missing))

    def verify(request: Request):
        if request.headers.get("Authorization") != "Bearer synthetic-token":
            raise HTTPException(401)

    upstream = FastAPI()
    router = APIRouter(prefix="/miot")
    bridge.mount(router, lambda: manager, verify)
    upstream.include_router(router, prefix="/api")
    return manager, missing, httpx.ASGITransport(app=upstream)


@pytest.mark.asyncio
async def test_passive_catalog_rechecks_live_membership_capabilities_and_grants(tmp_path, monkeypatch):
    from homeplane.miloco_devices import MilocoError

    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    manager.miot_proxy.cached_devices[api.did] = SimpleNamespace(home_id=api.home, room_id="room", model=api.model)
    routes = []
    mode = "live"

    async def metadata(route):
        request = httpx.Request("GET", api.settings.miloco_origin + "/api/miot/" + route,
                                headers={"Authorization": "Bearer synthetic-token"})
        data = (await api.serve(request)).json()["data"]
        if route == "device_list":
            del data[0]["room_id"]
        return data

    async def home(*, refresh):
        assert refresh is False
        return await metadata("home")

    manager.miot_service.get_home_info = home
    manager.miot_service.get_miot_device_list = lambda: metadata("device_list")

    async def serve(request):
        route = request.url.path.rsplit("/", 1)[-1]
        routes.append(route)
        if route == "catalog":
            if mode == "removed":
                return httpx.Response(404)
            if mode == "rotate":
                api.settings.miloco_config_path.write_text('{"server":{"token":"rotated"}}')
            response = await asgi.handle_async_request(request)
            if response.status_code == 200:
                await response.aread()
                assert response.headers["Cache-Control"] == "no-store"
                assert set(response.json()["data"]) == {"scope", "revision"}
            return response
        if route == "features":
            return await asgi.handle_async_request(request)
        return httpx.Response(200, json={"code": 0, "data": await metadata(route)})

    api.settings.transport = httpx.MockTransport(serve)
    read = api.devices.display_catalog
    first = await read()
    assert first["devices"][0]["room_id"] == "room"
    routes.clear()
    assert await read() is first and routes == ["catalog"]
    routes.clear()
    assert await api.devices.snapshot_catalog() is first
    assert sorted(routes) == ["device_list", "features", "home", "user_info"]
    await api.grant(first, "prop.7.1")
    routes.clear()
    assert (await read())["devices"][0]["spec"]["prop.7.1"]["authorized"]
    await api.grant(first, "prop.7.1", False)
    assert not (await read())["devices"][0]["spec"]["prop.7.1"]["authorized"]
    assert routes == ["catalog", "catalog"]

    api.online = False
    assert not (await read())["devices"][0]["online"]
    manager.miot_proxy.cached_devices[api.did].room_id = "new"
    assert (await read())["devices"][0]["room_id"] == "new"
    manager.denied.add(api.did + ":ch2")
    assert (await read())["devices"][0]["room_id"] is None
    api.spec["prop.7.1"]["readable"] = False
    assert not (await read())["devices"][0]["spec"]["prop.7.1"]["readable"]
    api.uid = manager.miot_service.get_miot_user_info.return_value.uid = "other"
    assert (await read())["scope"] != first["scope"]
    mode = "removed"
    api.online = True
    assert (await read())["devices"][0]["online"]
    mode = "rotate"
    with pytest.raises(MilocoError, match="miloco_scope_changed"):
        await read()
    assert api.devices.display_credential is None


@pytest.mark.asyncio
async def test_catalog_rejects_revocation_in_flight_and_limits_room_checks(tmp_path, monkeypatch):
    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    manager.miot_proxy.cached_devices = {
        str(i): SimpleNamespace(home_id=api.home, room_id="room", model=api.model) for i in range(120)}
    params = {"home_id": api.home, "scope": (await api.devices.catalog())["scope"], "rooms": True}
    headers = {"Authorization": "Bearer synthetic-token"}

    async def revoke():
        manager.generation += 1
        return []

    manager.miot_service.get_home_info = AsyncMock(return_value={})
    manager.miot_service.get_miot_device_list = revoke
    denied = manager.check_denied
    manager.denied.add("9:ch1")
    async with httpx.AsyncClient(base_url=api.settings.miloco_origin, transport=asgi) as client:
        features = "/api/miot/friday/device/features"
        rooms = (await client.get(features, params=params, headers=headers)).json()["data"]["rooms"]
        assert len(rooms) == 119 and "9" not in rooms and denied.call_count == 2
        denied.side_effect = [set(), {"5"}]
        assert (await client.get(features, params=params, headers=headers)).status_code == 409
        denied.side_effect = None
        route = "/api/miot/friday/device/catalog"
        assert (await client.get(route, params=params)).status_code == 401
        assert (await client.get(route, headers=headers, params=params)).status_code == 409


@pytest.mark.asyncio
async def test_scoped_batch_returns_distinct_devices_and_rejects_mid_read_scope_change(tmp_path, monkeypatch):
    from homeplane.miloco_home import MilocoHome

    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    sample, phase, requests = 10, "normal", []
    second = "second"
    manager.miot_proxy.get_devices.return_value[second] = SimpleNamespace(home_id=api.home)
    manager.miot_proxy.get_readable_prop_iids = AsyncMock(return_value=["prop.7.1", "prop.7.3", "prop.7.4"])

    async def status(did, iids):
        if phase == "cutover":
            manager.generation += 1
        if phase == "offline" and did == second:
            raise TimeoutError
        return {"properties": [{"iid": iids[0], "code": 0, "value": sample + (did == second)}]}

    manager.miot_service.get_device_status = status

    async def serve(request):
        route = request.url.path.rsplit("/", 1)[-1]
        requests.append(route)
        if route == "status-batch":
            if phase == "legacy":
                return httpx.Response(404)
            return await asgi.handle_async_request(request)
        if phase == "legacy" and route == "status":
            data = await status(request.url.path.split("/")[-2], request.url.params["iid"].split(","))
            return httpx.Response(200, json={"code": 0, "data": data})
        response = await api.serve(request)
        data = response.json()["data"]
        if route == "home":
            data["devices"].append({**data["devices"][0], "did": second})
        if route == "device_list":
            data.append({**data[0], "did": second})
        return httpx.Response(200, json={"code": 0, "data": data})

    api.settings.transport = httpx.MockTransport(serve)
    home = MilocoHome(api.devices)
    first = await home.snapshot()
    assert sorted(o.value for o in first.observations if o.value is not None) == [10, 11]
    assert sorted(requests) == ["device_list", "home", "status-batch", "user_info"]
    assert not any(o.measured_at for o in first.observations)
    phase, sample = "offline", 40
    healthy = await home.snapshot()
    assert [o.value for o in healthy.observations if o.value is not None] == [40]
    phase = "cutover"
    with pytest.raises(ValueError, match="miloco_scope_changed"):
        await home.snapshot()
    assert home.scope is None and not home.grants()
    phase = "normal"
    assert [o.value for o in (await home.snapshot()).observations if o.value is not None] == [40, 41]
    phase, sample = "legacy", 60
    requests.clear()
    assert [o.value for o in (await home.snapshot()).observations if o.value is not None] == [60, 61]
    assert sorted(requests) == ["device_list", "home", "status", "status", "status-batch", "user_info"]
    await home.close()


@pytest.mark.asyncio
async def test_actual_route_auth_scope_frames_reject_private_and_unsubscribe(tmp_path, monkeypatch):
    api = Upstream(tmp_path)
    manager, missing, asgi = _install_fixture(api, monkeypatch)
    c = await api.devices.catalog()
    params = {"home_id": api.home, "scope": c["scope"]}
    endpoint = "/api/miot/friday/changes"
    async with httpx.AsyncClient(base_url=api.settings.miloco_origin, transport=asgi) as http:
        assert (await http.get(endpoint, params=params)).status_code == 401
        assert (await http.get(endpoint, params={**params, "token": "synthetic-token"})).status_code == 401
        headers = {"Authorization": "Bearer synthetic-token"}
        assert (await http.get(endpoint, headers=headers, params={**params, "scope": "other"})).status_code == 409
        assert not manager.state_store.callbacks

    tree = manager.state_store

    def messages():
        tree.change("prop/7.2", 0, 1710000000000)
        tree.change("prop/7.1", 998, 1710000000001, did="other")
        tree.change("status/online", False, 1710000000002)
        tree.change("prop/7.1", missing, 1710000000003)

    tree.after_subscribe = messages

    async def upstream(request):
        if request.url.path == endpoint:
            return await asgi.handle_async_request(request)
        return await api.serve(request)

    api.settings.transport = httpx.MockTransport(upstream)
    async with aclosing(api.devices.changes()) as frames:
        opened = await anext(frames)
        assert (opened["kind"], opened["scope"], opened["delivery"], opened["raw_events"]) == (
            "open", c["scope"], "state_changes", "unavailable")
        assert await anext(frames) == {
            "kind": "property", "scope": c["scope"], "stream_id": opened["stream_id"], "seq": 2,
            "source": "iot_push", "did": api.did, "iid": "prop.7.2", "received_at_ms": 1710000000000, "value": 0}
        online = await anext(frames)
        assert (online["kind"], online["online"], online["seq"]) == ("availability", False, 3)
        assert await anext(frames) == {"kind": "gap", "scope": c["scope"], "reason": "device_state_removed"}
    assert not tree.callbacks
    assert not api.controls


@pytest.mark.asyncio
async def test_scope_change_between_queue_and_delivery_stops_previous_family(tmp_path, monkeypatch):
    api = Upstream(tmp_path)
    mgr, missing, _ = _install_fixture(api, monkeypatch)
    def allowed():
        return mgr.generation == 1 and mgr.aligned

    async with aclosing(bridge._stream(mgr, "scope", api.home, allowed, lambda: None, missing)) as frames:
        assert '"open"' in await anext(frames)
        mgr.state_store.change("prop/7.2", "must-not-cross-homes", 100)
        mgr.generation += 1
        gap = await anext(frames)
        assert "scope_changed" in gap and "must-not-cross-homes" not in gap
    assert not mgr.state_store.callbacks


@pytest.mark.asyncio
async def test_duplicate_sequence_gap_lost_connection_and_retry(tmp_path):
    api = Upstream(tmp_path)
    connections = 0

    async def serve(req):
        nonlocal connections
        if req.url.path != "/api/miot/friday/changes":
            return await api.serve(req)
        connections += 1
        if connections == 1:
            return httpx.Response(404)
        header = {"scope": req.url.params["scope"], "stream_id": str(connections)}
        opened = {"kind": "open", "seq": 1, **header, "delivery": "state_changes", "raw_events": "unavailable"}
        row = {"kind": "property", "did": api.did, "iid": "prop.7.1", "value": 1, "seq": 2, **header,
               "source": "iot_push", "received_at_ms": 100}
        content = "".join(bridge._data(f) for f in (opened, row, dict(row), {**row, "seq": 4}))
        return httpx.Response(200, content=content, headers={"Content-Type": "text/event-stream"})

    api.settings.transport = httpx.MockTransport(serve)
    async with aclosing(api.devices.changes()) as frames:
        assert (await anext(frames))["reason"] == "bridge_unavailable"
        assert (await asyncio.wait_for(anext(frames), 3))["kind"] == "open"
        assert (await anext(frames))["seq"] == 2
        assert (await anext(frames))["reason"] == "sequence_gap"
        assert (await asyncio.wait_for(anext(frames), 3))["stream_id"] == "3"
    assert connections == 3


def test_component_install_check_uninstall_uses_exact_pin_and_retains_other_files(tmp_path):
    source = tmp_path / "router.py"
    original = ("from fastapi import APIRouter\nfrom miloco.manager import get_manager\n"
                "from miloco.middleware import (\n    verify_token,\n)\n" + ROUTER + "\n").replace("\n", "\r\n").encode()
    source.write_bytes(original)
    assert not install_events(tmp_path, "2026.9.11")
    assert install_events(tmp_path, EVENT_VERSION, check_only=True)
    assert source.read_bytes() == original and not (tmp_path / "friday_device_changes.py").exists()
    assert install_events(tmp_path, EVENT_VERSION)
    assert not install_events(tmp_path, EVENT_VERSION)
    assert source.read_text().count(WITH_EVENTS) == 1
    assert install_events(tmp_path, EVENT_VERSION, uninstall=True)
    assert not install_events(tmp_path, EVENT_VERSION, uninstall=True)
    assert source.read_bytes() == original and not (tmp_path / "friday_device_changes.py").exists()
    source.write_bytes(original.replace(b'prefix="/miot"', b'prefix="/other"'))
    with pytest.raises(SystemExit):
        install_events(tmp_path, EVENT_VERSION)


def test_managed_event_upgrade_preserves_other_edits_and_recognizes_prior_receipt(tmp_path):
    import hashlib

    source = tmp_path / "router.py"
    source.write_text("from miloco.manager import get_manager\nfrom miloco.middleware import (verify_token,)\n"
                      "from fastapi import APIRouter\n" + WITH_EVENTS + "\n")
    helper = tmp_path / "friday_device_changes.py"
    receipt = tmp_path / ".friday-device-changes.sha256"
    helper.write_text("# 上一版已登记的合成事件组件\n")
    prior = helper.read_bytes()
    receipt.write_text(hashlib.sha256(prior).hexdigest())
    assert install_events(tmp_path, EVENT_VERSION, check_only=True) and helper.read_bytes() == prior
    helper.write_bytes(prior + b"# local addition\n")
    with pytest.raises(SystemExit, match="其他改动"):
        install_events(tmp_path, EVENT_VERSION)
    assert helper.read_bytes().endswith(b"local addition\n")
    helper.write_bytes(prior)
    assert install_events(tmp_path, EVENT_VERSION)
    assert "class LocalEventReports" in helper.read_text() and receipt.read_text() == hashlib.sha256(helper.read_bytes()).hexdigest()
    assert not install_events(tmp_path, EVENT_VERSION, check_only=True)


@pytest.mark.asyncio
async def test_bridge_device_uses_scoped_query_with_exact_did_and_original_service(tmp_path, monkeypatch):
    from typing import Literal

    from pydantic import BaseModel

    from homeplane.miloco_device_api import create_router

    api = Upstream(tmp_path)
    api.did = api.roster_did = "vendor/child?channel=2#sensor"
    manager, missing, asgi = _install_fixture(api, monkeypatch)
    urn = "urn:miot-spec-v2:device:synthetic:1"
    known = SimpleNamespace(home_id=api.home, urn=urn)
    manager.miot_proxy.get_devices.return_value = {api.did: known}
    manager.miot_service.get_device_status = AsyncMock(return_value={"properties": [api.readings[0]]})
    manager.miot_service.control_device = AsyncMock(return_value={"results": [
        {"did": api.did, "siid": 7, "piid": 1, "code": 0}]})
    arg = SimpleNamespace(iid=6, format="uint16", name="sample", unit="ppm")
    event = SimpleNamespace(iid=4, type_="urn:example:test-event", name="test-event", description_trans="测试事件",
                            description="test", arguments=[arg])
    full = SimpleNamespace(urn=urn, services=[SimpleNamespace(iid=7, name="sample", events=[event])])
    parser = SimpleNamespace(parse_async=AsyncMock(return_value=full))
    manager.miot_proxy.miot_client = SimpleNamespace(spec_parser=parser)

    class DeviceControl(BaseModel):
        type: Literal["set_properties"]
        properties: list[dict]

    monkeypatch.setitem(sys.modules, "miloco.miot.schema", SimpleNamespace(DeviceControlRequest=DeviceControl))
    paths = []

    async def upstream(request):
        paths.append(request.url.path)
        if "/friday/" in request.url.path:
            return await asgi.handle_async_request(request)
        return await api.serve(request)

    api.settings.transport = httpx.MockTransport(upstream)
    app = FastAPI()
    app.include_router(create_router(api.devices))
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4000))
    base = "http://localhost:9191"
    prefix = "/api/home/miloco"
    async with httpx.AsyncClient(transport=transport, base_url=base, headers={"origin": base}) as client:
        catalog = (await client.get(prefix + "/devices")).json()
        row = catalog["devices"][0]
        assert (row["did"], row["addressable"], row["addressing"]) == (api.did, True, "query")
        assert parser.parse_async.await_count == 0
        params = {"did": api.did, "home_id": api.home}
        res = await client.get(prefix + "/device/properties", params={**params, "iid": "prop.7.1"})
        assert res.json() == {"properties": [api.readings[0]]}
        manager.miot_service.get_device_status.assert_awaited_once_with(api.did, ["prop.7.1"])
        res = await client.get(prefix + "/device/events", params=params)
        assert res.json() == {"scope": catalog["scope"], "did": api.did, "delivery": "unavailable", "events": [{
            "iid": "event.7.4", "type": event.type_, "description": "测试事件", "name": "test-event", "service": "sample",
            "arguments": [{"iid": "prop.7.6", "name": "sample", "format": "uint16", "unit": "ppm"}]}]}
        parser.parse_async.assert_awaited_once_with(urn=urn)
        scope = catalog["scope"]
        grant = {"enabled": True, "scope": scope, "revision": row["spec"]["prop.7.1"]["revision"]}
        res = await client.put(prefix + "/device/grants/prop.7.1", params={"did": api.did}, json=grant)
        assert res.status_code == 200
        req = {"scope": scope, "request_id": "00000000-0000-4000-8000-000000000001", "values": {"prop.7.1": 8}}
        res = await client.post(prefix + "/device/control", params={"did": api.did}, json=req)
        assert res.json()["status"] == "accepted"
        args = manager.miot_service.control_device.await_args.args
        assert args[0] == api.did
        assert args[1].model_dump() == {"type": "set_properties", "properties": [{"iid": "prop.7.1", "value": 8}]}
        known.home_id = "other"
        res = await client.get(prefix + "/device/events", params=params)
        assert res.status_code == 409
        assert parser.parse_async.await_count == 1
    assert all(api.did not in path for path in paths)


@pytest.mark.asyncio
async def test_absent_component_keeps_bridge_inventory_without_granting_or_reading(tmp_path):
    from homeplane.miloco_devices import MilocoError

    api = Upstream(tmp_path)
    api.did = api.roster_did = "parent/child"
    api.spec["prop.7.90000"] = dict(api.spec["prop.7.1"])

    async def upstream(req):
        if req.url.path.startswith("/api/miot/friday/"):
            return httpx.Response(404)
        return await api.serve(req)

    api.settings.transport = httpx.MockTransport(upstream)
    c = await api.devices.catalog()
    row = c["devices"][0]
    assert row["did"] == api.did and row["addressable"] is False
    assert "prop.7.90000" in row["spec"]
    with pytest.raises(MilocoError, match="path_unsupported"):
        await api.devices.read(api.did, ["prop.7.1"], home_id=api.home)
    with pytest.raises(MilocoError, match="path_unsupported"):
        await api.grant(c, "prop.7.1")
    with pytest.raises(MilocoError, match="event_bridge_required"):
        await api.devices.event_specs(api.did, home_id=api.home)
    assert not api.controls


@pytest.mark.asyncio
async def test_real_reports_keep_repeat_values_and_release_subscribers_when_last_client_closes():
    import gc
    import weakref

    class Proxy:
        def __init__(self):
            self.official_listeners = []
            self.connect_listeners = []
            self.cached_devices = {did: SimpleNamespace(home_id="h") for did in ("parent/child", "example-vendor-17")}

        def add_device_props_listener(self, callback):
            self.official_listeners.append(callback)

        def add_mips_connect_listener(self, callback):
            self.connect_listeners.append(callback)

        async def report(self, value, received, did="parent/child"):
            msg = SimpleNamespace(did=did, timestamp_ms=received,
                                  changes=[SimpleNamespace(siid=7, piid=2, value=value)])
            for callback in self.official_listeners:
                await callback(msg)

    relay = bridge.PropertyReports()
    proxy = Proxy()
    proxy_ref = weakref.ref(proxy)
    manager_a = SimpleNamespace(miot_proxy=proxy, state_store=StateTree())
    manager_b = SimpleNamespace(miot_proxy=proxy, state_store=StateTree())
    reader_a = bridge._stream(manager_a, "s", "h", lambda: True, lambda: None, object(), reports=relay)
    reader_b = bridge._stream(manager_b, "s", "h", lambda: True, lambda: None, object(), reports=relay)
    async with aclosing(reader_a), aclosing(reader_b):
        assert '"property_reports":"miot_proxy"' in await anext(reader_a)
        assert '"property_reports":"miot_proxy"' in await anext(reader_b)
        assert len(proxy.official_listeners) == 1
        await proxy.report(False, 100)
        await proxy.report(False, 101)
        for reader in (reader_a, reader_b):
            first = await anext(reader)
            again = await anext(reader)
            assert '"report_kind":"report"' in first and '"received_at_ms":100' in first
            assert '"value":false' in again and '"received_at_ms":101' in again
        await reader_a.aclose()
        manager_b.state_store.change("prop/7.2", True, 99)
        await proxy.report(True, 102, did="example-vendor-17")
        next_frame = await anext(reader_b)
        assert '"received_at_ms":102' in next_frame and '"report_kind":"report"' in next_frame
        assert len(proxy.connect_listeners) == 1
        proxy.connect_listeners[0]()
        assert '"cloud_reconnected"' in await anext(reader_b)
    assert not manager_a.state_store.callbacks and not manager_b.state_store.callbacks
    assert all(not listeners for listeners in relay._listeners[proxy])
    del proxy, manager_a, manager_b
    gc.collect()
    assert proxy_ref() is None


@pytest.mark.asyncio
async def test_scoped_route_details_distinguish_local_control_push_subscription_and_cooldown(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from homeplane.miloco_device_api import create_router

    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    known = SimpleNamespace(home_id=api.home)
    manager.miot_proxy.get_devices.return_value = {api.did: known}
    hub = SimpleNamespace(
        enabled=True,
        can_control=Mock(return_value=True),
        can_push=Mock(return_value=False),
        in_local_cooldown=Mock(return_value=True),
    )
    sdk = SimpleNamespace(central_hub=hub, _props_sub_sources={api.did: "cloud"}, mips_connected=False)
    manager.miot_proxy.miot_client = sdk

    async def upstream(request):
        if "/friday/" in request.url.path:
            return await asgi.handle_async_request(request)
        return await api.serve(request)

    api.settings.transport = httpx.MockTransport(upstream)
    app = FastAPI()
    app.include_router(create_router(api.devices))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 4000)), base_url="http://test"
    ) as client:
        catalog = (await client.get("/api/home/miloco/devices")).json()
        params = {"scope": catalog["scope"], "home_id": api.home, "did": api.did}
        assert not hub.can_push.called
        route = "/api/home/miloco/device/routes"
        report = (await client.get(route, params=params)).json()
        assert report == {
            "scope": catalog["scope"],
            "did": api.did,
            "status": "available",
            "hub_enabled": True,
            "local_control": True,
            "local_push": False,
            "local_cooldown": True,
            "subscription_state": "registered",
            "subscription_source": "cloud",
            "cloud_push_connected": False,
        }
        for method in (hub.can_control, hub.can_push, hub.in_local_cooldown):
            method.assert_called_once_with(api.did)
        hub.can_control.return_value = False
        hub.can_push.return_value = True
        hub.in_local_cooldown.return_value = False
        sdk._props_sub_sources.clear()
        report = (await client.get(route, params=params)).json()
        assert report["local_control"] is False and report["local_push"] is True
        assert report["subscription_state"] == "none" and report["subscription_source"] is None
        sdk._props_sub_sources[api.did] = "local_central"
        assert (await client.get(route, params=params)).json()["subscription_source"] == "local_central"
        sdk.central_hub = None
        sdk._props_sub_sources.clear()
        report = (await client.get(route, params=params)).json()
        assert report["hub_enabled"] is False and report["local_push"] is False
        known.home_id = "another"
        denied = await client.get(route, params=params)
        assert denied.status_code == 409
        assert not api.controls


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [404, 501])
async def test_route_details_stay_unknown_without_component_or_real_source(tmp_path, missing):
    api = Upstream(tmp_path)

    async def upstream(request):
        if request.url.path.endswith("/friday/device/routes"):
            return httpx.Response(missing, json={"detail": "synthetic"})
        return await api.serve(request)

    api.settings.transport = httpx.MockTransport(upstream)
    catalog = await api.devices.catalog()
    reply = await api.devices.routes(api.did, home_id=api.home, scope=catalog["scope"])
    assert (reply["status"], reply["local_control"], reply["local_push"], reply["subscription_source"]) == (
        "bridge_unavailable",
        None,
        None,
        None,
    )
    with pytest.raises(ValueError):
        await api.devices.routes(api.did, home_id=api.home, scope="other")
    assert not api.controls


@pytest.mark.asyncio
async def test_switching_to_simulator_during_route_lookup_retires_response():
    from homeplane.miloco_device_api import create_router

    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(did, **selection):
        entered.set()
        await release.wait()
        return {"did": did}

    active = [SimpleNamespace(routes=lookup)]
    app = FastAPI()
    app.include_router(create_router(get_service=lambda: active[0]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 4010)), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/api/home/miloco/device/routes",
                params={"scope": "fixture", "home_id": "example", "did": "sample"},
            )
        )
        await asyncio.wait_for(entered.wait(), 1)
        active[0] = None
        release.set()
        result = await task
        assert result.status_code == 409 and result.json()["detail"] == "miloco_source_inactive"


@pytest.mark.asyncio
async def test_official_roster_missing_room_id_uses_scoped_bridge_and_tracks_moves(tmp_path, monkeypatch):
    from homeplane.miloco_devices import MilocoError
    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    proxy = manager.miot_proxy
    current = proxy.cached_devices[api.did]
    current.room_id, current.model = 'example-room', api.model
    other = proxy.cached_devices["other"]
    other.room_id, other.model = "foreign", "other.model"

    async def serve(request):
        if request.url.path.endswith("/features"):
            response = await asgi.handle_async_request(request)
            await response.aread()
            assert 'other' not in response.json()['data']['rooms']
            return response
        response = await api.serve(request)
        if request.url.path.endswith("/device_list"):
            data = response.json()
            del data['data'][0]['room_id']
            return httpx.Response(200, json=data)
        return response

    api.settings.transport = httpx.MockTransport(serve)
    first = await api.devices.snapshot_catalog()
    assert first['devices'][0]['room_id'] == 'example-room'
    assert await api.devices.snapshot_catalog() is first
    current.room_id = 'new-room'
    assert (await api.devices.snapshot_catalog())['devices'][0]['room_id'] == 'new-room'
    current.model = 'changed.model'
    with pytest.raises(MilocoError, match='miloco_scope_changed'):
        await api.devices.snapshot_catalog()
    manager.denied.add(api.did)
    assert (await api.devices.snapshot_catalog())['devices'][0]['room_id'] is None


@pytest.mark.asyncio
async def test_immediate_event_disconnect_after_open_keeps_backoff(monkeypatch):
    from homeplane import miloco_device_changes as events
    from homeplane.miloco_protocol import MilocoError
    attempts = []
    service = SimpleNamespace(catalog=AsyncMock(return_value=dict(scope='simulated')))

    async def faulty(service, catalog):
        yield dict(kind='open')
        raise MilocoError('catalog_changed')

    async def wait(seconds):
        attempts.append(seconds)

    monkeypatch.setattr(events, '_frames', faulty)
    monkeypatch.setattr(events, 'asyncio', SimpleNamespace(sleep=wait, get_running_loop=asyncio.get_running_loop))
    async with aclosing(events.changes(service)) as frames:
        for _ in range(9):
            assert (await anext(frames))['kind'] == 'open'
            assert (await anext(frames))['reason'] == 'catalog_changed'
    assert attempts == [.5, 1, 2, 4, 8, 16, 30, 30]


@pytest.mark.asyncio
@pytest.mark.parametrize('write_only', [False, True])
@pytest.mark.parametrize('malformed', [False, True])
async def test_vendor_only_property_advances_sequence_without_leaking_or_losing_next_value(tmp_path, write_only, malformed):
    from homeplane.miloco_home import MilocoHome

    api = Upstream(tmp_path)
    if write_only:
        api.spec["prop.99.88"] = {"writeable": True, "notify": False, "readable": False, "format": "string"}

    async def serve(req):
        if req.url.path != "/api/miot/friday/changes":
            return await api.serve(req)
        header = {"scope": req.url.params["scope"], "stream_id": "example"}
        opened = {"kind": "open", "seq": 1, **header, "delivery": "state_changes"}
        unknown = {"kind": "property", "did": api.did, "iid": "prop.99.88", "value": "private", "seq": 2,
                   **header, "source": "iot_push", "received_at_ms": 100}
        known = {**unknown, "iid": "prop.7.1", "value": 1, "seq": 3}
        invalid = {**unknown, "seq": 4, **({"iid": "bad"} if malformed else {"did": "outside"})}
        content = "".join(bridge._data(f) for f in (opened, unknown, known, invalid))
        return httpx.Response(200, content=content, headers={"Content-Type": "text/event-stream"})

    api.settings.transport = httpx.MockTransport(serve)
    home = MilocoHome(api.devices)
    async with aclosing(api.devices.changes()) as frames:
        start = await anext(frames)
        home.scope = start["scope"]
        home._receive(start)
        placeholder = await anext(frames)
        assert placeholder == {"kind": "unmapped_property", "seq": 2, "stream_id": "example", "scope": home.scope}
        home._receive(placeholder)
        assert not home._reports and not home._events
        following = await anext(frames)
        assert following["kind"] == "property" and following["value"] == 1
        home._receive(following)
        assert home.health()["continuous_subscription"] and home._sequence == 3
        gap = await anext(frames)
        assert gap["reason"] == ("invalid_property_frame" if malformed else "catalog_changed")
        home._receive(gap)
        assert home.health()["gap_reason"] == gap["reason"] and not home._reports


@pytest.fixture
def sdk_reads(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setitem(sys.modules, 'miot.types', SimpleNamespace(MIoTGetPropertyParam=SimpleNamespace))
    local = SimpleNamespace(get_prop_async=AsyncMock())
    hub = SimpleNamespace(enabled=True, can_control=lambda _: True, in_local_cooldown=lambda _: False,
                          local_device=lambda _: {'group_id': 'example'}, _clients={'example': local})
    cloud = AsyncMock()
    sdk = SimpleNamespace(central_hub=hub, _http_client=SimpleNamespace(get_props_async=cloud))
    manager = SimpleNamespace(miot_proxy=SimpleNamespace(miot_client=sdk),
                              miot_service=SimpleNamespace(_safe_lru_touch=Mock()))
    return manager, local.get_prop_async, cloud


@pytest.mark.asyncio
@pytest.mark.parametrize("via_cloud", [False, True])
async def test_target_read_passes_queued_batches_without_extra_slots(sdk_reads, via_cloud):
    manager, local, cloud = sdk_reads
    manager.miot_proxy.miot_client.central_hub.enabled = not via_cloud
    reader = bridge.PropertyReader()
    # 用一个槽逐次放行。后台排队时，前台最多再让出一个已进入队列的请求。
    reader.local = asyncio.Semaphore(1)
    reader.cloud = asyncio.Semaphore(1)
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def gate(did):
        order.append(did)
        if did == "first":
            entered.set()
            await release.wait()

    async def direct(did, *args, **kwargs):
        await gate(did)
        return {"code": 0, "value": False}

    async def remote(params):
        await gate(params[0].did)
        return [dict(vars(p), code=0, value=False) for p in params]

    local.side_effect = direct
    cloud.side_effect = remote
    iids = ["prop.2.1"]
    batch_ids = ["first", *(str(i) for i in range(8))]
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        for did in batch_ids:
            group.create_task(reader.read_many(manager, lambda: True, {did: iids}, sync=via_cloud))
        await entered.wait()
        # 已取消的读不能占用下一次机会，尤其不能在释放时重放。
        cancelled = group.create_task(reader.read_many(manager, lambda: True, {"obsolete": iids}, sync=via_cloud))
        await asyncio.sleep(0)
        target = group.create_task(reader.read(manager, lambda: True, "target", iids))
        for _ in range(5):
            await asyncio.sleep(0)
        cancelled.cancel()
        assert order == ["first"]
        release.set()
    assert order.index("target") <= 2
    assert [did for did in order if did != "target"] == batch_ids
    assert target.result()["properties"][0]["value"] is False
    assert reader.local._value == reader.cloud._value == 1


@pytest.mark.asyncio
async def test_local_miss_falls_back_by_exact_property_preserving_siblings(sdk_reads):
    manager, local, cloud = sdk_reads
    async def read(did, siid, piid, *, timeout_ms):
        assert timeout_ms == 900
        return {1: {'code': -10006}, 2: {'code': 0, 'value': False},
                3: {'code': -10001}, 4: {'code': 1, 'value': 0}}[piid]

    local.side_effect = read
    cloud.return_value = [{'did':'other', 'siid':2, 'piid':1, 'code':0, 'value':99},
                          {'did':'sensor', 'siid':2, 'piid':3, 'code':-704002000, 'value':99},
                          {'did':'sensor', 'siid':2, 'piid':1, 'code':0, 'value':20}]
    iids = [f'prop.2.{n}' for n in range(1,5)]
    rows = (await bridge.PropertyReader().read(manager, lambda: True, 'sensor', iids))['properties']
    assert [r['iid'] for r in rows] == iids
    assert [r['value'] for r in rows] == [20,False,None,0] and rows[1]['value'] is False
    assert [r['code'] for r in rows] == [0,0,-704002000,0]
    assert rows[0]['local_code'] == -10006 and rows[2]['local_code'] == -10001
    assert [p.piid for p in cloud.await_args.args[0]] == [1,3]
    manager.miot_service._safe_lru_touch.assert_called_once_with('sensor', iids)


@pytest.mark.asyncio
async def test_property_concurrency_bounded_across_families_and_duplicate_cloud_rows(sdk_reads):
    manager, local, cloud = sdk_reads
    peak = running = 0
    async def read(*args, **kwargs):
        nonlocal peak, running
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(.001)
        running -= 1
        return {'code': -10006}
    local.side_effect = read
    cloud.side_effect = lambda params: [dict(vars(p), code=0, value=1) for p in params]*2
    reader = bridge.PropertyReader()
    results = await asyncio.gather(*(reader.read(manager, lambda: True, f'd{i}',
                                      [f'prop.2.{j}' for j in range(1,19)]) for i in range(5)))
    assert 4 < peak <= 16
    assert all(len(c.args[0]) <= 100 for c in cloud.await_args_list)
    assert all(r['code'] is None and r['value'] is None for d in results for r in d['properties'])


@pytest.mark.asyncio
async def test_scope_changed_during_local_read_never_reaches_cloud(sdk_reads):
    manager, local, cloud = sdk_reads
    allowed = True
    async def change(*args, **kwargs):
        nonlocal allowed
        allowed = False
        return {'code': -10006}
    local.side_effect = change
    with pytest.raises(HTTPException) as changed:
        await bridge.PropertyReader().read(manager, lambda: allowed, 'one', ['prop.2.4'])
    assert changed.value.status_code == 409
    cloud.assert_not_awaited()
    manager.miot_service._safe_lru_touch.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_outage_is_bounded_and_backfilled_across_devices(sdk_reads):
    manager, local, cloud = sdk_reads
    local.return_value = {'code': -10006}
    cloud.side_effect = lambda params: [dict(vars(p), code=0, value=p.did) for p in reversed(params)]
    plan = {f'd{i}': [f'prop.2.{j}' for j in range(1,8)] for i in range(45)}
    result = await bridge.PropertyReader().read_many(manager, lambda: True, plan)
    assert local.await_count <= 19
    assert cloud.await_count == 4
    for did, readings in result.items():
        assert [r['iid'] for r in readings['properties']] == plan[did]
        assert all(r['value'] == did for r in readings['properties'])


@pytest.mark.asyncio
async def test_sync_uses_official_batches_and_confirms_invalid_values_locally(sdk_reads):
    manager, local, cloud = sdk_reads
    cloud.return_value = [
        {'did': 'a', 'siid': 2, 'piid': 1, 'code': -704220043},
        {'did': 'b', 'siid': 2, 'piid': 1, 'code': 0, 'value': False},
        {'did': 'c', 'siid': 2, 'piid': 1, 'code': -704010000},
    ]
    local.return_value = {'code': 0, 'value': 10}
    reader = bridge.PropertyReader()
    plan = {did: ['prop.2.1'] for did in 'abc'}
    result = await reader.read_many(manager, lambda: True, plan, sync=True)
    assert [result[k]['properties'][0]['value'] for k in plan] == [10, False, None]
    assert result['c']['properties'][0]['code'] == -704010000
    local.assert_awaited_once_with('a', 2, 1, timeout_ms=900)
    cloud.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_cloud_rechecks_only_pending_chunk_and_releases_cloud_slot(sdk_reads):
    manager, local, cloud = sdk_reads
    reader = bridge.PropertyReader()
    reader.SYNC_LOCAL_AFTER = .04
    released = asyncio.Event()

    async def split(params):
        if len(params) < 100:
            try:
                await asyncio.Event().wait()
            finally:
                released.set()
        return [dict(vars(p), code=0, value=False) for p in params]

    cloud.side_effect = split
    local.return_value = {'code': 0, 'value': 0}
    plan = {f'd{i}': ['prop.2.1'] for i in range(101)}
    result = await asyncio.wait_for(reader.read_many(manager, lambda: True, plan, sync=True), 1)
    assert released.is_set()
    local.assert_awaited_once_with('d100', 2, 1, timeout_ms=900)
    assert result['d0']['properties'][0]['value'] is False
    assert result['d100']['properties'][0]['route'] == 'local'
    assert result['d100']['properties'][0]['value'] == 0


@pytest.mark.asyncio
async def test_late_cloud_preserves_gateway_success_explicit_rejection_and_cloud_only(sdk_reads):
    manager, local, cloud = sdk_reads
    reader = bridge.PropertyReader()
    reader.SYNC_LOCAL_AFTER = .01
    started, finished = asyncio.Event(), asyncio.Event()
    manager.miot_proxy.miot_client.central_hub.can_control = lambda did: did != 'remote'

    async def delayed(params):
        await started.wait()
        finished.set()
        return [dict(vars(p), code=-704010000 if p.did == 'denied' else 0, value=1) for p in params]

    async def direct(*args, **kwargs):
        started.set()
        await finished.wait()
        return {'code': 0, 'value': 2}

    cloud.side_effect, local.side_effect = delayed, direct
    plan = {did: ['prop.2.1'] for did in ('room', 'remote', 'denied')}
    result = await asyncio.wait_for(reader.read_many(manager, lambda: True, plan, sync=True), 1)
    rows = [result[did]['properties'][0] for did in plan]
    assert [r['value'] for r in rows] == [2, 1, None]
    assert rows[-1]['code'] == -704010000


@pytest.mark.asyncio
@pytest.mark.parametrize('revoke', [False, True])
async def test_display_deadline_returns_only_current_verified_values_and_drains_requests(sdk_reads, revoke):
    manager, local, cloud = sdk_reads
    reader = bridge.PropertyReader()
    reader.SYNC_LOCAL_AFTER, reader.SYNC_DEADLINE = .01, .12
    allowed, ended = True, set()

    async def hang(*args, **kwargs):
        nonlocal allowed
        try:
            await asyncio.Event().wait()
        finally:
            allowed = not revoke
            ended.add('cloud' if len(args) == 1 else 'local')

    async def direct(did, siid, piid, **kwargs):
        if did == 'quick':
            return {'code': 0, 'value': False}
        return await hang(did, siid, piid)

    local.side_effect, cloud.side_effect = direct, hang
    plan = {did: ['prop.2.1'] for did in ('quick', 'stuck')}
    request = reader.read_many(manager, lambda: allowed, plan, sync=True)
    if revoke:
        with pytest.raises(HTTPException) as changed:
            await request
        assert changed.value.status_code == 409
        manager.miot_service._safe_lru_touch.assert_not_called()
    else:
        result = await request
        assert result['quick']['properties'][0]['value'] is False
        assert result['stuck']['properties'][0]['code'] is None
        assert result['stuck']['properties'][0]['value'] is None
    assert ended == {'cloud', 'local'}
    assert reader.local._value == 16 and reader.cloud._value == 4


@pytest.mark.asyncio
async def test_display_queue_wait_counts_toward_budget_and_caller_cancel_never_replays(sdk_reads):
    manager, local, cloud = sdk_reads
    reader = bridge.PropertyReader()
    reader.SYNC_LOCAL_AFTER, reader.SYNC_DEADLINE = .01, .06
    reader.local, reader.cloud = asyncio.Semaphore(0), asyncio.Semaphore(0)
    plan = {'only': ['prop.2.1']}
    task = asyncio.create_task(reader.read_many(manager, lambda: True, plan, sync=True))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    manager.miot_service._safe_lru_touch.assert_not_called()
    result = await asyncio.wait_for(reader.read_many(manager, lambda: True, plan, sync=True), 1)
    assert result['only']['properties'][0]['value'] is None
    local.assert_not_awaited()
    cloud.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,code", [
    (httpx.ReadTimeout("private"), "stream_read_timeout"),
    (httpx.ConnectTimeout("private"), "stream_timeout"),
    (httpx.RemoteProtocolError("private"), "stream_protocol"),
    (httpx.ReadError("private"), "stream_transport"),
    (httpx.DecodingError("private"), "stream_encoding"),
    (TypeError("private"), "invalid_frame"),
])
async def test_stream_fault_category_survives_ingest_without_private_text(tmp_path, error, code):
    from homeplane.miloco_home import MilocoHome
    from homeplane.miloco_device_changes import gap_reason

    api = Upstream(tmp_path)
    home = MilocoHome(api.devices)
    home.scope = (await api.devices.catalog())["scope"]

    async def fail(request):
        if request.url.path.endswith("/friday/changes"):
            raise error
        return await api.serve(request)

    api.settings.transport = httpx.MockTransport(fail)
    async with aclosing(api.devices.changes()) as frames:
        gap = await anext(frames)
        assert gap == dict(kind="gap", reason=code, scope=home.scope)
        home._receive(gap)
    assert home.health()["gap_reason"] == code
    assert home._events[-1].payload == dict(reason=code, trigger_eligible=False)
    for reason in ("private", [], None):
        assert gap_reason(reason) == "stream_interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["live", "unsupported", "multiple", "rotate", "replaced", "rename", "logout"])
async def test_scene_display_uses_one_scoped_read_without_reusing_authority(tmp_path, monkeypatch, case):
    from homeplane.miloco_protocol import MilocoError
    from homeplane.miloco_scenes import MilocoScenes

    api = Upstream(tmp_path)
    manager, _, asgi = _install_fixture(api, monkeypatch)
    catalog = await api.devices.catalog()
    api.devices.property_channel = (api.settings.miloco_origin, catalog["scope"])
    allowed = {api.home}
    monkeypatch.setattr(sys.modules["miloco.miot.filter"], "allowed_home_ids", lambda _: allowed, raising=False)
    calls = []
    rows = [{"scene_id": "s", "scene_name": "样例场景", "secret": "private"}]

    async def info(*, refresh):
        assert not refresh
        if case == "multiple":
            allowed.add("second")
        elif case == "replaced":
            manager.generation += 1
        elif case == "logout":
            manager.config.server.token = ""
        return dict(scenes=rows, devices=[{"private": True}])

    async def serve(request):
        route = request.url.path.removeprefix("/api/miot/")
        calls.append(route)
        assert request.method == "GET"
        if route == "friday/device/scene-directory":
            if case == "unsupported":
                return httpx.Response(404)
            reply = await asgi.handle_async_request(request)
            if case == "rotate":
                api.settings.miloco_config_path.write_text('{"server":{"token":"rotated"}}')
            if reply.status_code == 200:
                assert reply.headers["Cache-Control"] == "no-store"
                assert b"private" not in await reply.aread()
            return reply
        data = {"home": {"scenes": rows}, "scope/homes": [{"home_id": api.home, "in_use": True}],
                "user_info": {"uid": api.uid}}[route]
        return httpx.Response(200, json={"code": 0, "data": data})

    manager.miot_service.get_home_info = info
    api.settings.transport = httpx.MockTransport(serve)
    service = MilocoScenes(api.devices)
    if case in ("multiple", "rotate", "replaced", "logout"):
        with pytest.raises(MilocoError, match="miloco_authorization_required" if case == "logout" else "miloco_scope_changed"):
            await service.listing(display=True)
        assert calls == ["friday/device/scene-directory"]
        return
    result = await service.listing(display=True)
    assert calls[0] == "friday/device/scene-directory" and len(calls) == (6 if case == "unsupported" else 1)
    calls.clear()
    assert await service.listing() == result
    assert calls.count("scope/homes") == calls.count("user_info") == 2 and len(calls) == 5
    scene, = result["scenes"]
    calls.clear()
    if case == "rename":
        rows[0]["scene_name"] = "另一场景"
        with pytest.raises(MilocoError, match="miloco_scene_changed"):
            await service.grant("s", result["scope"], scene["revision"], True)
    else:
        await service.grant("s", result["scope"], scene["revision"], True)
    assert "friday/device/scene-directory" not in calls and len(calls) == 5
    assert (await service.listing(display=True))["scenes"][0]["authorized"] == (case != "rename")
