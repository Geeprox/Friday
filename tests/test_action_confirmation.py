"""用受控米家回报检查动作确认，始终通过模拟 HTTP 执行。"""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from test_miloco_household_controls import House, prop


async def start(house, operation="light.set", desired=None):
    for spec in house.spec.values():
        spec["notify"] = True
    await house.grant_all()
    plan = await house.plan(operation, desired or {"power": "on"})
    assert plan.status == "planned"
    home = house.home_adapter
    home._receive(dict(kind="open", scope=home.scope, stream_id="stream", seq=1))
    return plan.action_id


def report(house, seq, value, *, iid="prop.7.1", age=0, source="iot_push", stream="stream"):
    home = house.home_adapter
    home._receive(dict(kind="property", seq=seq, stream_id=stream, scope=home.scope,
                       did=house.did, iid=iid, value=value, source=source,
                       received_at_ms=int(datetime.now(UTC).timestamp() * 1000) - age))


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["contrary", "offline", "gap", "revoked", "credential", "moved", "same"])
async def test_inflight_reply_cannot_overrule_newer_feedback(tmp_path, monkeypatch, interruption):
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    home = house.home_adapter
    try:
        action = await start(house)
        reads = []
        original = house.devices.read

        async def read(*args, **kwargs):
            rows = await original(*args, **kwargs)
            reads.append(rows)
            if len(reads) == 1:
                if interruption == "contrary":
                    report(house, 2, False)
                    house.readings[0]["value"] = False
                elif interruption == "offline":
                    for seq, online in [(2, False), (3, True)]:
                        home._receive(dict(kind="availability", did=house.did, online=online, seq=seq,
                                           stream_id="stream", scope=home.scope))
                elif interruption == "gap":
                    home._receive(dict(kind="gap", scope=home.scope))
                elif interruption == "revoked":
                    house.core.actions.pause()
                elif interruption == "credential":
                    house.settings.miloco_config_path.write_text('{"server":{"token":"rotated-synthetic"}}')
                elif interruption == "moved":
                    house.devices._devices[house.did]["room_id"] = "different-room"
                else:
                    report(house, 2, True)
            return rows

        monkeypatch.setattr(house.devices, "read", read)
        result = await house.core.actions.execute(action)
        assert result.status == ("reported_match" if interruption == "same" else "unknown_outcome")
        assert not result.physically_confirmed
        assert await house.core.actions.execute(action) == result and len(house.controls) == 1
        assert len(reads) == (5 if interruption == "contrary" else 1)
        assert not home._confirmations
    finally:
        house.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["cancel", "supersede"])
async def test_delayed_read_cannot_confirm_superseded_write(tmp_path, monkeypatch, interrupt):
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    task = None
    try:
        action = await start(house)
        inflight, release = asyncio.Event(), asyncio.Event()
        original = house.devices.read

        async def read(*args, **kwargs):
            rows = await original(*args, **kwargs)
            if not inflight.is_set():
                inflight.set()
                await release.wait()
            return rows

        monkeypatch.setattr(house.devices, "read", read)
        task = asyncio.create_task(house.core.actions.execute(action))
        await asyncio.wait_for(inflight.wait(), 3)
        if interrupt == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            plan = await house.plan("light.set", {"power": "off"})
            assert plan.status == "planned"
            latest = await house.core.actions.execute(plan.action_id)
            assert latest.status == "reported_match"
            release.set()
            assert (await task).status == "unknown_outcome"
        assert not house.home_adapter._confirmations
        assert (await house.core.actions.execute(action)).status == "unknown_outcome"
        assert len(house.controls) == (1 if interrupt == "cancel" else 2)
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        house.close()


