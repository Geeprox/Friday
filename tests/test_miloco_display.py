"""只用合成家庭验证总览增量读取、时序和撤权隔离。"""
import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from homeplane.home_experience import create_router
from homeplane.miloco_protocol import MilocoError
from tests.miloco_household_fixture import Household


@pytest.fixture
async def household(tmp_path, monkeypatch):
    monkeypatch.setattr('homeplane.embodied.paths.configuration', lambda: {
        'cameras': [], 'suspended_cameras': [{'device': {'did': 'fan'}}]})
    house = Household(tmp_path, ['light', 'switch', 'fan'])
    try:
        yield house
    finally:
        await house.adapter.close()
        house.core.store.close()


@pytest.mark.asyncio
async def test_interaction_previews_do_not_sample_the_household_and_write_stays_scoped(household):
    from homeplane.embodied.household import DeviceCommands

    h = household
    await h.grants()
    h.row("light")["name"] = "台灯"
    reads = []

    async def upstream(req):
        if req.url.path.endswith("/status"):
            reads.append(req.url.params.get("did") or req.url.path.split("/")[-2])
        elif req.url.path.endswith("/status-batch"):
            reads.extend(json.loads(req.content))
        return await h.serve(req)

    h.settings.transport = httpx.MockTransport(upstream)
    commands = DeviceCommands(h.core, asyncio.Lock())
    preview = await commands.command("台灯", "on", "preview", preview=True)
    assert preview["status"] == "preview" and not reads and not h.calls and not h.adapter.display.task
    result = await commands.command("台灯", "on", "execute")
    assert result["reached_target"] and len(h.calls) == 1
    assert reads == ["light"] * 3  # 确定参数与规划共用一次，派发检查和回读各一次。
    assert not h.adapter.display.task


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["name", "room", "room_id"])
@pytest.mark.parametrize("phase", ["plan", "send"])
async def test_interaction_cannot_follow_a_moved_or_renamed_device(household, monkeypatch, change, phase):
    from homeplane.embodied.household import DeviceCommands

    h = household
    h.row("light")["name"] = "台灯"
    await h.grants()
    commands = DeviceCommands(h.core, asyncio.Lock())
    if phase == "plan":
        original = h.core.actions.execute

        async def before_execute(*args, **kwargs):
            h.row("light")[change] = "另一位置"
            return await original(*args, **kwargs)

        monkeypatch.setattr(h.core.actions, "execute", before_execute)
    else:
        original = h.devices.control

        async def before_send(*args, **kwargs):
            h.row("light")[change] = "另一位置"
            return await original(*args, **kwargs)

        monkeypatch.setattr(h.devices, "control", before_send)
    receipt = await commands.command("台灯", "on", "moving-device")
    assert not h.calls and not receipt["acknowledged"] and not receipt["write_attempted"]


@pytest.mark.asyncio
async def test_slow_device_does_not_hold_page_or_rewind_a_new_push(household):
    h = household
    gate, started, fast = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reads = []

    async def upstream(req):
        response = await h.serve(req)
        if req.url.path.endswith('/status'):
            reads.append(req.url.path)
            if '/light/' in req.url.path and 'prop.7.1' in req.url.params['iid']:
                started.set()
                await gate.wait()
            else:
                fast.set()
        return response

    h.settings.transport = httpx.MockTransport(upstream)
    await h.grants()
    home = h.adapter
    await home.display_snapshot(warm=False)
    assert not reads and not home.display.task
    home._receive(dict(kind='open', stream_id=str(uuid4()), seq=0, scope=home.scope))
    router = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []), None, SimpleNamespace())
    owner = router.home_owner
    try:
        page = await asyncio.wait_for(owner.overview(live=True, automation=True), 2)
        assert page['automation_catalog']['mode'] == 'miloco' and page['automation_catalog']['entities']
        assert not {'devices', 'events', 'action_targets'}.intersection(page['automation_catalog'])
        assert all('bindings' not in entry for entry in page['automation_catalog']['entities'])
        assert len(page['paused_cameras']) == 1
        assert set(page['paused_cameras'][0]) == {'name', 'room'}
        assert not any(b['external_id'] == 'fan' for d in page['devices'] for b in d['bindings'])
        assert not reads and not home.display.task
        page = await owner.overview(live=True)
        assert page['connected'] and page['display_revision']
        assert any(d['available'] is None for d in page['devices'])
        await asyncio.wait_for(asyncio.gather(started.wait(), fast.wait()), 2)
        assert len(reads) == 2 and not any('/fan/' in path for path in reads)
        assert home.display.samples['switch']['prop.7.1'].row['value'] is False
        assert not home._last and not home.household_controls
        changed = home.display.changed
        h.push('light', 'prop.7.1', True, age=1)
        assert changed.is_set()
        gate.set()
        await home.display.task
        assert home.display.samples['light']['prop.7.1'].row['value'] is True
        next_page = await owner.overview(live=True)
        assert next_page['control_count'] and next_page['display_revision'] != page['display_revision']
        assert len(reads) == 3
        await h.grants(False)
        assert not (await owner.overview(live=True))['control_count']
        home._receive(dict(kind='property', seq=h.seq+2, stream_id=home.connection_id, scope=home.scope))
        assert not home.display.samples and home.connection_id is None
    finally:
        gate.set()
        await owner.close()


@pytest.mark.asyncio
async def test_only_due_attributes_are_reconciled_and_receipt_time_is_preserved(household):
    h, home = household, household.adapter
    calls = []

    async def upstream(req):
        if req.url.path.endswith('/status'):
            calls.append(req.url.params['iid'])
        return await h.serve(req)

    h.settings.transport = httpx.MockTransport(upstream)
    await home.display_snapshot()
    await home.display.task
    values = home.display.samples['light']
    key = 'prop.7.1'
    sample = values[key]
    snapshot, _ = await home.display_snapshot()
    assert any(o.received_at == sample.wall_time for o in snapshot.observations)
    calls.clear()
    values[key] = replace(sample, received=time.monotonic()-31)
    assert home.display.pending('light')
    assert key not in {r['iid'] for r in home.display.read(home.display.devices['light'])[0]}
    await home.display_snapshot()
    await home.display.task
    assert calls == [key] and not home.display.pending('light')
    h.row('light')['values'][key] = True
    assert not values[key].row['value']
    await home.snapshot()
    assert values[key].row['value'] is True
    h.uid = 'different-owner'
    await home.display_snapshot(warm=False)
    assert not home.display.samples


@pytest.mark.asyncio
async def test_switch_mode_survives_normal_poll_alignment_but_expires_on_loss(household, monkeypatch):
    h = household
    switch = h.row("switch")
    key = "prop.7.3"
    switch["spec"][key] = dict(
        type_name="switch-mode", service_type_name="outlet", format="uint8", readable=True, notify=True,
        value_list=[{"name": "wired", "value": 1}, {"name": "wireless", "value": 2}],
    )
    switch["values"][key] = 1
    await h.grants()
    await h.adapter.display_snapshot(warm=False)
    h.adapter._receive(dict(kind="open", stream_id=str(uuid4()), seq=0, scope=h.adapter.scope,
                            property_reports="miot_proxy", cloud_connected=True))
    now = 100.
    monkeypatch.setattr("homeplane.miloco_display.time", SimpleNamespace(monotonic=lambda: now))
    display = h.adapter.display

    async def visible(*, warm=True):
        snapshot, controls = await h.core.display_snapshot(warm=warm, reuse=True)
        return any(controls[t].kind == "switch" for t in snapshot.action_targets)

    # 首批在可见窗口的整十秒检查后 1.5 秒交付；第二次检查时样本仅 18.5 秒。
    await visible()
    now = 101.5
    await display.task
    first = display.task
    now = 110.
    assert await visible() and display.task is first
    now = 120.
    assert await visible()
    now = 121.5
    await display.task
    # 第三次检查后的在途读尚未返回，此时其他设备触发了全屋重绘。
    gate = asyncio.Event()

    async def upstream(req):
        if req.url.path.endswith('/status'):
            await gate.wait()
        return await h.serve(req)

    h.settings.transport = httpx.MockTransport(upstream)
    try:
        now = 130.
        assert await visible()
        now = 131.6
        assert await visible(warm=False)
        assert not display.pending("switch")
    finally:
        gate.set()
        await display.task
    # 超过原来的 30 秒仍要撤掉资格，不能拿上一次的模式继续控制。
    now = 151.5
    assert not await visible(warm=False)
    assert display.pending("switch")
    switch["values"][key] = 2
    await visible()
    await display.task
    assert not await visible(warm=False)
    assert not display.pending("switch")


