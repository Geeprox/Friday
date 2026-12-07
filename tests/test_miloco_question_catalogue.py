"""通过正式会话与问答入口验证目录能力、授权和唯一一次设备采样。"""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from homeplane.home_questions import catalogue
from homeplane.measurement_settings_contracts import EditMeasurement, EditMeasurementGroup
from homeplane.miloco_home import _identity
from tests.test_homeplane_home_flow import bootstrap, domain, request, turn
from tests.test_homeplane_home_questions import QuestionRuntime
from tests.test_homeplane_measurement_settings import FIELDS
from tests.test_miloco_query_selection import house


@pytest.mark.asyncio
async def test_live_turn_catalogue_matches_full_snapshot_then_only_selected_room_reaches_sdk(house):
    core, flow = house.app.state.core, house.app.state.home_flow
    ready = await bootstrap(house.client)
    session = flow.sessions[ready["session_id"]]
    session.scope = replace(session.scope, all_home=False, rooms=frozenset({"east"}), entities=frozenset())
    expected = catalogue(await core.snapshot(), session.scope)
    house.sdk.clear()
    entities, registered, _ = await core.question_catalogue(session.scope)
    assert registered == expected[1] and {e.id for e in entities} == {e.id for e in expected[0]}
    assert "presence" in registered["capabilities"] and "light.state" in registered["capabilities"]
    assert not house.sdk
    clarify = await turn(house.client, request(session.id, operation="question:room", text="温度多少"))
    assert clarify["phase"] == "clarify" and not house.sdk
    actual = await turn(house.client, request(session.id, operation="question:local", text="east温度多少"))
    assert actual["phase"] == "result" and domain(actual)["interpretation"]["provider"] == "local_rules"
    assert {item["room"] for item in domain(actual)["query"]["items"]} == {"east"}
    assert sorted(house.sdk) == [("second", ("prop.7.1",)), ("sensor", ("prop.7.1",))]
    house.sdk.clear()
    runtime = QuestionRuntime(dict(kind="state", rooms=["east"], capabilities=["presence"]))
    flow.questions.runtime = runtime
    interpreted = await turn(house.client, request(session.id, operation="question:model", text="east的设备状态能查一下吗？"))
    report = domain(interpreted)
    assert interpreted["phase"] == "result" and report["interpretation"]["provider"] == "arl_application_scenario"
    assert not house.sdk
    prompt = json.loads(runtime.calls[0][1].split("\n", 1)[1])
    assert prompt["catalogue"] == registered and prompt["catalogue"]["rooms"] == ["east"]
    item = report["query"]["items"][0]
    assert item["entity_id"] == _identity(house.adapter.scope, "light") + ":prop.9.1"
    assert item["value"] is None and item["source_times"][0]["source_reported_at"] is None
    src = house.adapter
    frame = dict(scope=src.scope, stream_id="synthetic")
    src._receive(dict(frame, kind="open", seq=1))
    now = int(datetime.now(UTC).timestamp() * 1000)
    src._receive(dict(frame, kind="property", seq=2, did="light", iid="prop.9.1",
                      source="iot_push", value=False, received_at_ms=now))
    pushed_full = await core.snapshot()
    house.sdk.clear()
    _, after_push, _ = await core.question_catalogue(session.scope)
    assert after_push == catalogue(pushed_full, session.scope)[1] == registered and not house.sdk
    refresh = await turn(house.client, request(session.id, operation="question:model",
        expected_context=interpreted["context_token"], candidate_id=report["refresh_ref"]))
    again = domain(refresh)["query"]["items"][0]
    assert again["value"] is None and again["source_times"][0]["measured_at"] is None
    assert datetime.fromisoformat(again["source_times"][0]["source_reported_at"]).timestamp() == now / 1000
    assert not house.sdk


