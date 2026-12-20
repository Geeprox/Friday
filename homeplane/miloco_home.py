"""将当前米家家庭的设备规格和逐项读回投影为 Friday 家庭快照。"""
from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from contextlib import AsyncExitStack, aclosing, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from .miloco_directory import DirectoryRecovery
from .miloco_display import DisplayProjection, DisplayReadings, DisplaySamples
from .shared_reads import SharedReads
from .runtime_log import slow_stage
from .contracts import (
    Binding,
    CanonicalState,
    Capability,
    Entity,
    Event,
    Observation,
    PhysicalDevice,
    Snapshot,
)
from .event_provenance import SourceContextProvider, entity_binding, source_digest, valid_label
from .miloco_device_changes import event_specifications, gap_reason
from .miloco_household import observation, targets_for_device
from .miloco_protocol import MilocoError, miloco_digest
from .miloco_query import ManualControlSelection, MilocoQuestionSource, MilocoQuerySelection, RuleSelection
from .quality import resolve


def _identity(scope, did):
    return "miloco:" + miloco_digest([scope, did])[:32]


def _unit(value):
    return {"celsius": "°C", "percentage": "%", "lux": "lx"}.get(value, value) if isinstance(value, str) else None


def _property_name(prop, iid):
    return prop.get("type_name") or iid


def _spec_revision(prop):
    return prop.get("revision") or miloco_digest(prop)


def _superseded(did, row, reports, previous):
    key = did, row["iid"]
    notice = reports.get(key)
    return (notice is not None and notice is not previous.get(key)
            and (type(notice[0]) is not type(row.get("value")) or notice[0] != row.get("value")))


def _source_key(entity):
    return (entity.id, entity.physical_source_id, entity.room,
            tuple((b.source, b.external_id) for b in entity.bindings))


def _project_device(scope, device, rows, reports, received_at, calibration=None, event_specs=None, stamps=None,
                    properties=None):
    stamps = stamps or {}
    did, home_id = device["did"], device["home_id"]
    physical = _identity(scope, did)
    room, name = device.get("room") or None, device.get("name") or device.get("model") or did
    bindings = [Binding(source="miloco-home", external_id=home_id), Binding(source="miloco-device", external_id=did)]
    if valid_label(device.get("room_id")):
        bindings.append(Binding(source="miloco-room", external_id=device["room_id"]))
    entities, observations, states = [], [], []
    values = {row["iid"]: row for row in rows}
    visible_spec = {**device["spec"], **event_specs} if event_specs else device["spec"]
    for iid, prop in sorted(visible_spec.items()):
        if properties is not None and iid in properties:
            entity, observed, state = properties[iid]
            entities.append(entity)
            if observed is not None:
                observations.append(observed)
                states.append(state)
            continue
        entity_id = physical + ":" + iid
        label, unit = _property_name(prop, iid), _unit(prop.get("unit"))
        access = []
        if prop.get("readable") is True:
            access.append("read")
        if prop.get("writeable") is True or iid.startswith("action."):
            access.append("write")
        if prop.get("notify") is True or iid.startswith("event."):
            access.append("event")
        caps = [Capability(name=label, access=item, support="supported", unit=unit, verification="protocol") for item in access]
        if iid.startswith("event."):
            for arg_iid, argument in prop.get("arguments", {}).items():
                caps.append(Capability(name=arg_iid, access="event", support="supported",
                                       unit=_unit(argument.get("unit")), verification="protocol"))
        if iid.startswith("prop.") and prop.get("notify") is True:
            caps.append(Capability(name=label + ".transition", access="event", support="supported",
                                   unit=unit, verification="protocol"))
        row = values.get(iid, {})
        available = (device.get("online") is True and type(row.get("code")) is int and row["code"] == 0
                     and row.get("value") is not None)
        value = row.get("value") if available else None
        if isinstance(value, float) and not math.isfinite(value):
            value, available = None, False
        key = did, iid
        notice = reports.get(key) if device.get("online") is not False else None
        if notice and available and (type(notice[0]) is not type(value) or notice[0] != value):
            reports.pop(key)
            notice = None
        if notice and not available:
            value, available = notice[0], True
        entities.append(Entity(
            id=entity_id, physical_source_id=physical, name=prop.get("description") or label,
            kind="sensor" if "read" in access and "write" not in access else device.get("category") or "device",
            room=room, bindings=[*bindings, Binding(source="miloco-iid", external_id=iid),
                                 Binding(source="miloco-spec", external_id=_spec_revision(prop))],
            capabilities=caps, state_version=miloco_digest([home_id, did, iid, prop, device.get("online"), available, value]),
        ))
        if "read" not in access and not (prop.get("notify") and iid.startswith("prop.")):
            if properties is not None:
                properties[iid] = entities[-1], None, None
            continue
        observations.append(Observation(
            entity_id=entity_id, capability=label, value=value, unit=unit, physical_source_id=physical,
            ingest_source="miloco:" + notice[2] if notice else "miloco",
            source_reported_at=notice[1] if notice else None,
            received_at=notice[4] if notice else stamps.get(iid, received_at),
            freshness_basis="upstream_report" if notice else "unknown",
            semantics="change_triggered" if notice and notice[2] == "iot_push" else "latched_state",
            transport_health="online" if available else "offline" if device.get("online") is False else "unknown",
        ))
        # 上游状态接口没有设备采样时刻。回包时间不能证明这个读数足以驱动时效性规则。
        states.append(CanonicalState(
            id=entity_id + ":" + label, value=value, unit=unit, quality="suspect" if available else "unknown",
            reasons=["sample_time_unknown" if available else "property_unavailable"],
            selected_source=physical if available else None, as_of=notice[1] if notice else stamps.get(iid, received_at),
        ))
        if properties is not None:
            properties[iid] = entities[-1], observations[-1], states[-1]
    device_capabilities = {(cap.name, cap.access): cap for entity in entities for cap in entity.capabilities}
    product = PhysicalDevice(id=physical, name=name, kind=device.get("category") or "device", room=room,
                             function_ids=[e.id for e in entities], bindings=bindings,
                             limitations=["miloco_device_route_unavailable"] if device.get("addressable") is False else [],
                             capabilities=list(device_capabilities.values()), identity_basis="xiaomi_identifier")
    if device.get("online") is not True:
        product.limitations.append("miloco_device_offline" if device.get("online") is False
                                   else "miloco_device_availability_unknown")
    targets = targets_for_device(device, scope, product, rows, calibration)
    # 其他设备仍在采样时，本机可能收到同值推送。用合并时刻核验，不改写读回时刻。
    checked_at = datetime.now(UTC)
    for target in targets:
        entities.append(target.entity)
        product.function_ids.append(target.id)
        reported = observation(target, min((stamps.get(iid, received_at) for iid in target.latch_iids()),
                                           default=received_at))
        notices = [reports.get((did, iid)) for iid in target.latch_iids()]
        if (target.online and reported.value is not None and notices and
                all(n and n[2] == "iot_push" and n[1] <= n[4] <= checked_at
                    and checked_at - n[1] < timedelta(seconds=30)
                    for n in notices)):
            # 取所用属性中最早的推送时刻。一次重复轮询不能延长旧状态的有效期。
            earliest = min(n[1] for n in notices)
            reported = reported.model_copy(update={"source_reported_at": earliest, "freshness_basis": "upstream_report",
                                                   "ingest_source": "miloco:iot_push", "semantics": "latched_state"})
            state = resolve(reported, checked_at, ttl_seconds=30)
            states.append(state.model_copy(update={"valid_until": earliest + timedelta(seconds=30)}))
        observations.append(reported)
    return product, entities, observations, states, targets