@pytest.mark.asyncio
async def test_cancel_background_read_when_household_closes(household):
    h, home = household, household.adapter
    started = asyncio.Event()

    async def upstream(req):
        if req.url.path.endswith('/status'):
            started.set()
            await asyncio.Event().wait()
        return await h.serve(req)

    h.settings.transport = httpx.MockTransport(upstream)
    await home.display_snapshot()
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(home.close(), 2)
    assert home.display.task.done() and not home.display.samples


@pytest.mark.asyncio
async def test_large_device_delivers_power_before_bounded_serial_chunks(household):
    h = household
    lamp = h.row('light')
    for i in range(4, 41):
        lamp['spec'][f'prop.7.{i}'] = lamp['spec']['prop.7.2'].copy()
        lamp['values'][f'prop.7.{i}'] = 20
    groups = []
    running = False

    async def upstream(req):
        nonlocal running
        if not req.url.path.endswith('/light/status'):
            return await h.serve(req)
        assert not running
        running = True
        groups.append(req.url.params['iid'].split(','))
        await asyncio.sleep(0)
        running = False
        return await h.serve(req)

    h.settings.transport = httpx.MockTransport(upstream)
    await h.adapter.display_snapshot()
    await h.adapter.display.task
    assert groups[0] == ['prop.7.1'] and list(map(len, groups)) == [1, 16, 16, 7]
    assert set(h.adapter.display.samples['light']) == set(lamp['values'])


@pytest.mark.asyncio
async def test_only_revision_is_streamed_and_disconnect_invalidates_inflight(household):
    h = household
    home = h.adapter
    router = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []), None, SimpleNamespace())
    await home.display_snapshot(warm=False)
    route = next(route for route in router.routes if getattr(route, 'path', None) == '/api/home/updates')
    response = await route.endpoint()
    stream = response.body_iterator
    try:
        first = await anext(stream)
        assert first == f'data: {home.display.revision}\n\n'
        home._receive(dict(kind='open', stream_id=str(uuid4()), seq=0, scope=home.scope))
        h.push('switch', 'prop.7.1', True)
        current = await asyncio.wait_for(anext(stream), 2)
        assert first != current and current == f'data: {home.display.revision}\n\n'
        home._receive(dict(kind='availability', did='switch', online=False,
                           stream_id=home.connection_id, seq=h.seq+1, scope=home.scope))
        assert 'switch' not in home.display.samples and not home.display.pending('switch')
        await home.close()
        assert await anext(stream, None) is None
    finally:
        await stream.aclose()
        await router.home_owner.close()


@pytest.mark.asyncio
async def test_first_revision_after_idle_is_immediate_and_bursts_end_on_latest(household):
    h = household
    router = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []), None, SimpleNamespace())
    display = h.adapter.display
    route = next(r for r in router.routes if getattr(r, 'path', None) == '/api/home/updates')
    stream = (await route.endpoint()).body_iterator
    try:
        await anext(stream)
        display.signal()
        # 用事件循环轮次验证首个变化没有等待计时器，不依赖机器负载。
        started = time.monotonic()
        first = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        immediate = first.done()
        assert await first == f'data: {display.revision}\n\n'
        assert immediate
        display.signal()
        later = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        for _ in range(50):
            display.signal()
        assert await later == f'data: {display.revision}\n\n'
        assert time.monotonic() - started >= .39
    finally:
        await stream.aclose()
        await router.home_owner.close()


@pytest.mark.asyncio
async def test_navigation_cancelling_catalog_does_not_disconnect_active_home(household):
    h = household
    home = h.adapter
    await home.display_snapshot(warm=False)
    home._receive(dict(kind='open', stream_id=str(uuid4()), seq=0, scope=home.scope))
    before = (home.scope, home.connection_id, home.health(), home.display.binding)
    started = asyncio.Event()

    async def pause(req):
        started.set()
        await asyncio.Event().wait()

    h.settings.transport = httpx.MockTransport(pause)
    task = asyncio.create_task(home.display_snapshot())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert home.health()['transport'] == 'online'
    assert before == (home.scope, home.connection_id, home.health(), home.display.binding)


@pytest.mark.asyncio
async def test_scoped_secondary_reads_check_scope_and_response_membership(household):
    h, home = household, household.adapter
    await home.display_snapshot(warm=False)
    h.devices.property_channel = (h.devices._origin, home.scope)
    plan = {did: ['prop.7.1'] for did in ('light', 'switch')}
    mode = 'ok'

    async def upstream(req):
        assert req.url.path.endswith('/friday/device/status-batch')
        assert req.url.params['sync'] == ('true' if mode == 'ok' else 'false')
        assert json.loads(req.content) == plan
        data = (await h.serve(req)).json()
        data['data']['devices']['switch']['properties'][0]['route'] = 'cloud'
        if mode == 'wrong':
            data['data']['scope'] = 'other'
        if mode == 'missing':
            del data['data']['devices']['light']
        return httpx.Response(200, json=data)

    h.settings.transport = httpx.MockTransport(upstream)
    async with h.devices.display_reader(*home.display.binding) as read:
        result = await read.batch(plan, sync=True)
        assert result['switch'][0]['value'] is False
        for mode in ('wrong', 'missing'):
            with pytest.raises(MilocoError, match='invalid_response'):
                await read.batch(plan, sync=False)
        assert not read.fallbacks
        with pytest.raises(MilocoError, match='not_readable'):
            await read.batch({'light': ['prop.8.9']}, sync=False)


@pytest.mark.asyncio
async def test_display_learns_routes_without_reusing_values_across_a_gap(household):
    from tests.miloco_household_fixture import device

    h, service, model = household, household.devices, household.adapter.display
    h.rows = [device('switch', did=str(i)) for i in range(15)] + [device('fan')]
    slow = ('fan', 'prop.7.2')
    calls = []
    blocked, release = asyncio.Event(), asyncio.Event()

    async def upstream(req):
        response = await h.serve(req)
        if not req.url.path.endswith('status-batch'):
            return response
        assert req.url.params['sync'] == 'false'
        body = response.json()
        plan = json.loads(req.content)
        calls.append([(did, key) for did, keys in plan.items() for key in keys])
        if slow in calls[-1] and lag:
            blocked.set()
            await release.wait()
        for did, reply in body['data']['devices'].items():
            for row in reply['properties']:
                row['route'] = 'cloud' if (did, row['iid']) == slow and fallback else 'local'
        return httpx.Response(200, json=body)

    async def refresh():
        model.clear()
        catalog = await service.catalog()
        service.property_channel = (service._origin, catalog['scope'])
        model.bind(catalog, service.display_credential)
        model.refresh(service, continuous=True, excluded=set())

    h.settings.transport = httpx.MockTransport(upstream)
    fallback, lag = True, False
    await refresh()
    await model.task
    assert len(calls) == 1 and len(calls[0]) == 17
    keys = calls.pop()
    h.row('fan')['values']['prop.7.1'] = True
    fallback, lag = False, True
    try:
        await refresh()
        await asyncio.wait_for(blocked.wait(), 1)
        if not model.samples['fan']:
            await asyncio.wait_for(model.changed.wait(), 1)
        assert not model.task.done() and len(calls) == 2 and [slow] in calls
        assert sorted(calls[0]+calls[1]) == sorted(keys)
        assert sum(map(len, model.samples.values())) == 16
        assert model.samples['fan']['prop.7.1'].row == dict(iid='prop.7.1', value=True, code=0)
        assert slow[1] not in model.samples['fan']
        model.apply('fan', dict(iid=slow[1], value=50, code=0), time.monotonic())
    finally:
        release.set()
        await model.task
    assert model.samples['fan'][slow[1]].row['value'] == 50
    calls.clear()
    fallback, lag = True, False
    await refresh()
    await model.task
    assert calls == [keys]
    calls.clear()
    h.uid = 'other-resident'
    await refresh()
    await model.task
    assert calls == [keys]