@pytest.mark.asyncio
async def test_catalogue_retains_only_the_current_scopes_measurement_names_after_binding_changes(house):
    core, adapter = house.app.state.core, house.adapter
    ready = await bootstrap(house.client)
    scope = house.app.state.home_flow.sessions[ready["session_id"]].scope
    full = await core.snapshot()
    settings = core.measurements
    source = next(s for s in settings.view(adapter, full).sources if s.physical_source_id == _identity(adapter.scope, "sensor"))
    view = settings.view(adapter, full)
    settings.change(adapter, full, EditMeasurement(realm=view.realm, expected_revision=view.revision,
        source_key=source.source_key, binding_fingerprint=source.binding_fingerprint,
        fields={**FIELDS, "representativeness": "room_reference"}), "edit")
    view = settings.view(adapter, full)
    settings.enrollment.edit_group(adapter, full, EditMeasurementGroup(realm=view.realm, expected_revision=view.revision,
        name="SIMULATED group", primary_key=source.source_key, members=[source.model_dump(include={
            "source_key", "binding_fingerprint", "identity_fingerprint"})]))
    for renamed in (False, True):
        if renamed:
            house.row("sensor")["spec"]["prop.7.1"].update(type_name="sample-only")
        full = await core.snapshot()
        assert full.derived_entities
        local = replace(scope, all_home=False, rooms=frozenset(), entities=frozenset({source.entity_id}))
        for granted in (local, replace(local, entities=frozenset({full.derived_entities[0].id})), scope):
            house.sdk.clear()
            frozen = settings.engine.source_states.copy()
            entities, labels, _ = await core.question_catalogue(granted)
            expected, wanted = catalogue(full, granted)
            assert labels == wanted and [e.id for e in entities] == [e.id for e in expected]
            assert all(settings.engine.source_states[key] is item for key, item in frozen.items()) and not house.sdk
            if granted is local:
                assert "temperature" in labels["capabilities"]
    house.row("sensor")["spec"]["prop.7.1"]["type_name"] = "temperature"
    config = settings._config(adapter.scope).model_dump(mode="json")
    config["sources"][0]["profile"]["capability"] = "unregistered-reading"
    with settings.db:
        settings.db.execute("UPDATE measurement_settings SET body=? WHERE realm=?", (json.dumps(config), adapter.scope))
    expected = catalogue(await core.snapshot(), scope)[1]
    house.sdk.clear()
    _, labels, _ = await core.question_catalogue(scope)
    assert labels == expected and "unregistered-reading" not in labels["capabilities"] and not house.sdk


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["before_catalogue", "during_interpretation", "room_move", "revoked",
                                    "local_permission", "invalid_spec"])
async def test_new_home_or_denied_directory_never_samples_devices_for_old_question(house, change, monkeypatch):
    ready = await bootstrap(house.client)
    flow = house.app.state.home_flow

    class ChangingHome(QuestionRuntime):
        async def complete_scenario(self, *args, **kwargs):
            result = await super().complete_scenario(*args, **kwargs)
            if change == "during_interpretation":
                house.home = "SIMULATED-new-home"
            if change == "room_move":
                house.row("light").update(room="west", room_id="west")
            return result

    runtime = ChangingHome(dict(kind="state", rooms=["east"], capabilities=["light.state"], device_kind="light"))
    flow.questions.runtime = runtime
    house.sdk.clear()
    if change == "before_catalogue":
        house.home = "SIMULATED-new-home"
    if change == "revoked":
        house.rejected = True
    if change == "invalid_spec":
        house.row("light")["spec"]["action.4.1"] = dict(type_name="not-a-reading", readable=True, format="[]")
    if change == "local_permission":
        original = house.devices.snapshot_catalog
        async def revoked():
            result = await original()
            session = flow.sessions[ready["session_id"]]
            session.scope = replace(session.scope, permitted=False)
            return result
        monkeypatch.setattr(house.devices, "snapshot_catalog", revoked)
    result = await turn(house.client, request(ready["session_id"], operation="question:changed", text="east的设备状态能查一下吗？"))
    assert result["phase"] in {"unavailable", "cancelled", "refused"} and not house.sdk, result
    assert len(runtime.calls) == (change in {"during_interpretation", "room_move"})