class MilocoHome(SourceContextProvider):
    def __init__(self, service):
        self.service = service
        self.url = service.settings.miloco_origin
        self.scope = None
        self._last = None
        self._registry = None
        self.query_generation = 0
        self.household_controls = {}
        self._transport = "unknown"
        self._failure = None
        self._closed = False
        self._catalog_gate = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._snapshots = SharedReads()
        self._sampling = asyncio.Lock()
        self._membership = 0
        self._active_reads = {}
        self._confirmations = set()
        self._boot = str(uuid4())
        self.connection_id = None
        self._property_stream = False
        self._task = self._event_sink = None
        self._journal_ready = False
        self._events = deque(maxlen=128)
        self._rooms = {}
        self._functions = {}
        self._sequence = 0
        self._reports = {}
        self._unchecked_reports = set()
        self.display = DisplayReadings()
        self._directory = DirectoryRecovery(service, self.display)
        self._event_devices = {}
        self._event_members = {}
        self._source_contexts = set()
        self._source_bindings = None
        self._last_gap = None
        self._rejected_events = {"count": 0}

    @property
    def instance_id(self):
        return self.scope

    def health(self):
        return {"mode": "miloco", "source": "miloco", "transport": self._transport, "simulated": False,
                "registry_available": self._registry is not None, "failure": self._failure,
                "continuous_subscription": self.connection_id is not None, "observation_gap": self.connection_id is None,
                "rejected_events": self._rejected_events.copy(),
                "diagnostic_journal_available": self._journal_ready, "gap_reason": self._last_gap}

    def catalog_current(self):
        # 核对授权只依赖当前家庭目录，首次操作不必等待整屋遥测完成。
        return (bool(self.scope) and self._registry is not None
                and self.scope == getattr(self.service, "_scope", self.scope)
                and self.url == self.service.settings.miloco_origin)

    def grants(self):
        if not self.catalog_current():
            return set()
        return self.service.authorized_operations()

    def _entity_source_context(self, entity, binding):
        registered = self._functions.get(entity.id)
        if not self.scope or registered is None or registered.room != entity.room or entity_binding(registered) != binding:
            return None
        return source_digest(["friday.event-source.v1", "miloco", self.scope, entity.room, binding])

    def _registered_room_context(self, room):
        ids = self._rooms.get(room, set())
        if self.scope and len(ids) == 1:
            return source_digest(["friday.registered-room.v1", "miloco", self.scope, next(iter(ids))])
        return None

    def owns_event(self, event):
        return bool(self.scope and event.source_context and event.source_context in self._source_contexts)

    def _clear_event_history(self):
        self._events.clear()
        self._rejected_events = {"count": 0}

    @contextmanager
    def watch_confirmation(self, writer):
        """仅在动作执行期间通知目标读者，不把展示缓存作为回执。"""
        self._confirmations.add(writer)
        try:
            yield
        finally:
            self._confirmations.remove(writer)

    def supersede_confirmations(self, sent):
        """以实际派发为界，旧读取不能给已被改写的属性或已被停止的帘机报成功。"""
        for writer in self._confirmations:
            if writer is not sent and writer.superseded_by(sent):
                writer.interrupt()

    def _disconnect_stream(self):
        for writer in self._confirmations:
            writer.interrupt(stream_gap=True)
        self._directory.disconnect()
        if self.connection_id is not None:
            self.query_generation += 1
            if hasattr(self.service, "invalidate_stream"):
                self.service.invalidate_stream()
        for did, device in self._event_devices.items():
            for iid in device["spec"]:
                entity = self._functions.pop(_identity(self.scope, did) + ":" + iid, None)
                if entity:
                    self._source_bindings = None
                    self._source_contexts.discard(source_digest(["friday.event-source.v1", "miloco", self.scope,
                                                                 entity.room, entity_binding(entity)]))
        self._event_devices.clear()
        self.connection_id, self._sequence = None, 0
        self._property_stream = False
        self._reports.clear()
        self._unchecked_reports.clear()
        self.display.clear()

    def _extra_event_specs(self, device):
        announced = self._event_devices.get(device["did"])
        if announced and all(announced[key] == device.get(key) for key in ("room_id", "model", "home_id")):
            return announced["spec"]
        return None

    def button_channels(self, device, did):
        """把已登记的同服务按键手势归成一个通道，保留每种手势的规则实体。"""
        channels = {}
        registered = self._event_devices.get(did, {}).get("spec", {})
        for iid, spec in sorted(registered.items()):
            name, service = spec["type_name"], spec["service_type_name"]
            if name not in {"button-press", "button-pressed", "key-press", "key-pressed"} and not (
                service in ("button", "remote-control", "wireless-switch", "switch") and
                name in {"click", "single-click", "double-click", "triple-click", "long-press",
                         "single-press", "double-press", "long-press-down", "long-press-up"}
            ):
                continue
            entity = device.id + ":" + iid
            if entity not in device.function_ids:
                continue
            sid = iid.split(".")[1]
            channel = channels.setdefault(sid, dict(id=entity, name=device.name, role="event",
                                                     basis="miloco_event", events=[]))
            channel["events"].append(dict(entity=entity, iid=iid, name=spec.get("description") or name))
        for entity_id in device.function_ids:
            target = self.household_controls.get(entity_id)
            role = getattr(target, "switch_role", None)
            if role not in {"wireless", "unknown"}:
                continue
            sid = next(b.external_id for b in target.entity.bindings if b.source == "miloco-service")
            channel = channels.setdefault(sid, dict(events=[]))
            channel.update(id=target.id, name=target.entity.name, role=role, basis="miloco_switch_mode")
        if len(channels) > 1:
            for sid, channel in channels.items():
                if channel["name"] == device.name:
                    channel["name"] = f"{device.name} · 服务 {sid}"
        return list(channels.values())

    def _register_events(self, frame):
        did = frame["did"]
        row = next((d for d in self._registry["devices"] if d["did"] == did), None) if self._registry else None
        if row is None:
            return
        identity = (row["home_id"], frame.get("room_id"), frame.get("model"))
        if self._event_members.get(did) != identity:
            return
        device = {**row, "spec": event_specifications(frame)}
        previous = self._event_devices.get(did)
        self._event_devices[did] = ({**device, "spec": {**previous["spec"], **device["spec"]}}
                                    if previous else device)
        _, entities, _, _, _ = _project_device(self.scope, device, [], {}, datetime.now(UTC))
        for entity in entities:
            binding = entity_binding(entity)
            if binding:
                self._source_bindings = None
                self._functions[entity.id] = entity
                self._source_contexts.add(self._entity_source_context(entity, binding))

    def _record_device_event(self, frame):
        did, iid = frame["did"], frame["iid"]
        entity = self._functions.get(_identity(self.scope, did) + ":" + iid)
        if (not entity or iid not in self._event_devices.get(did, {}).get("spec", {}) or
                frame.get("source") != "local_central" or not isinstance(frame.get("arguments"), dict)):
            return
        binding = entity_binding(entity)
        context = self._entity_source_context(entity, binding) if binding else None
        if context is None:
            return
        try:
            recorded = datetime.fromtimestamp(frame["received_at_ms"] / 1000, UTC)
        except (OverflowError, OSError, ValueError):
            return
        now = datetime.now(UTC)
        self._record(Event(source="miloco", kind="source-report", correlation_id=str(uuid4()), boot_id=self._boot,
                           source_context=context,
                           source_seq=f"{self.connection_id}:{self._sequence}", wall_time=recorded, received_at=now,
                           monotonic_time=time.monotonic(), time_basis="upstream_event",
                           payload={"entity_id": entity.id, "capability": entity.capabilities[0].name, "value": True,
                                    "event_iid": iid, "arguments": frame["arguments"], "ingest_source": "local_central",
                                    "live_packet": frame.get("live_packet") is True,
                                    "trigger_eligible": frame.get("live_packet") is True and
                                                        0 <= (now - recorded).total_seconds() <= 30,
                                    "hardware_sample_time_known": False}))

    def _prune_reports(self, realm, devices, *, unchanged=False):
        """目录和登记表完全复用时只核对新增上报，换源或换目录要全量复核。"""
        pending = self._unchecked_reports
        self._unchecked_reports = set()
        keys = pending if unchanged else tuple(self._reports)
        if not keys:
            return
        roster = {device["did"]: device for device in devices if device.get("online") is not False}
        prefixes = {}
        for did, iid in keys:
            device = roster.get(did)
            spec = device and device["spec"].get(iid)
            if did not in prefixes:
                prefixes[did] = _identity(realm, did) + ":"
            old = self._functions.get(prefixes[did] + iid)
            if old is not None and spec:
                bindings = {b.source: b.external_id for b in old.bindings}
                if (old.room == (device.get("room") or None)
                        and bindings.get("miloco-room") == (device.get("room_id") or None)
                        and bindings.get("miloco-spec") == _spec_revision(spec)):
                    continue
            self._reports.pop((did, iid))

    async def property_reports(self, did, *, scope, home_id):
        """返回当前家庭和连接内的纯通知属性上报，保留中枢与 Friday 各自的接收时刻。"""
        # 目录返回后的剪裁和投影同步完成，等待上游时事件流仍可接收上报。
        async with self._catalog_gate:
            if self._closed or self.url != self.service.settings.miloco_origin:
                raise MilocoError("miloco_source_inactive")
            try:
                catalog = await self.service.snapshot_catalog()
                if self._closed or self.url != self.service.settings.miloco_origin:
                    raise MilocoError("miloco_scope_changed")
            except MilocoError as exc:
                if str(exc) in {"miloco_scope_changed", "miloco_authorization_required"}:
                    self._disconnect_stream()
                else:
                    self._reports.clear()
                    self._unchecked_reports.clear()
                raise
            devices = catalog["devices"]
            if self.scope != catalog["scope"]:
                self._disconnect_stream()
            self._prune_reports(catalog["scope"], devices)
            device = next((item for item in devices if item["did"] == did), None)
            if scope != catalog["scope"] or not device or home_id != device["home_id"]:
                raise MilocoError("miloco_scope_changed")
            rows = []
            for iid, spec in device["spec"].items():
                notice = self._reports.get((did, iid))
                if notice and iid.startswith("prop.") and spec.get("notify") and not spec.get("readable"):
                    value, recorded, source, _, received = notice
                    rows.append(dict(iid=iid, value=value, source=source, source_reported_at=recorded,
                                     received_at=received, measured_at=None))
            return dict(scope=scope, home_id=home_id, did=did, reports=rows)

    def _receive(self, frame):
        kind = frame.get("kind")
        if kind == "gap":
            self._disconnect_stream()
            reason = gap_reason(frame.get("reason"))
            if self.scope and frame.get("scope") == self.scope and self._last_gap != reason:
                self._last_gap = reason
                self._record(Event(source="miloco", source_context=self.scope, kind="observation-gap",
                                   correlation_id=str(uuid4()), boot_id=self._boot, wall_time=datetime.now(UTC),
                                   monotonic_time=time.monotonic(), time_basis="local_event",
                                   payload={"reason": reason, "trigger_eligible": False}))
            return
        if not self.scope or frame.get("scope") != self.scope:
            self._disconnect_stream()
            return
        stream, seq = frame.get("stream_id"), frame.get("seq")
        if kind == "open":
            if stream == self.connection_id:
                return
            if self.connection_id is not None:
                self._disconnect_stream()
            if isinstance(stream, str) and stream and type(seq) is int:
                self.connection_id, self._sequence = stream, seq
                self._property_stream = (frame.get('property_reports') == 'miot_proxy'
                                         and frame.get('cloud_connected') is True)
                self._last_gap = None
                if frame.get("cloud_connected") is True and self._task is not None:
                    self._directory.connected(self._registry)
                self.display.signal()
            return
        if not self.connection_id or stream != self.connection_id or type(seq) is not int or seq <= self._sequence:
            return
        if seq != self._sequence + 1:
            self._disconnect_stream()
            return
        self._sequence = seq
        if kind == "rejected_event":
            self._rejected_events = dict(count=self._rejected_events["count"] + 1,
                                         expected=frame["expected"], received=frame["received"])
            return
        if kind == "unmapped_property":
            return
        if kind == "event_catalog":
            self._register_events(frame)
            return
        if kind == "device_event":
            self._record_device_event(frame)
            return
        if kind == "availability":
            if frame.get("did") in self._event_members:
                self._directory.availability(frame["did"], frame.get("online") is True)
                for routes in self._active_reads.values():
                    routes.add(frame["did"])
            for writer in self._confirmations:
                if writer.target.did == frame.get("did"):
                    writer.interrupt()
            self.display.availability(frame.get("did"), frame.get("online") is True)
            if frame.get("online") is not True:
                self._reports = {key: val for key, val in self._reports.items() if key[0] != frame.get("did")}
                self._unchecked_reports.intersection_update(self._reports)
            return
        if kind != "property":
            return
        did, iid = frame.get("did"), frame.get("iid")
        if not isinstance(did, str) or not isinstance(iid, str):
            return
        entity = self._functions.get(_identity(self.scope, did) + ":" + iid)
        if entity is None or not entity.capabilities or "value" not in frame or frame["value"] is None:
            return
        source, stamp = frame.get("source"), frame.get("received_at_ms")
        if source not in {"iot_push", "iot_align", "iot_reconcile"} or type(stamp) is not int:
            return
        now = datetime.now(UTC)
        try:
            recorded = datetime.fromtimestamp(stamp / 1000, UTC)
        except (OverflowError, OSError, ValueError):
            return
        key = did, iid
        previous = self._reports.get(key)
        if previous and recorded < previous[1]:
            return
        value = frame["value"]
        self._reports[key] = (value, recorded, source, seq, now)
        self._unchecked_reports.add(key)
        for writer in self._confirmations:
            if writer.target.did == did:
                fresh = source == "iot_push" and (not previous or recorded > previous[1]) and recorded <= now
                writer.notice(iid, value, stamp, fresh)
        device = self.display.devices.get(did)
        if device and self.display.binding and self.display.binding[0] == self.scope and iid in device["spec"]:
            self.display.push(did, iid, self._reports[key], device["spec"][iid])
        same = bool(previous and previous[0] == value and type(previous[0]) is type(value))
        if same and frame.get("report_kind") != "report":
            return
        notified = any(cap.access == "event" for cap in entity.capabilities)
        eligible = bool(previous and not same and notified and source == "iot_push"
                        and 0 <= (now - recorded).total_seconds() <= 30)
        event = Event(source="miloco", kind="state-transition" if eligible else "source-report",
                      source_context=self._entity_source_context(entity, entity_binding(entity)),
                      correlation_id=str(uuid4()), source_seq=f"{stream}:{seq}", boot_id=self._boot,
                      wall_time=recorded, received_at=now, monotonic_time=time.monotonic(), time_basis="upstream_event",
                      payload={"entity_id": entity.id, "capability": entity.capabilities[0].name,
                               "from": previous[0] if previous else None, "to": value, "value": value,
                               "ingest_source": source, "trigger_eligible": eligible, "hardware_sample_time_known": False})
        self._record(event)

    def _record(self, event):
        self._events.append(event)
        if self._event_sink:
            try:
                self._event_sink([event])
            except Exception:
                self._journal_ready = False
            else:
                self._journal_ready = True

    async def subscribe(self, *, event_sink):
        if self._closed:
            raise ValueError("miloco_home_closed")
        self._event_sink = event_sink
        if self._task is not None and not self._task.done():
            return

        async def consume():
            # 上游负责常规重连。迭代器本身退出或处理帧失败时，也要撤销旧输入并重新建联。
            delay = .5
            try:
                while not self._closed:
                    started = time.monotonic()
                    reason = "stream_ended"
                    try:
                        async with aclosing(self.service.changes()) as stream:
                            async for frame in stream:
                                if frame.get("kind") == "open" and (
                                    frame.get("scope") != self.scope or frame.get("stream_id") != self.connection_id
                                ):
                                    # 只刷新目录和规格。空闲恢复不应触发整屋属性读取。
                                    await self.query_snapshot(MilocoQuerySelection())
                                async with self._lock:
                                    if self._closed:
                                        return
                                    self._receive(frame)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        reason = "stream_interrupted"
                    if self._closed:
                        return
                    async with self._lock:
                        self._receive({"kind": "gap", "scope": self.scope, "reason": reason})
                    if time.monotonic() - started >= 30:
                        delay = .5
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
            finally:
                self._disconnect_stream()

        self._task = asyncio.create_task(consume(), name="miloco-household-events")

    async def snapshot(self):
        """只合并还未开始访问上游的读取；已开始采样时，新请求等候下一轮。"""
        if self._closed:
            raise ValueError("miloco_home_closed")
        return await self._snapshots.run(self._refresh)

    async def query_snapshot(self, selection):
        """读取本次查询需要的属性；快照和控制目标仅交给本次请求。"""
        return await self._refresh(selection)

    async def question_registry(self):
        """核验最新家庭目录，问答解释仅需要已登记实体和额外的规范状态名称。"""
        await self.query_snapshot(MilocoQuerySelection())
        state_ids = []
        for device in self._registry["devices"]:
            prefix = _identity(self.scope, device["did"]) + ":"
            for iid, spec in device["spec"].items():
                if (spec.get("readable") is True and not iid.startswith("prop.") and device.get("online") is True
                        and device.get("addressable") is not False):
                    raise MilocoError("miloco_not_readable")
                if iid.startswith("prop.") and spec.get("notify") and spec.get("readable") is not True:
                    state_ids.append(prefix + iid + ":" + _property_name(spec, iid))
        return list(self._functions.values()), state_ids, MilocoQuestionSource((self._boot, self.scope, self.query_generation))

    async def display_snapshot(self, *, warm=True, reuse=False):
        """仅供页面展示。调用方与控制层分别持有目标表。"""
        return await self._refresh(display=True, warm=warm, reuse=reuse)

    async def _refresh(self, selection=None, *, display=False, warm=False, reuse=False):
        # 目录请求与提交按序执行。已建联家庭等待目录时，允许通过原会话校验的事件先入账。
        # 手动控制不在整屋诊断的慢读队列里等候。目录变更和设备掉线仍分别使每个读者失效。
        independent = display or isinstance(selection, (ManualControlSelection, RuleSelection))
        async with nullcontext() if independent else self._sampling, AsyncExitStack() as state:
            with slow_stage("miloco.catalog.wait"):
                await state.enter_async_context(self._catalog_gate)
            streaming = self.connection_id is not None and self._registry is not None and bool(self.scope)
            if not streaming:
                await state.enter_async_context(self._lock)
            if selection is None and not display:
                self._snapshots.seal()
            if self._closed:
                raise ValueError("miloco_home_closed")
            expected = selection.question_source if selection is not None else None
            if expected is not None and expected.identity != (self._boot, self.scope, self.query_generation):
                raise ValueError("miloco_scope_changed")
            registry_changed = None
            fence = None
            try:
                if self.url != self.service.settings.miloco_origin:
                    raise ValueError("miloco_scope_changed")
                read = getattr(self.service, "snapshot_catalog", self.service.catalog)
                if display and warm and reuse:
                    read = getattr(self.service, "display_catalog", read)
                catalog = await read()
                if streaming:
                    await state.enter_async_context(self._lock)
                if self._closed or self.url != self.service.settings.miloco_origin:
                    raise MilocoError("miloco_scope_changed")
                home_id, realm = catalog.get("home_id"), catalog.get("scope")
                devices = catalog["devices"]
                if devices and (not home_id or not realm):
                    raise ValueError("miloco_home_scope_unknown")
                if any(not d.get("did") or d.get("home_id") != home_id for d in devices):
                    raise ValueError("miloco_home_scope_unknown")
                identities = [(d["home_id"], d["did"]) for d in devices]
                if len(set(identities)) != len(identities):
                    raise ValueError("miloco_device_identity_ambiguous")
                if expected is not None and expected.identity != (self._boot, realm, self.query_generation):
                    raise ValueError("miloco_scope_changed")
                registry_changed = catalog is not self._registry and catalog != self._registry
                if registry_changed:
                    self._membership += 1
                if self.scope != realm:
                    if self.scope is not None:
                        self.query_generation += 1
                    self._disconnect_stream()
                    self._clear_event_history()
                    self._journal_ready = False
                self._event_members = {d["did"]: (d["home_id"], d.get("room_id"), d.get("model")) for d in devices}
                for did, entry in tuple(self._event_devices.items()):
                    if self._event_members.get(did) != (entry["home_id"], entry["room_id"], entry["model"]):
                        del self._event_devices[did]
                self._prune_reports(realm, devices, unchanged=display and reuse and catalog is self._registry)
                if (display or selection is None) and hasattr(self.service, "display_reader"):
                    self.display.bind(catalog, self.service.display_credential)
                    if warm and realm:
                        from .embodied.paths import configuration
                        try:
                            cfg = configuration()
                            cameras = {str(d["device"]["did"]) for group in ("cameras", "suspended_cameras")
                                       for d in cfg.get(group, [])}
                        except FileNotFoundError:
                            cameras = set()
                        except (KeyError, OSError, ValueError, TypeError):
                            cameras = set(self.display.devices)
                        cameras.update(d["did"] for d in devices if d.get("category") == "camera")
                        self.display.refresh(self.service, continuous=self._property_stream, excluded=cameras)
                # 每台在线设备一次请求读一组属性，限制并发，防止全屋刷新占满中枢。
                slots = asyncio.Semaphore(8)
                from .embodied.miot_spec import cover_calibration
                calibration = cover_calibration(realm, home_id)

                ordered = sorted(devices, key=lambda d: d["did"])
                plan = None
                version_scope = realm
                if selection is not None:
                    physical = {d["did"]: _identity(realm, d["did"]) for d in ordered}
                    selection.prepare(realm, {physical[d["did"]]: d.get("room") or None for d in ordered})
                    requested = {d["did"]: iids for d in ordered
                                 if (iids := selection.properties(d, physical[d["did"]])) is not None}
                    projection = requested.keys() | {d["did"] for d in ordered if selection.needs_temperature_registry(d)}
                    plan = {d["did"]: requested[d["did"]] for d in ordered if requested.get(d["did"])
                            and d.get("online") is True and d.get("addressable") is not False}
                    if len(requested) != len(devices) or any(
                        any(s.get("readable") is True and iid not in requested[d["did"]] for iid, s in d["spec"].items())
                        for d in devices if d.get("online") is True and d.get("addressable") is not False
                    ):
                        version_scope = ["query", realm]
                    if not registry_changed:
                        ordered = [d for d in ordered if d["did"] in projection]

                def project_display(device):
                    did = device["did"]
                    rows, reports, stamps = self.display.read(device)
                    if did in self.display.blocked:
                        device = {**device, "online": False}
                    extras = self._extra_event_specs(device)
                    binding = calibration if calibration and str(calibration["did"]) == did else None
                    if not reuse:
                        return _project_device(realm, device, rows, reports, datetime.now(UTC), binding, extras, stamps)
                    # 每次重新核对有效样本集合。属性可以独立变化，服务状态仍用本轮整组样本合成。
                    key = (device, binding, extras)
                    cached = self.display.projections.get(did)
                    if cached and cached.key != key:
                        cached = None
                    values = self.display.samples.get(did, {})
                    if cached and cached.samples.matches(stamps, values):
                        return cached.result
                    samples = {iid: values[iid] for iid in stamps}
                    if cached and (renewed := cached.renew(samples)) is not None:
                        self.display.projections[did] = renewed
                        return renewed.result
                    properties = cached.unchanged_properties(samples) if cached else {}
                    result = _project_device(realm, device, rows, reports, datetime.now(UTC),
                                             binding, extras, stamps, properties)
                    self.display.projections[did] = DisplayProjection(key, result, DisplaySamples(samples), properties)
                    return result

                async def read(device):
                    iids = ([iid for iid, prop in device["spec"].items() if prop.get("readable") is True]
                            if plan is None else plan.get(device["did"], []))
                    rows = []
                    if device.get("online") is True and device.get("addressable") is not False and iids:
                        async with slots:
                            try:
                                rows = await read_status(device["did"], iids, home_id=device["home_id"])
                            except (httpx.TransportError, TimeoutError):
                                pass
                            except ValueError as exc:
                                if str(exc) != "miloco_unavailable":
                                    raise
                    return rows, time.monotonic(), datetime.now(UTC)

                if display:
                    with slow_stage("miloco.project"):
                        results = [project_display(d) for d in ordered]
                else:
                    if hasattr(self.service, "snapshot_reader"):
                        reader = self.service.snapshot_reader(realm, plan=plan) if plan is not None else self.service.snapshot_reader(realm)
                    else:
                        reader = nullcontext(self.service.read)
                    started = time.monotonic()
                    previous = self._reports.copy()
                    changed_routes = set()
                    if not registry_changed and self.scope == realm:
                        # 目录尚未建立或正在换源时不能让出状态锁。
                        fence = self._membership, self.display.epoch
                        self._active_reads[id(changed_routes)] = changed_routes
                        await state.aclose()
                    # 读者退出时会核对凭据和授权，因此在退出前必须先收回状态锁。
                    async with AsyncExitStack() as validation:
                        try:
                            read_status = await validation.enter_async_context(reader)
                            async with asyncio.TaskGroup() as group:
                                reads = [group.create_task(read(d)) for d in ordered]
                        except ExceptionGroup as exc:
                            raise exc.exceptions[0] from None
                        finally:
                            if fence is not None:
                                try:
                                    await state.enter_async_context(self._catalog_gate)
                                    await state.enter_async_context(self._lock)
                                finally:
                                    del self._active_reads[id(changed_routes)]
                        if self._closed or fence is not None and fence != (self._membership, self.display.epoch):
                            raise MilocoError("miloco_scope_changed")

                    results = []
                    for device, task in zip(ordered, reads):
                        did = device["did"]
                        rows, received, wall = task.result()
                        # 离线、重连或切换通道只撤销本台未确认的读回。
                        if did in changed_routes or did in self.display.blocked:
                            device = {**device, "online": False if did in self.display.blocked else None}
                            rows = []
                        reports = self._reports if selection is None or did in requested else {}
                        # 采样期间出现冲突通知，旧读数不得撤回通知或成为控制依据。
                        rows = [r for r in rows if not _superseded(did, r, reports, previous)]
                        if (selection is None or isinstance(selection, ManualControlSelection)) and self.display.binding:
                            self.display.accept(device, rows, started, received)
                        results.append(_project_device(realm, device, rows, reports, wall,
                                                       calibration, self._extra_event_specs(device)))
                products, entities, observations, states, controls = [], [], [], [], {}
                registered = []
                for device, projected in zip(ordered, results):
                    product, functions, observed, canonical, targets = projected
                    registered.extend(functions)
                    if selection is not None and device["did"] not in projection:
                        continue
                    controls.update((t.id, t) for t in targets)
                    products.append(product)
                    entities.extend(functions)
                    observations.extend(observed)
                    states.extend(canonical)
                if selection is None or registry_changed:
                    with slow_stage("miloco.registry"):
                        self._register_catalog(catalog, registered)
                version = miloco_digest([version_scope, [(d.id, d.name, d.room, d.kind) for d in products],
                                   [(e.id, e.state_version) for e in entities]])
                result = Snapshot(mode="miloco", version=version, generated_at=datetime.now(UTC),
                                  devices=products, entities=entities, observations=observations, states=states,
                                  rules=[], events=list(self._events), limitations=[])
            except BaseException as exc:
                # 旧读者不得用迟到的数据或错误清空后继会话。
                if fence is not None and (self._closed or fence != (self._membership, self.display.epoch)):
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    raise MilocoError("miloco_scope_changed") from None
                # 页面离开时浏览器会取消目录请求。取消不是授权或传输失败。
                if isinstance(exc, asyncio.CancelledError):
                    if registry_changed:
                        self._last, self.household_controls = None, {}
                        self._registry = None
                        self._disconnect_stream()
                    raise
                if self.scope is not None:
                    self.query_generation += 1
                self._disconnect_stream()
                self._transport, self._last, self.scope, self._registry = "offline", None, None, None
                self._rooms.clear()
                self._event_members.clear()
                self._functions.clear()
                self._clear_event_history()
                self._source_contexts.clear()
                self._source_bindings = None
                self.household_controls = {}
                code = str(exc)
                self._failure = code if code in {"miloco_invalid_credentials", "miloco_authorization_required",
                                                 "miloco_scope_changed"} else "miloco_unavailable"
                raise
            self._transport, self.scope = "online", realm
            self._failure = None
            if selection is not None or display:
                if registry_changed:
                    self._last, self.household_controls = None, {}
                return result, controls
            self._last, self.household_controls = result, controls
            return result

    def _register_catalog(self, catalog, entities):
        # 状态版本变化无需重建事件来源。逐项核对变动实体的不可变绑定，全部匹配后一起替换。
        realm = catalog.get("scope")
        if (self._registry is catalog and self._source_bindings is not None and self._source_bindings[0] == realm
                and len(entities) == len(self._functions) == len(self._source_bindings[1])):
            updates = {}
            for entity, key in zip(entities, self._source_bindings[1]):
                if entity.id == key[0] and self._functions.get(entity.id) is entity:
                    continue
                if _source_key(entity) != key:
                    break
                updates[entity.id] = entity
            else:
                self._functions.update(updates)
                return
        self._registry = catalog
        rooms = {}
        for device in catalog["devices"]:
            if valid_label(room_id := device.get("room_id")):
                rooms.setdefault(room_id, set()).add(room_id)
                if valid_label(device.get("room")):
                    rooms.setdefault(device["room"], set()).add(room_id)
        self._rooms = rooms
        self._functions = {entity.id: entity for entity in entities}
        # 保留完整不可变绑定，避免由某一房间的查询改写全家的事件来源。
        bindings = (realm, tuple(map(_source_key, entities)))
        if bindings != self._source_bindings:
            self._source_contexts = set()
            if realm:
                self._source_contexts.add(realm)
                self._source_contexts.update(source_digest(["friday.event-source.v1", "miloco", realm, e.room,
                                                           entity_binding(e)]) for e in entities)
            self._source_bindings = bindings

    async def room_cover_status(self, camera_did):
        """按摄像头在当前米家目录中的房间读取唯一窗帘。"""
        from .embodied.miot_spec import cover_calibration
        from .miloco_household import SERVICE

        unavailable = {"status": "unavailable", "position": None}
        if not camera_did or self._closed or self.url != self.service.settings.miloco_origin:
            return unavailable
        catalog = await self.service.catalog()
        scope, home = catalog.get("scope"), catalog.get("home_id")
        devices = catalog["devices"]
        cameras = [d for d in devices if d["did"] == camera_did and d["home_id"] == home]
        if not scope or len(cameras) != 1 or not (room := cameras[0].get("room_id")):
            return unavailable
        calibration = cover_calibration(scope, home)
        candidates = []
        for device in devices:
            if (device["home_id"] != home or device.get("room_id") != room
                    or not any(SERVICE.get(p.get("service_type_name")) == "cover" for p in device["spec"].values())):
                continue
            *_, targets = _project_device(scope, device, [], {}, datetime.now(UTC), calibration)
            candidates.extend(target for target in targets if target.kind == "cover")
        if len(candidates) != 1 or not candidates[0].online:
            return unavailable
        target = candidates[0]
        iids = [p[0] for name, p in target.properties.items()
                if name in {"status", "fault", "current-position"} and p[1].get("readable") is True]
        if iids:
            rows = await self.service.read(target.did, iids, home_id=home)
            target.raw = {row["iid"]: row.get("value") for row in rows if type(row.get("code")) is int and row["code"] == 0}
        if self._closed or self.service._scope != scope or self.url != self.service.settings.miloco_origin:
            return unavailable
        return target.cover_status()

    async def close(self):
        self._closed = True
        await self.display.close()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._directory.close()
        await self._snapshots.close()
        async with self._sampling, self._catalog_gate, self._lock:
            self._closed, self._transport, self._last, self.scope = True, "offline", None, None
            self._registry = None
            self._event_sink = None
            self._disconnect_stream()
            self._clear_event_history()
            self._rooms.clear()
            self._event_members.clear()
            self._functions.clear()
            self._source_contexts.clear()
            self._source_bindings = None
            self.household_controls = {}
