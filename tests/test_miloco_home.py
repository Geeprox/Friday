"""用合成家庭验证米家规格、属性、身份及家庭快照的正常入口。"""
from copy import deepcopy
import asyncio
from datetime import UTC, datetime
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from homeplane.miloco_home import MilocoHome


class Household:
    def __init__(self):
        self.settings = SimpleNamespace(miloco_origin="http://127.0.0.1:1810")
        self.scope = "a" * 64
        self.home_id = "test-home"
        self.spec = {
            "prop.1.1": {"description": "开关", "type_name": "on", "readable": True, "writeable": True},
            "prop.2.1": {"type_name": "illuminance", "unit": "lux", "readable": True, "notify": True},
            "prop.3.1": {"type_name": "illuminance", "unit": "lux", "readable": True},
            "action.4.1": {"type_name": "identify"},
        }
        self.devices = [
            {"did": did, "home_id": self.home_id, "name": "合成设备", "room": "样板间",
             "category": "light", "online": online, "spec": self.spec}
            for did, online in (("one", True), ("two", False))
        ]
        self.reads = []
        self.failure = None
        self.frames = asyncio.Queue()
        self.unsubscribed = False

    async def catalog(self):
        return {"scope": self.scope, "home_id": self.home_id, "devices": deepcopy(self.devices), "scenes": []}

    def authorized_operations(self):
        return set()

    async def changes(self):
        try:
            while True:
                yield await self.frames.get()
        finally:
            self.unsubscribed = True

    async def read(self, did, iids, *, home_id=None):
        self.reads.append((home_id, did, tuple(iids)))
        if self.failure:
            raise self.failure
        return [{"iid": "prop.1.1", "value": False, "code": 0},
                {"iid": "prop.2.1", "value": 0, "code": 0},
                {"iid": "prop.3.1", "value": 90, "code": -1}]


