"""从模拟目录和实际批读请求验证跨刷新路由，不依赖特定家庭。"""

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from homeplane import miloco_devices
from tests.miloco_household_fixture import Household, device


@pytest.fixture
async def family(tmp_path, monkeypatch):
    monkeypatch.setattr("homeplane.embodied.paths.configuration", lambda: {"cameras": []})
    h = Household(tmp_path, [])
    h.rows = [device("light", did=str(n)) for n in range(20)]
    await h.grants()
    h.clock = 100.
    monkeypatch.setattr(miloco_devices, "time", SimpleNamespace(monotonic=lambda: h.clock))
    h.batches = []
    h.delayed = {("0", "prop.7.1"), ("1", "prop.7.2")}
    h.invalid = set()
    h.sync_down = False
    h.gate = None

    async def upstream(req):
        response = await h.serve(req)
        if not req.url.path.endswith("/status-batch"):
            return response
        payload = response.json()
        sync = req.url.params["sync"] == "true"
        part = {(did, key) for did, keys in json.loads(req.content).items() for key in keys}
        h.batches.append((sync, part))
        if sync and h.sync_down:
            return httpx.Response(503)
        if h.gate:
            started, release = h.gate
            started.set()
            await release.wait()
        for did, item in payload["data"]["devices"].items():
            for row in item["properties"]:
                key = did, row["iid"]
                if key in h.invalid:
                    row.update(route="cloud", local_code=-10006, value="bad")
                elif sync or key in h.delayed:
                    row.update(route="cloud", local_code=None if sync else -10006)
                else:
                    row.update(route="local")
        return httpx.Response(200, json=payload)

    h.settings.transport = httpx.MockTransport(upstream)
    try:
        yield h
    finally:
        await h.adapter.close()
        h.core.actions.close()
        h.core.store.close()


async def resume(h):
    h.batches.clear()
    await h.adapter.display_snapshot(warm=False, reuse=True)
    catalog = await h.devices.catalog()
    h.devices.property_channel = (h.devices._origin, catalog["scope"])
    scene = h.adapter.display
    scene.clear()
    scene.bind(catalog, h.devices.display_credential)
    scene.refresh(h.devices, continuous=True, excluded=set())
    await asyncio.wait_for(scene.task, 2)
    expected = {(did, k) for did, keys in scene.summary.items()
                for k in keys if scene.devices[did]["online"]}
    assert Counter(key for _, batch in h.batches for key in batch) == Counter(expected)
    assert not h.calls
    return {key for sync, batch in h.batches if sync for key in batch}


def chunks(h, did):
    return [keys for sync, batch in h.batches if not sync
            and (keys := {iid for d, iid in batch if d == did})]


@pytest.mark.asyncio
async def test_unrelated_roster_change_keeps_only_verified_paths_and_no_values(family):
    h = family
    assert await resume(h) == set()
    assert len(chunks(h, "2")) == 2
    h.row("19")["online"] = False
    h.row("2")["values"]["prop.7.1"] = True
    h.row("0")["values"]["prop.7.1"] = True
    h.clock += 60
    assert await resume(h) == h.delayed
    assert len(chunks(h, "2")) == 1
    for did in ("0", "2"):
        assert h.adapter.display.samples[did]["prop.7.1"].row["value"] is True
    h.row("19")["online"] = True
    h.clock += 60
    assert await resume(h) == set()
    assert len(chunks(h, "19")) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["room", "spec", "account", "home", "credential", "removed"])
async def test_affected_device_and_principal_cannot_reuse_paths(family, change):
    h = family
    await resume(h)
    if change == "room":
        h.row("0")["room_id"] = "new-room"
    elif change == "spec":
        h.row("0")["spec"]["prop.7.2"]["value_range"] = [2, 90, 1]
    elif change == "account":
        h.uid = "other-user"
    elif change == "home":
        h.home = "other-home"
    elif change == "credential":
        h.settings.miloco_config_path.write_text(json.dumps({"server": {"token": "another-synthetic-token"}}))
        old = h.settings.transport

        async def reauthorized(req):
            assert req.headers["authorization"] == "Bearer another-synthetic-token"
            return await old.handle_async_request(httpx.Request(
                req.method, req.url, headers={"Authorization": "Bearer synthetic-token"}, content=req.content))

        h.settings.transport = httpx.MockTransport(reauthorized)
    else:
        original = h.rows.pop(0)
        await resume(h)
        h.rows.append(original)
    global_change = change in {"account", "home", "credential"}
    assert await resume(h) == (set() if global_change else {("1", "prop.7.2")})
    assert len(chunks(h, "0")) == 2
    assert len(chunks(h, "2")) == (2 if global_change else 1)


@pytest.mark.asyncio
async def test_repeat_timeout_backoff_requires_verified_recovery_and_never_renews_itself(family):
    h = family
    assert not await resume(h)
    h.clock = 220
    assert not await resume(h)
    h.clock = 821
    assert await resume(h) == h.delayed
    h.clock = 822
    h.invalid.add(("0", "prop.7.1"))
    await resume(h)
    h.clock = 823
    h.invalid.clear()
    h.delayed.clear()
    assert await resume(h) == {("1", "prop.7.2")}
    h.clock = 1420
    assert not await resume(h)
    h.clock += 10
    assert not await resume(h)
    assert len(chunks(h, "1")) == 1


@pytest.mark.asyncio
async def test_failed_cloud_transport_returns_to_gateway_without_waiting_for_expiry(family):
    h = family
    await resume(h)
    h.clock += 120
    await resume(h)
    h.clock += 60
    h.sync_down = True
    assert await resume(h) == h.delayed
    for did, iid in h.delayed:
        assert iid not in h.adapter.display.samples[did]
    h.sync_down = False
    h.delayed.clear()
    assert await resume(h) == set()
    assert not h.devices._display_fallbacks


@pytest.mark.asyncio
async def test_late_success_after_catalog_replacement_must_not_change_the_new_route(family):
    h = family
    await resume(h)
    svc = h.devices
    h.delayed.clear()
    entered, release = h.gate = asyncio.Event(), asyncio.Event()
    async with svc.display_reader(*h.adapter.display.binding) as read:
        late = asyncio.create_task(read.batch({"0": ["prop.7.1"]}, sync=False))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            h.row("19")["online"] = False
            await svc.catalog()
        finally:
            release.set()
            await late
    h.gate = None
    assert await resume(h) == {("0", "prop.7.1"), ("1", "prop.7.2")}


@pytest.mark.asyncio
async def test_expired_route_does_not_inherit_history_after_a_long_gap(family):
    h = family
    await resume(h)
    h.clock += 3600
    assert not await resume(h)
    h.clock += 120
    assert not await resume(h)