@pytest.mark.asyncio
async def test_known_fallbacks_do_not_fill_all_slots_or_combine_unrelated_gateway_timeouts():
    from contextlib import asynccontextmanager
    from homeplane.miloco_display import DisplayReadings

    model = DisplayReadings()
    key = 'prop.2.1'
    spec = {key: dict(type_name='temperature', readable=True)}
    devices = [dict(did=str(n), home_id='home', spec=spec, addressable=True, online=True) for n in range(80)]
    model.bind(dict(scope='scope', devices=devices), 'credential')
    misses = {str(n) for n in range(0, 80, 16)}
    last, resume = asyncio.Event(), asyncio.Event()
    waiting = []

    @asynccontextmanager
    async def reader(*args):
        async def read(*args, **kwargs):
            pytest.fail('不应逐台重读')

        async def batch(plan, *, sync):
            if misses.intersection(plan):
                assert len(plan) == 1 and not sync
                waiting.extend(plan)
                if len(waiting) == 4:
                    assert model.samples['79']
                    last.set()
                await resume.wait()
            return {did: [dict(iid=key, code=0, value=20)] for did in plan}

        read.batch = batch
        read.fallbacks = {(did, key) for did in misses}
        yield read

    try:
        model.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded=set())
        await asyncio.wait_for(last.wait(), 1)
        assert len(waiting) == 4 and sum(map(len, model.samples.values())) == 75
        resume.set()
        await asyncio.wait_for(model.task, 1)
        assert sorted(waiting) == sorted(misses) and all(not model.pending(d['did']) for d in devices)
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_slow_large_device_does_not_hold_other_backfill_or_overwrite_push():
    from homeplane.miloco_display import DisplayReadings
    from contextlib import asynccontextmanager

    display = DisplayReadings()
    plan = {did: [f'prop.2.{n}' for n in range(count)] for did, count in [('large', 102), ('small', 4)]}
    devices = [dict(did=d, home_id='home', online=True, addressable=True,
                    spec={iid: dict(readable=True, service_type_name='switch',
                                    type_name='on', format='bool') for iid in keys}) for d, keys in plan.items()]
    display.bind(dict(scope='scope', devices=devices), 'credential')
    slow, fast = asyncio.Event(), asyncio.Event()
    calls = {}

    @asynccontextmanager
    async def reader(*args):
        async def read(did, iids, *, home_id):
            assert len(iids) == 1
            return [dict(iid=iids[0], code=0, value=1)]

        async def batch(parts, *, sync):
            calls[sync] = parts
            if sync:
                fast.set()
            else:
                await slow.wait()
            return {d: [dict(iid=i, code=0, value=1) for i in keys] for d, keys in parts.items()}

        read.batch = batch
        yield read

    try:
        display.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded=set())
        await asyncio.wait_for(fast.wait(), 1)
        assert display.samples['small']['prop.2.2'].row['value'] == 1
        display.apply('large', dict(iid='prop.2.8', code=0, value=2), time.monotonic())
        slow.set()
        await display.task
        assert calls == {False: {'large': plan['large'][1:]}, True: {'small': plan['small'][1:]}}
        assert display.samples['large']['prop.2.8'].row['value'] == 2
        assert len(display.samples['large']) == 102
    finally:
        await display.close()


@pytest.mark.asyncio
async def test_interaction_inventory_uses_current_grants_without_strict_snapshot(household, monkeypatch):
    from homeplane.embodied.household import DeviceCommands

    h = household
    await h.grants()
    commands = DeviceCommands(h.core, asyncio.Lock())
    strict, strict_calls = h.core.snapshot, []

    async def record_strict():
        strict_calls.append(True)
        return await strict()

    monkeypatch.setattr(h.core, 'snapshot', record_strict)
    visible = await commands.inventory(display=True)
    await h.adapter.display.task
    actions = {i['id']: i['actions'] for i in visible if i['controllable']}
    assert actions and all(actions.values())
    assert not strict_calls and not h.adapter.household_controls
    actual = await commands.inventory()
    assert strict_calls == [True]
    assert actions == {i['id']: i['actions'] for i in actual if i['controllable']}
    await h.grants(False)
    assert not any(i['controllable'] for i in await commands.inventory(display=True))
    assert strict_calls == [True]


@pytest.mark.asyncio
async def test_zone_summary_preserves_detail_push_and_reconciles_only_stale_readings():
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime

    from homeplane.miloco_display import DisplayReadings

    model = DisplayReadings()
    spec = {f'prop.{zone}.{i}': dict(type_name=name, readable=True, notify=True)
            for zone in range(2, 35) for i, name in enumerate(
                ['occupancy-status', 'has-someone-duration', 'no-one-duration'], 1)}
    for i, name in enumerate(['illumination', 'on', 'enable-switch'], 4):
        spec[f'prop.2.{i}'] = dict(type_name=name, readable=True, notify=True)
    sensor = dict(did='sensor', home_id='home', online=True, addressable=True, spec=spec)
    model.bind(dict(scope='scope', devices=[sensor]), 'credential')
    assert len(spec) == 102 and set(model.summary['sensor']) == {'prop.2.1', 'prop.2.4', 'prop.2.5'}
    calls = []

    @asynccontextmanager
    async def reader(*args):
        async def read(did, keys, **kwargs):
            calls.extend(keys)
            return [dict(iid=i, code=0, value=1) for i in keys]
        yield read

    def refresh():
        model.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded=set())

    try:
        refresh()
        await model.task
        assert calls == ['prop.2.1', 'prop.2.4', 'prop.2.5']
        calls.clear()
        now = datetime.now(UTC)
        for iid in ['prop.34.1', 'prop.2.1']:
            model.push('sensor', iid, (2, now, 'iot_push', 2, now), spec[iid])
        assert len(model.read(sensor)[0]) == 4
        sample = model.samples['sensor']['prop.2.4']
        model.samples['sensor']['prop.2.4'] = replace(sample, received=time.monotonic()-21)
        refresh()
        await model.task
        assert calls == ['prop.2.4']
        assert model.samples['sensor']['prop.34.1'].row['value'] == 2
        model.availability('sensor', False)
        assert not model.read(sensor)[0]
    finally:
        await model.close()


@pytest.mark.parametrize("code", [-704010000, -704002000])
def test_denied_property_does_not_penalize_other_properties_or_follow_a_new_scope(code):
    from datetime import UTC, datetime

    from homeplane.miloco_display import DisplayReadings

    model = DisplayReadings()
    key = 'prop.2.1'
    spec = dict(readable=True, type_name='temperature')
    sensor = dict(did='sensor', online=True, addressable=True, spec={key: spec})
    catalog = dict(scope='scope', devices=[sensor])
    model.bind(catalog, 'credential')
    for _ in range(10):
        model.apply('sensor', dict(iid=key, code=code), time.monotonic()-31)
    assert 895 < model.failures['sensor'][key][1] - time.monotonic() <= 900
    assert not model.read(sensor)[0] and not model.pending('sensor')
    now = datetime.now(UTC)
    model.push('sensor', key, (18, now, 'iot_push', 1, now), spec)
    assert not model.failures['sensor'] and model.read(sensor)[0][0]['value'] == 18
    model.apply('sensor', dict(iid=key, code=code), time.monotonic())
    model.bind(catalog, 'different')
    assert not model.failures and model.pending('sensor')


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_gateway_groups_and_an_older_bridge_fall_back_without_losing_sensors(supported):
    from contextlib import asynccontextmanager

    from homeplane.miloco_display import DisplayReadings

    model = DisplayReadings()
    spec = {'prop.2.1': dict(readable=True, type_name='temperature')}
    devices = [dict(did=str(n), online=True, addressable=True, home_id='home', spec=spec) for n in range(33)]
    model.bind(dict(scope='scope', devices=devices), 'credential')
    batches, calls = [], []

    @asynccontextmanager
    async def reader(*args):
        async def read(did, keys, **kwargs):
            calls.append(did)
            return [dict(iid=i, code=0, value=20) for i in keys]

        async def batch(plan, *, sync):
            assert not sync
            batches.append(len(plan))
            if not supported:
                raise MilocoError('miloco_batch_unavailable')
            return {did: [dict(iid=i, code=0, value=20) for i in keys] for did, keys in plan.items()}

        read.batch = batch
        yield read

    try:
        model.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded=set())
        await model.task
        assert sorted(batches) == [1, 16, 16]
        assert len(calls) == (0 if supported else 33)
        assert all(model.read(d)[0][0]['value'] == 20 for d in devices)
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_control_version_preserves_power_changes_without_unrelated_diagnostics(household):
    h = household
    lamp = h.row('light')
    key = 'prop.7.90'
    lamp['spec'][key] = dict(lamp['spec']['prop.7.2'], type_name='usage-duration', writeable=False)
    lamp['values'][key] = 8

    async def version():
        await h.adapter.snapshot()
        return next(target.entity.state_version for target in h.adapter.household_controls.values()
                    if target.did == 'light')

    before = await version()
    lamp['values'][key] = 14
    assert before == await version()
    lamp['values']['prop.7.1'] = not lamp['values']['prop.7.1']
    assert before != await version()