@pytest.mark.asyncio
async def test_overlapping_refreshes_share_only_before_first_upstream_read():
    service = Household()
    home = MilocoHome(service)
    started, release = asyncio.Event(), asyncio.Event()
    first_read = service.read
    samples = []

    async def controlled(did, iids, *, home_id):
        samples.append(len(samples) + 1)
        value = samples[-1]
        started.set()
        await release.wait()
        rows = await first_read(did, iids, home_id=home_id)
        rows[1]["value"] = value
        return rows

    service.read = controlled
    waiting = [asyncio.create_task(home.snapshot()) for _ in range(3)]
    await started.wait()
    later = asyncio.create_task(home.snapshot())
    waiting[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting[0]
    release.set()
    first, same, second = await asyncio.gather(*waiting[1:], later)
    assert samples == [1, 2]
    assert first.version == same.version != second.version
    assert [first.observations[1].value, second.observations[1].value] == [1, 2]
    assert second.generated_at >= first.generated_at
    await home.close()


@pytest.mark.asyncio
async def test_native_snapshot_batches_each_online_device_and_preserves_property_evidence():
    service = Household()
    home = MilocoHome(service)
    first = await home.snapshot()
    assert service.reads == [(service.home_id, "one", ("prop.1.1", "prop.2.1", "prop.3.1"))]
    assert first.mode == "miloco" and home.health()["registry_available"]
    assert len(first.devices) == 2 and len(first.entities) == 8
    assert first.devices[0].function_ids == [entity.id for entity in first.entities[:4]]
    assert len({entity.id for entity in first.entities}) == 8
    assert first.observations[0].value is False
    assert first.observations[1].value == 0 and first.observations[1].unit == "lx"
    assert first.observations[2].value is None
    assert all(row.measured_at is None and row.freshness_basis == "unknown" for row in first.observations)
    assert all(row.quality == "unknown" for row in first.states[2:])
    assert first.events == [] and first.states[1].quality == "suspect"
    assert (await home.snapshot()).version == first.version
    service.scope = "b" * 64
    other = await home.snapshot()
    assert first.version != other.version
    assert set(d.id for d in first.devices).isdisjoint(d.id for d in other.devices)
    await home.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_room", [False, True])
async def test_event_provenance_tracks_actual_room_id_and_home_across_reassignment(tmp_path, has_room):
    from datetime import timedelta
    from homeplane.core import HomeCore
    from homeplane.event_evidence import EventEvidence
    from homeplane.query import HomeQueries
    from homeplane.store import TraceStore

    service = Household()
    if has_room:
        service.devices[0]["room_id"] = "example-room"
    adapter = MilocoHome(service)
    store = TraceStore(tmp_path / "events.sqlite")
    core = HomeCore(adapter, store)
    queries = HomeQueries(core)
    owner = EventEvidence(core, queries, None)
    try:
        await owner.context()
        adapter._event_sink = store.append_events
        adapter._receive(dict(kind="open", stream_id="synthetic", seq=1, scope=adapter.scope))
        now = datetime.now(UTC)
        adapter._receive(dict(kind="property", scope=adapter.scope, did="one", iid="prop.2.1",
                              source="iot_push", value=0, received_at_ms=int(now.timestamp()*1000),
                              stream_id="synthetic", seq=2))
        event = adapter._events[-1]
        assert adapter.owns_event(event)
        assert owner._provenance(event)["verified"]
        assert owner._provenance(event)["recording_verified"] is has_room
        service.devices[0]["room_id"] = "example-room-new-id-same-name"
        await owner.context()
        assert not adapter.owns_event(event) and not owner._provenance(event)["verified"]
        def new_report(seq, value):
            adapter._receive(dict(kind="property", scope=adapter.scope, did="one", iid="prop.2.1",
                                  source="iot_push", value=value, received_at_ms=int(now.timestamp()*1000),
                                  stream_id="synthetic", seq=seq))
            return adapter._events[-1]
        moved = new_report(3, 6)
        assert moved.kind == "source-report" and moved.payload["from"] is None
        service.spec["prop.2.1"]["type_name"] = "vendor-light-level"
        await owner.context()
        assert not adapter.owns_event(moved)
        assert new_report(4, 8).payload["from"] is None
        adapter._receive(dict(kind="gap", scope=adapter.scope, reason="sequence_gap"))
        start, end = now - timedelta(seconds=10), now + timedelta(seconds=10)
        assert [gap["code"] for gap in owner._coverage_gaps(start, end)] == ["sequence_gap"]
        service.scope = "b" * 64
        await owner.context()
        assert not owner._coverage_gaps(start, end)
    finally:
        queries.close()
        await adapter.close()
        store.close()


@pytest.mark.asyncio
async def test_temperature_identity_binds_home_and_device_and_rejects_duplicate_bindings():
    from homeplane.measurement_settings_contracts import contextual_device, identity_material

    service = Household()
    service.spec["prop.2.1"].update(type_name="temperature", unit="celsius", service_type_name="air-conditioner")
    service.spec["prop.2.2"] = dict(type_name="on", service_type_name="air-conditioner", format="bool",
                                    readable=True, writeable=True)
    adapter = MilocoHome(service)
    try:
        snapshot = await adapter.snapshot()
        device = snapshot.devices[0]
        sensor = next(e for e in snapshot.entities if e.id == device.id + ":prop.2.1")
        assert identity_material(sensor, snapshot) == ["miloco_device", service.home_id, "one"]
        assert contextual_device(sensor, snapshot)
        home = next(b for b in device.bindings if b.source == "miloco-home")
        home.external_id = "example-other-home"
        assert identity_material(sensor, snapshot) == ["miloco_device", "example-other-home", "one"]
        device.bindings.append(home)
        assert identity_material(sensor, snapshot) is None
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_unaddressable_child_does_not_hide_the_rest_of_the_home():
    service = Household()
    bridge_child = dict(service.devices[0], did="hub/child", addressable=False)
    service.devices.append(bridge_child)
    home = MilocoHome(service)
    result = await home.snapshot()
    assert len(result.devices) == 3 and [read[1] for read in service.reads] == ["one"]
    assert result.devices[0].limitations == ["miloco_device_route_unavailable"]
    await home.close()


@pytest.mark.asyncio
async def test_native_scope_loss_does_not_reuse_previous_authority_or_observations():
    service = Household()
    home = MilocoHome(service)
    await home.snapshot()
    service.failure = ValueError("miloco_unavailable")
    assert all(row.value is None for row in (await home.snapshot()).observations)
    service.failure = ValueError("miloco_authorization_required")
    with pytest.raises(ValueError, match="miloco_authorization_required"):
        await home.snapshot()
    assert home._last is None and home.scope is None and home.health()["transport"] == "offline"
    service.failure = None
    service.devices[0]["home_id"] = "other-home"
    with pytest.raises(ValueError, match="miloco_home_scope_unknown"):
        await home.snapshot()
    service.devices.clear()
    empty = await home.snapshot()
    assert empty.devices == [] and empty.observations == [] and empty.mode == "miloco"
    await home.close()
    with pytest.raises(ValueError, match="miloco_home_closed"):
        await home.snapshot()


@pytest.mark.asyncio
async def test_native_console_and_simulator_switch_use_only_the_selected_source(tmp_path, monkeypatch):
    monkeypatch.setenv("FRIDAY_EMBODIED_DATA", str(tmp_path / "embodied"))
    from homeplane.api import create_app
    service = Household()
    app = create_app(MilocoHome(service), db_path=tmp_path / "traces.sqlite", settings_path=tmp_path / "settings.json")
    origin = "http://127.0.0.1:8740"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        live = await client.get("/api/snapshot")
        assert live.status_code == 200 and live.json()["mode"] == "miloco"
        setup = (await client.get("/api/settings/setup")).json()
        assert setup["active_source"] == "miloco" and setup["home_readable"]
        assert (await client.get("/api/home/miloco/devices")).json()["scope"] == service.scope
        previous = len(service.reads)
        switch = await client.post("/api/source/simulator", headers={"Origin": origin})
        assert switch.status_code == 200 and switch.json()["mode"] == "simulator"
        assert (await client.get("/api/home/miloco/devices")).status_code == 409
        assert len(service.reads) == previous
    app.state.core.actions.close()
    app.state.core.store.close()


@pytest.mark.asyncio
async def test_desktop_reads_miloco_without_ha_configuration_or_an_actuator(tmp_path, monkeypatch):
    from homeplane.settings import SettingsService
    from test_miloco_devices import Upstream

    monkeypatch.setenv("FRIDAY_HOME", str(tmp_path))
    monkeypatch.setenv("FRIDAY_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setenv("FRIDAY_EMBODIED_DATA", str(tmp_path / "embodied"))
    path = Path(__file__).resolve().parents[1] / "native/FridayDesktop/backend/desktop_backend.py"
    spec = importlib.util.spec_from_file_location("miloco_test_desktop", path)
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    upstream = Upstream(tmp_path)
    settings = SettingsService(tmp_path / "settings.json", transport=upstream.settings.transport)
    settings.update({"miloco_url": upstream.settings.miloco_origin})
    monkeypatch.setattr(backend, "home_settings", lambda: settings)
    facts = backend.connection_configuration()
    assert facts["credentialAvailable"] and facts["configurationAvailable"]
    assert "synthetic-private" not in json.dumps(facts)
    _, adapter, result = await backend.real_adapter()
    assert result.mode == "miloco" and len(result.devices) == 1
    assert upstream.controls == []
    await adapter.close()
    upstream.rejected = True
    with pytest.raises(backend.RealHomeFailure, match="miloco_authorization_required"):
        await backend.real_adapter()
    assert upstream.controls == []


@pytest.mark.asyncio
async def test_push_only_property_has_provenance_and_no_replayed_trigger():
    service = Household()
    service.spec["prop.5.1"] = {"type_name": "presence", "notify": True}
    home = MilocoHome(service)
    await home.snapshot()
    received = []
    pending = asyncio.Event()

    def collect(events):
        received.extend(events)
        pending.set()

    await home.subscribe(event_sink=collect)
    stamp = int(datetime.now(UTC).timestamp() * 1000)
    def frame(kind, seq, **data):
        return {"kind": kind, "stream_id": "test-stream", "seq": seq, "scope": service.scope, **data}

    def push(seq, value):
        return frame("property", seq, did="one", iid="prop.5.1", value=value, received_at_ms=stamp, source="iot_push")

    try:
        await service.frames.put(frame("open", 1))
        await service.frames.put(push(2, False))
        await asyncio.wait_for(pending.wait(), 1)
        pending.clear()
        await service.frames.put(push(3, True))
        await asyncio.wait_for(pending.wait(), 1)
        assert [event.kind for event in received] == ["source-report", "state-transition"]
        assert received[1].source_context and received[1].payload["trigger_eligible"]
        result = await home.snapshot()
        observed = next(o for o in result.observations if o.capability == "presence" and o.value is not None)
        assert observed.value is True and observed.measured_at is None
        assert observed.source_reported_at.timestamp() == stamp / 1000
        assert observed.freshness_basis == "upstream_report"
        pending.clear()
        await service.frames.put(push(3, False))
        await service.frames.put(frame("gap", 4))
        await service.frames.put(push(5, False))
        await service.frames.put(frame("open", 10))
        await service.frames.put(push(11, False))
        await asyncio.wait_for(pending.wait(), 1)
        assert [e.kind for e in received[-2:]] == ["observation-gap", "source-report"]
        assert received[-1].payload["from"] is None
        pending.clear()
        await service.frames.put({**push(12, False), "report_kind": "report"})
        await asyncio.wait_for(pending.wait(), 1)
        assert received[-1].kind == "source-report" and not received[-1].payload["trigger_eligible"]
    finally:
        await home.close()
    assert service.unsubscribed


@pytest.mark.asyncio
async def test_cancel_confirmed_same_catalog_read_does_not_disconnect_live_events():
    service = Household()
    home = MilocoHome(service)
    await home.snapshot()
    home._receive({"kind": "open", "scope": service.scope, "stream_id": "stream", "seq": 1})
    started = asyncio.Event()

    async def stall(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    service.read = stall
    pending = asyncio.create_task(home.snapshot())
    await asyncio.wait_for(started.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert home.health()["transport"] == "online" and home.health()["continuous_subscription"]
    await home.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["end", "os", "consumer"])
async def test_unexpected_stream_exit_recovers_without_replaying_old_state(failure):
    service = Household()
    home = MilocoHome(service)
    await home.snapshot()
    received, starts = [], []
    gap, restored, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def collect(events):
        received.extend(events)
        if events[0].kind == "observation-gap":
            gap.set()
        elif len(starts) > 1:
            restored.set()

    async def changes():
        starts.append(asyncio.get_running_loop().time())
        stream = "initial" if len(starts) == 1 else "restored"
        params = dict(scope=service.scope, stream_id=stream)
        yield dict(kind="open", seq=1, **params)
        yield dict(kind="property", seq=2, did="one", iid="prop.2.1", value=len(starts),
                   received_at_ms=int(datetime.now(UTC).timestamp()*1000), source="iot_push", **params)
        if stream == "initial":
            if failure == "os":
                raise OSError("synthetic-private")
            if failure == "consumer":
                yield None
            return
        await stop.wait()

    service.changes = changes
    try:
        await home.subscribe(event_sink=collect)
        await asyncio.wait_for(gap.wait(), 1)
        assert not home.health()["continuous_subscription"]
        assert home.health()["observation_gap"] and "synthetic-private" not in str(home.health())
        await home.subscribe(event_sink=collect)
        await asyncio.wait_for(restored.wait(), 2)
        assert home.connection_id == "restored" and not home.health()["observation_gap"]
        assert len(starts) == 2 and starts[1] - starts[0] >= .4
        assert [e.kind for e in received] == ["source-report", "observation-gap", "source-report"]
        assert not any(e.payload.get("trigger_eligible") for e in received)
    finally:
        await home.close()
    assert home._task.done() and not home.connection_id
