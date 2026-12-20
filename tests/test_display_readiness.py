"""通过首页和实际控制入口核验同一服务的展示与写前版本。"""

import asyncio
import json
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from homeplane.action_contracts import DevicePlanRequest
from homeplane.home_experience import create_router
from tests.miloco_household_fixture import Household, device


@pytest.fixture
async def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr("homeplane.embodied.paths.configuration", lambda: {"cameras": []})
    h = Household(tmp_path, [])
    h.rows = [device(kind, did=str(n), name=f'SIMULATED {kind} {n}') for n, kind in enumerate(["light", "climate", "switch"] * 6 + ["sensor"] * 18)]
    h.rows[2]["spec"]["prop.8.1"] = dict(h.rows[2]["spec"]["prop.7.1"])
    h.rows[2]["values"]["prop.8.1"] = True
    for r in h.rows:
        r["spec"]["prop.9.1"] = dict(service_type_name="battery", type_name="battery-level",
                                      format="uint8", readable=True, writeable=False)
        r["values"]["prop.9.1"] = 42
    await h.grants()
    await h.adapter.display_snapshot(warm=False, reuse=True)
    h.devices.property_channel = (h.devices._origin, h.adapter.scope)
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    h.adapter.display.retry_after = time.monotonic() + 3600
    try:
        yield h, h.adapter.display, owner
    finally:
        await owner.close()
        await h.adapter.close()
        h.core.actions.close()
        h.core.store.close()


async def card(owner, name):
    result = json.loads(await owner.display_bytes(passive=True))
    return next(d for d in result["devices"] if d["name"] == name)


@pytest.mark.asyncio
async def test_partial_service_cannot_present_conflicting_action_version(fixture):
    h, display, owner = fixture
    lamp = h.rows[0]
    did = lamp["did"]

    def receive(*iids):
        for row in h.status(did, iids)["properties"]:
            display.apply(did, row, time.monotonic())

    receive("prop.7.1")
    early, = (await card(owner, lamp["name"]))["controls"]
    receive("prop.7.2", "prop.7.3")
    ready, = (await card(owner, lamp["name"]))["controls"]
    assert ready["available"] and ready["value"] == "off"
    assert display.pending(did)
    assert ready["state_version"] != early["state_version"]
    assert not early["available"] and early["pending"]
    receive("prop.9.1")
    assert (await card(owner, lamp["name"]))["controls"] == [ready]
    assert not h.calls
    request = DevicePlanRequest(target=ready["id"], operation="light.set", desired={"power": "on"},
                                expected_state_version=ready["state_version"], idempotency_key=str(uuid4()),
                                expires_at=datetime.now(UTC) + timedelta(seconds=15))
    actions = h.core.actions
    plan = await actions.plan(request)
    assert plan.status == "planned", plan.code
    result = await actions.execute(plan.action_id)
    assert result.status == "reported_match", result.code
    await actions.execute(plan.action_id)
    assert len(h.calls) == 1


@pytest.mark.asyncio
async def test_other_channel_does_not_block_a_ready_switch(fixture):
    h, display, owner = fixture
    row, = h.status("2", ["prop.7.1"])["properties"]
    display.apply("2", row, time.monotonic())
    card_row = await card(owner, h.rows[2]["name"])
    assert sorted((c["available"], str(c["value"])) for c in card_row["controls"]) == [
        (False, "None"), (True, "off")]
    assert not h.calls


@pytest.mark.asyncio
async def test_missing_power_is_never_offered_as_switch_on(fixture):
    h, display, owner = fixture
    for row in h.status("0", display.summary["0"])["properties"]:
        if row["iid"] == "prop.7.1":
            row.update(value=None, code=-704010000)
        display.apply("0", row, time.monotonic())
    assert not display.pending("0")
    control, = (await card(owner, h.rows[0]["name"]))["controls"]
    assert control["value"] is None and not control["available"]
    assert not h.calls


def expire(display):
    for rows in display.samples.values():
        for key, sample in rows.items():
            rows[key] = replace(sample, received=sample.received - 60)


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [True, False])
async def test_resume_keeps_control_versions_together_only_for_proven_gateway(fixture, local):
    h, display, owner = fixture
    mode = "local" if local else "cloud"
    plans = []
    pause = False
    release, entered = asyncio.Event(), asyncio.Event()

    async def upstream(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        plan = json.loads(req.content)
        plans.append((req.url.params["sync"], plan))
        if pause and any(did == "0" for did in plan):
            entered.set()
            await release.wait()
        body = response.json()
        for row in body["data"]["devices"].values():
            for prop in row["properties"]:
                prop["route"] = mode
        return httpx.Response(200, json=body)

    h.settings.transport = httpx.MockTransport(upstream)
    display.retry_after = 0
    await owner.display_bytes(passive=True)
    await display.task
    assert not display.pending("0")
    expire(display)
    plans.clear()
    pause = True
    h.rows[0]["values"]["prop.7.1"] = True
    try:
        stale, = (await card(owner, h.rows[0]["name"]))["controls"]
        assert not stale["available"] and stale["value"] is None
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not display.samples["0"]["prop.7.1"].row["value"]
    finally:
        release.set()
        await display.task
    new, = (await card(owner, h.rows[0]["name"]))["controls"]
    assert new["available"] and new["value"] == "on"
    wanted = {(d, key) for d, keys in display.summary.items() for key in keys}
    seen = Counter((d, k) for _, part in plans for d, keys in part.items() for k in keys)
    assert seen == Counter(wanted) and not h.calls
    if local:
        assert all(sum(map(len, part.values())) <= 16 for sync, part in plans
                   if sync == "false" and any(int(did) < 18 and "prop.7.1" in ks for did, ks in part.items()))
        for row in h.rows[:18]:
            did = row["did"]
            controls = {k for k in row["spec"] if k.startswith(("prop.7.", "prop.8."))}
            batches = [part for _, part in plans if controls.intersection(part.get(did, []))]
            assert len(batches) == 1 and set(batches[0][did]) == controls
            assert all("prop.9.1" not in keys for keys in batches[0].values())
    else:
        assert not any("prop.7.1" in p.get("0", []) and "prop.7.2" in p["0"] for _, p in plans)