@pytest.mark.asyncio
async def test_view_delta_is_per_window_and_rechecks_source_freshness_and_permissions(household, monkeypatch):
    from homeplane import miloco_home

    h = household
    await h.grants()
    await h.start_stream()
    home = h.adapter
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    projected = []
    original = miloco_home._project_device

    def track(scope, device, *args):
        projected.append(device['did'])
        return original(scope, device, *args)

    async def view(known=None):
        return json.loads(await owner.display_bytes(passive=True, known=known))

    monkeypatch.setattr(miloco_home, '_project_device', track)
    try:
        initial = await view()
        token = initial['display_token']
        assert initial['control_count'] and len(projected) == 3
        projected.clear()
        same, new = await asyncio.gather(view(token), view())
        assert same['display_base'] == same['display_token'] == token
        assert same['changed'] == [] and 'devices' not in same and not projected
        assert new['devices'] == initial['devices']
        h.push('light', 'prop.7.1', True)
        updated = await view(token)
        assert projected == ['light']
        assert len(updated['changed']) == 1
        assert updated['display_token'] != token
        late = await view(token)
        assert late['display_base'] == token and late['changed'] == updated['changed']
        assert late['display_token'] == updated['display_token']
        assert (await view())['devices'] != initial['devices']
        projected.clear()
        # 不发事件也要撤掉自然过期的值，不能靠新的页面时间戳给旧状态续期。
        samples = home.display.samples['light']
        samples['prop.7.1'] = replace(samples['prop.7.1'], received=time.monotonic()-31)
        home.display.retry_after = time.monotonic()+5
        expired = await view(updated['display_token'])
        assert projected == ['light'] and len(expired['changed']) == 1
        assert expired['changed'][0] != updated['changed'][0]
        await h.grants(False)
        revoked = await view(expired['display_token'])
        assert revoked['control_count'] == 0 and all(not d['controls'] for d in revoked['devices'])
        home._disconnect_stream()
        reset = await view(revoked['display_token'])
        assert 'display_base' not in reset and reset['display_token'] != revoked['display_token']
        assert 'display_token' not in json.loads(await owner.display_bytes(passive=False, known=reset['display_token']))
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_cards_encode_only_changed_rows_but_recheck_style_and_control_authority(household, monkeypatch):
    from homeplane import home_experience, home_presentation
    from homeplane.miloco_device_access import MilocoAccess

    h = household
    await h.grants()
    await h.start_stream()
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    original = home_experience._json_bytes
    written = []

    def encode(value):
        if isinstance(value, dict) and 'controls' in value:
            written.append(value['id'])
        return original(value)

    async def read(token=None):
        written.clear()
        return json.loads(await owner.display_bytes(passive=True, known=token))

    def lamp_power(rows):
        return next(c for d in rows for ctrl in d['controls'] for c in ctrl['capabilities']
                    if c['name'] == 'light.set')

    monkeypatch.setattr(home_experience, '_json_bytes', encode)
    monkeypatch.setattr(h.adapter.display, 'refresh', lambda *args, **kwargs: None)
    try:
        first = await read()
        lamp = next(r for r in first['devices'] if r['kind'] == 'light')
        assert len(written) == 2 and lamp_power([lamp])['maximum'] == 255
        assert (await read())['devices'] == first['devices'] and not written
        h.push('light', 'prop.7.1', True)
        delta = await read(first['display_token'])
        assert written == [lamp['id']] and delta['changed'][0]['controls'][0]['value'] == 'on'
        # 不更改设备的读数，直接切换外观。
        profile = home_presentation.Profile(overrides={lamp['id']: {'fixture': 'pendant'}})
        monkeypatch.setattr(home_presentation, 'load', lambda: profile)
        restyled = await read()
        assert written == [lamp['id']]
        assert next(d for d in restyled['devices'] if d['id'] == lamp['id'])['presentation']['fixture'] == 'pendant'
        # 本地仅撤销调光，开关仍可操作。权限变化会重建目录并要求新样本。
        spec = h.adapter.display.devices['light']['spec']['prop.7.2']
        MilocoAccess(h.settings.path.parent).grant(h.adapter.scope, 'light', 'prop.7.2', spec['revision'], False)
        await read()
        h.push('light', 'prop.7.1', True)
        limited = await read()
        assert lamp_power(limited['devices'])['maximum'] is None
        # 目录和样本都没变化，失去本地执行锁也必须撤掉操作。
        h.core.actions.close()
        readonly = await read(limited['display_token'])
        assert readonly['control_count'] == 0 and not any(d['controls'] for d in readonly['devices'])
        h.adapter._disconnect_stream()
        assert not h.adapter.display.projections
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_resume_with_stopped_monotonic_clock_expires_reports_and_refreshes_summary(household, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from homeplane import miloco_display

    h = household
    await h.grants()
    await h.start_stream()
    display = h.adapter.display
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    try:
        first = json.loads(await owner.display_bytes(passive=True))
        switch = display.devices['switch']
        display.apply('switch', dict(iid='prop.7.1', code=0, value=True), time.monotonic())
        await owner.display_bytes(passive=True)
        assert display.read(switch)[0][0]['value'] is True
        with monkeypatch.context() as m:
            # 只推进挂钟，覆盖真实推送和主动读回两种时间来源。
            future = datetime.now(UTC) + timedelta(hours=8)
            m.setattr(miloco_display, 'datetime', SimpleNamespace(now=lambda tz: future))
            assert display.pending('switch') and not display.read(switch)[0]
            assert display.pending('light') and not display.read(display.devices['light'])[0]
            stale = json.loads(await owner.display_bytes(passive=True, known=first['display_token']))
            assert all(d['available'] is None for d in stale['changed']) and len(stale['changed']) == 2
            await display.task
            assert not display.pending('switch') and display.read(switch)[0][0]['value'] is False
            assert not display.pending('light')
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_slow_windows_merge_net_changes_and_fall_back_outside_history(household, monkeypatch):
    h = household
    await h.grants()
    await h.start_stream()
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    monkeypatch.setattr(h.adapter.display, 'refresh', lambda *args, **kwargs: None)

    async def read(token=None):
        return json.loads(await owner.display_bytes(passive=True, known=token))

    try:
        first = await read()
        original = first['display_token']
        h.push('light', 'prop.7.1', True)
        light = await read(original)
        h.push('switch', 'prop.7.1', True)
        slow, fast, full = await asyncio.gather(read(original), read(light['display_token']), read())
        assert slow['display_base'] == original and fast['display_base'] == light['display_token']
        assert len(slow['changed']) == 2 and len(fast['changed']) == 1
        assert slow['display_token'] == fast['display_token'] == full['display_token']
        changes = {d['id']: d for d in slow['changed']}
        assert [changes.get(d['id'], d) for d in first['devices']] == full['devices']
        assert (await read('unknown'))['devices'] == full['devices']
        for i in range(12):
            h.push('light', 'prop.7.1', bool(i % 2))
            await read()
        assert 'devices' in await read(original)
        assert 'devices' in await read(full['display_token'])
        current = (await read())['display_token']
        h.adapter._disconnect_stream()
        assert 'display_base' not in await read(current)
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_stream_reset_during_local_status_revalidates_before_publishing(household):
    h = household
    await h.grants()
    await h.start_stream()
    reset = False

    async def status():
        if reset:
            h.adapter._receive(dict(kind='gap', scope=h.adapter.scope, reason='catalog_changed'))
            await h.grants(False)
        return dict(camera_sessions=[{'camera': 'test', 'state': 'stopped'}])

    camera = dict(id='test', name='合成设备', room='合成房间')
    embodied = SimpleNamespace(cameras=lambda: [camera], status=status, coverage_status=status)
    owner = create_router(h.core, asyncio.Lock(), h.settings, embodied, None, SimpleNamespace()).home_owner
    try:
        first = json.loads(await owner.display_bytes(passive=True))
        assert first['control_count']
        reset = True
        after = json.loads(await owner.display_bytes(passive=True, known=first['display_token']))
        assert 'display_base' not in after and after['display_token'] != first['display_token']
        assert after['connected'] and not after['control_count']
        assert next(d for d in after['devices'] if d['id'] == 'test')['camera_state'] == 'stopped'
        assert all(not d['controls'] for d in after['devices'])
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_automation_catalog_never_waits_for_coverage_and_passive_timeout_recovers(household):
    h = household
    await h.grants()
    await h.start_stream()
    calls, cancelled = [], asyncio.Event()

    async def status():
        calls.append(True)
        if len(calls) == 1:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return dict(camera_sessions=[{'camera': 'test', 'state': 'stopped'}])

    camera = dict(id='test', name='合成设备', room='合成房间')
    embodied = SimpleNamespace(cameras=lambda: [camera], coverage_status=status)
    owner = create_router(h.core, asyncio.Lock(), h.settings, embodied, None, SimpleNamespace()).home_owner
    try:
        editor = json.loads(await asyncio.wait_for(owner._encode_overview(passive=True, automation=True), 2))
        assert editor['automation_catalog']['entities'] and editor['control_count'] and not calls
        first = json.loads(await asyncio.wait_for(owner.display_bytes(passive=True), 2))
        assert first['control_count'] and cancelled.is_set()
        assert next(d for d in first['devices'] if d['id'] == 'test')['camera_state'] == 'unknown'
        after = json.loads(await owner.display_bytes(passive=True))
        assert next(d for d in after['devices'] if d['id'] == 'test')['camera_state'] == 'stopped'
    finally:
        await owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", ["authorization", "close", "scope"])
async def test_newly_online_device_progresses_during_slow_read_and_both_retire(reset):
    from contextlib import asynccontextmanager
    from homeplane.miloco_display import DisplayReadings

    display = DisplayReadings()
    iid = "prop.2.1"
    devices = [dict(did=did, home_id="home", online=True, addressable=True,
                    spec={iid: dict(type_name="temperature", readable=True)})
               for did in ("slow", "fast", "other", "excluded")]
    catalog = dict(scope="scope", devices=devices)
    display.bind(catalog, "credential")
    for d in devices[1:]:
        display.apply(d["did"], dict(iid=iid, code=0, value=12), time.monotonic())
    calls = []
    entered, ready, fail = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def reader(*args):
        async def read(did, keys, **kwargs):
            calls.append(did)
            if did == "slow":
                entered.set()
                await asyncio.Future()
            if did == "other":
                ready.set()
                await fail.wait()
                raise MilocoError("miloco_authorization_required")
            return [dict(iid=iid, code=0, value=21)]
        yield read

    def refresh():
        display.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded={"excluded"})

    try:
        refresh()
        first = display.task
        await asyncio.wait_for(entered.wait(), 2)
        for d in devices[1:]:
            display.availability(d["did"], True)
        for _ in range(20):
            refresh()
        second = display.task
        await asyncio.wait_for(ready.wait(), 2)
        assert display.read(devices[1])[0][0]["value"] == 21
        assert not first.done() and not second.done()
        assert sorted(calls) == ["fast", "other", "slow"]
        if reset == "scope":
            display.bind(dict(catalog, scope="other"), "credential")
        elif reset == "authorization":
            fail.set()
        else:
            await display.close()
        await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 2)
        assert first.cancelled() and not display.samples
        assert second.cancelled() == (reset != "authorization")
    finally:
        await display.close()


