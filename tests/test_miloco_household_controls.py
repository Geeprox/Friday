"""以官方接口形状的内存中枢，经家庭、命令和语义动作入口核对实际派发。"""

import asyncio
import json
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_miloco_devices import Upstream

from homeplane.action_contracts import DevicePlanRequest
from homeplane.core_rule_contracts import CoreRuleApproval, CoreRuleProposal
from homeplane.api import create_app
from homeplane.automation_actions import AutomationActions, RecordEdit
from homeplane.embodied.household import DeviceCommands, basic_command
from homeplane.miloco_home import MilocoHome
from homeplane.rule_contracts import RuleIR


def prop(name, fmt, *, write=True, read=True, unit=None, scale=None, choices=None):
    spec = {"type_name": name, "format": fmt, "readable": read, "writeable": write}
    if unit:
        spec["unit"] = unit
    if scale:
        spec["value_range"] = scale
    if choices:
        spec["value_list"] = [{"name": label, "value": value} for label, value in choices.items()]
    return spec


class House(Upstream):
    def __init__(self, directory, service_name, fields):
        super().__init__(directory)
        self.spec = {
            f"prop.7.{i}": {**field, "service_type_name": service_name}
            for i, (field, _) in enumerate(fields, 1)
        }
        self.readings = [
            {"iid": f"prop.7.{i}", "value": value, "code": 0} for i, (_, value) in enumerate(fields, 1)
        ]
        self.home_adapter = MilocoHome(self.devices)
        self.app = create_app(
            self.home_adapter, db_path=directory / "traces.sqlite", settings_path=directory / "settings.json"
        )
        self.core = self.app.state.core

    async def serve(self, req):
        reply = await super().serve(req)
        if req.method == "POST":
            for item in json.loads(req.content).get("properties", []):
                row = next(r for r in self.readings if r["iid"] == item["iid"])
                row["value"] = item["value"]
        return reply

    async def grant_all(self):
        catalog = await self.devices.catalog()
        for iid, spec in self.spec.items():
            if spec["writeable"]:
                await self.grant(catalog, iid)

    async def plan(self, operation, desired):
        snapshot = await self.core.snapshot()
        entity = next(e for e in snapshot.entities if any(b.source == "miloco-service" for b in e.bindings))
        request = DevicePlanRequest(
            target=entity.id,
            operation=operation,
            desired=desired,
            expected_state_version=entity.state_version,
            idempotency_key=str(uuid4()),
            expires_at=datetime.now(UTC) + timedelta(seconds=20),
        )
        return await self.core.actions.plan(request)

    def close(self):
        self.core.actions.close()
        self.core.store.close()


