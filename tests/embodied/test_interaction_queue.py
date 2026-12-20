"""检查手势排队时效，以及慢设备回读与后续发送之间的隔离。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from tests.miloco_household_fixture import written
from homeplane.embodied.household import DeviceCommands

@pytest.mark.asyncio
async def test_gesture_expiring_behind_another_command_never_reaches_miloco(tmp_path):
    from tests.test_miloco_household_controls import House, prop

    house = House(tmp_path, "curtain", [(prop("target-position", "uint8", unit="percentage", scale=[0, 100, 1]), 0)])
    lock = asyncio.Lock()
    commands = DeviceCommands(house.core, lock)
    selected = asyncio.Event()
    inventory = commands.inventory

    async def discovered(**options):
        items = await inventory(**options)
        selected.set()
        return items

    commands.inventory = discovered
    try:
        await house.grant_all()
        admitted = [True]
        async with lock:
            task = asyncio.create_task(commands.command("窗帘", "open", "gesture", room="样例房间",
                                                        dispatch_guard=lambda: admitted[0]))
            await asyncio.wait_for(selected.wait(), 2)
            admitted[0] = False
        result = await task
        assert result["outcomes"][0]["code"] == "stale_interaction" and not house.controls
        manual = await commands.command("窗帘", "open", "manual", room="样例房间")
        assert manual["acknowledged"] and len(house.controls) == 1
        assert await commands.command("窗帘", "open", "manual", room="样例房间") == manual
        assert len(house.controls) == 1
    finally:
        await house.home_adapter.close()
        house.close()

@pytest.mark.asyncio
async def test_native_send_boundary_rechecks_event_after_plan(tmp_path):
    from tests.test_homeplane_device_controls import rig,plan
    from tests.test_homeplane_actions import close
    core,rows,calls,fault,path,authority=await rig(tmp_path)
    try:
        trace=await plan(core,'light.set',{'power':'on'})
        assert trace.status=='planned'
        with pytest.raises(ValueError,match='dispatch_guard_rejected'):
            await core.actions.execute(trace.action_id,dispatch_guard=lambda:False)
        assert not calls
    finally:await close(core)


@pytest.mark.asyncio
@pytest.mark.parametrize('target,source_kind', [
    ('ha:SIMULATED:lamp', None),
    ('ha:SIMULATED:lamp', 'unknown'),
    ('SIMULATED-legacy-lamp', 'light'),
])
async def test_unregistered_source_keeps_shared_queue_freshness_check(target, source_kind):
    """缺少原生来源证据时不进入快速通道，排队过期后不能进入计划阶段。"""
    lock = asyncio.Lock()
    core = SimpleNamespace(snapshot=AsyncMock(), actions=SimpleNamespace(plan=AsyncMock()))
    commands = DeviceCommands(core, lock)
    commands.inventory = AsyncMock(return_value=[dict(
        id=target, kind='light', source_kind=source_kind,
        controllable=True, capabilities=['light.set'])])
    fresh = [True]
    await lock.acquire()
    task = asyncio.create_task(commands.command(
        None, 'on', 'SIMULATED-unknown-source', target=target, dispatch_guard=lambda: fresh[0]))
    try:
        await asyncio.sleep(0)
        assert not task.done()
        fresh[0] = False
        lock.release()
        result = await task
        assert result['outcomes'][0]['code'] == 'stale_interaction'
        assert not result['write_attempted']
        core.actions.plan.assert_not_called()
    finally:
        if lock.locked():
            lock.release()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_fresh_native_gesture_dispatches_while_previous_readback_is_pending(tmp_path, monkeypatch):
    """等待窗帘到位不能耗尽下一次手势的有效期。"""
    from tests.test_homeplane_device_controls import rig
    from tests.test_homeplane_actions import close

    core, _, calls, *_ = await rig(tmp_path)
    commands = DeviceCommands(core, asyncio.Lock())
    reading, release = asyncio.Event(), asyncio.Event()
    settle = core.actions._settle
    tasks = []

    async def delayed_readback(writer, desired):
        if desired == {'position': 100}:
            reading.set()
            await release.wait()
        return await settle(writer, desired)

    monkeypatch.setattr(core.actions, '_settle', delayed_readback)
    try:
        target = next(i['id'] for i in await commands.inventory() if i['kind'] == 'cover')
        first = asyncio.create_task(commands.command(
            None, 'open', 'SIMULATED-open', target=target, dispatch_guard=lambda: True))
        tasks.append(first)
        await asyncio.wait_for(reading.wait(), 1)
        second = asyncio.create_task(commands.command(
            None, 'close', 'SIMULATED-close', target=target, dispatch_guard=lambda: True))
        tasks.append(second)
        result = await asyncio.wait_for(asyncio.shield(second), 1)
        assert not first.done()
        assert [written(c, "prop.7.1") for c in calls] == [100, 0]
        assert result['reached_target'] and not result['physical_confirmation']
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close(core)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_readback', [False, True])
async def test_duplicate_native_gesture_waits_for_own_readback_without_resend(tmp_path, monkeypatch, cancel_readback):
    from tests.test_homeplane_device_controls import rig
    from tests.test_homeplane_actions import close

    core, _, calls, *_ = await rig(tmp_path)
    commands = DeviceCommands(core, asyncio.Lock())
    reading, release = asyncio.Event(), asyncio.Event()
    settle = core.actions._settle
    tasks = []

    async def delayed_readback(writer, desired):
        reading.set()
        await release.wait()
        return await settle(writer, desired)

    monkeypatch.setattr(core.actions, '_settle', delayed_readback)
    try:
        target = next(i['id'] for i in await commands.inventory() if i['kind'] == 'cover')
        async def same_event():
            return await commands.command(None, 'open', 'SIMULATED-same-event',
                                          target=target, dispatch_guard=lambda: True)
        first = asyncio.create_task(same_event())
        tasks.append(first)
        await asyncio.wait_for(reading.wait(), 1)
        duplicate = asyncio.create_task(same_event())
        tasks.append(duplicate)
        await asyncio.sleep(0)
        assert not duplicate.done() and len(calls) == 1
        if cancel_readback:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
        else:
            release.set()
        result = await asyncio.wait_for(duplicate, 1)
        assert len(calls) == 1 and result['write_attempted']
        assert result['status'] == ('unknown_outcome' if cancel_readback else 'reported_match')
        assert not result['physical_confirmation']
        if not cancel_readback:
            assert await first == result
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close(core)


@pytest.mark.asyncio
async def test_native_send_still_serializes_and_rejects_gesture_expiring_during_transport(tmp_path, monkeypatch):
    from homeplane.miloco_household import Writer
    from tests.test_homeplane_device_controls import rig
    from tests.test_homeplane_actions import close

    core, _, calls, fault, *_ = await rig(tmp_path)
    fault['mismatch'] = True  # 保持状态不变，单独检验发送前的最终时效检查。
    monkeypatch.setattr(core.actions, '_settle', AsyncMock(return_value={'position': 0}))
    commands = DeviceCommands(core, asyncio.Lock())
    sending, release, checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    send = Writer.send
    admitted = [True]
    tasks = []

    async def delayed_send(writer, desired):
        sending.set()
        await release.wait()
        return await send(writer, desired)

    def second_guard():
        checked.set()
        return admitted[0]

    monkeypatch.setattr(Writer, 'send', delayed_send)
    try:
        target = next(i['id'] for i in await commands.inventory() if i['kind'] == 'cover')
        first = asyncio.create_task(commands.command(
            None, 'open', 'SIMULATED-slow-send', target=target, dispatch_guard=lambda: True))
        tasks.append(first)
        await asyncio.wait_for(sending.wait(), 1)
        second = asyncio.create_task(commands.command(
            None, 'close', 'SIMULATED-expiring', target=target, dispatch_guard=second_guard))
        tasks.append(second)
        await asyncio.wait_for(checked.wait(), 1)
        assert not calls
        admitted[0] = False
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert len(calls) == 1 and written(calls[0], "prop.7.1") == 100
        assert not results[1]['write_attempted']
        assert results[1]['outcomes'][0]['code'] == 'stale_interaction'
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close(core)