@pytest.mark.asyncio
async def test_queued_batch_filters_new_reports_replacements_and_isolates_timeouts():
    from contextlib import asynccontextmanager
    from homeplane.miloco_display import DisplayReadings

    display = DisplayReadings()
    iid = "prop.2.1"
    devices = [dict(did=str(i), home_id="home", online=True, addressable=True,
                    spec={iid: dict(type_name="temperature", readable=True)}) for i in range(33)]
    display.bind(dict(scope="s", devices=devices), "credential")
    batches = []

    @asynccontextmanager
    async def reader(*args):
        async def read(*args, **kwargs):
            pytest.fail("不应退回逐台读取")

        async def batch(part, *, sync):
            batches.append(set(part))
            if "2" in part:
                raise httpx.ReadTimeout("模拟超时")
            return {did: [dict(iid=iid, code=0, value=23)] for did in part}

        read.batch = batch
        yield read

    try:
        display.refresh(SimpleNamespace(display_reader=reader), continuous=True, excluded=set())
        display.apply("0", dict(iid=iid, code=0, value=21), time.monotonic())
        display.availability("1", False)
        display.availability("1", True)
        await display.task
        assert sorted(map(len, batches)) == [1, 14, 16]
        assert {"0", "1"}.isdisjoint(set.union(*batches))
        assert display.read(devices[0])[0][0]["value"] == 21
        assert display.pending("1") and display.pending("2")
        assert display.read(devices[-1])[0][0]["value"] == 23
    finally:
        await display.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['normal', 'reports', 'different_home', 'gap', 'cancel', 'failure'])