@pytest.mark.asyncio
async def test_miloco_core_rule_needs_a_live_granted_source_and_never_replays(tmp_path):
    house = House(tmp_path, "light", [(prop("on", "bool"), False), (prop("brightness", "uint8",
                  unit="percentage", scale=[1, 100, 1]), 30), (prop("contact-state", "bool", write=False), False)])
    for spec in house.spec.values():
        spec["notify"] = True
    adapter = house.home_adapter
    manager, runtime = house.app.state.core_rules, house.app.state.core_rule_runtime
    runtime.start = lambda: None
    def push(seq, iid, value):
        house.readings[int(iid.split(".")[-1]) - 1]["value"] = value
        adapter._receive(dict(kind="property", seq=seq, stream_id="mock-stream", scope=adapter.scope,
                              did=house.did, iid=iid, value=value, source="iot_push",
                              received_at_ms=int(datetime.now(UTC).timestamp()*1000)))
        return adapter._events[-1]
    try:
        await house.grant_all()
        ready = await house.app.state.home_flow.bootstrap()
        assert ready.code == 'flow_ready'
        snapshot = await house.core.snapshot()
        assert not manager.available()
        [light] = snapshot.action_targets
        source = next(e.id for e in snapshot.entities if e.id.endswith(":prop.7.3"))
        scope = SimpleNamespace(all_home=True, rooms=[], entities=[])
        read = await house.app.state.home_flow._read_current(
            light, adapter.household_controls[light].entity.state_version, SimpleNamespace(read_scope=lambda: scope))
        assert read["reported"]["power"] == "off" and type(read["reported"]["brightness"]) is int
        assert read["physically_confirmed"] is False and not house.controls
        adapter._event_sink = house.core.store.append_events
        adapter._receive(dict(kind="open", stream_id="mock-stream", seq=1, scope=adapter.scope))
        push(2, "prop.7.1", False)
        baseline = push(3, "prop.7.3", False)
        assert manager.available() and baseline.kind == "source-report"
        rule = RuleIR(id="mock-rule", revision=1, intent="模拟触点控制模拟灯", simulated=False,
                      trigger=dict(type="state_transition", entity=source, capability="contact-state",
                                   from_value=False, to_value=True),
                      actions=[dict(id="mock-light",type="device.set", target=light,
                                    operation="light.set", desired={"power":"on"})],
                      execution=dict(preferred_backend="home_core", max_event_age_ms=10000))
        plan = await manager.plan(CoreRuleProposal(rule=rule, expected_context=manager.context()["fingerprint"],
                                  idempotency_key="mock-miloco-rule", expires_at=datetime.now(UTC)+timedelta(seconds=45)))
        trial = await manager.trial(plan.id)
        assert trial.status == "awaiting_approval", trial.trial
        applied = await manager.apply(CoreRuleApproval(plan_id=plan.id, approval_digest=trial.approval_digest))
        record = applied.new
        actions = AutomationActions(manager, runtime, asyncio.Lock())
        for enabled in (False, True):
            record = await actions.set_enabled(record.id, RecordEdit(
                expected_context=manager.context()["fingerprint"], expected_fingerprint=record.fingerprint,
                enabled=enabled))
        assert record.enabled and not house.controls
        await house.app.state.home_experience.household_mode.select("awake")
        assert not (await runtime.ingest(adapter, baseline))["accepted"]
        # 上游记录以毫秒传输，模式边界后再提供新回报。
        await asyncio.sleep(.003)
        event = push(4, "prop.7.3", True)
        await runtime.ingest(adapter, event)
        assert len(house.controls) == 1, [(r["status"], r["code"]) for r in runtime.status()["runs"]]
        assert runtime.status()["runs"][0]["status"] == "completed"
        await runtime.ingest(adapter, event)
        assert len(house.controls) == 1
        adapter._receive(dict(kind="gap",scope=adapter.scope,reason="sequence_gap"))
        assert not manager.available() and not (await runtime.ingest(adapter, event))["accepted"]
        await house.grant(await house.devices.catalog(), "prop.7.1", False)
        await house.grant(await house.devices.catalog(), "prop.7.2", False)
        assert not house.core.actions.authority_revision()
    finally:
        await runtime.close()
        await adapter.close()
        house.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_game_lights_recover_rounded_miloco_brightness_and_respect_manual_change(tmp_path, manual):
    from homeplane.werewolf_effects import SceneLights

    house = House(tmp_path, "light", [(prop("on", "bool"), False),
                  (prop("brightness", "uint8", unit="percentage", scale=[1, 100, 1]), 12)])
    journal = tmp_path / "scene.json"
    try:
        await house.grant_all()
        lamps = SceneLights(house.core, asyncio.Lock(), journal)
        [choice] = await lamps.choices()
        target = choice["id"]
        await lamps.select("synthetic-night", [target])
        await lamps.scene(True, 1, lambda: True)
        assert lamps.receipts[-1]["status"] == "reported_match"
        assert house.readings[0]["value"] is True and house.readings[1]["value"] == 19
        assert lamps.records[target]["expected"] == {"power": "on", "brightness": 47}
        if manual:
            house.readings[1]["value"] = 96
        restarted = SceneLights(house.core, asyncio.Lock(), journal)
        assert restarted.recovery
        status = await restarted.restore()
        assert status["selected"] == 0 and not journal.exists()
        assert status["receipts"][-1]["status"] == ("left_unchanged" if manual else "reported_match")
        assert len(house.controls) == (1 if manual else 2)
        assert house.readings[0]["value"] is manual
    finally:
        await house.home_adapter.close()
        house.close()


