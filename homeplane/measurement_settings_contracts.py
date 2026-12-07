"""Local profile edits do not supply observations, identity or hardware timestamps."""

import hashlib
import json
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator, model_validator

from .contracts import CanonicalState, Contract
from .measurement_profiles import MeasurementGroup, MeasurementProfile, RelativeCalibration


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def source_key(entity):
    return digest([entity.id, entity.physical_source_id, "temperature"])


def binding_fingerprint(entity):
    return digest([entity.id, entity.physical_source_id, entity.room, entity.simulated,
                   sorted((b.source, b.external_id) for b in entity.bindings),
                   sorted((c.name, c.access, c.unit, c.support) for c in entity.capabilities
                          if c.name == "temperature")])


def identity_material(entity, snapshot):
    if snapshot.mode == "simulator" and entity.simulated:
        return ["simulated", entity.physical_source_id]
    devices = [
        d
        for d in snapshot.devices
        if entity.id in d.function_ids and not d.simulated and d.identity_basis == "xiaomi_identifier"
    ]
    if len(devices) != 1:
        return None
    if snapshot.mode == "miloco":
        device = devices[0]
        home = [b.external_id for b in device.bindings if b.source == "miloco-home"]
        did = [b.external_id for b in device.bindings if b.source == "miloco-device"]
        if (device.id == entity.physical_source_id and len(home) == len(did) == 1 and home[0] and did[0]):
            return ["miloco_device", home[0], did[0]]
        return None
    identifiers = sorted(b.external_id for b in devices[0].bindings if b.source == "xiaomi-identity")
    return ["upstream_xiaomi_identifiers", identifiers] if len(identifiers) == 1 else None


def contextual_device(entity, snapshot):
    if snapshot.mode == "miloco" and any(
        item.kind == "climate" and item.physical_source_id == entity.physical_source_id
        and any(b.source == "miloco-service" for b in item.bindings) for item in snapshot.entities
    ):
        return True
    return (
        entity.kind == "climate"
        or any(c.name == "climate.set" for c in entity.capabilities)
        or any(entity.id in d.function_ids and d.kind == "climate" for d in snapshot.devices)
    )


class ProfileFields(Contract):
    placement: str = Field(min_length=1, max_length=128)
    installation_height_m: float | None = Field(default=None, ge=0, le=10)
    reporting: Literal["periodic_sample", "change_triggered", "latched_state", "derived"]
    expected_context: Literal["ambient", "cooling", "heating", "fan-only", "unknown"]
    ttl_seconds: int = Field(default=300, ge=1, le=3600, strict=True)
    representativeness: Literal["unreviewed", "room_reference", "contextual_air"] = "unreviewed"

    @field_validator("placement")
    @classmethod
    def plain_placement(cls, value):
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("invalid_placement")
        return value


class MeasurementChange(Contract):
    realm: str = Field(pattern="^[a-f0-9]{64}$")
    expected_revision: str = Field(min_length=1, max_length=64)
    source_key: str = Field(pattern="^[a-f0-9]{64}$")
    binding_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")


class EditMeasurement(MeasurementChange):
    fields: ProfileFields


class ExcludeMeasurement(MeasurementChange):
    duration_seconds: int = Field(ge=30, le=86400, strict=True)


class SavedMeasurement(Contract):
    source_key: str = Field(pattern="^[a-f0-9]{64}$")
    binding_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    profile: MeasurementProfile
    edited: bool = False
    excluded_until: AwareDatetime | None = None
    representativeness: Literal["unreviewed", "room_reference", "contextual_air"] = "unreviewed"


class GroupMember(Contract):
    source_key: str = Field(pattern="^[a-f0-9]{64}$")
    binding_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    identity_fingerprint: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class EditMeasurementGroup(Contract):
    realm: str = Field(pattern="^[a-f0-9]{64}$")
    expected_revision: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=96)
    primary_key: str = Field(pattern="^[a-f0-9]{64}$")
    members: list[GroupMember] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def distinct_members(self):
        keys = [m.source_key for m in self.members]
        if len(set(keys)) != len(keys) or self.primary_key not in keys:
            raise ValueError("distinct_group_members_required")
        return self


class SavedMeasurementGroup(Contract):
    group: MeasurementGroup
    members: list[GroupMember] = Field(min_length=1, max_length=8)
    independence_basis: Literal["single_source", "simulated_fixture", "upstream_xiaomi_identifiers"]


class SavedCalibration(Contract):
    group_entity: str
    group_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    calibration: RelativeCalibration
    approved_at: AwareDatetime


class MeasurementConfiguration(Contract):
    revision: str = Field(min_length=1, max_length=64)
    sources: list[SavedMeasurement] = Field(default_factory=list, max_length=32)
    groups: list[SavedMeasurementGroup] = Field(default_factory=list, max_length=16)
    calibrations: list[SavedCalibration] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_entries(self):
        keys = [s.source_key for s in self.sources]
        entities = [g.group.entity for g in self.groups]
        rooms = [g.group.location for g in self.groups]
        calibrations = [(c.group_entity, c.calibration.source) for c in self.calibrations]
        if (
            len(set(keys)) != len(keys)
            or len(set(entities)) != len(entities)
            or len(set(rooms)) != len(rooms)
            or len(set(calibrations)) != len(calibrations)
        ):
            raise ValueError("duplicate_measurement_configuration")
        return self


class MeasurementSource(Contract):
    source_key: str
    binding_fingerprint: str
    entity_id: str
    physical_source_id: str
    name: str
    room: str | None
    unit: Literal["°C"] = "°C"
    capability: Literal["temperature"] = "temperature"
    configured: bool
    binding_valid: bool
    profile: MeasurementProfile | None = None
    excluded_until: AwareDatetime | None = None
    excluded: bool = False
    state: CanonicalState | None = None
    simulated: bool
    identity_fingerprint: str | None = None
    representativeness: Literal["unreviewed", "room_reference", "contextual_air"] = "unreviewed"


class MeasurementGroupView(Contract):
    entity: str
    name: str
    location: str
    primary_key: str | None
    source_keys: list[str]
    managed: bool
    binding_valid: bool
    independence_basis: str
    physical_independence_verified: Literal[False] = False
    state: CanonicalState | None
    calibration_status: Literal["none", "active", "invalid", "expired"]
    calibration: RelativeCalibration | None = None
    reasons: list[str]


class PreviewRelativeCalibration(Contract):
    realm: str = Field(pattern="^[a-f0-9]{64}$")
    expected_revision: str = Field(min_length=1, max_length=64)
    group_entity: str = Field(min_length=1, max_length=128)
    source_key: str = Field(pattern="^[a-f0-9]{64}$")


class CalibrationPreview(Contract):
    candidate_id: str
    fingerprint: str
    realm: str
    revision: str
    group_entity: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    calibration: RelativeCalibration
    installed: Literal[False] = False
    sample_history_persisted: Literal[False] = False
    evidence_refs: list[str] = Field(max_length=32)


class ApproveRelativeCalibration(Contract):
    realm: str = Field(pattern="^[a-f0-9]{64}$")
    expected_revision: str = Field(min_length=1, max_length=64)
    candidate_id: str = Field(min_length=1, max_length=64)
    fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    reviewed_relative_only: Literal[True]


class MeasurementSettingsView(Contract):
    realm: str
    revision: str
    generated_at: AwareDatetime
    simulated: bool
    sources: list[MeasurementSource] = Field(max_length=256)
    omitted_count: int = Field(ge=0)
    limits: list[str]
    groups: list[MeasurementGroupView] = Field(default_factory=list, max_length=16)
