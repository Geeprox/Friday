"""Simulated multi-device services, durable action guards, no household access."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from homeplane.action_contracts import DevicePlanRequest, HomeDeviceAuthority
from homeplane.actions import ActionController
from homeplane.core import HomeCore
from homeplane.store import TraceStore
from tests.test_homeplane_actions import close
from tests.miloco_household_fixture import Household

# 操作、界面参数、合成设备标识与预期写入的精确属性。
CASES = [
    ("light.set", {"power": "on", "brightness": 8}, "light", "prop.7.2"),
    ("light.color_temperature", {"color_temp_kelvin": 3500}, "light", "prop.7.3"),
    ("humidifier.power", {"power":"on"}, "humidifier", "prop.7.1"),
    ("humidifier.humidity", {"humidity":55}, "humidifier", "prop.7.2"),
    ("humidifier.mode", {"mode":"quiet"}, "humidifier", "prop.7.3"),
    ("water_heater.power", {"power":"on"}, "water_heater", "prop.7.1"),
    ("water_heater.mode", {"operation_mode":"低档"}, "water_heater", "prop.7.2"),
    ("switch.set", {"power": "on"}, "switch", "prop.7.1"),
    ("fan.set", {"power": "off"}, "fan", "prop.7.1"),
    ("fan.percentage", {"percentage": 50}, "fan", "prop.7.2"),
    ("climate.power", {"power": "on"}, "climate", "prop.7.1"),
    ("climate.mode", {"hvac_mode": "cool"}, "climate", "prop.7.2"),
    ("climate.temperature", {"temperature": 24.5}, "climate", "prop.7.3"),
    ("climate.fan_mode", {"fan_mode": "low"}, "climate", "prop.7.4"),
    ("cover.position", {"position": 20}, "cover", "prop.7.1"),
    ("cover.tilt", {"tilt_position": 65}, "cover", "prop.7.3"),
]


async def rig(tmp_path, *, second_light=False):
    kinds = list(dict.fromkeys([case[2] for case in CASES] + ["sensor", "contact"]))
    home = Household(tmp_path, kinds, second_light=second_light)
    await home.grants()
    return home.core, home.rows, home.calls, home.fault, home.path, home


async def plan(core, operation, desired):
    snap = await core.snapshot()
    entity = next(e for e in snap.entities if e.kind == operation.split(".")[0] and e.id in core.adapter.household_controls)
    return await core.actions.plan(
        DevicePlanRequest(
            target=entity.id,
            operation=operation,
            desired=desired,
            expected_state_version=entity.state_version,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
            idempotency_key=str(uuid4()),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,desired,domain,service", CASES)
async def test_all_registered_operations_plan_once_send_exact_target_and_report(
    tmp_path, operation, desired, domain, service
):
    core, rows, calls, *_ = await rig(tmp_path)
    try:
        snap = await core.snapshot()
        assert len(snap.action_targets) == 7 and not calls  # Camera and sampled sensor excluded.
        trace = await plan(core, operation, desired)
        assert trace.status == "planned" and not calls and not trace.real_write_attempted
        before = json.loads(json.dumps(rows))
        a, b = await asyncio.gather(
            core.actions.execute(trace.action_id), core.actions.execute(trace.action_id)
        )
        assert a.status == b.status == "reported_match" and not a.physically_confirmed
        assert len(calls) == 1 and calls[0].url.path == f"/api/miot/devices/{domain}/control"
        assert service in {p["iid"] for p in json.loads(calls[0].content)["properties"]}
        assert [r for r in before if r["did"] != domain] == [
            r for r in rows if r["did"] != domain
        ]
        assert "SIMULATED-private" not in a.model_dump_json()
    finally:
        await close(core)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,desired",
    [
        ("climate.mode", {"hvac_mode": "dry"}),
        ("climate.temperature", {"temperature": 12}),
        ("climate.temperature", {"temperature": 24.25}),
        ("fan.percentage", {"percentage": 37}),
    ],
)
async def test_live_choices_ranges_and_steps_reject_without_send(tmp_path, operation, desired):
    core, _, calls, *_ = await rig(tmp_path)
    try:
        trace = await plan(core, operation, desired)
        assert trace.status == "rejected" and trace.code == "unsupported_parameters"
        assert not calls and not trace.real_write_attempted
    finally:
        await close(core)


@pytest.mark.parametrize(
    "operation,desired",
    [
        ("switch.set", {"power": "toggle"}),
        ("switch.set", {"power": "on", "service": "restart"}),
        ("climate.mode", {"hvac_mode": ["cool"]}),
        ("climate.temperature", {"temperature": True}),
        ("cover.position", {"position": 101}),
        ("cover.position", {"position": True}),
        ("lock.set", {"lock": "toggle"}),
        ("number.value", {"value": float("inf")}),
    ],
)
def test_client_cannot_supply_raw_services_or_untyped_parameters(operation, desired):
    with pytest.raises(ValidationError):
        DevicePlanRequest(
            target="SIMULATED",
            operation=operation,
            desired=desired,
            expected_state_version="SIMULATED",
            expires_at=datetime.now(UTC),
            idempotency_key="SIMULATED",
        )


@pytest.mark.asyncio
async def test_global_grant_changes_source_binding_pause_and_restart_fail_closed(tmp_path):
    core, rows, calls, fault, path, authority = await rig(tmp_path)
    try:
        trace = await plan(core, "switch.set", {"power": "on"})
        await authority.grants(False, did="switch")
        assert (await core.actions.execute(trace.action_id)).code == "authority_changed" and not calls
        await authority.grants()
        pending = await plan(core, "cover.position", {"position": 20})
        core.actions.pause()
        assert (await core.snapshot()).action_targets == []
        assert (await core.actions.execute(pending.action_id)).status == "expired" and not calls
        core.actions.resume(core.actions.policy_report()["revision"])
        pending = await plan(core, "switch.set", {"power": "on"})
        core.actions.close()
        core.actions = ActionController(core, path)
        assert (await core.actions.execute(pending.action_id)).code == "restart_requires_new_plan"
        authority.home = "other-home"
        assert (await core.snapshot()).action_targets == [] and not calls
    finally:
        await close(core)


@pytest.mark.asyncio
async def test_timeout_and_delayed_cover_readback_require_readonly_reconcile_no_retry(tmp_path):
    core, rows, calls, fault, *_ = await rig(tmp_path)
    try:
        fault["mismatch"] = True
        pending = await plan(core, "cover.position", {"position": 20})
        unknown = await core.actions.execute(pending.action_id)
        assert unknown.status == "unknown_outcome" and len(calls) == 1
        core.adapter.fixture.row("cover")["values"]["prop.7.2"] = 20
        checked = await core.actions.reconcile(pending.action_id)
        assert checked.status == "reported_match" and not checked.physically_confirmed and len(calls) == 1
        fault["send"] = "timeout"
        p = await plan(core, "switch.set", {"power": "on"})
        assert (await core.actions.execute(p.action_id)).status == "unknown_outcome"
        await core.actions.execute(p.action_id)
        assert len(calls) == 2
        original = core.actions.binding_fingerprint
        core.actions.binding_fingerprint = lambda _: "f" * 64
        # A renamed/rebound or different HA source cannot verify the old operation.
        core.adapter.fixture.row("switch")["values"]["prop.7.1"] = True
        assert (await core.actions.reconcile(p.action_id)).status == "unknown_outcome" and len(calls) == 2
        core.actions.binding_fingerprint = original
    finally:
        await close(core)


@pytest.mark.asyncio
async def test_missing_entity_features_or_service_never_becomes_controllable(tmp_path):
    core, rows, calls, *_ = await rig(tmp_path)
    try:
        cover = core.adapter.fixture.row("cover")
        for spec in cover["spec"].values():
            spec["writeable"] = False
        snap = await core.snapshot()
        assert not any(e.id in snap.action_targets for e in snap.entities if e.kind == "cover")
        core.adapter.fixture.row("switch")["online"] = False
        assert (await plan(core, "switch.set", {"power": "on"})).code == "offline_dependency"
        assert not calls
    finally:
        await close(core)


@pytest.mark.asyncio
async def test_resume_only_restores_current_private_grant_and_never_revives_old_plan(tmp_path):
    core, _, calls, _, _, _ = await rig(tmp_path)
    try:
        pending = await plan(core, "switch.set", {"power": "on"})
        core.actions.pause()
        report = core.actions.policy_report()
        assert report["scope"] == "miloco_iid" and not report["enabled"]
        with pytest.raises(ValueError, match="source_conflict"):
            core.actions.resume("a" * 64)
        core.actions.resume(report["revision"])
        assert core.actions.policy_report()["enabled"]
        assert (await core.actions.execute(pending.action_id)).status == "expired" and not calls
        assert (await plan(core, "switch.set", {"power": "on"})).status == "planned" and not calls
    finally:
        await close(core)


@pytest.mark.asyncio
async def test_tilt_and_climate_power_require_device_feature_and_live_service(tmp_path):
    core,rows,calls,*_=await rig(tmp_path)
    try:
        await core.snapshot()
        for kind,operation,desired,iid in [("cover","cover.tilt",{"tilt_position":50},"prop.7.3"),
                                          ("climate","climate.power",{"power":"on"},"prop.7.1")]:
            core.adapter.fixture.row(kind)["spec"][iid]["writeable"] = False
            assert (await plan(core,operation,desired)).status == "rejected"
        assert not calls
    finally:await close(core)
