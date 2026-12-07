"""Join an imported house to devices by saved upstream identities.

Room labels are presentation, never device authority. Missing positions remain
missing; membership does not create a point in the floor plan.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Membership(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    schema_version: Literal[1] = 1
    floor_id: str = Field(min_length=1, max_length=128)
    home_id: str = Field(min_length=1, max_length=128)
    device_rooms: dict[str, str] = Field(default_factory=dict, max_length=2048)


def from_mijia(homes: list[dict], layout, region: str) -> Membership:
    """Select one home by its imported room IDs, never a household name."""
    room_ids = {r.id for r in layout.rooms}
    candidates = [h for h in homes if room_ids <= {str(r['id']) for r in h['rooms']}]
    if len(candidates) != 1 or not region.isalpha() or len(region) != 2:
        raise ValueError('spatial_home_ambiguous')
    home = candidates[0]
    members = {}
    for room in home['rooms']:
        room_id = str(room['id'])
        if room_id not in room_ids:
            continue
        for did in room['devices']:
            key = f'xiaomi-identity:{region}_{did}'
            if key in members and members[key] != room_id:
                raise ValueError('spatial_room_ambiguous')
            members[key] = room_id
    return Membership(floor_id=str(layout.source.get('floor_id', '')),
                      home_id=str(home['home_id']), device_rooms=members)


def load(path: Path, layout) -> Membership | None:
    if (layout is None or not path.exists() or path.is_symlink()
            or path.stat().st_size > 262144):
        return None
    value = Membership.model_validate_json(path.read_bytes())
    if value.schema_version != 1 or value.floor_id != str(layout.source.get('floor_id', '')):
        return None
    if not set(value.device_rooms.values()) <= {r.id for r in layout.rooms}:
        return None
    return value


def _device_layout(device, layout, membership, scope, legacy_ids):
    bindings = {b['source']: b['external_id'] for b in device.get('bindings', [])}
    native = bindings.get('miloco-device')
    owner = layout.source.get('miloco_scope')
    identities = {device.get('layout_device_id', device['id'])}
    references = {f"friday:{device['id']}"}
    if owner and owner != scope:
        return set(), set(), None, False
    if native is None:
        if scope and not owner:
            return identities, set(), None, False
        identities.update(b['external_id'] for b in device.get('bindings', []))
        if old := bindings.get('xiaomi-identity'):
            region, _, did = old.partition('_')
            if len(region) == 2 and region.isalpha() and did:
                identities.add(did)
        references.update(f"{b['source']}:{b['external_id']}" for b in device.get('bindings', []))
        return identities, references, None, True

    same_home = membership is not None and membership.home_id == bindings.get('miloco-home')
    if not owner and membership and not same_home:
        return set(), set(), None, False
    if owner or same_home:
        identities.update((native, device['id']))
        if same_home:
            references.add('miloco-device:' + native)
            regional_ids = legacy_ids.get(native, ())
            if len(regional_ids) == 1:
                regional = regional_ids[0]
                references.add('xiaomi-identity:' + regional)
                identities.add(regional)
        return identities, references if same_home else set(), bindings.get('miloco-room'), False
    return identities, references, None, False


def project(devices: list[dict], layout, membership: Membership | None, *, scope=None) -> list[dict]:
    if layout is None:
        return devices
    rooms = {r.id: r for r in layout.rooms}
    located = {p.id: p.room_id for p in [*layout.devices, *layout.unplaced_devices] if p.room_id in rooms}
    legacy_ids = {}
    for key in membership.device_rooms if membership else ():
        if key.startswith('xiaomi-identity:'):
            identity = key.removeprefix('xiaomi-identity:')
            region, _, did = identity.partition('_')
            if did and len(region) == 2 and region.isalpha():
                legacy_ids.setdefault(did, []).append(identity)
    matches = [_device_layout(device, layout, membership, scope, legacy_ids) for device in devices]
    counts = Counter(identity for ids, *_ in matches for identity in ids)
    result = []
    for device, (ids, references, registered_room, use_labels) in zip(devices, matches):
        identities = {k for k in ids if counts[k] == 1}
        placed = {located[key] for key in identities if key in located}
        imported = {membership.device_rooms[key] for key in references if membership and key in membership.device_rooms}
        candidates = placed or imported or ({registered_room} if registered_room in rooms else set())
        if not candidates and use_labels:
            candidates = {r.id for r in layout.rooms if r.name == device['room']}
        room_id = next(iter(candidates)) if len(candidates) == 1 else None
        result.append(dict(device, source_room=device['room'], room_id=room_id, layout_ids=sorted(identities),
                           room=rooms[room_id].name if room_id else device['room']))
    return result
