"""经真实 Friday 查询与受管只读路由统计 SDK 调用，家庭、权限与设备值均为合成输入。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from homeplane.api import create_app
from homeplane.measurement_settings_contracts import EditMeasurement, EditMeasurementGroup
from homeplane.miloco_home import _identity
from homeplane.miloco_protocol import miloco_digest
from homeplane.query_contracts import HomeQuery, ReadScope
from tests.miloco_household_fixture import Household, device
from tests.test_household_timezone_wiring import OfflineARL
from tests.test_miloco_device_changes import _install_fixture
from tests.test_homeplane_measurement_settings import FIELDS


@pytest_asyncio.fixture
async def house(tmp_path, monkeypatch):
    origin = "http://127.0.0.1:8740"
    monkeypatch.setenv("FRIDAY_EMBODIED_DATA", str(tmp_path / "embodied"))
    home = Household(tmp_path, ["light", "sensor", "fan"])
    home.rows += [device("sensor", did="second"), device("sensor", did="third")]
    for row in home.rows:
        row["room"] = row["room_id"] = "east" if row["did"] in {"light", "sensor", "second"} else "west"
    home.row("light")["spec"]["prop.9.1"] = dict(type_name="presence", format="bool", notify=True, readable=False)
    manager, _, bridge = _install_fixture(home, monkeypatch)
    manager.miot_proxy.get_devices.side_effect = lambda: {
        row["did"]: SimpleNamespace(home_id=home.home, urn=row["kind"]) for row in home.rows}
    manager.miot_proxy.get_readable_prop_iids = AsyncMock(side_effect=lambda did: [
        iid for iid, spec in home.row(did)["spec"].items() if spec.get("readable")])
    home.sdk = []
    home.upstream = []
    home.after_read = None

    async def read(did, iids):
        home.sdk.append((did, tuple(iids)))
        if home.after_read:
            callback, home.after_read = home.after_read, None
            callback()
        return home.status(did, iids)

    manager.miot_service.get_device_status = read
    official = FastAPI()

    @official.get("/api/miot/devices/{did}/status")
    async def status(did: str, iid: str):
        return {"code": 0, "data": await manager.miot_service.get_device_status(did, iid.split(","))}

    direct = httpx.ASGITransport(app=official)

    async def serve(request):
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        home.upstream.append(request.url.path)
        if home.rejected:
            return httpx.Response(403)
        if request.url.path.endswith("/status-batch"):
            return await bridge.handle_async_request(request)
        if request.url.path.endswith("/status"):
            return await direct.handle_async_request(request)
        return await home.serve(request)

    home.settings.transport = httpx.MockTransport(serve)
    app = create_app(home.adapter, tmp_path / "query.sqlite", settings_path=tmp_path / "settings.json",
                     authority_path=tmp_path / "query-authority.json", arl_runtime=OfflineARL())
    home.app = app
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=("127.0.0.1", 1)), base_url=origin,
                                     headers={"Origin": origin}) as client:
            async def query(**fields):
                home.sdk.clear()
                response = await client.post("/api/query", json={"kind": "state", **fields})
                response.raise_for_status()
                return response.json()
            home.query = query
            home.client = client
            yield home
    finally:
        if not app.state.queries.closed:
            await app.state.core.adapter.close()
            app.state.core.actions.close()
            app.state.core.store.close()
        home.core.actions.close()
        home.core.store.close()
        assert not home.calls


@pytest.mark.asyncio
async def test_cold_and_paginated_room_reads_only_matching_devices_and_preserves_whole_snapshot(house):
    room = dict(rooms=["east"], limit=1)
    first = await house.query(**room)
    expected = {"light": ("prop.7.1", "prop.7.2", "prop.7.3"), "sensor": ("prop.7.1",), "second": ("prop.7.1",)}
    assert first["next_cursor"] and first["status"] == "ok" and dict(house.sdk) == expected
    core = house.app.state.core
    assert core._diagnostic_snapshot is None and house.adapter._last is None and not house.adapter.household_controls
    physical = _identity(house.adapter.scope, "light")
    house.row("light")["values"]["prop.7.2"] += 1
    next_page = await house.query(**room, cursor=first["next_cursor"])
    assert dict(house.sdk) == expected and next_page["snapshot_ref"] == first["snapshot_ref"]
    assert next_page["items"][0]["id"] != first["items"][0]["id"]
    assert (await house.query(**room))["snapshot_ref"] != first["snapshot_ref"]
    await core.snapshot()
    full, controls, diagnostic = house.adapter._last, house.adapter.household_controls, core._diagnostic_snapshot
    one = await house.query(entities=[physical + ":prop.7.2"])
    assert one["status"] == "ok" and one["items"][0]["entity_id"] == physical + ":prop.7.2"
    assert house.sdk == [("light", ("prop.7.2",))]
    assert house.adapter._last is full and house.adapter.household_controls is controls and core._diagnostic_snapshot is diagnostic
    complete = await house.query(rooms=["east", "west"])
    assert complete["snapshot_ref"] == diagnostic[1].version
    unknown = await house.query(entities=[physical + ":prop.99.88", "unknown"])
    assert unknown["status"] == "empty" and not house.sdk
    moved = house.row("sensor")
    moved["room"] = moved["room_id"] = "west"
    page = await house.query(**room, cursor=first["next_cursor"])
    assert page["code"] == "query_context_changed" and not page["items"]
    assert set(dict(house.sdk)) == {"light", "second"} and core._diagnostic_snapshot is None


@pytest.mark.asyncio
async def test_capability_filter_samples_raw_fields_and_preserves_service_evidence(house):
    house.rows.append(device("climate", did="air"))
    air = house.row("air")
    air.update(room="east", room_id="east")
    air["spec"]["prop.9.8"] = dict(format="uint8", readable=True, service_type_name="diagnostics")
    air["values"]["prop.9.8"] = 0
    await house.start_stream()
    candidates = await house.query(rooms=["east"], capabilities=["climate.state", "temperature", "prop.9.8"])
    assert set(dict(house.sdk)) == {"air", "second", "sensor"}
    assert set(dict(house.sdk)["air"]) == set(air["spec"])
    assert {item["capability"] for item in candidates["items"]} == {"climate.state", "temperature", "prop.9.8"}
    service = next(item for item in candidates["items"] if item["capability"] == "climate.state")
    assert service["value"] == "off" and service["quality"] == "healthy"
    flags = await house.query(rooms=["east"], capabilities=["prop.9.8"])
    assert house.sdk == [("air", ("prop.9.8",))] and len(flags["items"]) == 1
    before = flags["snapshot_ref"]
    air["values"]["prop.7.3"] += 2
    assert (await house.query(rooms=["east"], capabilities=["prop.9.8"]))["snapshot_ref"] == before
    air["values"]["prop.9.8"] = 1
    assert (await house.query(rooms=["east"], capabilities=["prop.9.8"]))["snapshot_ref"] != before


@pytest.mark.asyncio
async def test_room_cursor_checks_switch_role_when_only_temperature_was_requested(house):
    switch = device("switch", did="relay")
    switch.update(room="east", room_id="east")
    switch["spec"]["prop.7.3"] = dict(type_name="switch-mode", service_type_name="outlet", format="uint8",
        readable=True, value_list=[{"name": "wired", "value": 1}, {"name": "wireless", "value": 2}])
    switch["values"]["prop.7.3"] = 1
    house.rows.append(switch)
    await house.grants(did="relay")
    query = dict(rooms=["east"], capabilities=["temperature"], limit=1)
    page = await house.query(**query)
    assert page["next_cursor"] and dict(house.sdk)["relay"] == ("prop.7.3",)
    switch["values"]["prop.7.3"] = 2
    changed = await house.query(**query, cursor=page["next_cursor"])
    assert not changed["items"] and changed["code"] == "query_context_changed"


@pytest.mark.asyncio
async def test_room_motion_during_read_authority_loss_and_recovery_cannot_reuse_old_pages(house):
    first = await house.query(rooms=["east"], limit=1)
    lamp = _identity(house.adapter.scope, "light") + ":prop.7.1"
    house.after_read = lambda: house.row("light").update(room="west", room_id="west")
    moved = await house.query(rooms=["east"], entities=[lamp])
    assert moved["code"] == "query_source_unavailable" and not moved["items"]
    assert house.adapter.scope is None and house.sdk == [("light", ("prop.7.1",))]
    recovered = await house.query(rooms=["east"], limit=1)
    assert recovered["status"] == "ok" and set(dict(house.sdk)) == {"sensor", "second"}
    expired = await house.query(rooms=["east"], limit=1, cursor=first["next_cursor"])
    assert expired["code"] == "query_context_changed" and not house.sdk
    house.rejected = True
    denied = await house.query(rooms=["east"], limit=1, cursor=recovered["next_cursor"])
    assert denied["code"] == "query_source_unavailable" and not denied["items"] and not house.sdk
    house.rejected = False
    assert (await house.query(rooms=["east"]))["status"] == "ok"
    previous = await house.query(rooms=["east"], limit=1, cursor=recovered["next_cursor"])
    assert previous["code"] == "query_context_changed" and not house.sdk


@pytest.mark.asyncio
async def test_scoped_room_and_exact_grant_intersect_and_push_only_never_polls(house):
    await house.query(rooms=["east"])
    src = house.adapter
    logical = lambda did, iid: _identity(src.scope, did) + ":" + iid
    west, east = logical("fan", "prop.7.2"), logical("light", "prop.7.2")
    peer = ReadScope(subject="fixture", revision="r1", boundary="registered_peer", rooms=frozenset({"east"}),
                     expires_at=datetime.now(UTC) + timedelta(minutes=1), permitted=True)
    queries = house.app.state.queries
    fields = HomeQuery(kind="state", entities=[east, west])
    house.sdk.clear()
    selected = await queries.read(fields, peer)
    assert [i["entity_id"] for i in selected.items] == [east] and house.sdk == [("light", ("prop.7.2",))]
    exact = replace(peer, rooms=frozenset(), entities=frozenset({west}))
    house.sdk.clear()
    assert (await queries.read(fields, exact)).code == "outside_read_scope" and not house.sdk
    frame = dict(scope=src.scope, stream_id="synthetic", did="light", iid="prop.9.1")
    src._receive(dict(frame, kind="open", seq=1))
    now = int(datetime.now(UTC).timestamp() * 1000)
    src._receive(dict(frame, kind="property", seq=2, source="iot_push", value=False, received_at_ms=now))
    notice = await house.query(entities=[logical("light", "prop.9.1")])
    assert not house.sdk
    item = notice["items"][0]
    assert item["value"] is None and item["source_times"][0]["ingest_source"] == "miloco:iot_push"
    assert datetime.fromisoformat(item["source_times"][0]["source_reported_at"]).timestamp() == now / 1000
    assert item["source_times"][0]["measured_at"] is None
    page = await house.query(rooms=["east"], limit=1)
    src._receive(dict(frame, kind="gap", reason="stream_interrupted"))
    src._receive(dict(frame, kind="open", seq=1, stream_id="new-stream"))
    assert (await house.query(rooms=["east"], limit=1, cursor=page["next_cursor"]))["code"] == "query_context_changed"
    reset = await house.query(entities=[logical("light", "prop.9.1")])
    assert reset["items"][0]["source_times"][0]["source_reported_at"] is None and not house.sdk


@pytest.mark.asyncio
async def test_measurement_group_polls_only_its_sources_and_keeps_independent_quality_history(house):
    core, adapter = house.app.state.core, house.adapter
    settings = core.measurements
    snapshot = await core.snapshot()
    for key in [s.source_key for s in settings.view(adapter, snapshot).sources]:
        view = settings.view(adapter, snapshot)
        source = next(s for s in view.sources if s.source_key == key)
        settings.change(adapter, snapshot, EditMeasurement(realm=view.realm, expected_revision=view.revision,
            source_key=key, binding_fingerprint=source.binding_fingerprint,
            fields={**FIELDS, "representativeness": "room_reference"}), "edit")
    view = settings.view(adapter, snapshot)
    members = [s for s in view.sources if s.room == "east"]
    settings.enrollment.edit_group(adapter, snapshot, EditMeasurementGroup(realm=view.realm, expected_revision=view.revision,
        name="SIMULATED group", primary_key=members[0].source_key, members=[s.model_dump(include={
            "source_key", "binding_fingerprint", "identity_fingerprint"}) for s in members]))
    full = await core.snapshot()
    group = full.derived_entities[0].id
    third = _identity(adapter.scope, "third")
    old_state = settings.engine.source_states[third]
    expected = next(s for s in full.states if s.id == group + ":temperature")
    selected = await house.query(entities=[group])
    assert selected["status"] == "ok" and dict(house.sdk) == {"sensor": ("prop.7.1",), "second": ("prop.7.1",)}
    result = selected["items"][0]
    assert result["quality"] == expected.quality and result["reasons"] == expected.reasons
    assert settings.engine.source_states[third] is old_state
    house.row("second").update(room="west", room_id="west")
    moved = await house.query(entities=[group])
    assert house.sdk == [("sensor", ("prop.7.1",))] and moved["items"][0]["quality"] == "unknown"
    assert moved["items"][0]["reasons"] == ["measurement_group_binding_changed"]
    source = _identity(adapter.scope, "second") + ":prop.7.1"
    new_room = await house.query(rooms=["west"], entities=[source])
    assert house.sdk == [("second", ("prop.7.1",))]
    assert new_room["items"][0]["reasons"] == ["measurement_binding_changed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("whole", [True, False])
async def test_invalid_readable_action_in_multiple_device_plan_rejected_before_any_status_request(house, whole):
    house.row("light")["spec"]["action.4.1"] = dict(type_name="example", readable=True, format="[]")
    if whole:
        with pytest.raises(ValueError, match="miloco_not_readable"):
            await house.adapter.snapshot()
    else:
        result = await house.query(rooms=["east"])
        assert result["code"] == "query_source_unavailable" and not result["items"]
    assert not house.sdk and not any(path.endswith(("/status-batch", "/status")) for path in house.upstream)


@pytest.mark.asyncio
async def test_real_lifespan_registers_all_event_sources_without_polling_on_start_and_reconnect(house, monkeypatch):
    src = house.adapter
    scope = miloco_digest([house.settings.miloco_origin, house.uid, house.home])
    frames = asyncio.Queue()

    async def changes():
        while True:
            frame, consumed = await frames.get()
            yield frame
            consumed.set()

    def feed(kind, stream, seq, **data):
        consumed = asyncio.Event()
        frames.put_nowait((dict(kind=kind, stream_id=stream, seq=seq, scope=scope, **data), consumed))
        return asyncio.wait_for(consumed.wait(), timeout=3)

    entering, release, requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = src.service.snapshot_catalog

    async def catalog():
        if not entering.is_set():
            entering.set()
            await release.wait()
        return await original()

    project = src.query_snapshot

    async def query(selection):
        if selection.scope is not None:
            requested.set()
        return await project(selection)

    monkeypatch.setattr(src.service, "changes", changes)
    monkeypatch.setattr(src.service, "snapshot_catalog", catalog)
    monkeypatch.setattr(src, "query_snapshot", query)
    app = house.app
    async with app.router.lifespan_context(app):
        opened = feed("open", "first", 1)
        await asyncio.wait_for(entering.wait(), 3)
        entity = _identity(scope, "light") + ":prop.7.2"
        first = asyncio.create_task(house.query(entities=[entity]))
        try:
            await asyncio.wait_for(requested.wait(), 3)
        finally:
            release.set()
        await opened
        assert (await first)["status"] == "ok" and house.sdk == [("light", ("prop.7.2",))]
        assert src._last is None and app.state.core._diagnostic_snapshot is None
        house.sdk.clear()
        physical = _identity(scope, "fan")
        event = dict(iid="event.8.1", name="click", type="urn:synthetic:event", arguments=[], service="button")
        await feed("event_catalog", "first", 2, did="fan", room_id="west", model="sample.fan",
                   urn="urn:synthetic:device", events=[event])
        now = int(datetime.now(UTC).timestamp() * 1000)
        await feed("device_event", "first", 3, did="fan", iid="event.8.1", source="local_central",
                   arguments={}, live_packet=True, received_at_ms=now)
        previous = src._events[-1]
        assert previous.payload["entity_id"] == physical + ":event.8.1" and src.owns_event(previous)
        push = dict(did="light", iid="prop.9.1", source="iot_push", value=False, received_at_ms=now)
        await feed("property", "first", 4, **push)
        assert not house.sdk
        notice = await house.query(entities=[_identity(scope, "light") + ":prop.9.1"])
        assert notice["items"][0]["source_times"][0]["source_reported_at"] and not house.sdk
        await feed("gap", "first", 5, reason="stream_interrupted")
        house.row("fan").update(room="east", room_id="east")
        await feed("open", "second", 1)
        assert not src.owns_event(previous) and physical + ":event.8.1" not in src._functions
        assert src._functions[physical + ":prop.7.1"].room == "east" and not house.sdk
        expired = await house.query(entities=[_identity(scope, "light") + ":prop.9.1"])
        assert expired["items"][0]["source_times"][0]["source_reported_at"] is None and not house.sdk
        await feed("property", "second", 2, **push)
        assert src._events[-1].payload["from"] is None and not src._events[-1].payload["trigger_eligible"]


@pytest.mark.asyncio
async def test_explicit_household_activation_reads_all_devices_and_returns_their_current_values(house, monkeypatch):
    await house.query(rooms=["east"])
    old = house.adapter.scope
    house.home = "SIMULATED-new-home"
    monkeypatch.setattr("homeplane.miloco_devices.MilocoDevices", lambda settings: house.devices)
    house.sdk.clear()
    response = await house.client.post("/api/settings/miloco/activate")
    response.raise_for_status()
    active = house.app.state.core.adapter
    assert active is not house.adapter and active.scope != old and house.adapter.health()["transport"] == "offline"
    assert {d for d, _ in house.sdk} == {r["did"] for r in house.rows} and len(house.sdk) == len(house.rows)
    snapshot = response.json()
    observed = {o["entity_id"]: o["value"] for o in snapshot["observations"]}
    assert all(observed[_identity(active.scope, row["did"]) + ":" + iid] == value
               for row in house.rows for iid, value in row["values"].items())
