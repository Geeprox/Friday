"""将旧家庭规划界面的设备和动作映射到 Friday 当前的 Miloco 家庭。"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from homeplane.miloco_devices import MilocoDevices
from homeplane.miloco_home import MilocoHome
from homeplane.miloco_protocol import service_token
from homeplane.settings import SettingsConfig, SettingsService


def private_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".private-", delete=False) as file:
        temporary = Path(file.name)
        json.dump(value, file, ensure_ascii=False)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Entity(BaseModel):
    id: str
    name: str
    room: str = ""
    domain: str
    state: str
    category: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, dict] = Field(default_factory=dict)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_id: str
    service: str
    parameters: dict[str, Any] = Field(default_factory=dict)


def device_service(settings=None):
    base = Path(os.environ.get("FRIDAY_HOME", ".")).expanduser()
    path = os.environ.get("FRIDAY_SETTINGS", base / "data/homeplane/settings.json")
    owner = SettingsService(path, token_path=base / "data/miloco/config.json")
    if settings and not owner.config.miloco_url and not owner.config.camera_service_url:
        origin = SettingsConfig(miloco_url=settings.miloco_url).miloco_url
        owner.config = owner.config.model_copy(update={"miloco_url": origin})
    return MilocoDevices(owner)


def camera_token(settings):
    owner = device_service(settings).settings
    if owner.miloco_origin != settings.miloco_url:
        raise ValueError("miloco_scope_changed")
    return os.environ.get(settings.miloco_token_env) or service_token(owner.miloco_config_path)


# 各行只给规划器已有的服务名；数值范围和枚举在发现时取自实际设备规格。
PARAMETER_SERVICES = {
    "light.color_temperature": ("set_color_temperature", "color_temp_kelvin"),
    "climate.mode": ("set_hvac_mode", "hvac_mode"),
    "climate.temperature": ("set_temperature", "temperature"),
    "climate.fan_mode": ("set_fan_mode", "fan_mode"),
    "fan.percentage": ("set_percentage", "percentage"),
    "humidifier.humidity": ("set_humidity", "humidity"),
    "humidifier.mode": ("set_mode", "mode"),
    "water_heater.mode": ("set_operation_mode", "operation_mode"),
    "cover.position": ("set_cover_position", "position"),
    "cover.tilt": ("set_cover_tilt_position", "tilt_position"),
}
POWER = {"light.set", "switch.set", "fan.set", "climate.power", "humidifier.power", "water_heater.power"}
COVERS = {"open": "open_cover", "closed": "close_cover", "stopped": "stop_cover"}


def _routes(target, grants):
    entries = {}

    def add(name, operation, defaults=None, params=None):
        entries[name] = (
            operation,
            defaults or {},
            {
                "parameters": params or {},
                "confirm": target.kind == "switch",
            },
        )

    for cap in target.capabilities(grants):
        op = cap.name
        if op in POWER:
            brightness = (
                {"brightness_pct": {"type": "number", "min": 1, "max": 100}}
                if (op == "light.set" and cap.maximum is not None)
                else {}
            )
            add("turn_on", op, {"power": "on"}, brightness)
            add("turn_off", op, {"power": "off"})
        elif op in PARAMETER_SERVICES:
            name, key = PARAMETER_SERVICES[op]
            rule = (
                {"enum": cap.choices}
                if cap.choices
                else {"type": "number", "min": cap.minimum, "max": cap.maximum}
            )
            add(name, op, params={key: {**rule, "required": True}})
        elif op == "cover.state":
            for state in cap.choices:
                if state in COVERS:
                    add(COVERS[state], op, {"state": state})
    return entries


def _value(value):
    if value is None:
        return "unavailable"
    if type(value) is bool:
        return "on" if value else "off"
    return str(value) if isinstance(value, (int, float, str)) else "unknown"


class PlannerHome:
    def __init__(self, service):
        self.service = service
        self.adapter = MilocoHome(service) if service is not None else None
        self.entities, self.bindings = {}, {}
        self.last_sync = self.error = None

    @property
    def connected(self):
        return self.last_sync is not None and self.error is None and bool(self.adapter.scope)

    async def discover(self):
        if self.adapter is None:
            return []
        try:
            snap = await self.adapter.snapshot()
        except Exception as exc:
            self.entities, self.bindings = {}, {}
            self.error = type(exc).__name__
            raise
        entities, bindings = {}, {}
        observed = {obs.entity_id: obs for obs in snap.observations}
        targets = self.adapter.household_controls
        grants = self.service.authorized_operations()
        for item in snap.entities:
            if target := targets.get(item.id):
                entities[item.id] = Entity(
                    id=item.id,
                    name=item.name,
                    room=item.room or "",
                    domain=target.kind,
                    state=_value(target.current()) if target.online else "unavailable",
                    attributes=target.attributes(),
                    capabilities={k: v[2] for k, v in _routes(target, grants).items()},
                )
            elif (obs := observed.get(item.id)) is not None:
                refs = {b.source: b.external_id for b in item.bindings}
                if "miloco-iid" not in refs:
                    continue
                bindings[item.id] = refs
                entities[item.id] = Entity(
                    id=item.id,
                    name=item.name,
                    room=item.room or "",
                    domain="sensor",
                    state=_value(obs.value),
                    attributes={"unit_of_measurement": obs.unit} if obs.unit else {},
                )
        self.entities, self.bindings, self.last_sync, self.error = entities, bindings, time.time(), None
        return list(entities.values())

    def configured_id(self, device):
        targets = self.adapter.household_controls if self.adapter else {}
        if device.entity_id in targets:
            return device.entity_id
        hits = [t for t in targets.values() if t.kind == "light" and device.did and t.did == device.did]
        if device.power_siid or device.power_piid:
            iid = f"prop.{device.power_siid}.{device.power_piid}"
            hits = [t for t in hits if t.fields.get("power") and t.fields["power"].iid == iid]
        return hits[0].id if len(hits) == 1 else None

    async def read(self, entity_id):
        target = self.adapter.household_controls.get(entity_id)
        if target:
            iids = [iid for iid, spec in target.properties.values() if spec.get("readable")]
            rows = (
                await self.service.read(target.did, iids, home_id=target.home_id)
                if iids and target.online
                else []
            )
            fresh = replace(target, raw={r["iid"]: r["value"] for r in rows if r["code"] == 0})
            return {
                "state": _value(fresh.current()),
                "attributes": fresh.attributes(),
                "identity": [target.scope, target.device_spec, self.service.grant_state()[0]],
            }
        refs = self.bindings.get(entity_id)
        if not refs:
            raise ValueError("unknown_device")
        rows = await self.service.read(
            refs["miloco-device"], [refs["miloco-iid"]], home_id=refs["miloco-home"]
        )
        return {"state": _value(rows[0]["value"]), "attributes": self.entities[entity_id].attributes}

    async def execute_current(self, action, *, request_id, guard, identity):
        target = self.adapter.household_controls.get(action.entity_id)
        if not target or not guard() or not identity:
            raise ValueError("device_binding_changed")
        scope, device_spec, epoch = identity
        if scope != target.scope or device_spec != target.device_spec:
            raise ValueError("device_binding_changed")
        grants = self.service.authorized_operations()
        validate_action(action, self.entities)
        route = _routes(target, grants).get(action.service)
        if not route:
            raise ValueError("device_authority_required")
        op, defaults, _ = route
        desired = {**defaults, **action.parameters}
        if "brightness_pct" in desired:
            desired["brightness"] = max(1, round(desired.pop("brightness_pct") * 255 / 100))
        values, revisions = target.command(op, desired, grants)
        outcome = await self.service.control(
            target.did,
            scope=scope,
            request_id=request_id,
            values=values,
            expected_revisions=revisions,
            expected_epoch=epoch,
            expected_device_spec=device_spec,
            dispatch_guard=guard,
        )
        if outcome["status"] != "accepted":
            raise ValueError("device_write_unconfirmed")


def validate_action(action, entities):
    entity = entities.get(action.entity_id)
    if not entity or action.service not in entity.capabilities:
        raise ValueError("Entity capability is not available")
    capability = entity.capabilities[action.service]
    schema = capability["parameters"]
    if set(action.parameters) - set(schema):
        raise ValueError("Unsupported action parameters")
    for name, rule in schema.items():
        if name not in action.parameters:
            if rule.get("required"):
                raise ValueError("Required action parameter missing")
            continue
        value = action.parameters[name]
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError("Value outside capability options")
        if rule.get("type") == "number":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not rule["min"] <= value <= rule["max"]
            ):
                raise ValueError("Value outside capability range")
    return capability["confirm"] or entity.category in ("config", "diagnostic")
