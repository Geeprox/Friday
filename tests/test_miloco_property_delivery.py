"""用真实的家庭展示和内存米家客户端核对分组、推送和失败交付。"""
import asyncio
import json
from collections import Counter

import httpx
import pytest

from homeplane.miloco_household import control_input
from tests.miloco_household_fixture import Household, device


@pytest.fixture
async def house(tmp_path, monkeypatch):
    monkeypatch.setattr("homeplane.embodied.paths.configuration", lambda: {"cameras": []})
    h = Household(tmp_path, [])
    for n in range(24):
        kind = ("light", "cover", "climate", "sensor")[n % 4]
        row = device(kind, did=str(n))
        if kind == "cover":
            row["spec"]["prop.7.5"] = dict(type_name="fault", service_type_name="curtain", readable=True,
                                           writeable=False, format="uint8")
            row["values"]["prop.7.5"] = 0
        row["spec"]["prop.8.1"] = dict(type_name="battery-level", service_type_name="battery",
                                       readable=True, writeable=False, format="uint8")
        row["values"]["prop.8.1"] = 50
        h.rows.append(row)
    await h.grants()
    try:
        await h.adapter.display_snapshot(warm=False, reuse=True)
        h.devices.property_channel = (h.devices._origin, h.adapter.scope)
        yield h
    finally:
        await h.adapter.close()
        h.core.store.close()


def keys(plan):
    return {(did, key) for did, items in plan.items() for key in items}


@pytest.mark.asyncio
async def test_compound_controls_survive_a_blocked_cloud_and_keep_newer_events(house):
    h, display = house, house.adapter.display
    started, release = asyncio.Event(), asyncio.Event()
    controls = {(d["did"], k) for d in h.rows for k, spec in d["spec"].items() if control_input(k, spec)}
    seen = Counter()

    async def upstream(req):
        response = await h.serve(req)
        if req.url.path.endswith("/status-batch"):
            part = keys(json.loads(req.content))
            seen.update(part)
            if req.url.params["sync"] == "true":
                started.set()
                await release.wait()
            elif ("2", "prop.7.3") in part:
                # 目标温度更新来自此批打包之后。旧读回不能盖掉它。
                h.push("2", "prop.7.3", 26)
        return response

    h.settings.transport = httpx.MockTransport(upstream)
    h.adapter._receive(dict(kind="open", stream_id="simulated", seq=1, scope=h.adapter.scope))
    h.seq = 1
    try:
        await h.adapter.display_snapshot(reuse=True)
        await asyncio.wait_for(started.wait(), 1)
        async with asyncio.timeout(1):
            while not controls.issubset(keys(display.samples)):
                await display.changed.wait()
        assert not display.task.done()
        assert ("2", "prop.8.1") not in keys(display.samples)
        assert display.samples["2"]["prop.7.3"].row["value"] == 26
        assert display.samples["1"]["prop.7.5"].row["value"] == 0
        release.set()
        await display.task
        assert seen == Counter(keys(display.summary))
        assert keys(display.samples) == keys(display.summary)
        assert not h.calls
    finally:
        release.set()


