"""以固定版 Miloco 报文验证独立的家庭目录、读写与授权。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from homeplane.miloco_device_api import create_router
from homeplane.miloco_devices import MilocoDevices, MilocoError


class Upstream:
    def __init__(self, root):
        self.did = "example-vendor-17"
        self.home = "home-example"
        self.uid = "resident-example"
        self.model = "example.sensor"
        self.online = True
        self.spec = {
            "prop.7.1": {"description": "厂商自定义数值", "format": "uint16", "readable": True,
                         "writeable": True, "notify": True, "value_range": [0.0, 100.0, 2.0],
                         "type_name": "vendor-level", "service_type_name": "vendor-controller"},
            "prop.7.2": {"description": "瞬时报告", "format": "uint8", "readable": False,
                         "writeable": False, "notify": True},
            "prop.7.3": {"description": "设备可用", "format": "bool", "readable": True,
                         "writeable": False, "notify": False},
            "prop.7.4": {"description": "自定义模式", "format": "int8", "readable": True,
                         "writeable": True, "notify": False,
                         "value_list": [{"name": "test", "description": "例", "value": 3}]},
            "action.7.1": {"description": "设置命名模式", "format": '["名称: string"]', "readable": False,
                           "writeable": True, "notify": False, "in_params": [{"name": "label", "format": "string"}]},
        }
        self.readings = [{"iid": "prop.7.1", "value": 0, "code": 0},
                         {"iid": "prop.7.3", "value": False, "code": 0}]
        self.requests = []
        self.controls = []
        self.roster_did = self.did
        self.action_outcome = 0
        self.rejected = False
        self.drop_after_send = False
        self.barrier = None
        root = root.resolve()
        config = root / "config.json"
        config.write_text(json.dumps({"server": {"token": "synthetic-token"}}))
        config.chmod(0o600)
        self.settings = SimpleNamespace(miloco_origin="http://127.0.0.1:1810", miloco_config_path=config,
                                        path=root / "settings.json", transport=httpx.MockTransport(self.serve))
        self.devices = MilocoDevices(self.settings)

    async def serve(self, req):
        assert req.headers["Authorization"] == "Bearer synthetic-token"
        assert req.url.host == "127.0.0.1"
        route = req.url.path.removeprefix("/api/miot/")
        self.requests.append(route)
        if self.rejected:
            return httpx.Response(401, json={"detail": "synthetic-private-error"})
        if route == "home":
            data = {"home_name": "样例家庭", "devices": [{
                "did": self.did, "name": "样例传感器", "home": "样例家庭", "room": "样例房间", "online": self.online,
                "model": self.model, "category": "vendor-device", "spec": self.spec,
                "sub_devices": {"7": "样例通道"},
            }], "persons": [{"name": "synthetic-private-person"}],
                    "scenes": [{"scene_id": "scene-example", "scene_name": "样例场景"}]}
        elif route == "device_list":
            data = [{"did": self.roster_did, "model": self.model, "home_id": self.home, "home_name": "样例家庭",
                     "room_name": "样例房间", "room_id": "synthetic-room", "private": "synthetic-private-value"}]
        elif route == "user_info":
            data = {"uid": self.uid, "avatar": "synthetic-private-avatar"}
        elif route == f"devices/{self.did}/status":
            assert req.method == "GET"
            iids = req.url.params["iid"].split(",")
            data = {"properties": [row for row in self.readings if row["iid"] in iids]}
        elif route == f"devices/{self.did}/control":
            assert req.method == "POST"
            body = json.loads(req.content)
            self.controls.append(body)
            if self.barrier:
                self.barrier[0].set()
                await self.barrier[1].wait()
            if self.drop_after_send:
                raise httpx.ReadTimeout("fixture", request=req)
            if body["type"] == "set_properties":
                data = {"results": [{"did": self.did, "siid": 7, "piid": int(item["iid"].split(".")[2]),
                                     "code": 0} for item in body["properties"]]}
            else:
                data = {"result": {"did": self.did, "siid": 7, "aiid": 1, "code": self.action_outcome, "out": [3]}}
        else:
            pytest.fail(f"unexpected upstream route {route}")
        return httpx.Response(200, json={"code": 0, "data": data})

    async def grant(self, catalog, iid, enabled=True):
        revision = catalog["devices"][0]["spec"][iid]["revision"]
        return await self.devices.authorize(self.did, iid, scope=catalog["scope"], revision=revision, enabled=enabled)

    def run(self, catalog, **command):
        return self.devices.control(self.did, scope=catalog["scope"], **{"request_id": uuid4(), **command})


@pytest.fixture
def api(tmp_path):
    return Upstream(tmp_path)


@pytest.mark.asyncio
async def test_snapshot_session_rechecks_credentials_and_does_not_cache_a_device_sample(api):
    from homeplane.miloco_home import MilocoHome

    home = MilocoHome(api.devices)
    first = await home.snapshot()
    source = next(o for o in first.observations if o.entity_id.endswith("prop.7.1"))
    assert source.value == 0 and source.measured_at is None
    api.readings[0] = {**api.readings[0], "value": 2}
    second = await home.snapshot()
    observed = next(o for o in second.observations if o.entity_id == source.entity_id)
    assert observed.value == 2 and observed.received_at > source.received_at

    async def rotate(request):
        response = await api.serve(request)
        if request.url.path.endswith("/status"):
            api.settings.miloco_config_path.write_text('{"server":{"token":"rotated-synthetic"}}')
        return response

    api.settings.transport = httpx.MockTransport(rotate)
    with pytest.raises(ValueError, match="miloco_scope_changed"):
        await home.snapshot()
    assert home.scope is None and not home.grants()
    await home.close()


@pytest.mark.asyncio
async def test_catalog_preserves_vendor_capability_and_batches_only_requested_reads(api):
    c = await api.devices.catalog()
    device = c["devices"][0]
    assert (c["home_id"], device["home_id"], device["room_id"]) == (api.home, api.home, "synthetic-room")
    assert device["spec"]["prop.7.1"]["type_name"] == "vendor-level"
    assert device["spec"]["prop.7.2"]["notify"] is True
    assert device["sub_devices"] == {"7": "样例通道"}
    assert c["scenes"] == [{"scene_id": "scene-example", "scene_name": "样例场景"}]
    assert "synthetic-private" not in json.dumps(c) and api.uid not in json.dumps(c)
    assert not (api.settings.path.parent / "credentials").exists()
    device["spec"]["prop.7.2"]["readable"] = True
    with pytest.raises(MilocoError, match="not_readable"):
        await api.devices.read(api.did, ["prop.7.2"], home_id=api.home)
    with pytest.raises(MilocoError, match="scope_changed"):
        await api.devices.read(api.did, ["prop.7.1"], home_id="unrelated")
    values = await api.devices.read(api.did, ["prop.7.1", "prop.7.3", "prop.7.4"], home_id=api.home)
    assert values == [*api.readings, {"iid": "prop.7.4", "value": None, "code": None}]
    assert api.requests == ["home", "device_list", "user_info", f"devices/{api.did}/status"]
    api.readings[0].update(value=1234, code=-120)
    assert (await api.devices.read(api.did, ["prop.7.1"]))[0] == {"iid": "prop.7.1", "code": -120, "value": None}
    api.readings.append(dict(api.readings[0]))
    with pytest.raises(MilocoError, match="ambiguous"):
        await api.devices.read(api.did, ["prop.7.1"])


@pytest.mark.asyncio
async def test_control_requires_exact_grant_valid_input_and_reports_device_code(api):
    c = await api.devices.catalog()
    with pytest.raises(MilocoError, match="authority_required"):
        await api.run(c, values={"prop.7.1": 8})
    with pytest.raises(MilocoError, match="not_writable"):
        await api.grant(c, "prop.7.2")
    await api.grant(c, "prop.7.1")
    await api.grant(c, "prop.7.4")
    assert api.devices.authorized_operations() == {(api.did, "prop.7.1"), (api.did, "prop.7.4")}
    restarted = MilocoDevices(api.settings)
    assert restarted.authorized_operations() == set()
    entries = (await restarted.catalog())["devices"][0]["spec"]
    assert {key for key, entry in entries.items() if entry["authorized"]} == {"prop.7.1", "prop.7.4"}
    for iid, bad in (("prop.7.1", True), ("prop.7.1", -1), ("prop.7.1", 9), ("prop.7.4", 4)):
        with pytest.raises(MilocoError, match="invalid_value"):
            await api.run(c, values={iid: bad})
    assert api.controls == []
    res = await api.run(c, values={"prop.7.1": 8, "prop.7.4": 3})
    assert res == {"status": "accepted", "results": [
        {"iid": "prop.7.1", "code": 0, "status": "accepted"}, {"iid": "prop.7.4", "code": 0, "status": "accepted"}]}
    assert api.controls == [{"type": "set_properties", "properties": [
        {"iid": "prop.7.1", "value": 8}, {"iid": "prop.7.4", "value": 3}]}]
    with pytest.raises(MilocoError, match="authority_required"):
        await api.run(c, action="action.7.1", params=["样例"])
    await api.grant(c, "action.7.1")
    with pytest.raises(MilocoError, match="invalid_value"):
        await api.run(c, action="action.7.1", params=[12])
    for code, status in ((-10006, "unknown"), (-704000001, "rejected"), (-702000000, "accepted"), (0, "accepted")):
        api.action_outcome = code
        assert await api.run(c, action="action.7.1", params=["样例"]) == {
            "status": status, "iid": "action.7.1", "code": code, "out": [3]}
    assert api.controls[-1] == {"type": "call_action", "iid": "action.7.1", "params": ["样例"]}


@pytest.mark.asyncio
async def test_retry_concurrent_and_across_restart_never_sends_twice(api):
    c = await api.devices.catalog()
    await api.grant(c, "prop.7.1")
    req = {"values": {"prop.7.1": 8}, "request_id": uuid4()}
    api.barrier = (asyncio.Event(), asyncio.Event())
    task = asyncio.create_task(api.run(c, **req))
    await asyncio.wait_for(api.barrier[0].wait(), timeout=3)
    api.devices = MilocoDevices(api.settings)
    assert await api.run(c, **req) == {"status": "unknown"}
    api.barrier[1].set()
    assert (await task)["status"] == "accepted"
    assert (await api.run(c, **req))["status"] == "accepted"
    with pytest.raises(MilocoError, match="request_changed"):
        await api.run(c, request_id=req["request_id"], values={"prop.7.1": 10})
    api.drop_after_send = True
    req["request_id"] = str(uuid4())
    assert await api.run(c, **req) == {"status": "unknown"}
    api.devices = MilocoDevices(api.settings)
    assert await api.run(c, **req) == {"status": "unknown"}
    assert len(api.controls) == 2
    dbpath = api.settings.path.parent / "credentials/miloco-controls.sqlite3"
    assert dbpath.stat().st_mode & 0o077 == 0
    with sqlite3.connect(dbpath) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (2,)


@pytest.mark.asyncio
async def test_revalidation_refuses_rebound_spec_household_account_and_inconsistent_roster(api):
    c = await api.devices.catalog()
    await api.grant(c, "prop.7.1")
    api.spec["prop.7.1"]["value_range"][-1] = 4.0
    with pytest.raises(MilocoError, match="authority_required"):
        await api.run(c, values={"prop.7.1": 8})
    assert api.devices.authorized_operations() == set()
    with pytest.raises(MilocoError, match="capability_changed"):
        await api.grant(c, "prop.7.1")
    api.rejected = True
    await api.grant(c, "prop.7.1", False)
    api.rejected = False
    api.spec["prop.7.1"]["value_range"][-1] = 2.0
    with pytest.raises(MilocoError, match="authority_required"):
        await api.run(c, values={"prop.7.1": 8})
    await api.grant(c, "prop.7.1")
    for field in ("home", "uid"):
        orig = getattr(api, field)
        setattr(api, field, "other")
        with pytest.raises(MilocoError, match="scope_changed"):
            await api.run(c, values={"prop.7.1": 8})
        new = await api.devices.catalog()
        assert new["scope"] != c["scope"]
        with pytest.raises(MilocoError, match="authority_required"):
            await api.run(new, values={"prop.7.1": 8})
        setattr(api, field, orig)
    api.roster_did = "other-device"
    with pytest.raises(MilocoError, match="scope_changed"):
        await api.devices.catalog()
    with pytest.raises(MilocoError, match="scope_changed"):
        await api.devices.read(api.did, ["prop.7.1"])
    assert api.controls == []


@pytest.mark.asyncio
async def test_router_local_source_grant_and_idempotent_uuid(api):
    app = FastAPI()
    source = [None]
    app.include_router(create_router(get_service=lambda: source[0]))
    base = "http://localhost:9191"
    endpoint = "/api/home/miloco/devices"
    local = httpx.ASGITransport(app=app, client=("127.0.0.1", 4000))
    remote = httpx.ASGITransport(app=app, client=("192.0.2.99", 4001))
    async with httpx.AsyncClient(base_url=base, transport=local) as cli:
        assert (await cli.get(endpoint)).status_code == 409 and api.requests == []
        source[0] = api.devices
        c = (await cli.get(endpoint)).json()
        origin = {"origin": base}
        iid = "prop.7.1"
        grant = {"enabled": True, "scope": c["scope"], "revision": c["devices"][0]["spec"][iid]["revision"]}
        grant_path = f"{endpoint}/{api.did}/grants/{iid}"
        control_path = f"{endpoint}/{api.did}/control"
        req = {"values": {iid: 4}, "request_id": str(uuid4()), "scope": c["scope"]}
        assert (await cli.put(grant_path, json=grant)).status_code == 403
        assert (await cli.put(grant_path, headers={"origin": "http://cross.example"}, json=grant)).status_code == 403
        assert (await cli.post(control_path, headers=origin, json=req)).status_code == 403
        assert (await cli.put(grant_path, headers=origin, json=grant)).status_code == 200
        assert (await cli.post(control_path, headers=origin, json=req)).json()["status"] == "accepted"
        assert (await cli.post(control_path, headers=origin, json=req)).json()["status"] == "accepted"
        seen = len(api.requests)
        source[0] = None
        assert (await cli.post(control_path, headers=origin, json=req)).status_code == 409
        assert len(api.requests) == seen
    assert len(api.controls) == 1
    async with httpx.AsyncClient(base_url=base, transport=remote) as cli:
        assert (await cli.get(endpoint)).status_code == 403
    read_only = FastAPI()
    read_only.include_router(create_router(api.devices, read_only=True))
    async with httpx.AsyncClient(base_url=base, transport=httpx.ASGITransport(
            app=read_only, client=("127.0.0.1", 4000))) as cli:
        assert (await cli.put(grant_path, headers=origin, json=grant)).status_code == 403
        assert len(api.requests) == seen


@pytest.mark.asyncio
async def test_token_guard_and_credential_error_are_local(api):
    api.settings.miloco_config_path.chmod(0o644)
    with pytest.raises(MilocoError, match="invalid_credentials"):
        await api.devices.catalog()
    assert api.requests == []
    api.settings.miloco_config_path.chmod(0o600)
    api.rejected = True
    with pytest.raises(MilocoError, match="authorization_required") as error:
        await api.devices.catalog()
    assert "synthetic-private" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["grant", "schema"])
async def test_retired_grant_cannot_send_after_async_dispatch_checkpoint(api, changed):
    catalog = await api.devices.catalog()
    iid = "action.7.1"
    await api.grant(catalog, iid)
    epoch = api.devices.grant_state()[0]
    entered, release = asyncio.Event(), asyncio.Event()

    async def checkpoint():
        entered.set()
        await release.wait()

    operation = asyncio.create_task(api.run(catalog, action=iid, params=["synthetic"],
                                            before_dispatch=checkpoint, expected_epoch=epoch))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        if changed == "grant":
            await api.grant(catalog, iid, False)
            await api.grant(catalog, iid)
        else:
            api.spec[iid]["type_name"] = "different-action"
            await api.devices.catalog()
    finally:
        release.set()
    with pytest.raises(ValueError):
        await operation
    assert not api.controls


@pytest.mark.parametrize(
    "source,latency,expected_route",
    [
        ("local_central", 0, "local_central"),
        ("cloud", 235, "cloud"),
        ("local_central", None, None),
        ("other", 21, None),
        ("cloud", False, None),
    ],
)
def test_action_receipt_distinguishes_sdk_source_and_measured_request_route(source, latency, expected_route):
    from homeplane.miloco_device_access import control_result

    payload = {
        "did": "synthetic",
        "siid": 7,
        "aiid": 2,
        "code": 0,
        "out": [],
        "source": source,
        "latency": latency,
    }
    result = control_result({"result": payload}, did="synthetic", action="action.7.2", iids=[])
    assert result.get("request_route") == expected_route
    assert result.get("round_trip_ms") == (latency if expected_route else None)
    assert result.get("source") == (source if source in {"cloud", "local_central"} else None)
    payload["did"] = "different"
    assert control_result({"result": payload}, did="synthetic", action="action.7.2", iids=[]) == {
        "status": "unknown"
    }


@pytest.mark.parametrize("limits,value,ok", [
    ([0, 2**64-1, 3], 2**64-1, True), ([0, 2**64-1, 3], 2**64-2, False),
    ([-60, 60, 5], -55, True), ([0, 60, 0], 20, False), ([0, 60, True], 20, False),
    ([0, 100, 1], True, False), ([0, 1, .1], .3, True), ([0, 1, .1], .30000000000000004, False),
])
def test_exact_integer_and_decimal_steps(limits, value, ok):
    from homeplane.miloco_devices import _check_value
    spec = dict(format="float", value_range=limits)
    if ok:
        _check_value(spec, value)
    else:
        with pytest.raises(MilocoError, match="miloco_invalid_value"):
            _check_value(spec, value)


@pytest.mark.asyncio
async def test_query_device_reuses_verified_catalog_only_while_bridge_matches(api):
    from homeplane.miloco_protocol import miloco_digest

    api.did = api.roster_did = 'special/identifier'
    scope = miloco_digest([api.settings.miloco_origin, api.uid, api.home])
    probes = []

    async def upstream(req):
        if not req.url.path.endswith('/friday/device/features'):
            return await api.serve(req)
        probes.append(1)
        if len(probes) == 3:
            return httpx.Response(404)
        return httpx.Response(200, json={'code': 0, 'data': {
            'scope': scope, 'query_ids': True, 'property_reads': 1}})

    api.settings.transport = httpx.MockTransport(upstream)
    first = await api.devices.snapshot_catalog()
    assert first['devices'][0]['addressing'] == 'query' and api.devices.property_channel
    assert await api.devices.snapshot_catalog() is first
    missing = await api.devices.snapshot_catalog()
    assert not missing['devices'][0]['addressable'] and api.devices.property_channel is None
    restored = await api.devices.snapshot_catalog()
    assert restored['devices'][0]['addressable'] and api.devices.property_channel
    assert len(probes) == api.requests.count('user_info') == 4


@pytest.mark.asyncio
async def test_local_http_setup_reuses_only_certificate_context(tmp_path, monkeypatch):
    from unittest.mock import Mock

    settings = SimpleNamespace(transport=None, miloco_config_path=tmp_path / "synthetic",
                               miloco_origin="http://127.0.0.1:1810")
    create = Mock(wraps=httpx.create_ssl_context)
    monkeypatch.setattr(httpx, "create_ssl_context", create)
    monkeypatch.setattr("homeplane.miloco_devices.service_token", Mock(side_effect=["first", "next", "secure"]))
    devices = MilocoDevices(settings)
    async with devices._client() as first:
        first.cookies.set("session", "local")
        assert first.headers["Authorization"] == "Bearer first"
    async with devices._client() as second:
        assert first.is_closed and not second.cookies
        assert second.headers["Authorization"] == "Bearer next"
    create.assert_called_once_with(trust_env=False)
    settings.miloco_origin = "https://127.0.0.1:1810"
    client = Mock(wraps=httpx.AsyncClient)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    async with devices._client() as secure:
        assert second.is_closed and not secure.cookies
        assert secure.headers["Authorization"] == "Bearer secure"
    assert client.call_args.kwargs["verify"] is True
