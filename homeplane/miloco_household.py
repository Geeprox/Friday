"""按 MIoT 服务和属性的类型名把家庭常用操作绑定到当前家庭的精确 IID。"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any

from .contracts import Binding, Capability, Entity, Observation
from .miloco_devices import _check_value
from .miloco_protocol import MilocoError, device_control_revision, miloco_digest
from .runtime_log import observe
from .switch_channels import SwitchRole, switch_modes, switch_role

POWER = {
    "light": "light.set",
    "switch": "switch.set",
    "fan": "fan.set",
    "climate": "climate.power",
    "humidifier": "humidifier.power",
    "water_heater": "water_heater.power",
}
SERVICE = {
    "light": "light",
    "switch": "switch",
    "outlet": "switch",
    "fan": "fan",
    "air-conditioner": "climate",
    "heater": "climate",
    "thermostat": "climate",
    "humidifier": "humidifier",
    "dehumidifier": "humidifier",
    "water-heater": "water_heater",
    "curtain": "cover",
    "airer": "cover",
    "motor-controller": "cover",
}
NUMERIC = {
    ("light", "brightness"): ("light.set", "brightness", {None, "percentage"}, 0, 100),
    ("light", "color-temperature"): ("light.color_temperature", "color_temp_kelvin", {"kelvin"}, 1000, 15000),
    ("climate", "target-temperature"): ("climate.temperature", "temperature", {"celsius"}, 0, 65),
    ("fan", "speed-level"): ("fan.percentage", "percentage", {"percentage"}, 0, 100),
    ("fan", "fan-level"): ("fan.percentage", "percentage", {"percentage"}, 0, 100),
    ("humidifier", "target-humidity"): ("humidifier.humidity", "humidity", {"percentage"}, 0, 100),
    ("cover", "target-position"): ("cover.position", "position", {"percentage"}, 0, 100),
    ("cover", "target-angle"): ("cover.tilt", "tilt_position", {"percentage"}, 0, 100),
}
MODES = {
    "auto": "auto",
    "cool": "cool",
    "dry": "dry",
    "fan": "fan_only",
    "fan_only": "fan_only",
    "heat": "heat",
    "heat_cool": "heat_cool",
    "自动": "auto",
    "制冷": "cool",
    "除湿": "dry",
    "送风": "fan_only",
    "制热": "heat",
}
MOTOR = {
    "open": "open",
    "up": "open",
    "close": "closed",
    "down": "closed",
    "stop": "stopped",
    "pause": "stopped",
    "打开": "open",
    "关闭": "closed",
    "停止": "stopped",
}
MOTION = {
    "opening": "opening",
    "closing": "closing",
    "stop": "stopped",
    "stopped": "stopped",
    "pause": "stopped",
    "paused": "stopped",
    "正在打开": "opening",
    "正在关闭": "closing",
    "停止": "stopped",
}
FAN_MODES = {"自动": "auto", "低风": "low", "中风": "medium", "middle": "medium", "高风": "high"}
HUMIDITY_MODES = {
    "constant_humidity": "auto",
    "const_humidity": "auto",
    "自动": "auto",
    "none": "normal",
    "标准": "normal",
    "智能模式": "smart",
    "轻音模式": "sleep",
    "干衣模式": "clothes drying",
    "睡眠": "sleep",
    "strong": "boost",
}
WATER_MODES = {
    "low": "低档",
    "medium": "中档",
    "high": "高档",
    "低档": "低档",
    "中档": "中档",
    "高档": "高档",
}
ENUM = {
    ("climate", "mode"): ("climate.mode", "hvac_mode", MODES, False),
    ("climate", "fan-level"): ("climate.fan_mode", "fan_mode", FAN_MODES, True),
    ("humidifier", "mode"): ("humidifier.mode", "mode", HUMIDITY_MODES, True),
    ("water_heater", "mode"): ("water_heater.mode", "operation_mode", WATER_MODES, False),
    ("cover", "motor-control"): ("cover.state", "state", MOTOR, False),
}
INTEGERS = {"uint8", "uint16", "uint32", "uint64", "int8", "int16", "int32", "int64", "int"}


CLEAR_FAULT = dict.fromkeys(
    ("nofault", "no_faults", "normal", "none", "no_fault", "no_fault_detected", "no_error"), "clear"
)


def _choices(spec, aliases, allow_other=False):
    choices = {}
    for row in spec.get("value_list") or []:
        if not isinstance(row, dict) or type(code := row.get("value")) is not int:
            return {}
        names = [
            s.strip().lower().replace("-", "_").replace(" ", "_")
            for s in (row.get("name"), row.get("description"))
            if isinstance(s, str) and s.strip()
        ]
        canonical = {aliases[s] for s in names if s in aliases}
        if len(canonical) > 1:
            return {}
        choice = next(iter(canonical), names[0] if allow_other and names else None)
        if choice is not None:
            if choice in choices or code in choices.values():
                return {}
            choices[choice] = code
    return choices


def _range(spec, units, low, high):
    values = spec.get("value_range")
    if (
        spec.get("format") not in INTEGERS | {"float"}
        or spec.get("unit") not in units
        or not isinstance(values, list)
        or len(values) != 3
        or not all(type(n) in (float, int) and math.isfinite(n) for n in values)
    ):
        return None
    return tuple(values) if low <= values[0] < values[1] <= high and values[2] > 0 else None


@dataclass
class Field:
    iid: str
    spec: dict
    operation: str
    key: str
    scale: tuple | None = None
    choices: dict | None = None

    def wire(self, value):
        if self.key == "power":
            if value not in ("on", "off"):
                raise MilocoError("unsupported_parameters")
            value = value == "on"
        elif self.choices:
            if value not in self.choices:
                raise MilocoError("unsupported_parameters")
            value = self.choices[value]
        elif self.key == "brightness":
            low, high, step = self.scale
            if type(value) is not int or not 1 <= value <= 255:
                raise MilocoError("unsupported_parameters")
            value = low + round((value - 1) / 254 * (high - low) / step) * step
        if self.spec.get("format") in INTEGERS and type(value) is float and value.is_integer():
            value = int(value)
        _check_value(self.spec, value)
        return value

    def view(self, value):
        if value is None:
            return None
        try:
            _check_value(self.spec, value)
        except MilocoError:
            return None
        if self.key == "power":
            return "on" if value else "off"
        if self.choices:
            return next((name for name, code in self.choices.items() if code == value), None)
        if self.key == "brightness":
            low, high, _ = self.scale
            return max(1, min(255, round(1 + 254 * (value - low) / (high - low))))
        return value


def _field(kind, iid, spec):
    name = spec.get("type_name")
    if name == "on" and kind in POWER and spec.get("format") == "bool":
        return Field(iid, spec, POWER[kind], "power")
    if numeric := NUMERIC.get((kind, name)):
        operation, key, units, low, high = numeric
        if scale := _range(spec, units, low, high):
            return Field(iid, spec, operation, key, scale)
    if enum := ENUM.get((kind, name)):
        operation, key, aliases, allow_other = enum
        if spec.get("format") in INTEGERS and (choices := _choices(spec, aliases, allow_other)):
            return Field(iid, spec, operation, key, choices=choices)
    return None


def control_input(iid, spec):
    """用于计算控制状态和写前版本的属性，排除同服务内无关的统计量。"""
    kind = SERVICE.get(spec.get("service_type_name"))
    name = spec.get("type_name")
    if kind and _field(kind, iid, spec):
        return True
    if kind == "cover":
        return name in {"current-position", "current-angle", "fault", "status"}
    return kind == "switch" and name in {"mode", "switch-mode"}


@dataclass
class Target:
    id: str
    did: str
    scope: str
    home_id: str
    kind: str
    entity: Entity
    fields: dict[str, Field]
    properties: dict[str, tuple[str, dict]]
    raw: dict[str, Any]
    device_spec: str
    online: bool
    position_semantics: str = "travel"
    feedback_quality: str = "reported"
    switch_role: SwitchRole | None = None

    @property
    def relay_available(self):
        return self.kind != "switch" or self.switch_role == "relay"

    def capabilities(self, grants):
        allowed = {
            key: f
            for key, f in self.fields.items()
            if f.spec.get("writeable") is True and (self.did, f.iid) in grants and self.relay_available
        }
        caps = []
        for key, f in allowed.items():
            if key == "brightness":
                continue
            args = {
                "name": f.operation,
                "access": "write",
                "support": "supported",
                "verification": "protocol",
            }
            if f.choices:
                args["choices"] = list(f.choices)
            if f.scale:
                args.update(minimum=f.scale[0], maximum=f.scale[1], step=f.scale[2], unit=f.spec.get("unit"))
            if f.operation == "light.set" and "brightness" in allowed:
                args.update(minimum=1, maximum=255, step=1, unit="ha_brightness")
            caps.append(Capability(**args))
        return caps

    def command(self, operation, desired, grants):
        if not self.relay_available:
            raise MilocoError("unsupported")
        values, revisions = {}, {}
        for key, value in desired.items():
            field = self.fields.get(key)
            if not field or field.operation != operation or field.spec.get("writeable") is not True:
                raise MilocoError("unsupported")
            if (self.did, field.iid) not in grants:
                raise MilocoError("unauthorized")
            values[field.iid] = field.wire(value)
            revisions[field.iid] = field.spec["revision"]
        return values, revisions

    def _cover_reports(self, raw):
        """解析可读属性。设备上报的位置尚未通过故障状态核验。"""
        actual = {}
        for name in ("fault", "status", "current-position", "current-angle"):
            pair = self.properties.get(name)
            if not pair or pair[1].get("readable") is not True or pair[0] not in raw:
                continue
            iid, spec = pair
            value = raw[iid]
            if name in {"fault", "status"}:
                aliases = MOTION if name == "status" else CLEAR_FAULT
                choices = _choices(spec, aliases, allow_other=name == "fault")
                actual[name] = next((k for k, v in choices.items() if type(value) is int and v == value
                                     and (name != "fault" or "clear" in choices)), "unknown")
            elif (self.feedback_quality != "unreliable" and _range(spec, {"percentage"}, 0, 100)
                  and type(value) in (int, float) and 0 <= value <= 100):
                actual[name] = value
        return actual

    def cover_feedback(self, raw):
        """只有读到明确无故障的位置才能用于指令确认、手势及自动化。"""
        actual = self._cover_reports(raw)
        if "fault" in self.properties and actual.get("fault") != "clear":
            actual.pop("current-position", None)
            actual.pop("current-angle", None)
        return actual

    def cover_display(self):
        """详情页单列未确认的数值，与目标属性和可用于动作判断的状态隔离。"""
        if self.kind != "cover" or not self.online or "fault" not in self.properties:
            return {}
        report = self._cover_reports(self.raw)
        if report.get("fault") == "clear":
            return {}
        result = {"cover_diagnostic": "not_reported"}
        if report.get("fault") is not None:
            code = self.raw.get(self.properties["fault"][0])
            result["cover_diagnostic"] = "unknown" if report["fault"] == "unknown" else "fault"
            if type(code) is int and -(2**31) <= code < 2**32:
                result["cover_status_code"] = code
        if self.position_semantics == "travel" and "current-position" in report:
            result["reported_position"] = report["current-position"]
        return result

    def cover_status(self):
        if not self.online:
            return {"status": "unavailable", "position": None}
        feedback = self.cover_feedback(self.raw)
        position = feedback.get("current-position") if self.position_semantics == "travel" else None
        if feedback.get("fault") not in {None, "clear", "unknown"}:
            status = "fault"
        elif feedback.get("status") in {"opening", "closing"}:
            status = "moving"
        else:
            status = "ready" if position is not None else "unconfirmed"
        return {"status": status, "position": position}

    def attributes(self):
        attrs = {key: field.view(self.raw.get(field.iid)) for key, field in self.fields.items()}
        if self.kind == "cover":
            feedback = self.cover_feedback(self.raw) if self.online else {}
            attrs.update(current_position=feedback.get("current-position"),
                         current_tilt_position=feedback.get("current-angle"))
            if self.position_semantics != "travel" or self.feedback_quality != "reported":
                attrs.update(position_semantics=self.position_semantics, feedback_quality=self.feedback_quality,
                             requested_position=attrs.get("position"))
        return {k: v for k, v in attrs.items() if v is not None}

    def current(self):
        if self.kind == "cover":
            pos = self.cover_status()["position"]
            return "closed" if pos == 0 else "open" if type(pos) in (int, float) else None
        attrs = self.attributes()
        if self.kind == "climate" and attrs.get("power") != "off":
            return attrs.get("hvac_mode") or attrs.get("power")
        return attrs.get("power")

    def waiting_for_control(self, pending):
        """写前核对同一服务的控制版本。无需等电量、照度或其他通道。"""
        power = self.fields.get("power")
        if power and power.spec.get("readable") and power.view(self.raw.get(power.iid)) is None:
            return True
        return bool(pending) and any(pair and pair[0] in pending and control_input(*pair)
                                     for pair in self.properties.values())

    def latch_iids(self):
        """列出确定当前设备状态所需的全部属性，分别核对推送时间。"""
        if self.kind == "cover":
            prop = self.properties.get("current-position")
            if not prop or self.current() is None:
                return []
            return [self.properties[name][0] for name in ("current-position", "fault") if name in self.properties]
        power = self.fields.get("power")
        mode = self.fields.get("hvac_mode")
        if self.kind == "climate" and mode and self.attributes().get("power") != "off":
            return [f.iid for f in (power, mode) if f is not None]
        return [power.iid] if power else []

    async def light_readback(self, adapter):
        fields = [self.fields.get(key) for key in ("power", "brightness")]
        if not self.online or self.kind != "light" or any(not f or f.spec.get("readable") is not True for f in fields):
            raise MilocoError("brightness_state_unavailable")
        if self.scope != adapter.scope:
            raise MilocoError("miloco_scope_changed")
        rows = await adapter.service.read(self.did, [f.iid for f in fields], home_id=self.home_id)
        values = {row["iid"]:row.get("value") for row in rows if type(row.get("code")) is int and row["code"] == 0}
        return {f.key: f.view(values.get(f.iid)) for f in fields}


def targets_for_device(device, scope, product, rows, calibration=None):
    if device.get("addressable") is False:
        return []
    groups = {}
    for iid, spec in device["spec"].items():
        if iid.startswith("prop."):
            groups.setdefault(iid.split(".")[1], []).append((iid, spec))
    out = []
    modes = switch_modes(groups)
    for sid, props in groups.items():
        types = {p.get("service_type_name") for _, p in props}
        if len(types) != 1 or not (kind := SERVICE.get(types.pop())):
            continue
        names, fields = {}, {}
        for iid, spec in props:
            name = spec.get("type_name")
            names[name] = None if name in names else (iid, spec)
            if field := _field(kind, iid, spec):
                fields[field.key] = None if field.key in fields else field
        fields = {key: f for key, f in fields.items() if f and names.get(f.spec["type_name"])}
        if not fields:
            continue
        raw = {r["iid"]: r.get("value") for r in rows if type(r.get("code")) is int and r["code"] == 0}
        stable = product.id + ":service." + sid
        semantics, quality = "travel", "reported"
        if (kind == "cover" and calibration and str(calibration["did"]) == device["did"]
                and (not calibration.get("model") or calibration["model"] == device.get("model"))
                and all(names.get(name) and names[name][0] == f"prop.{siid}.{piid}"
                        for name, (siid, piid) in calibration["refs"].items())):
            semantics = calibration.get("position_semantics", semantics)
            quality = calibration.get("feedback_quality", quality)
        device_revision = device_control_revision(device)
        version = miloco_digest(
            [
                scope,
                device["did"],
                sid,
                [(i, s.get("revision"), raw.get(i) if control_input(i, s) else None)
                 for i, s in sorted(props)],
                device_revision,
                *([semantics, quality] if (semantics, quality) != ("travel", "reported") else []),
            ]
        )
        entity = Entity(
            id=stable,
            name=product.name,
            kind=kind,
            room=product.room,
            physical_source_id=product.id,
            state_version=version,
            bindings=[*product.bindings, Binding(source="miloco-service", external_id=sid)],
            capabilities=[
                Capability(name=kind + ".state", access="read", support="supported", verification="protocol")
            ],
        )
        out.append(
            Target(
                stable,
                device["did"],
                scope,
                device["home_id"],
                kind,
                entity,
                fields,
                {k: v for k, v in names.items() if v},
                raw,
                device_revision,
                device.get("online") is True,
                semantics, quality, switch_role(modes, sid, raw) if kind == "switch" else None,
            )
        )
    for target in out:
        if len(out) > 1:
            sid = target.entity.bindings[-1].external_id
            service_label = next(
                (s.get("service_description") for _, s in groups[sid] if s.get("service_description")), None
            )
            target.entity.name = product.name + " · " + (service_label or "服务 " + sid)
    return out


def observation(target, at):
    return Observation(
        entity_id=target.id,
        capability=target.kind + ".state",
        physical_source_id=target.entity.physical_source_id,
        value=target.current(),
        received_at=at,
        ingest_source="miloco",
        freshness_basis="unknown",
        transport_health="online" if target.online else "offline",
    )


class Writer:
    def __init__(self, adapter, target, request, *, action_id, epoch, guard, confirmation_guard, on_dispatch=None):
        self.adapter, self.target, self.request = adapter, target, request
        self.action_id, self.epoch, self.guard, self.on_dispatch = action_id, epoch, guard, on_dispatch
        self.operation = getattr(request, "operation", "light.set")
        self.values, self.revisions = target.command(self.operation, request.desired, adapter.grants())
        self._confirmation_guard = confirmation_guard
        self._credential = adapter.service.display_credential
        self._interrupted = False
        self._awaiting_ack = False
        self._changed_before_send = False
        self._wake = asyncio.Event()
        self._notices = {}
        self._last_read = {}
        self._required = set(self.read_iids())
        self._started_ms = time.time_ns() // 1_000_000

    def superseded_by(self, sent):
        if self.target.did != sent.target.did:
            return False
        if self.target.kind == "cover" and self.request.target == sent.request.target:
            return True
        return not self.values.keys().isdisjoint(sent.values)

    def interrupt(self, *, stream_gap=False):
        # 已发出的动作不能撤回。若仅在等待网关受理时断流，之后仍可从当前授权独立取证。
        if stream_gap and self._awaiting_ack:
            self._notices.clear()
            self._wake.clear()
            return
        self._interrupted = True
        self._wake.set()

    def ready_to_send(self):
        return (not self._interrupted and not self._changed_before_send
                and self.adapter.service.confirmation_current(self.target, self._credential))

    def notice(self, iid, value, stamp, fresh):
        # 发送前最后一次目录复核仍允许接收事件。开关模式可能登记在同设备的另一路服务。
        if (any(key == iid and control_input(key, spec) for key, spec in self.target.properties.values())
                or self.target.kind == "switch" and iid in self.target.raw):
            before = self.target.raw.get(iid)
            if type(before) is not type(value) or before != value:
                self._changed_before_send = True
        if iid in self._required:
            self._notices[iid] = value
            if fresh and stamp >= self._started_ms:
                self._wake.set()

    def _check_source(self):
        if (self._interrupted or self.adapter.scope != self.target.scope or not self._confirmation_guard()
                or not self.adapter.service.confirmation_current(self.target, self._credential)):
            raise MilocoError("miloco_scope_changed")

    async def wait_for_hint(self, delay):
        """新上报仅能提前下一次独立读取，不能单独确认动作。"""
        try:
            async with asyncio.timeout(delay):
                while True:
                    await self._wake.wait()
                    self._wake.clear()
                    if self._interrupted:
                        raise MilocoError("miloco_scope_changed")
                    if self._report(self._last_read | self._notices)["matched"]:
                        return True
        except TimeoutError:
            return False

    async def verification_times(self):
        """首读立即进行，最多插入一次事件触发的读回，未确认时仍保留原来的核对窗口。"""
        yield
        if not self.can_confirm():
            return
        expedited = False
        loop = asyncio.get_running_loop()
        for delay in (.25, .5, 1, 2):
            deadline = loop.time() + delay
            if not expedited and await self.wait_for_hint(delay):
                expedited = True
                yield
            if expedited:
                if loop.time() >= deadline:
                    continue
                await asyncio.sleep(deadline - loop.time())
            yield

    def can_confirm(self):
        # 规格没有可读的停止或无故障语义时，重复轮询也无法确认到位。
        if self.target.kind != "cover":
            return self.values.keys() <= self._required
        for name, aliases, needed in (("fault", CLEAR_FAULT, "clear"), ("status", MOTION, "stopped")):
            prop = self.target.properties.get(name)
            if prop and (prop[0] not in self._required or needed not in _choices(prop[1], aliases, name == "fault")):
                return False
        return True

    @observe('device.call', upstream='miloco')
    async def send(self, desired):
        def dispatched():
            self.on_dispatch()
            self.adapter.supersede_confirmations(self)
            self._awaiting_ack = True

        result = await self.adapter.service.control(
            self.target.did,
            scope=self.target.scope,
            request_id=self.action_id,
            values=self.values,
            expected_revisions=self.revisions,
            expected_epoch=self.epoch,
            dispatch_guard=self.guard,
            expected_device_spec=self.target.device_spec,
            on_dispatch=dispatched,
        )
        self._awaiting_ack = False
        return {"accepted": "accepted", "rejected": "rejected_by_miloco"}.get(
            result.get("status"), "miloco_outcome_unknown"
        )

    async def cover_preflight(self):
        """用当前快照核对已知故障，以及设备同时报告的目标和实测位置。"""
        target = self.target
        feedback = target.cover_feedback(target.raw)
        if feedback.get("fault") not in (None, "clear", "unknown"):
            return "cover_fault", {**feedback, "matched": False, "physical_confirmation": False}
        if target.feedback_quality == "unreliable" or self.request.desired.get("state") == "stopped":
            return None
        if target.position_semantics == "slat_angle" and self.operation == "cover.state":
            return None
        tilt = self.operation == "cover.tilt"
        key = "tilt_position" if tilt else "position"
        arrival = self.request.desired.get(key)
        if arrival is None:
            arrival = {"open": 100, "closed": 0}.get(self.request.desired.get("state"))
        current = feedback.get("current-angle" if tilt else "current-position")
        goal = target.fields.get(key)
        if (arrival is None or current != arrival or not goal or goal.spec.get("readable") is not True
                or goal.view(target.raw.get(goal.iid)) != arrival
                or "status" in target.properties and feedback.get("status") != "stopped"):
            return None
        return "already_at_target", {**feedback, "matched": True, "source": "miloco_property_readback",
                                     "physical_confirmation": False}

    def read_iids(self):
        if self.target.kind != "cover":
            return [
                f.iid
                for key, f in self.target.fields.items()
                if key in self.request.desired and f.spec.get("readable") is True
            ]
        stopped = self.request.desired.get("state") == "stopped"
        required = "status" if stopped else "current-angle" if self.operation == "cover.tilt" else "current-position"
        feedback = self.target.properties.get(required)
        if (not feedback or feedback[1].get("readable") is not True
                or not stopped and (self.target.feedback_quality == "unreliable"
                                    or self.target.position_semantics == "slat_angle" and self.operation == "cover.state")):
            return []
        names = list(dict.fromkeys([required, "status", "fault"]))
        return [
            prop[0]
            for name in names
            if (prop := self.target.properties.get(name)) and prop[1].get("readable") is True
        ]

    @observe('device.readback', upstream='miloco')
    async def readback(self):
        self._check_source()
        self._notices.clear()
        self._wake.clear()
        iids = self.read_iids()
        display = getattr(self.adapter, "display", None)
        if display:
            fence = display.binding, display.epoch
            device = display.devices.get(self.target.did)
        started = time.monotonic()
        rows = await self.adapter.service.read(self.target.did, iids, home_id=self.target.home_id)
        self._check_source()
        # 等待设备期间到达的相反上报使旧响应失效。同值上报不能代替缺失字段。
        rows = [row for row in rows if row["iid"] not in self._notices
                or (type(row.get("value")) is type(self._notices[row["iid"]])
                    and row.get("value") == self._notices[row["iid"]])]
        if (display and device and display.binding and fence == (display.binding, display.epoch)
                and display.binding[0] == self.target.scope and display.devices.get(self.target.did) is device):
            display.accept(device, rows, started, time.monotonic())
        self._last_read = {r["iid"]: r["value"] for r in rows if type(r.get("code")) is int and r["code"] == 0}
        return self._report(self._last_read)

    def _report(self, raw):
        actual = {}
        if self.target.kind == "cover":
            actual = self.target.cover_feedback(raw)
            desired = self.request.desired
            state = desired.get("state")
            if state == "stopped":
                match = actual.get("status") == "stopped"
            else:
                arrival = {"open": 100, "closed": 0}.get(
                    state, desired.get("position", desired.get("tilt_position"))
                )
                present = "current-angle" if self.operation == "cover.tilt" else "current-position"
                match = actual.get(present) == arrival and (
                    "status" not in self.target.properties or actual.get("status") == "stopped"
                )
            match = match and ("fault" not in self.target.properties or actual.get("fault") == "clear")
        else:
            for key in self.request.desired:
                field = self.target.fields[key]
                actual[key] = field.view(raw.get(field.iid))
            # float 规格可由中枢用整数 JSON 回报；字段校验仍排除布尔值混入数值。
            match = all(value is not None for value in actual.values()) and all(
                raw.get(iid) == value for iid, value in self.values.items()
            )
        return {
            **actual,
            "matched": match,
            "source": "miloco_property_readback",
            "physical_confirmation": False,
        }

    @staticmethod
    def matches(_desired, report):
        return report.get("matched") is True