@pytest.mark.asyncio
async def test_console_and_voice_share_exact_light_authority_and_durable_journal(tmp_path):
    house = House(
        tmp_path,
        "light",
        [
            (prop("on", "bool"), False),
            (prop("brightness", "uint8", unit="percentage", scale=[1, 100, 1]), 12),
        ],
    )
    try:
        denied = await house.plan("light.set", {"power": "on"})
        assert denied.status == "rejected" and not denied.real_write_attempted and not house.controls
        await house.grant_all()
        commands = DeviceCommands(house.core, asyncio.Lock())
        [item] = await commands.inventory()
        assert item["kind"] == "light" and item["capability_specs"]["light.set"]["maximum"] == 255
        assert item["current"] == "off"
        snapshot = await house.core.snapshot()
        assert all(s.quality != "healthy" and s.valid_until is None for s in snapshot.states)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=house.app),
            base_url="http://127.0.0.1:8740",
            headers={"Origin": "http://127.0.0.1:8740"},
        ) as client:
            overview = (await client.get("/api/home/overview")).json()
            [control] = overview["devices"][0]["controls"]
            assert control["id"] == item["id"] and control["value"] == "off" and control["available"]
            command = {
                "target": item["id"],
                "operation": "light.set",
                "desired": {"power": "on", "brightness": 128},
                "expected_state_version": control["state_version"],
                "event_id": "synthetic-console-event",
            }
            first = await client.post("/api/home/control", json=command)
            assert first.status_code == 200, first.text
            trace = first.json()
            assert trace["route"] == "miloco-scoped-device" and trace["status"] == "reported_match"
            assert trace["physically_confirmed"] is False and trace["reported"]["power"] == "on"
            assert (await client.post("/api/home/control", json=command)).json()["action_id"] == trace[
                "action_id"
            ]
        assert [[(p["iid"], p["value"]) for p in c["properties"]] for c in house.controls] == [
            [("prop.7.1", True), ("prop.7.2", 51)]
        ]
        command = await commands.command(
            "样例传感器", "off", "synthetic-voice", target=item["id"], dispatch_guard=lambda: True
        )
        assert (
            command["acknowledged"]
            and command["status"] == "reported_match"
            and not command["physical_confirmation"]
        )
        await commands.command("样例传感器", "off", "synthetic-voice", target=item["id"])
        assert len(house.controls) == 2
    finally:
        house.close()