@pytest.mark.asyncio
async def test_target_push_wakes_an_independent_read_not_the_receipt(tmp_path, monkeypatch):
    house = House(tmp_path, "light", [
        (prop("on", "bool"), False), (prop("contact-state", "bool", write=False), False)])
    task = None
    try:
        action = await start(house)
        first, second, finish = (asyncio.Event() for _ in range(3))
        calls = []
        original = house.devices.read

        async def read(*args, **kwargs):
            rows = await original(*args, **kwargs)
            calls.append(rows)
            if len(calls) == 1:
                first.set()
                return [dict(rows[0], value=False)]
            second.set()
            await finish.wait()
            return rows

        monkeypatch.setattr(house.devices, "read", read)
        task = asyncio.create_task(house.core.actions.execute(action))
        await asyncio.wait_for(first.wait(), 3)
        report(house, 2, True, age=3000)
        report(house, 3, True, iid="prop.7.2")
        report(house, 4, True, source="iot_align")
        report(house, 5, True, stream="old")
        await asyncio.sleep(.025)
        assert not second.is_set()
        report(house, 5, True)
        await asyncio.wait_for(second.wait(), .15)
        assert not task.done()
        finish.set()
        result = await task
        assert result.status == "reported_match" and result.reported["source"] == "miloco_property_readback"
        assert not result.physically_confirmed and len(house.controls) == 1 and len(calls) == 2
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        house.close()


@pytest.mark.asyncio
async def test_undefined_fault_dictionary_cannot_confirm_position_by_waiting(tmp_path, monkeypatch):
    scale = dict(unit="percentage", scale=[0, 100, 1])
    house = House(tmp_path, "curtain", [
        (prop("target-position", "uint8", **scale), 0),
        (prop("current-position", "uint8", write=False, **scale), 0),
        (prop("fault", "uint8", write=False, choices={"other": 0}), 19)])
    try:
        action = await start(house, "cover.position", {"position": 75})
        calls = []
        original = house.devices.read

        async def read(*args, **kwargs):
            calls.append(True)
            return await original(*args, **kwargs)

        monkeypatch.setattr(house.devices, "read", read)
        result = await house.core.actions.execute(action)
        assert result.status == "unknown_outcome" and not result.physically_confirmed
        assert result.reported["fault"] == "unknown" and "current-position" not in result.reported
        assert len(calls) == 1 and len(house.controls) == 1
    finally:
        house.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "power", "availability", "gap", "wrong_iid", "same"])
async def test_immediate_home_action_reads_once_checks_last_change_and_never_resends(tmp_path, monkeypatch, change):
    import httpx

    house = House(tmp_path, "light", [(prop("on", "bool"), False),
                                      (prop("contact-state", "bool", write=False), False)])
    try:
        pending = await start(house)
        request = house.core.store.light_action(pending).request
        body = dict(target=request.target, operation=request.operation, desired=request.desired,
                    expected_state_version=request.expected_state_version, event_id=str(uuid4()))
        reads, checks = [], []
        original_read = house.devices._read
        original_control = house.devices.control

        async def count(*args, **kwargs):
            reads.append("after" if house.controls else "before")
            return await original_read(*args, **kwargs)

        async def during(*args, **kwargs):
            async def interrupt():
                checks.append(True)
                home = house.home_adapter
                if change == "gap":
                    home._receive(dict(kind="gap", scope=home.scope))
                elif change == "availability":
                    home._receive(dict(kind="availability", did=house.did, online=False, seq=2,
                                       stream_id="stream", scope=home.scope))
                elif change in ("power", "same", "wrong_iid"):
                    report(house, 2, change != "same", iid="prop.7.2" if change == "wrong_iid" else "prop.7.1")

            return await original_control(*args, before_dispatch=interrupt, **kwargs)

        monkeypatch.setattr(house.devices, "_read", count)
        monkeypatch.setattr(house.devices, "control", during)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=house.app),
                                     base_url="http://127.0.0.1:8740",
                                     headers={"Origin": "http://127.0.0.1:8740"}) as client:
            result = (await client.post("/api/home/control", json=body)).json()
            assert (await client.post("/api/home/control", json=body)).json() == result
        valid = change in ("none", "wrong_iid", "same")
        assert result["status"] == ("reported_match" if valid else "rejected"), result
        assert len(checks) == 1 and len(house.controls) == int(valid)
        assert reads == (["before", "after"] if valid else ["before"])
    finally:
        house.close()
