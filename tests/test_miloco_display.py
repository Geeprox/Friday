"""只用合成家庭验证总览增量读取、时序和撤权隔离。"""
import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from homeplane.home_experience import create_router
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
        page = await asyncio.wait_for(owner.overview(live=True), 2)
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