@pytest.mark.parametrize(
    ("service", "fields", "operation", "desired", "expected"),
    [
        ("outlet", [(prop("on", "bool"), False)], "switch.set", {"power": "on"}, True),
        (
            "fan",
            [(prop("speed-level", "uint8", unit="percentage", scale=[0, 100, 5]), 30)],
            "fan.percentage",
            {"percentage": 45},
            45,
        ),
        (
            "air-conditioner",
            [(prop("mode", "uint8", choices={"cool": 7, "heat": 4}), 4)],
            "climate.mode",
            {"hvac_mode": "cool"},
            7,
        ),
        (
            "thermostat",
            [(prop("target-temperature", "float", unit="celsius", scale=[16, 30, 0.5]), 23)],
            "climate.temperature",
            {"temperature": 24.5},
            24.5,
        ),
        (
            "dehumidifier",
            [(prop("target-humidity", "uint8", unit="percentage", scale=[35, 75, 5]), 50)],
            "humidifier.humidity",
            {"humidity": 55},
            55,
        ),
        (
            "water-heater",
            [(prop("mode", "uint8", choices={"low": 9, "high": 2}), 9)],
            "water_heater.mode",
            {"operation_mode": "高档"},
            2,
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_published_operation_uses_the_spec_wire_value(
    tmp_path, service, fields, operation, desired, expected
):
    house = House(tmp_path, service, fields)
    try:
        await house.grant_all()
        trace = await house.plan(operation, desired)
        assert trace.status == "planned", trace.code
        done = await house.core.actions.execute(trace.action_id)
        assert done.status == "reported_match" and done.physically_confirmed is False
        assert house.controls[0]["properties"] == [{"iid": "prop.7.1", "value": expected}]
    finally:
        house.close()


@pytest.mark.asyncio
async def test_final_guard_revocation_and_ambiguous_spec_never_dispatch(tmp_path):
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    try:
        await house.grant_all()
        plan = await house.plan("light.set", {"power": "on"})
        current = [True, False]
        result = await house.core.actions.execute(plan.action_id, dispatch_guard=lambda: current.pop(0))
        assert result.status == "rejected" and not result.real_write_attempted and not house.controls
        plan = await house.plan("light.set", {"power": "on"})
        before = house.core.actions.authority_revision()
        catalog = await house.devices.catalog()
        await house.grant(catalog, "prop.7.1", False)
        await house.grant(catalog, "prop.7.1", True)
        assert house.core.actions.authority_revision() != before
        result = await house.core.actions.execute(plan.action_id)
        assert result.code == "authority_changed" and not result.real_write_attempted and not house.controls
        house.spec["prop.7.2"] = dict(house.spec["prop.7.1"])
        snapshot = await house.core.snapshot()
        assert len(snapshot.entities) == 2 and not snapshot.action_targets
    finally:
        house.close()


@pytest.mark.asyncio
async def test_cover_target_echo_alone_is_acknowledged_not_arrival(tmp_path):
    house = House(
        tmp_path, "curtain", [(prop("target-position", "uint8", unit="percentage", scale=[0, 100, 1]), 0)]
    )
    try:
        await house.grant_all()
        plan = await house.plan("cover.position", {"position": 75})
        done = await house.core.actions.execute(plan.action_id)
        assert done.status == "accepted" and done.reported is None and not done.physically_confirmed
        house.spec["prop.7.2"] = {
            **prop("current-position", "uint8", unit="percentage", scale=[0, 100, 1], write=False),
            "service_type_name": "curtain",
        }
        house.readings.append({"iid": "prop.7.2", "code": 0, "value": 50})
        plan = await house.plan("cover.position", {"position": 50})
        done = await house.core.actions.execute(plan.action_id)
        assert (
            done.status == "reported_match"
            and done.reported["current-position"] == 50
            and not done.physically_confirmed
        )
    finally:
        house.close()


@pytest.mark.asyncio
async def test_calibrated_slats_keep_target_separate_from_travel_and_scope(tmp_path, monkeypatch):
    from homeplane.embodied import miot_spec, paths
    from tests.test_publication import config, spec_for

    pct = dict(unit="percentage", scale=[0, 100, 1])
    house = House(tmp_path, "curtain", [
        (prop("current-position", "uint8", write=False, **pct), 100),
        (prop("target-position", "uint8", **pct), 80),
        (prop("fault", "uint8", write=False, choices={"no_fault": 0, "overload": 1}), 0),
        (prop("motor-control", "uint8", choices={"open": 8, "close": 3, "stop": 5}), 8),
    ])
    old = config(spec_for(7))
    binding = old["miot_covers"]["imported"]
    binding.update(did=house.did, model=house.model, position_semantics="slat_angle", feedback_quality="unreliable")
    monkeypatch.setattr(miot_spec, "configuration", lambda: old)
    monkeypatch.setattr(paths, "PRIVATE", tmp_path)
    membership = tmp_path / "home-room-membership.json"

    def save_home(home):
        membership.write_text(json.dumps({"floor_id": "floor", "home_id": home,
            "device_rooms": {"xiaomi-identity:cn_" + house.did: "room"}}))

    try:
        await house.grant_all()
        save_home(house.home)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=house.app),
                                     base_url="http://127.0.0.1:8740") as client:
            [card] = (await client.get("/api/home/overview")).json()["devices"]
        [item] = card["controls"]
        attrs = item["attributes"]
        assert item["value"] is None and attrs.get("current_position") is None
        assert (attrs["position_semantics"], attrs["feedback_quality"], attrs["requested_position"]) == (
            "slat_angle", "unreliable", 80)
        plan = await house.plan("cover.position", {"position": 100})
        result = await house.core.actions.execute(plan.action_id)
        assert result.status == "accepted" and result.reported is None and not result.physically_confirmed
        assert len(house.controls) == 1
        save_home("other-home")
        await house.core.snapshot()
        [cover] = house.home_adapter.household_controls.values()
        assert cover.current() == "open" and cover.cover_status() == {"status": "ready", "position": 100}
        save_home(house.home)
        binding["model"] = "different.model"
        await house.core.snapshot()
        assert next(iter(house.home_adapter.household_controls.values())).current() == "open"
        binding.update(model=house.model, miloco_scope="different-account")
        await house.core.snapshot()
        assert next(iter(house.home_adapter.household_controls.values())).current() == "open"
        house.readings[2]["value"] = 1
        await house.core.snapshot()
        assert next(iter(house.home_adapter.household_controls.values())).cover_status() == {
            "status": "fault", "position": None}
    finally:
        await house.home_adapter.close()
        house.close()


@pytest.mark.asyncio
async def test_game_reads_only_the_unique_cover_in_the_registered_camera_room(tmp_path, monkeypatch):
    from homeplane.embodied import paths

    pct = dict(unit="percentage", scale=[0, 100, 1])
    house = House(tmp_path, "curtain", [(prop("target-position", "uint8", **pct), 88),
                  (prop("current-position", "uint8", write=False, **pct), 24)])
    placements = {"room-camera": ("synthetic-room", "camera")}
    mock_camera = {"id": "cam_1111111111", "device": {"did": "room-camera"}}
    monkeypatch.setattr(paths, "camera", lambda _: mock_camera.copy())

    async def serve(req):
        result = await house.serve(req)
        route = req.url.path.rsplit("/", 1)[-1]
        if route not in {"home", "device_list"}:
            return result
        body = result.json()
        rows = body["data"]["devices"] if route == "home" else body["data"]
        for did, (room_id, kind) in placements.items():
            entry = {**rows[0], "did": did, "room_id": room_id, "category": kind}
            if route == "home" and kind == "camera":
                entry["spec"] = {}
            rows.append(entry)
        return httpx.Response(200, json=body)

    house.settings.transport = httpx.MockTransport(serve)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=house.app),
                                     base_url="http://127.0.0.1:8740") as client:
            url = "/api/embodied/cameras/cam_1111111111/cover-status"
            assert (await client.get(url)).json() == {"status": "ready", "position": 24}
            assert [p for p in house.requests if p.endswith("/status")] == [f"devices/{house.did}/status"]
            house.requests.clear()
            placements["other-cover"] = ("synthetic-room", "curtain")
            assert (await client.get(url)).json() == {"status": "unavailable", "position": None}
            placements.pop("other-cover")
            placements["room-camera"] = ("another-room-with-same-name", "camera")
            assert (await client.get(url)).json() == {"status": "unavailable", "position": None}
            assert not any(p.endswith("/status") for p in house.requests)
            assert not house.controls
    finally:
        await house.home_adapter.close()
        house.close()