@pytest.mark.asyncio
async def test_cloud_only_route_coalesces_controls_separately_from_sensors(house):
    h, display = house, house.adapter.display
    extra = []
    for n in range(24, 74):
        h.rows.append(device("switch", did=str(n)))
    await h.adapter.display_snapshot(warm=False, reuse=True)
    h.devices.property_channel = (h.devices._origin, h.adapter.scope)

    async def cloud(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        payload = response.json()
        part = keys(json.loads(req.content))
        if any(key in {"prop.7.5", "prop.7.3"} for _, key in part):
            extra.append((req.url.params["sync"], part))
        for item in payload["data"]["devices"].values():
            for row in item["properties"]:
                row["route"] = "cloud"
        return httpx.Response(200, json=payload)

    h.settings.transport = httpx.MockTransport(cloud)
    for _ in range(2):
        display.clear()
        extra.clear()
        await h.adapter.display_snapshot(reuse=True)
        await display.task
        assert len(extra) == 1 and extra[0][0] == "true"
        assert all(k != "prop.8.1" for _, k in extra[0][1])
        assert keys(display.samples) == keys(display.summary)
    assert not h.calls


@pytest.mark.asyncio
async def test_gateway_miss_routes_only_the_missing_property_and_recovers(house, monkeypatch):
    from homeplane import miloco_devices

    h, display = house, house.adapter.display
    missed = ("0", "prop.7.2")
    plans = []
    now = 100.
    monkeypatch.setattr(miloco_devices, "time", type("Clock", (), {"monotonic": lambda: now}))

    async def mixed(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        payload = response.json()
        sync = req.url.params["sync"] == "true"
        part = keys(json.loads(req.content))
        if missed in part:
            plans.append((sync, part))
        for did, item in payload["data"]["devices"].items():
            for row in item["properties"]:
                if (did, row["iid"]) == missed and now < 220:
                    row["route"] = "cloud"
                else:
                    row["route"] = "local"
        return httpx.Response(200, json=payload)

    h.settings.transport = httpx.MockTransport(mixed)
    for now in (100, 219, 220):
        display.clear()
        await h.adapter.display_snapshot(reuse=True)
        await display.task
        assert keys(display.samples) == keys(display.summary)
    assert [s for s, _ in plans] == [False, True, False]
    assert len(plans[0][1]) <= 16 and plans[1][1] == {missed}
    assert not h.devices._display_fallbacks and not h.calls


@pytest.mark.asyncio
async def test_cloud_only_sensor_cannot_choose_the_route_for_local_controls(house):
    h, display = house, house.adapter.display
    h.rows.extend(device("sensor", did=str(n)) for n in range(24, 48))
    await h.adapter.display_snapshot(warm=False, reuse=True)
    h.devices.property_channel = (h.devices._origin, h.adapter.scope)
    sensors = {d["did"] for d in h.rows if d["kind"] == "sensor"}
    release, observed = asyncio.Event(), asyncio.Event()
    modes = []

    async def mixed(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        plan = json.loads(req.content)
        if ("2", "prop.7.3") in keys(plan):
            modes.append(req.url.params["sync"])
        if req.url.params["sync"] == "true":
            return response
        if not sensors.intersection(plan):
            await release.wait()
            return response
        data = response.json()
        for item in data["data"]["devices"].values():
            for row in item["properties"]:
                row["route"] = "cloud"
        observed.set()
        return httpx.Response(200, json=data)

    h.settings.transport = httpx.MockTransport(mixed)
    try:
        await h.adapter.display_snapshot(reuse=True)
        await asyncio.wait_for(observed.wait(), 1)
        await asyncio.sleep(0)
    finally:
        release.set()
        await display.task
    assert modes == ["false"] and keys(display.samples) == keys(display.summary)
    assert not h.calls


@pytest.mark.asyncio
async def test_partial_read_is_marked_and_timed_out_batch_releases_slots(house, monkeypatch):
    from homeplane import miloco_display
    from homeplane.runtime_log import RuntimeLog, binding

    h, display = house, house.adapter.display
    monkeypatch.setattr(miloco_display, "CONTROL_BATCH_TIMEOUT", .08)
    journal = RuntimeLog()
    slow = ("0", "prop.7.2")
    unknown = ("1", "prop.8.1")
    hanging = True
    released = asyncio.Event()

    async def interrupted(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch") or not hanging:
            return response
        part = keys(json.loads(req.content))
        if slow in part:
            try:
                await asyncio.Event().wait()
            finally:
                released.set()
        payload = response.json()
        if unknown in part:
            rows = payload["data"]["devices"][unknown[0]]["properties"]
            rows[:] = [r for r in rows if r["iid"] != unknown[1]]
        return httpx.Response(200, json=payload)

    h.settings.transport = httpx.MockTransport(interrupted)
    with binding(journal):
        await h.adapter.display_snapshot(reuse=True)
        await asyncio.wait_for(display.task, 2)
    assert released.is_set() and slow not in keys(display.samples)
    assert display.samples[unknown[0]][unknown[1]].row["value"] is None
    results = {(r["stage"], r["result"], r["code"]) for r in journal.export()["events"] if r["event"] == "result"}
    assert ("miloco.display.controls", "timeout", "deadline_exceeded") in results
    assert ("miloco.display.sync", "unavailable", "partial_readback") in results
    assert "prop.7." not in json.dumps(journal.export())
    hanging = False
    await h.adapter.display_snapshot(reuse=True)
    await asyncio.wait_for(display.task, 2)
    assert display.samples[slow[0]][slow[1]].row["value"] == 40
    assert not h.calls


@pytest.mark.asyncio
async def test_sensor_backlog_cannot_take_the_last_slot_from_control_dependencies(house):
    h, display = house, house.adapter.display
    h.rows.extend(device("sensor", did=str(n)) for n in range(24, 96))
    await h.adapter.display_snapshot(warm=False, reuse=True)
    h.devices.property_channel = (h.devices._origin, h.adapter.scope)
    controls = {(d["did"], k) for d in h.rows for k, spec in d["spec"].items() if control_input(k, spec)}
    sensors = {d["did"] for d in h.rows if d["kind"] == "sensor"}
    waiting, release = asyncio.Event(), asyncio.Event()
    seen = Counter()
    running = peak = 0

    async def delayed(req):
        nonlocal running, peak
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        plan = json.loads(req.content)
        seen.update(keys(plan))
        if req.url.params["sync"] == "true":
            assert not controls.intersection(keys(plan))
            return response
        running += 1
        peak = max(peak, running)
        try:
            if sensors.intersection(plan):
                waiting.set()
                await release.wait()
            else:
                await waiting.wait()
        finally:
            running -= 1
        return response

    h.settings.transport = httpx.MockTransport(delayed)
    try:
        await h.adapter.display_snapshot(reuse=True)
        async with asyncio.timeout(1):
            while not controls.issubset(keys(display.samples)):
                await display.changed.wait()
        assert waiting.is_set() and not display.task.done()
    finally:
        release.set()
        await display.task
    assert peak <= 4 and running == 0
    assert seen == Counter(keys(display.summary)) and keys(display.samples) == keys(display.summary)
    assert not h.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("miss,success", [(-10006, True), (-10006, False), (-704002000, True)])
async def test_primary_timeout_uses_only_a_verified_cloud_reply_then_rechecks_gateway(
        house, monkeypatch, miss, success):
    from homeplane import miloco_devices

    h, display = house, house.adapter.display
    key = ("0", "prop.7.1")
    requests = []
    now = 100.
    monkeypatch.setattr(miloco_devices, "time", type("Clock", (), {"monotonic": lambda: now}))

    async def upstream(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        part = keys(json.loads(req.content))
        if key not in part:
            return response
        requests.append((req.url.params["sync"], part))
        payload = response.json()
        row = next(p for p in payload["data"]["devices"]["0"]["properties"] if p["iid"] == key[1])
        if now < 220:
            row.update(route="cloud", local_code=miss)
            if not success:
                row.update(code=None, value=None)
        else:
            row.update(route="local")
        return httpx.Response(200, json=payload)

    h.settings.transport = httpx.MockTransport(upstream)
    for now in (100, 119, 219, 220):
        display.clear()
        await h.adapter.display_snapshot(reuse=True)
        await display.task
    if success and miss == -10006:
        assert requests[1:3] == [("true", {key})] * 2
    else:
        assert all(mode == "false" for mode, _ in requests)
    assert len(requests) == 4 and requests[0][0] == requests[-1][0] == "false"
    assert not h.devices._display_fallbacks and not h.calls