async def test_slow_catalog_keeps_receiving_and_commits_in_order(household, outcome):
    h, home = household, household.adapter
    await h.start_stream()
    queue = asyncio.Queue()
    delivered, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests = []
    initial = home.scope

    async def changes():
        while True:
            yield await queue.get()
            delivered.set()

    async def delayed(request):
        if request.url.path.endswith('/user_info'):
            requests.append(request.method)
            if len(requests) == 1:
                waiting.set()
                await release.wait()
                if outcome == 'failure':
                    return httpx.Response(503)
        return await h.serve(request)

    h.devices.changes = changes
    h.settings.transport = httpx.MockTransport(delayed)
    await home.subscribe(event_sink=h.core.store.append_events)
    first = asyncio.create_task(home.property_reports('light', scope=initial, home_id=h.home)
                                if outcome == 'reports' else home.display_snapshot(warm=False))
    tasks = [first]
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        frame = dict(kind='property', scope=initial, stream_id=home.connection_id, seq=h.seq + 1,
                     did='light', iid='prop.7.1', value=True, source='iot_push', received_at_ms=int(time.time()*1000))
        if outcome == 'gap':
            frame.update(kind='gap', reason='sequence_gap')
        await queue.put(frame)
        await asyncio.wait_for(delivered.wait(), 2)
        assert not first.done()
        if outcome != 'gap':
            assert home._reports['light', 'prop.7.1'][0] is True
        if outcome == 'different_home':
            h.uid = 'new-resident'
        if outcome == 'normal':
            tasks.append(asyncio.create_task(home.display_snapshot(warm=False)))
            await asyncio.sleep(0)
            assert requests == ['GET'] and not tasks[-1].done()
        if outcome == 'cancel':
            first.cancel()
        release.set()
        if outcome == 'failure':
            with pytest.raises(MilocoError):
                await first
        elif outcome == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
        if outcome in ('normal', 'reports', 'cancel'):
            assert home.scope == initial and home.connection_id
            assert home.display.samples['light']['prop.7.1'].row['value'] is True
            if outcome == 'reports':
                assert first.result()['reports'] == []
            if outcome == 'normal':
                assert requests == ['GET', 'GET']
        else:
            assert not home._reports and not home.connection_id
            assert not home.display.samples
            if outcome == 'different_home':
                assert home.scope != initial
        assert not h.calls
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["push", "membership", "scope", "gap", "cancel"])
async def test_sampling_does_not_block_live_push_and_old_results_cannot_reset_new_scope(household, change):
    house = household
    home = house.adapter
    await house.start_stream()
    queue = asyncio.Queue()
    handled, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def changes():
        while True:
            yield await queue.get()
            handled.set()

    async def delayed(request):
        response = await house.serve(request)
        if request.url.path.endswith("/status-batch"):
            started.set()
            await release.wait()
        return response

    house.settings.transport = httpx.MockTransport(delayed)
    house.devices.changes = changes
    await home.subscribe(event_sink=house.core.store.append_events)
    pending = asyncio.create_task(home.snapshot())
    try:
        await asyncio.wait_for(started.wait(), 2)
        frame = dict(kind="property", scope=home.scope, stream_id=home.connection_id, seq=house.seq+1,
                     did="light", iid="prop.7.1", value=True, source="iot_push", received_at_ms=int(time.time()*1000))
        if change == "gap":
            frame.update(kind="gap", reason="sequence_gap")
        if change == "membership":
            frame.update(kind="availability", online=False)
        await queue.put(frame)
        await asyncio.wait_for(handled.wait(), 2)
        if change == "scope":
            house.uid = "replacement"
        await asyncio.wait_for(home.display_snapshot(warm=False), 2)
        assert not pending.done()
        current_scope = home.scope
        if change == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        elif change == "membership":
            release.set()
            snapshot = await pending
            assert "light" in home.display.blocked and "light" not in home.display.samples
            assert any(o.transport_health == "offline" for o in snapshot.observations)
            assert home.display.samples["switch"]["prop.7.1"].row["value"] is False
        elif change == "push":
            assert home.display.samples["light"]["prop.7.1"].row["value"] is True
            release.set()
            snapshot = await pending
            assert any(o.entity_id.endswith(":prop.7.1") and o.value is True
                       and o.ingest_source == "miloco:iot_push" for o in snapshot.observations)
            assert home.display.samples["light"]["prop.7.1"].row["value"] is True
            assert home._reports["light", "prop.7.1"][0] is True
        else:
            release.set()
            with pytest.raises(ValueError, match="miloco_scope_changed"):
                await pending
            if change == "scope":
                assert home.scope != frame["scope"] and not home.display.samples
            if change == "gap":
                assert not home.connection_id and not home.display.samples
        assert home.health()["transport"] == "online" and current_scope == home.scope
        assert not house.calls
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("notice", ["same", "conflict", "future"])
async def test_notice_between_two_device_replies_preserves_only_matching_state(household, monkeypatch, notice):
    """灯先读完，插座尚未返回时收到灯的推送。"""
    from contextlib import asynccontextmanager
    from datetime import timedelta

    await household.start_stream()
    home = household.adapter
    reader = household.devices.snapshot_reader
    light_read = asyncio.Event()

    @asynccontextmanager
    async def staggered(*args, **kwargs):
        async with reader(*args, **kwargs) as read:
            async def sample(did, *args, **kwargs):
                rows = await read(did, *args, **kwargs)
                if did == "light":
                    light_read.set()
                if did == "switch":
                    await asyncio.wait_for(light_read.wait(), 1)
                    # 上游只给毫秒精度，确保报告进入下一个毫秒。
                    await asyncio.sleep(0.005)
                    household.push("light", "prop.7.1", notice == "conflict", age=-5 if notice == "future" else 0)
                return rows

            yield sample

    monkeypatch.setattr(household.devices, "snapshot_reader", staggered)
    snapshot = await home.snapshot()
    report = home._reports["light", "prop.7.1"]
    states = [s for s in snapshot.states if s.id.endswith(":light.state") and s.quality == "healthy"]
    assert not household.calls
    if notice != "same":
        assert not states
    else:
        assert len(states) == 1
        state, = states
        assert state.value == "off"
        assert report[1] <= state.as_of <= snapshot.generated_at
        assert state.valid_until == report[1] + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_delivery_rechecks_projected_samples_without_reloading(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from homeplane import home_experience

    monkeypatch.setattr('homeplane.embodied.paths.configuration', lambda: {'cameras': []})
    h = Household(tmp_path, ['light', 'switch', 'sensor'])
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    try:
        await h.grants()
        await h.start_stream()
        display = h.adapter.display
        display.retry_after = time.monotonic() + 60
        await owner.display_bytes(passive=True)
        h.adapter._reports.clear()
        display.samples.clear()
        display.projections.clear()
        h.push('sensor', 'prop.7.1', 27, age=20)
        h.push('light', 'prop.7.1', True, age=20)
        h.push('switch', 'prop.7.1', True)
        deliver = await owner._encode_overview(passive=True, frames=True)
        original = json.loads(deliver(None, False))
        token = original['display_token']
        old = next(r for d in original['devices'] for r in d['readings'] if r['available'] and r['value'] == 27)
        # 迟到的送达不能拿同属性较新的样本来延长旧值，且不得重读目录。
        h.push('sensor', 'prop.7.1', 28)
        h.calls.clear()
        with monkeypatch.context() as m:
            m.setattr(home_experience, 'datetime', SimpleNamespace(
                now=lambda tz: datetime.now(tz) + timedelta(seconds=15)))
            delayed = json.loads(deliver(token, False))
            full = json.loads(deliver(None, False))
        assert not h.calls and delayed['display_base'] == token
        assert delayed['display_token'] != token and delayed['display_token'] == full['display_token']
        assert len(delayed['changed']) == 2
        missing = next(r for d in delayed['changed'] for r in d['readings'] if r['id'] == old['id'])
        assert not missing['available'] and missing['value'] is None
        controls = [c for d in full['devices'] for c in d['controls']]
        assert any(c['pending'] and not c['available'] and not c['attributes'] and c['value'] is None
                   for c in controls if c.get('pending'))
        assert any(c['available'] and c['value'] == 'on' for c in controls)
        latest = json.loads(await owner.display_bytes(passive=True, known=delayed['display_token']))
        assert any(r['available'] and r['value'] == 28 for d in latest['changed'] for r in d['readings'])
        display.clear()
        with pytest.raises(ValueError, match="miloco_scope_changed"):
            deliver(token, False)
    finally:
        await owner.close()
        await h.adapter.close()
        h.core.store.close()


@pytest.mark.asyncio
async def test_catalog_reuse_checks_new_reports_and_rebinds_changed_room(household, monkeypatch):
    from copy import deepcopy
    from homeplane import miloco_home

    h = household
    await h.grants()
    await h.start_stream()
    home = h.adapter
    catalog = await h.devices.display_catalog()
    home.display.retry_after = time.monotonic() + 60

    async def current():
        return catalog

    monkeypatch.setattr(h.devices, 'display_catalog', current)
    await home.display_snapshot(reuse=True)
    checks = []
    revision = miloco_home._spec_revision

    def checked(spec):
        checks.append(spec)
        return revision(spec)

    monkeypatch.setattr(miloco_home, '_spec_revision', checked)
    await home.display_snapshot(reuse=True)
    assert not checks
    h.push('light', 'prop.7.1', True)
    h.push('light', 'prop.7.1', False)
    key = 'light', 'prop.7.1'
    assert home._unchecked_reports == {key}
    await home.display_snapshot(reuse=True)
    assert not home._unchecked_reports and home._reports[key][0] is False
    assert checks
    checks.clear()
    await home.display_snapshot(reuse=True)
    assert not checks
    catalog = deepcopy(catalog)
    next(d for d in catalog['devices'] if d['did'] == 'light')['room_id'] = 'another'
    await home.display_snapshot(reuse=True)
    assert key not in home._reports and ('switch', 'prop.7.1') in home._reports
    h.push('light', 'prop.7.1', True)
    home._disconnect_stream()
    assert not home._unchecked_reports and not home._reports


@pytest.mark.asyncio
async def test_partial_update_matches_full_projection_and_expires_independently(household, monkeypatch):
    from copy import deepcopy
    from homeplane import miloco_home

    h = household
    await h.grants()
    await h.start_stream()
    home = h.adapter
    catalog = await h.devices.display_catalog()

    async def current():
        return catalog

    monkeypatch.setattr(h.devices, "display_catalog", current)

    home.display.retry_after = time.monotonic() + 60

    async def snapshot():
        return (await home.display_snapshot(reuse=True))[0]

    before = await snapshot()
    previous = dict(home._functions)
    seen = []
    source_key = miloco_home._source_key

    def checked(entity):
        seen.append(entity.id)
        return source_key(entity)

    monkeypatch.setattr(miloco_home, "_source_key", checked)
    event = h.push("light", "prop.7.1", True)
    after = await snapshot()
    assert after.version != before.version and home.owns_event(event)
    assert seen and set(seen) == {k for k, v in previous.items() if home._functions[k] is not v}
    samples = home.display.samples["light"]
    level, power = "prop.7.2", "prop.7.1"
    light = next(d for d in after.devices if d.name == "SIMULATED light")
    level_id, power_id = light.id + ":" + level, light.id + ":" + power
    assert home._functions[level_id] is previous[level_id]
    assert home._functions[power_id].state_version != previous[power_id].state_version
    full, _ = await home.display_snapshot(warm=False)

    # 服务合成的核验时刻随调用变化，原始属性的时间、有效期限和来源必须完全一致。
    def content(snapshot):
        data = snapshot.model_dump(exclude={"generated_at"})
        for state in data["states"]:
            if state["valid_until"]:
                state.pop("as_of")
        return data

    assert content(after) == content(full)

    # 同一毫秒的不同值仍要替换。亮度过期不撤销更新的电源读数。
    old = samples[power]
    samples[power] = replace(old, row={**old.row, "value": False}, notice=(False, *old.notice[1:]))
    samples[level] = replace(samples[level], received=time.monotonic() - 31)
    expired = await snapshot()
    readings = {obs.entity_id: obs for obs in expired.observations}
    assert readings[power_id].value is False and readings[level_id].value is None
    assert home._functions[power_id].state_version == previous[power_id].state_version
    assert home.owns_event(event)

    catalog = deepcopy(catalog)
    next(d for d in catalog["devices"] if d["did"] == "light")["room_id"] = "new-room"
    moved = await snapshot()
    assert not home.owns_event(event)
    assert "light" not in home.display.samples
    assert next(o for o in moved.observations if o.entity_id == power_id).value is None


def test_push_order_uses_report_time_and_inflight_interval(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from homeplane import miloco_display

    display = miloco_display.DisplayReadings()
    iid = "prop.2.1"
    device = {"did": "switch", "spec": {iid: {"format": "bool", "readable": True}}, "online": True}
    display.bind({"scope": "demo", "devices": [device]}, "credential")
    tick = 100.0
    monkeypatch.setattr(miloco_display, "time", SimpleNamespace(monotonic=lambda: tick))
    wall = datetime.now(UTC)

    def push(value, age, seq, source="iot_push"):
        stamp = wall - timedelta(seconds=age)
        display.push("switch", iid, (value, stamp, source, seq, wall), device["spec"][iid])

    def read():
        return display.samples["switch"][iid]

    # 98 秒发起补读，99.8 秒收到旧值，99 秒的变化才送达。两种到达顺序要收敛。
    display.accept(device, [{"iid": iid, "code": 0, "value": False}], 98, 99.8)
    changed = display.changed
    push(True, 1, 1)
    assert read().row["value"] is True and changed.is_set()
    assert read().received == 99 and not read().fresh(129, wall)
    push(False, 1.5, 2)
    assert read().row["value"] is True
    # 同毫秒以已验证的流顺序为准。接收时的两种时钟会有微小偏差。
    wall += timedelta(milliseconds=1)
    tick += 0.00099
    push(False, 1.001, 3)
    assert read().row["value"] is False
    tick = 102
    wall += timedelta(milliseconds=1999)
    display.accept(device, [{"iid": iid, "code": 0, "value": True}], 101, 101.8)
    current = read()
    push(False, 1.5, 4)
    push(False, .6, 5, "iot_reconcile")
    assert read() is current


@pytest.mark.asyncio
async def test_new_report_time_notifies_visible_page_without_retriggering_control(household):
    h, home = household, household.adapter
    from datetime import datetime
    from tests.miloco_household_fixture import device

    h.rows.append(device('sensor'))
    await h.start_stream()
    router = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []), None, SimpleNamespace())
    route = next(r for r in router.routes if getattr(r, 'path', None) == '/api/home/updates')
    stream = (await route.endpoint()).body_iterator
    owner = router.home_owner
    try:
        first = json.loads(await owner.display_bytes(passive=True))
        await anext(stream)
        previous = home.display.samples['sensor']['prop.7.1']
        stamp = round(previous.origin.timestamp() * 1000)
        await asyncio.sleep(.005)

        def report(ms):
            h.seq += 1
            home._receive(dict(kind='property', seq=h.seq, stream_id=home.connection_id, scope=home.scope,
                               did='sensor', iid='prop.7.1', value=previous.row['value'], source='iot_push',
                               received_at_ms=ms, report_kind='report'))

        changed = home.display.changed
        report(stamp)
        report(stamp - 1)
        assert not changed.is_set()
        report(stamp + 1)
        assert changed.is_set()
        assert await asyncio.wait_for(anext(stream), 2) == f'data: {home.display.revision}\n\n'
        assert home._events[-1].kind == 'source-report'
        assert not home._events[-1].payload['trigger_eligible']
        next_page = json.loads(await owner.display_bytes(passive=True, known=first['display_token']))
        assert next_page['display_base'] == first['display_token']
        assert len(next_page['changed']) == 1
        reading = next_page['changed'][0]['readings'][0]
        assert round(datetime.fromisoformat(reading['reported_at']).timestamp() * 1000) == stamp + 1
        assert next_page['display_revision'] != first['display_revision']
        updated = home.display.samples['sensor']['prop.7.1']
        assert updated.row == previous.row and round(updated.origin.timestamp() * 1000) == stamp + 1
    finally:
        await stream.aclose()
        await owner.close()