@pytest.mark.asyncio
async def test_local_event_subscription_preserves_existing_device_write_spec(tmp_path):
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    try:
        await house.grant_all()
        first = await house.core.snapshot()
        [target] = house.home_adapter.household_controls.values()
        plan = await house.plan("light.set", {"power": "on"})
        adapter = house.home_adapter
        common = {"scope": adapter.scope, "stream_id": "synthetic-local-event-session"}
        adapter._receive({**common, "seq": 1, "kind": "open"})
        adapter._receive({**common, "seq": 2, "kind": "event_catalog", "did": house.did, "model": house.model,
            "room_id": "synthetic-room", "urn": "urn:fixture", "events": [{"iid": "event.7.4",
            "type": "urn:synthetic:press", "name": "press", "arguments": []}]})
        after = await house.core.snapshot()
        assert any(e.id.endswith(":event.7.4") for e in after.entities)
        assert after.version != first.version
        assert adapter.household_controls[target.id].device_spec == target.device_spec
        result = await house.core.actions.execute(plan.action_id)
        assert result.status == "reported_match" and len(house.controls) == 1
        previous_model = house.model
        house.model = "synthetic.replacement"
        replaced = await house.core.snapshot()
        assert not any(e.id.endswith(":event.7.4") for e in replaced.entities)
        adapter._receive({**common, "seq": 3, "kind": "event_catalog", "did": house.did, "model": previous_model,
            "room_id": "synthetic-room", "urn": "urn:fixture", "events": [{"iid": "event.7.4",
            "type": "urn:synthetic:press", "name": "press", "arguments": []}]})
        assert not any(e.endswith(":event.7.4") for e in adapter._functions)
    finally:
        await house.home_adapter.close()
        house.close()


@pytest.mark.asyncio
async def test_global_pause_blocks_both_apis_and_resume_cannot_revive_an_old_plan(tmp_path):
    house = House(tmp_path, "outlet", [(prop("on", "bool"), False)])
    try:
        await house.grant_all()
        plan = await house.plan("switch.set", {"power": "on"})
        before = house.core.actions.authority_revision()
        catalog = await house.devices.catalog()
        house.core.actions.pause()
        paused = house.core.actions.policy_report()
        assert paused["configured"] and not paused["enabled"] and paused["revision"] != before
        assert house.core.actions.authority_revision() is None
        assert not (await house.core.snapshot()).action_targets
        with pytest.raises(ValueError, match="authority_required"):
            await house.run(catalog, values={"prop.7.1": True})
        with pytest.raises(ValueError, match="source_conflict"):
            house.core.actions.resume(before)
        house.core.actions.resume(paused["revision"])
        assert house.core.actions.policy_report()["enabled"]
        assert (await house.core.actions.execute(plan.action_id)).status != "reported_match"
        assert not house.controls
    finally:
        house.close()


