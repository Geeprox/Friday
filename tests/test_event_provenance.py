"""Persistent producer provenance over synthetic HA transports; no household I/O."""

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from homeplane.contracts import Binding, Event
from homeplane.event_provenance import entity_source_context
from homeplane.miloco_home import MilocoHome
from homeplane.simulator import FIXTURE, Simulator
from homeplane.store import TraceStore
from tests.test_miloco_home import Household


def room_household():
    service = Household()
    for row in service.devices:
        row.update(room="Simulated Room", room_id="sample-room")
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "name", "room_id", "spec", "account", "did"])
async def test_miloco_source_identity_survives_restart_only_for_matching_bindings(tmp_path, change):
    service = room_household()
    first = MilocoHome(service)
    original = next(e for e in (await first.snapshot()).entities if e.id.endswith('prop.2.1')
                    and any(b.source == 'miloco-device' and b.external_id == 'one' for b in e.bindings))
    first._receive(dict(kind="open", stream_id="sample", seq=1, scope=first.scope))
    for seq, value in ((2, 0), (3, 10)):
        first._receive(dict(kind="property", stream_id="sample", seq=seq, scope=first.scope, did="one",
                            iid="prop.2.1", source="iot_push", value=value,
                            received_at_ms=int(datetime.now(UTC).timestamp()*1000)))
    event = first._events[-1]
    with_context = entity_source_context(first, original)
    assert event.kind == "state-transition" and event.source_context == with_context
    store = TraceStore(tmp_path/"events.sqlite")
    try:
        store.append_events([event])
        assert store.recent_events(simulated=False)[-1] == event
    finally:
        store.close()
        await first.close()
    if change == "name":
        service.devices[0]["name"] = "重命名设备"
    elif change == "room_id":
        service.devices[0]["room_id"] = "another-room"
    elif change == "spec":
        service.spec["prop.2.1"]["unit"] = "percentage"
    elif change == "account":
        service.scope = "b"*64
    elif change == "did":
        service.devices[0]["did"] = "another"
    current = MilocoHome(service)
    try:
        entities = (await current.snapshot()).entities
        selected = next(e for e in entities if e.id.endswith("prop.2.1")
                        and any(b.source == "miloco-device" and b.external_id == service.devices[0]["did"] for b in e.bindings))
        assert (entity_source_context(current, selected) == with_context) == (change in {"same", "name"})
    finally:
        await current.close()


def test_legacy_event_has_no_provenance_and_malformed_context_is_rejected():
    event = Event(source='ha', kind='state-transition', correlation_id='SYNTHETIC-event',
                  wall_time=datetime.now(UTC), monotonic_time=1, boot_id='SYNTHETIC-old-boot', payload={})
    legacy = event.model_dump(mode='json')
    legacy.pop('source_context')
    assert Event.model_validate(legacy).source_context is None
    for value in ('not-a-digest', 'A' * 64, 'a' * 63, 'a' * 65, 7):
        with pytest.raises(ValidationError):
            Event.model_validate({**legacy, 'source_context': value})


@pytest.mark.asyncio
async def test_simulator_producer_provenance_is_explicit_stable_and_fixture_bound(tmp_path):
    first, second = Simulator(), Simulator()
    event = first.contact_event('open')
    entity = next(item for item in second.entities if item.id == event.payload['entity_id'])
    assert first.boot_id != second.boot_id
    assert event.simulated and event.source_context == entity_source_context(second, entity)
    assert all(item.source_context is None for item in first.events if item.kind == 'state-snapshot')
    snapshot = await first.snapshot()
    for item in snapshot.events:
        if item.kind == 'quality-change':
            assert item.source_context
    fixture = json.loads(FIXTURE.read_text())
    copied = tmp_path / 'same-synthetic-fixture.json'
    copied.write_text(json.dumps(fixture))
    same_fixture = Simulator(copied)
    matching = next(item for item in same_fixture.entities if item.id == entity.id)
    assert entity_source_context(same_fixture, matching) == event.source_context
    target = next(item for item in fixture['entities'] if item['id'] == entity.id)
    target['physical_source_id'] = 'SYNTHETIC-replacement-contact'
    path = tmp_path / 'synthetic-fixture.json'
    path.write_text(json.dumps(fixture))
    changed = Simulator(path)
    replacement = next(item for item in changed.entities if item.id == entity.id)
    assert entity_source_context(changed, replacement) != event.source_context
    assert entity_source_context(changed, replacement.model_copy(update={'simulated': False})) is None


@pytest.mark.asyncio
async def test_action_producer_records_initial_binding_and_stage_never_relabels_history(tmp_path):
    from tests.test_homeplane_actions import close, plan, rig

    core, _, _, posts, _, _, _ = await rig(tmp_path)
    try:
        trace = await plan(core)
        initial = trace.events[0].source_context
        assert initial and not posts
        entity = next(e for e in (await core.snapshot()).entities if e.id == trace.request.target)
        assert initial == entity_source_context(core.adapter, entity)
        core.adapter.fixture.row("light").update(room="SYNTHETIC other room", room_id="moved")
        await core.snapshot()
        relocated = entity.model_copy(update={'room': 'SYNTHETIC other room'})
        assert initial != entity_source_context(core.adapter, relocated)
        updated = core.actions._stage(trace, 'failed', 'unavailable_readback')
        assert all(item.source_context == initial for item in updated.events)
        legacy = updated.model_copy(update={'events': [item.model_copy(update={'source_context': None}) for item in updated.events]})
        unchanged = core.actions._stage(legacy, 'failed', 'unavailable_readback')
        assert all(item.source_context is None for item in unchanged.events)
        assert not posts and not unchanged.real_write_attempted
    finally:
        await close(core)