@pytest.mark.asyncio
async def test_camera_labels_do_not_block_devices_and_only_same_source_can_publish(household):
    h = household
    await h.grants()
    await h.start_stream()
    gates = [asyncio.Event() for _ in range(4)]
    started = [asyncio.Event() for _ in gates]
    calls = []

    async def status():
        i = len(calls)
        calls.append(i)
        started[i].set()
        await gates[i].wait()
        return dict(camera_sessions=[dict(camera='test', state='live', recognition='recovering')])

    camera = dict(id='test', name='合成镜头', room='房间')
    service = SimpleNamespace(cameras=lambda: [camera], capture_enabled=True, source=1,
                              coverage_source=lambda: service.source, coverage_status=status)
    owner = create_router(h.core, asyncio.Lock(), h.settings, service, None, SimpleNamespace()).home_owner

    async def view():
        data = json.loads(await asyncio.wait_for(owner.display_bytes(passive=True), 2))
        assert data['connected'] and data['control_count']
        return next(d['camera_state'] for d in data['devices'] if d['id'] == 'test')

    try:
        assert await view() == 'unknown'
        await asyncio.wait_for(started[0].wait(), 1)
        assert await view() == 'unknown' and len(calls) == 1
        sample, = owner._label_tasks.values()
        assert not sample.done()
        revision = h.adapter.display.revision
        gates[0].set()
        await sample
        assert revision != h.adapter.display.revision
        assert await view() == 'recovering' and len(calls) == 1
        deliver = await owner._encode_overview(passive=True, frames=True)
        service.source = 2
        changed = json.loads(deliver(None, False))
        assert next(d['camera_state'] for d in changed['devices'] if d['id'] == 'test') == 'unknown'
        assert await view() == 'unknown'
        await asyncio.wait_for(started[1].wait(), 1)
        obsolete, = owner._label_tasks.values()
        service.source = 3
        gates[1].set()
        await obsolete
        assert await view() == 'unknown'
        await asyncio.wait_for(started[2].wait(), 1)
        pending, = owner._label_tasks.values()
        service.capture_enabled, service.source = False, None
        assert await view() == 'paused'
        assert pending.cancelled()
        service.capture_enabled, service.source = True, 4
        assert await view() == 'unknown'
        await asyncio.wait_for(started[3].wait(), 1)
        final, = owner._label_tasks.values()
    finally:
        await owner.close()
    assert final.cancelled() and not owner._label_tasks


@pytest.mark.asyncio
async def test_background_coverage_timeout_and_sleep_never_extend_a_label(household, monkeypatch):
    from homeplane import home_experience

    h = household
    await h.grants()
    await h.start_stream()
    calls = []
    clock = time.time()

    async def status():
        calls.append(True)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return dict(camera_sessions=[dict(camera='test', state='shutter_closed')])

    camera = dict(id='test', name='合成镜头', room='房间')
    service = SimpleNamespace(cameras=lambda: [camera], capture_enabled=True,
                              coverage_source=lambda: 1, coverage_status=status)
    owner = create_router(h.core, asyncio.Lock(), h.settings, service, None, SimpleNamespace()).home_owner
    monkeypatch.setattr(home_experience, 'time', SimpleNamespace(time=lambda: clock, monotonic=time.monotonic))

    def state(data):
        return next(d['camera_state'] for d in json.loads(data)['devices'] if d['id'] == 'test')

    try:
        assert state(await owner.display_bytes(passive=True)) == 'unknown'
        await asyncio.wait_for(asyncio.gather(*owner._label_tasks.values()), 2)
        assert state(await owner.display_bytes(passive=True)) == 'unknown' and len(calls) == 1
        clock += 60
        await owner.display_bytes(passive=True)
        await asyncio.gather(*owner._label_tasks.values())
        deliver = await owner._encode_overview(passive=True, frames=True)
        assert state(deliver(None, False)) == 'shutter_closed'
        clock -= 120
        assert state(deliver(None, False)) == 'unknown'
    finally:
        await owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', ['none', 'changed', 'revoked', 'blocked'])
async def test_manual_control_from_display_samples_only_its_target(household, interruption):
    from datetime import UTC, datetime, timedelta
    from homeplane.action_contracts import DevicePlanRequest

    h = household
    await h.grants()
    reads = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def upstream(req):
        if req.url.path.endswith('/status'):
            reads.append(req.url.path.split('/')[-2])
        if req.url.path.endswith('/status-batch'):
            reads.extend(json.loads(req.content))
        response = await h.serve(req)
        if (interruption == 'blocked' and req.url.path.endswith('/status-batch')
                and 'switch' in json.loads(req.content) and not entered.is_set()):
            entered.set()
            await release.wait()
        return response

    h.settings.transport = httpx.MockTransport(upstream)
    await h.adapter.display_snapshot(warm=True)
    await h.adapter.display.task
    _, controls = await h.adapter.display_snapshot(warm=False)
    target = next(t for t in controls.values() if t.did == 'light')
    actions = h.core.actions
    assert actions.authority_revision() and h.adapter._last is None
    if interruption == 'blocked':
        slow = asyncio.create_task(h.adapter.snapshot())
        await asyncio.wait_for(entered.wait(), 2)
    reads.clear()
    request = DevicePlanRequest(target=target.id, operation='light.set', desired={'power': 'on'},
                                expected_state_version=target.entity.state_version, idempotency_key=str(uuid4()),
                                expires_at=datetime.now(UTC) + timedelta(seconds=15))
    plan = await asyncio.wait_for(actions.plan(request), 2)
    assert plan.status == 'planned', plan.code
    if interruption == 'changed':
        h.row('light')['values']['prop.7.1'] = True
    elif interruption == 'revoked':
        await h.grants(False)
    result = await asyncio.wait_for(actions.execute(plan.action_id), 2)
    assert set(reads) == {'light'} and len(reads) >= 2
    assert h.adapter._last is None and not h.adapter.household_controls
    if interruption in ('none', 'blocked'):
        if interruption == 'blocked':
            release.set()
            await asyncio.wait_for(slow, 2)
        assert result.status == 'reported_match', result.code
        assert h.adapter.display.samples['light']['prop.7.1'].row['value'] is True
        await actions.execute(plan.action_id)
        assert len(h.calls) == 1
    else:
        assert result.status == 'rejected' and not h.calls