def test_spoken_fan_switch_and_compound_requests():
    for query in ("风扇", "开关", "除湿机", "热水器"):
        assert basic_command("打开客厅" + query, attending=True)["device"] == "客厅" + query
    assert basic_command("打开风扇和客厅灯", attending=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected", [(0, "already_at_target"), (1, "cover_fault")])
async def test_cover_preflight_finishes_the_original_plan_without_sending(tmp_path, fault, expected):
    pct = dict(unit="percentage", scale=[0, 100, 1])
    house = House(tmp_path, "curtain", [
        (prop("target-position", "uint8", **pct), 100),
        (prop("current-position", "uint8", write=False, **pct), 100),
        (prop("fault", "uint8", write=False, choices={"no-faults": 0, "blocked": 1}), fault),
    ])
    try:
        await house.grant_all()
        trace = await house.plan("cover.position", {"position": 100})
        result = await house.core.actions.execute(trace.action_id)
        assert (result.code, result.status) == (expected, "rejected" if fault else "reported_match")
        assert not result.real_write_attempted and not house.controls and not result.physically_confirmed
        assert await house.core.actions.execute(trace.action_id) == result
    finally:
        house.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,diagnostic", [(0, None), (1, "fault"), (19, "unknown")])
async def test_status_code_does_not_promote_unverified_curtain_readings(tmp_path, fault, diagnostic):
    pct = dict(unit="percentage", scale=[0, 100, 1])
    house = House(tmp_path, "curtain", [
        (prop("target-position", "uint8", **pct), 80),
        (prop("current-position", "uint8", write=False, **pct), 0),
        (prop("fault", "uint8", write=False, choices={"No Faults": 0, "blocked": 1}), fault),
    ])
    try:
        await house.grant_all()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=house.app),
                                     base_url="http://127.0.0.1:8740") as client:
            [card] = (await client.get("/api/home/overview")).json()["devices"]
        [control] = card["controls"]
        attrs = control["attributes"]
        assert attrs.get("cover_diagnostic") == diagnostic
        if diagnostic:
            assert attrs["reported_position"] == 0
            assert attrs["cover_status_code"] == fault
            assert control["value"] is None and "current_position" not in attrs
            target = house.home_adapter.household_controls[control["id"]]
            assert target.cover_status()["position"] is None
            assert "reported_position" not in target.attributes()
        else:
            assert attrs["current_position"] == 0 and control["value"] == "closed"
            assert "reported_position" not in attrs
        assert not house.controls
    finally:
        house.close()


@pytest.mark.asyncio
async def test_duplicate_console_request_never_finishes_an_interrupted_plan(tmp_path, monkeypatch):
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    try:
        await house.grant_all()
        planned = await house.plan("light.set", {"power": "on"})
        assert planned.status == "planned"
        before = house.app.state.core_rule_runtime.manual_until
        request = planned.request
        body = dict(target=request.target, operation=request.operation, desired=request.desired,
                    expected_state_version=request.expected_state_version, event_id=request.idempotency_key)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=house.app),
                                     base_url="http://127.0.0.1:8740",
                                     headers={"Origin": "http://127.0.0.1:8740"}) as client:
            for _ in range(2):
                response = await client.post("/api/home/control", json=body)
                assert response.status_code == 409 and not house.controls
            assert house.app.state.core_rule_runtime.manual_until == before
            body["event_id"] = str(uuid4())
            response = await client.post("/api/home/control", json=body)
            assert response.json()["status"] == "reported_match" and len(house.controls) == 1
            held = house.app.state.core_rule_runtime.manual_until
            same = await client.post("/api/home/control", json=body)
            assert same.json()["action_id"] == response.json()["action_id"] and len(house.controls) == 1
            assert house.app.state.core_rule_runtime.manual_until == held

            # 请求进队后时间前移，等待结束不能重新赋予 15 秒有效期。
            arrived = datetime.now(UTC)
            instants = iter((arrived, arrived + timedelta(seconds=16)))
            with monkeypatch.context() as clock:
                clock.setattr("homeplane.home_experience.datetime",
                              SimpleNamespace(now=lambda tz: next(instants, arrived + timedelta(seconds=16))))
                late = await client.post("/api/home/control", json={**body, "event_id": str(uuid4())})
            assert late.status_code == 409 and len(house.controls) == 1
            assert house.app.state.core_rule_runtime.manual_until == held
    finally:
        await house.home_adapter.close()
        house.close()