@pytest.mark.asyncio
async def test_identical_gateway_samples_refresh_time_without_reencoding_devices(household, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from homeplane import home_experience, miloco_home

    h = household
    await h.grants()
    home = h.adapter
    await home.display_snapshot(warm=False)
    monkeypatch.setattr(home.display, "refresh", lambda *args, **kwargs: None)
    owner = create_router(h.core, asyncio.Lock(), h.settings, SimpleNamespace(cameras=lambda: []),
                          None, SimpleNamespace()).home_owner
    projected, encoded = [], []
    process, encode = miloco_home._project_device, home_experience._json_bytes

    def project(scope, device, *args):
        projected.append(device["did"])
        return process(scope, device, *args)

    def serialize(row):
        if isinstance(row, dict) and "readings" in row:
            encoded.append(row["id"])
        return encode(row)

    def sample(did, key, value):
        home.display.apply(did, {"iid": key, "code": 0, "value": value}, time.monotonic())

    monkeypatch.setattr(miloco_home, "_project_device", project)
    monkeypatch.setattr(home_experience, "_json_bytes", serialize)
    try:
        for did in ("light", "switch"):
            for key, value in h.row(did)["values"].items():
                sample(did, key, value)
        first = json.loads(await owner.display_bytes(passive=True))
        previous = home.display.projections["light"]
        stale_at = datetime.now(UTC) + timedelta(seconds=29)
        old_report = previous.result[2][0].received_at
        old_age = previous.samples.start
        projected.clear()
        encoded.clear()
        sample("light", "prop.7.1", False)
        now = home.display.samples["light"]["prop.7.1"].wall_time
        delta = json.loads(await owner.display_bytes(passive=True, known=first["display_token"]))
        current = home.display.projections["light"]
        assert delta["changed"] == [] and not projected and not encoded
        assert now > old_report == previous.result[2][0].received_at
        assert previous.card.samples is previous.samples and current.card.samples is current.samples
        assert current.card is not previous.card
        assert "prop.7.1" in previous.card.samples.expired(old_age + 30, stale_at)
        assert "prop.7.1" not in current.card.samples.expired(old_age + 30, stale_at)
        assert current.result[2][0].received_at == current.result[2][-1].received_at == now
        assert current.result[3][0].as_of == now
        assert current.result[1][0] is previous.result[1][0]
        # 亮度变化时，电源继续保留最新接收时刻。
        sample("light", "prop.7.2", 45)
        changed = json.loads(await owner.display_bytes(passive=True, known=first["display_token"]))
        assert len(changed["changed"]) == 1 and projected == ["light"]
        fresh, _ = await home.display_snapshot(warm=False)
        views = home.display.projections["light"].result
        assert views[2][0].received_at == now
        assert all(item in fresh.observations for item in views[2])
        assert all(item in fresh.states for item in views[3])
        assert not h.calls
    finally:
        await owner.close()


def test_mixed_service_prioritizes_actual_control_over_sensor_power_flag():
    from homeplane.miloco_display import _batches
    from tests.miloco_household_fixture import device

    spec = {"prop.2.1": dict(type_name="on", readable=True),
            "prop.2.2": dict(type_name="occupancy-status", readable=True),
            **device("switch")["spec"]}
    first, rest = _batches({"mixed": dict(spec=spec)}, {"mixed": list(spec)})
    assert first == ("mixed", ["prop.7.1"], False)
    assert rest == ("mixed", ["prop.2.1", "prop.2.2"], True)


@pytest.mark.asyncio
async def test_slow_sensors_leave_cold_control_batches_available(household):
    from tests.miloco_household_fixture import device

    h, home = household, household.adapter
    h.rows = [device(kind, did=str(n)) for n, kind in enumerate(["sensor", "switch"] * 17)]
    await h.grants()
    sensors = {row["did"] for row in h.rows if row["kind"] == "sensor"}
    switches = {row["did"] for row in h.rows} - sensors
    started, resumed = asyncio.Event(), asyncio.Event()
    plans = []

    async def upstream(req):
        response = await h.serve(req)
        if req.url.path.endswith("/status-batch"):
            plan = set(json.loads(req.content))
            plans.append(plan)
            if plan & sensors:
                started.set()
                await resumed.wait()
        return response

    h.settings.transport = httpx.MockTransport(upstream)
    await home.display_snapshot(warm=False, reuse=True)
    h.devices.property_channel = (h.devices._origin, home.scope)
    try:
        assert not plans
        await home.display_snapshot(reuse=True)
        await asyncio.wait_for(started.wait(), 2)
        assert not any(dids & switches and dids & sensors for dids in plans)
        assert all(home.display.samples.get(did) for did in switches)
        assert all(home.display.pending(did) for did in sensors)
        resumed.set()
        await home.display.task
        assert all(0 < len(plan) <= 16 for plan in plans)
        assert sum(map(len, plans)) == 34 and set.union(*plans) == switches | sensors
        assert all(not home.display.pending(did) for did in switches | sensors)
        assert not h.calls
    finally:
        resumed.set()


@pytest.mark.asyncio
async def test_renewed_multifield_control_uses_oldest_value_and_preserves_push(household, monkeypatch):
    from tests.miloco_household_fixture import device

    h, home = household, household.adapter
    h.rows = [device("climate")]
    h.row("climate")["values"]["prop.7.1"] = True
    await home.display_snapshot(warm=False)
    monkeypatch.setattr(home.display, "refresh", lambda *args, **kwargs: None)
    home._receive(dict(kind="open", stream_id=str(uuid4()), seq=0, scope=home.scope))

    async def sample(keys):
        for row in h.status("climate", keys)["properties"]:
            home.display.apply("climate", row, time.monotonic())
        await home.display_snapshot(reuse=True)
        return home.display.projections["climate"]

    first = await sample(h.row("climate")["values"])
    power, mode = "prop.7.1", "prop.7.2"
    renewed = await sample([power])
    assert renewed.result[0] is first.result[0]
    assert renewed.result[2][-1].received_at == first.samples.by_iid[mode].wall_time
    assert renewed.result[2][-1].received_at < renewed.samples.by_iid[power].wall_time
    h.push("climate", mode, 1)
    updated = await sample([power])
    assert updated.result[0] is not renewed.result[0]
    assert updated.properties[mode][1].source_reported_at is not None
    assert updated.result[2][-1].source_reported_at is None
    assert not h.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_slow_home_confirmation_only_holds_its_own_control(household, monkeypatch, cancel):
    from fastapi import FastAPI

    h = household
    await h.grants()
    await h.adapter.display_snapshot(warm=True)
    await h.adapter.display.task
    _, controls = await h.adapter.display_snapshot(warm=False)
    requests = {}
    for target in controls.values():
        if target.did in ("light", "switch"):
            requests[target.did] = dict(
                target=target.id, operation=target.did + ".set", desired={"power": "on"},
                expected_state_version=target.entity.state_version, event_id=str(uuid4()),
            )
    holds = []

    async def manual():
        holds.append(1)

    lock = asyncio.Lock()
    router = create_router(h.core, lock, h.settings, SimpleNamespace(cameras=lambda: []), None,
                           SimpleNamespace(hold_for_manual=manual))
    app = FastAPI()
    app.include_router(router)
    entered, release = asyncio.Event(), asyncio.Event()
    settle = h.core.actions._settle

    async def slow(writer, desired):
        if writer.target.did == "light":
            entered.set()
            await release.wait()
        return await settle(writer, desired)

    monkeypatch.setattr(h.core.actions, "_settle", slow)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        def send(device):
            return asyncio.create_task(client.post("/api/home/control", json=requests[device]))

        tasks = [send("light")]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert len(h.calls) == 1
            repeat, other = send("light"), send("switch")
            tasks.extend([repeat, other])
            result = await asyncio.wait_for(other, 1.5)
            assert result.json()["status"] == "reported_match"
            assert not tasks[0].done() and not repeat.done()
            assert not lock.locked()
            if cancel:
                tasks[0].cancel()
            release.set()
            first, duplicate = await asyncio.gather(tasks[0], repeat, return_exceptions=True)
            if cancel:
                assert isinstance(first, asyncio.CancelledError)
                assert duplicate.json()["status"] == "unknown_outcome"
            else:
                assert duplicate.json() == first.json()
                assert first.json()["status"] == "reported_match"
            assert len(h.calls) == len(holds) == 2
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await router.home_owner.close()
