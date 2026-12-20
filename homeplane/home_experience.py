"""Product-facing projection over existing home, camera and action owners.

Reported values remain separate from qualified measurements. This layer never
invents device authority, source freshness, room geometry or physical success.
"""
import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from .action_contracts import DevicePlanRequest
from .query_contracts import state_entity_id
from .recordings import Recordings
from .shared_reads import SharedReads
from .preview_request import prepare_for_viewer
from . import home_presentation
from .runtime_log import stage_span, slow_stage
from .miloco_display import DisplaySamples

HOME_NAME = '我的家'
DISPLAY_HISTORY = 8
_KIND_ORDER = {'light': 0, 'climate': 1, 'humidifier': 1, 'water_heater': 1, 'cover': 2, 'fan': 3,
               'camera': 4, 'media_player': 5, 'lock': 6, 'sensor': 7, 'binary_sensor': 8, 'switch': 9}


def _primary_kind(functions, fallback):
    primary = min(functions, key=lambda item: _KIND_ORDER.get(item.kind, 20), default=None)
    return primary.kind if primary else fallback


def room_name(value):
    return (value or '').strip() or '其他'


def control_name(entity_name,device_name):
    if '  ' not in entity_name:return entity_name
    label=entity_name.split('  ',1)[1].strip()
    if label.endswith(' 开关'):label=label[:-3].strip()
    if label in {'开关','灯','灯光','空调','窗帘','风扇'}:return device_name
    return label if label.startswith(device_name) else f'{device_name} · {label}'


class Control(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: str = Field(min_length=1, max_length=256)
    operation: str = Field(min_length=1, max_length=48)
    desired: dict
    expected_state_version: str = Field(min_length=1, max_length=256)
    event_id: str = Field(min_length=1, max_length=128)


class Preferences(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=0)
    rooms: list[dict] | None = Field(default=None, max_length=16)
    recording_names: dict[str, str] | None = None
    automatic_running: bool | None = None


class LayoutInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    layout: dict
    expected_revision: int | None = Field(default=None,ge=0)
    accept_device_changes: bool = False
    expected_scope: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

class DevicePosition(BaseModel):
    model_config=ConfigDict(extra='forbid')
    expected_scope: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    expected_revision:int=Field(ge=0)
    device_id:str=Field(min_length=1)
    room_id:str=Field(min_length=1,max_length=128)
    position:list[float]=Field(min_length=2,max_length=2)

class RecordingRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-f0-9]{32}$')
    offset_seconds: float = Field(default=0, strict=True, ge=0, lt=600, allow_inf_nan=False)


class RecordingStopRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str = Field(pattern=r'^[a-f0-9]{48}$')


class PresentationEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=0)
    profile: home_presentation.Profile


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'),
                      default=jsonable_encoder).encode()


@dataclass
class _DisplayCard:
    """输入读数随设备投影一起失效。授权、按键、待更新状态另行比较。"""
    key: tuple
    row: dict
    samples: DisplaySamples
    spec: dict
    rendered: dict | None = None
    encoded: tuple | None = None

    def at_delivery(self, device, now, wall):
        # 投影完成到共享读者取件间可能跨过有效期。只依据本帧的样本，不把新事件套在旧值上。
        expired = self.samples.expired(now, wall)
        if not expired:
            return device
        from .miloco_household import control_input

        stale = {device["id"] + ":" + iid for iid in expired}
        services = {device["id"] + ":service." + iid.split(".")[1] for iid in expired
                    if control_input(iid, self.spec[iid])}
        readings = [dict(row, available=False, value=None, transport="unknown")
                    if row["id"] in stale else row for row in device["readings"]]
        controls = [dict(row, available=False, pending=True, value=None, attributes={}, quality="unknown")
                    if row["id"] in services else row for row in device["controls"]]
        available = device["available"]
        if (available and device["kind"] != "trigger"
                and not any(row["available"] for row in readings + controls)):
            available = None
        return dict(device, readings=readings, controls=controls, available=available)

    def encode(self, device, now, wall):
        device = self.at_delivery(device, now, wall)
        # 外观、房间归属在整屋合并后才能确定，不能只用设备版本判断。
        if self.rendered != device:
            raw = _json_bytes(device)
            self.encoded = raw, sha256(raw).digest()
            self.rendered = device
        return self.encoded


def _session_labels(report):
    if not isinstance(report, dict):
        return {}
    return {r["camera"]: "recovering" if r.get("recognition") == "recovering" else r.get("state", "unknown")
            for r in report.get("camera_sessions", []) if isinstance(r, dict) and r.get("camera")}


class HomeExperience:
    def __init__(self, core, settings, embodied, archive, runtime, *, household_mode=None):
        self.core, self.settings, self.embodied = core, settings, embodied
        self.runtime=runtime
        self.household_mode=household_mode
        self.preference_lock=asyncio.Lock()
        self._display_reads = SharedReads()
        self._baseline = None
        self._label_tasks = {}
        self._waiting_labels = self._labels = None
        self.task=None
        from .storage_preparation import StoragePreparation
        from .simulator import Simulator
        self.storage = StoragePreparation(settings, simulated=lambda: isinstance(self.core.adapter, Simulator))
        self.closed=False
        self.path = settings.path.with_name('home-experience.json')
        self.recordings = Recordings(archive, directory=settings.path.parent / 'recording-previews')
        self.preferences = dict(revision=0, rooms=[], recording_names={},automatic_running=True)
        try:
            if self.path.is_file() and not self.path.is_symlink() and self.path.stat().st_size < 32768:
                self.preferences.update(json.loads(self.path.read_text()))
        except (OSError,ValueError,TypeError):pass

    def connection_health(self):
        from .simulator import Simulator
        if isinstance(self.core.adapter, Simulator):
            return {'transport': 'simulated', 'source': 'simulator', 'simulated': True,
                    'registry_available': False}
        return self.core.adapter.health()

    async def start(self):
        await self.runtime.set_execution(bool(self.preferences.get("automatic_running")))
        if self.household_mode is not None:await self.household_mode.maintain()
        if self.task is None:self.task=asyncio.create_task(self._maintain())

    async def close(self):
        self.closed=True
        await self.storage.close()
        await self._display_reads.close()
        for pending in self._label_tasks.values():
            pending.cancel()
        await asyncio.gather(*self._label_tasks.values(), return_exceptions=True)
        self._labels = self._waiting_labels = None
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
        await self.recordings.close()

    async def _maintain_once(self):
        if self.household_mode is not None:
            await self.household_mode.maintain()
            return
        remaining = self.runtime.mode_deadline - time.monotonic()
        modes = self.runtime.modes
        awake = set(modes) == {'home.sleep', 'home.manual'} and all(m.value is False for m in modes.values())
        current = self.runtime.mode_generation == self.runtime.manager.generation
        now = datetime.now(UTC)
        fresh = all(m.issued_at <= now < m.valid_until for m in modes.values())
        # Only extend a still-valid, explicitly awake window. An expired, unknown,
        # sleep or externally manual state is never interpreted as permission.
        if self.preferences.get("automatic_running") and awake and current and fresh and 0 < remaining <= 20:
            await self.runtime.renew_awake(modes)

    async def _maintain(self):
        while not self.closed:
            try:await self._maintain_once()
            except (ValueError,OSError,sqlite3.Error):
                if self.household_mode is not None:
                    await self.runtime.invalidate('household_mode_unavailable')
            await asyncio.sleep(15)

    def save(self, edit, *, commit=True):
        if edit.expected_revision != self.preferences['revision']:
            raise ValueError('preferences_changed')
        updated = dict(self.preferences)
        if edit.rooms is not None:
            cleaned = []
            for row in edit.rooms:
                if set(row) != {'name', 'x', 'z', 'w', 'd'} or not isinstance(row['name'],str) or not 1 <= len(row['name']) <= 32:
                    raise ValueError('invalid_room')
                if any(type(row[k]) not in (int,float) or not -30 <= row[k] <= 30 for k in ('x','z')):
                    raise ValueError('invalid_room')
                if any(type(row[k]) not in (int,float) or not .5 <= row[k] <= 20 for k in ('w','d')):
                    raise ValueError('invalid_room')
                cleaned.append(row)
            updated['rooms'] = cleaned
        if edit.recording_names is not None:
            from .recording_index import FOLDER
            if len(edit.recording_names) > 8 or any(not FOLDER.fullmatch(k) or not isinstance(v,str) or not 1 <= len(v) <= 64 for k,v in edit.recording_names.items()):
                raise ValueError('invalid_recording_name')
            updated['recording_names'] = edit.recording_names
        if edit.automatic_running is not None:updated['automatic_running']=edit.automatic_running
        updated['revision'] += 1
        if not commit:return updated
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.path.with_suffix('.tmp')
        descriptor = os.open(temp, os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as f:
            json.dump(updated, f, ensure_ascii=False)
        os.replace(temp, self.path)
        self.preferences = updated
        return self.preferences

    async def update_preferences(self, edit, *, guard=lambda: True):
        async with self.preference_lock:
            if guard() is not True:raise ValueError('preferences_changed')
            self.save(edit,commit=False)
            # Stop first; resume only after the explicit choice is durable.
            if edit.automatic_running is False:
                await self.runtime.set_execution(False)
            if guard() is not True:raise ValueError('preferences_changed')
            saved=self.save(edit)
            if edit.automatic_running is True:
                await self.runtime.set_execution(True)
            return saved

    async def pause_automatic(self, *, guard=lambda: True):
        await self.update_preferences(Preferences(expected_revision=self.preferences['revision'],automatic_running=False),guard=guard)
        return {'status':'paused','simulated':False,'governed_only':True,
                'external_rules_intercepted':False,'real_write_attempted':False}

    def _frame(self, result, epoch, cards, known, with_layout):
        # 同一家庭、顺序和户型下只留最近几版的逐行摘要。历史不保留原始读数。
        layout = result.pop("_view_layout")
        devices = result.pop("devices")
        rows, digests = [], []
        now, wall = time.monotonic(), datetime.now(UTC)
        labels = None
        for device in devices:
            if "camera_state" in device and callable(getattr(self.embodied, "coverage_source", None)):
                if labels is None:
                    labels = self._camera_labels(self.core.adapter, publish=True)
                state = labels.get(device["id"], "unknown") if self.embodied.capture_enabled else "paused"
                device = dict(device, camera_state=state)
            card = cards.get(device["id"])
            if card is None or device["kind"] == "camera":
                raw = _json_bytes(device)
                digest = sha256(raw).digest()
            else:
                raw, digest = card.encode(device, now, wall)
            rows.append(raw)
            digests.append(digest)
        stamps = tuple(digests)
        head = {k: result.pop(k) for k in ("generated_at", "display_revision")}
        identity = (epoch, tuple(d["id"] for d in devices), sha256(_json_bytes(result)).digest(),
                    sha256(layout).digest())
        history = self._baseline[1] if self._baseline and self._baseline[0] == identity else {}
        token = next(reversed(history), None)
        if not token or history[token] != stamps:
            token = uuid4().hex
            recent = {**history, token: stamps}
            if len(recent) > DISPLAY_HISTORY:
                del recent[next(iter(recent))]
            self._baseline = identity, recent
        head["display_token"] = token

        # 读者按自己的基准直接对比最新状态。只有需要完整目录的窗口才拼接整份响应。
        if known in history:
            changed = (row for row, old, new in zip(rows, history[known], stamps) if old != new)
            return _json_bytes(dict(**head, display_base=known))[:-1] + b',"changed":[' + b','.join(changed) + b']}'
        suffix = b',"layout":' + layout if with_layout else b''
        return _json_bytes(dict(**head, **result))[:-1] + b',"devices":[' + b','.join(rows) + b']' + suffix + b'}'

    async def display_bytes(self, *, passive, known=None, with_layout=False):
        """只共用同一实例正在进行的后台展示读取。主动刷新和写后核验始终独立。"""
        if not passive:
            return await self._encode_overview()
        if self.closed:
            raise HTTPException(503, detail='home_not_connected')
        with stage_span('home.passive'):
            encode = await self._display_reads.run(
                lambda: self._encode_overview(passive=True, frames=True))
            return encode(known, with_layout)

    async def _encode_overview(self, *, passive=False, automation=False, frames=False):
        with stage_span('home.overview'):
            adapter = getattr(self.core, 'adapter', None)
            live = passive and hasattr(adapter, 'display_snapshot') and hasattr(adapter.service, 'display_reader')
            cards = {} if frames and live else None
            if automation:
                result = await self.overview(live=live, automation=True)
            elif live:
                from .embodied.paths import reading_configuration
                with reading_configuration():
                    result = await self.overview(live=True, cards=cards)
            else:
                result = await self.overview()
            for key in ('preferences', 'presentation'):
                result[key] = jsonable_encoder(result[key])
            if cards is not None:
                epoch = adapter.display.epoch

                def deliver(known, with_layout):
                    if self.core.adapter is not adapter or adapter.display.epoch is not epoch:
                        raise ValueError("miloco_scope_changed")
                    with slow_stage("home.delivery"):
                        return self._frame(result.copy(), epoch, cards, known, with_layout)

                return deliver
            payload = _json_bytes(result)
            return (lambda known, with_layout: payload) if frames else payload

    def _camera_labels(self, adapter, *, publish):
        """被动总览只取同一来源的新鲜标签。工作进程慢时独立补齐，不向用户动作提供状态。"""
        display = adapter.display
        try:
            source = self.embodied.coverage_source()
        except (OSError, ValueError, KeyError, TypeError):
            source = None
        key = (display.epoch, source) if source is not None and display.binding else None
        for previous, task in self._label_tasks.items():
            if previous != key and not task.cancelling():
                task.cancel()
        if self.closed or display.closed:
            return {}
        if self._labels is not None:
            previous, started, wall, labels = self._labels
            if previous == key and time.monotonic() - started < 1 and 0 <= time.time() - wall < 1:
                return labels
            self._labels = None
        if key is None:
            return {}
        if key not in self._label_tasks:
            self._waiting_labels = None
            task = asyncio.create_task(self._sample_labels(adapter, key), name="home-camera-labels")
            self._label_tasks[key] = task
            task.add_done_callback(lambda _: self._label_tasks.pop(key))
        if publish:
            self._waiting_labels = key
        return {}

    async def _sample_labels(self, adapter, key):
        display = adapter.display
        started, wall = time.monotonic(), time.time()
        try:
            from .embodied.paths import reading_configuration
            with slow_stage("home.coverage"), reading_configuration():
                try:
                    async with asyncio.timeout(.4):
                        report = await self.embodied.coverage_status()
                    labels = _session_labels(report)
                except (OSError, ValueError, KeyError, TypeError):
                    labels = {}
            if (time.monotonic() - started >= 1 or not 0 <= time.time() - wall < 1
                    or self.closed or display.closed or self.core.adapter is not adapter
                    or (display.epoch, self.embodied.coverage_source()) != key):
                return
            self._labels = key, started, wall, labels
            # 只有总览已先行发布未知状态时才唤醒页面。
            if labels and self._waiting_labels == key:
                display.signal()
        except (OSError, ValueError, KeyError, TypeError):
            return

    async def overview(self, *, live=False, automation=False, cards=None):
        adapter = self.core.adapter
        if not live:
            snapshot = await self.core.snapshot()
            native_targets = getattr(self.core.adapter, 'household_controls', {})

        camera_sessions = {}
        capture_enabled = getattr(self.embodied, "capture_enabled", True)
        independent = cards is not None and callable(getattr(self.embodied, "coverage_source", None))
        if independent:
            self._camera_labels(adapter, publish=False)
        elif not automation:
            status = getattr(self.embodied, "coverage_status", None) or getattr(self.embodied, "status", None)
            if callable(status) and self.embodied.cameras():
                try:
                    async with asyncio.timeout(0.4 if live else None):
                        report = await status()
                    camera_sessions = _session_labels(report)
                    capture_enabled = report.get("capture_enabled", True)
                except (OSError, ValueError, KeyError):
                    pass
        if self.core.adapter is not adapter:
            raise ValueError("miloco_scope_changed")
        if live:
            with stage_span("home.display"):
                snapshot, native_targets = await self.core.display_snapshot(
                    warm=not automation, reuse=not automation, aggregate=cards is None)
        live_fields = {"display_revision": self.core.adapter.display.revision} if live else {}
        numeric_entities = []
        if automation:
            # 自动化编辑器和总览使用同一目录、同一授权。页面展示不进入执行路径。
            if live and self.core.measurements:
                snapshot = snapshot.model_copy(update={"derived_entities": self.core.measurements.display_groups(
                    self.core.adapter.scope, snapshot)})
                numeric_entities.extend(e.id for e in snapshot.derived_entities)
            # 编辑器只需事件能力、可用测量的类型和单位。完整目录由高级设置单独读取。
            entity_fields = {"id": True, "name": True, "kind": True, "room": True,
                             "capabilities": {"__all__": {"name", "access", "support", "unit"}}}
            live_fields["automation_catalog"] = dict(
                mode=snapshot.mode, numeric_entities=numeric_entities,
                entities=[e.model_dump(mode="json", include=entity_fields) for e in snapshot.entities],
                derived_entities=[e.model_dump(mode="json", include=entity_fields) for e in snapshot.derived_entities],
                observations=[dict(entity_id=o.entity_id, capability=o.capability, unit=o.unit, value=o.value)
                              for o in snapshot.observations if type(o.value) in (int, float)],
                states=[dict(id=s.id, unit=s.unit, value=s.value)
                        for s in snapshot.states if type(s.value) in (int, float)],
            )
        scope = getattr(self.core.adapter, "scope", None) if snapshot.mode == "miloco" else None
        entities = {e.id:e for e in snapshot.entities}
        observations = {(o.entity_id,o.capability):o for o in snapshot.observations}
        authorized = set(snapshot.action_targets)
        control_states, control_readings = {}, {}
        if authorized:
            registered = entities.keys() | {e.id for e in snapshot.derived_entities}
            for observation in observations.values():
                if observation.entity_id in authorized:
                    control_readings.setdefault(observation.entity_id, observation)
            for state in {s.id:s for s in snapshot.states}.values():
                owner = state_entity_id(state.id, registered)
                if owner in authorized:
                    control_states.setdefault(owner, state)
        from .embodied.paths import PRIVATE, configuration
        aliases = {}
        # 旧实体别名仅适用于旧来源，不能按空键覆盖原生设备。
        if snapshot.mode != 'miloco' and any(b.source == 'ha' for e in snapshot.entities for b in e.bindings):
            try:
                saved = json.loads((PRIVATE/'device-aliases.json').read_text())
                if isinstance(saved, dict):
                    aliases = {key: value for key, value in saved.items() if key and isinstance(value, dict)}
            except (OSError, ValueError):
                pass
        camera_ids, paused = {}, []
        try:
            cfg = configuration()
            camera_ids = {c['id']: str(c['device']['did']) for c in cfg['cameras']}
            if snapshot.mode == 'miloco':
                paused = cfg.get('suspended_cameras', [])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        camera_dids = set(camera_ids.values())
        # 暂停项单列。只能看到同一家庭内的登记名称和房间，不发设备标识或操作入口。
        paused_dids = {str(item['device']['did']) for item in paused
                       if isinstance(item, dict) and isinstance(item.get('device'), dict)
                       and item['device'].get('did')} if isinstance(paused, list) else set()
        paused_dids.difference_update(camera_dids)
        camera_dids.update(paused_dids)
        camera_catalog={}
        devices=[]
        native_buttons = getattr(self.core.adapter, 'button_channels', None)
        for device in snapshot.devices:
            native_did=next((b.external_id for b in device.bindings if b.source=='miloco-device'),None)
            if native_did in camera_dids:
                camera_catalog[native_did]=device
                continue
            if device.category == 'service' or any(b.source=='xiaomi-identity' and b.external_id.partition('_')[2] in camera_dids for b in device.bindings):
                continue
            triggers = native_buttons(device, native_did) if scope and native_did and native_buttons else []
            pending = live and native_did and adapter.display.pending(native_did)
            projection = adapter.display.projections.get(native_did) if cards is not None and native_did else None
            if projection:
                # 撤销单项授权也会改变能力（如灯可开关但不可调光）。只比较控制目标 ID 不够。
                permissions = [(x, entities[x].capabilities) for x in device.function_ids if x in authorized]
                key = permissions, triggers, pending
                if projection.card and projection.card.key == key:
                    if projection.card.samples is not projection.samples:
                        # 复用编码结果，交付时仍按本轮每一项的时间判定是否过期。
                        projection.card = replace(projection.card, samples=projection.samples)
                    cards[device.id] = projection.card
                    devices.append(projection.card.row)
                    continue
            functions=[entities[x] for x in device.function_ids if x in entities]
            # 同一物理设备的原生属性、服务与动作归入同一张家庭卡片。
            controls=[]
            named_control = False
            readings=[]
            for e in functions:
                alias = next((aliases[b.external_id] for b in e.bindings
                              if b.source == 'ha' and b.external_id in aliases), {}) if aliases else {}
                caps=[c.model_dump(mode='json') for c in e.capabilities if c.access=='write' and c.support=='supported' and c.name in {'humidifier.power','humidifier.humidity','humidifier.mode','water_heater.power','water_heater.mode','light.set','light.color_temperature','switch.set','fan.set','fan.percentage','climate.mode','climate.power','climate.temperature','climate.fan_mode','cover.position','cover.tilt','cover.state','lock.set','media_player.power','media_player.volume','media_player.mute','media_player.playback'}] if e.id in authorized else []
                native = native_targets.get(e.id)
                if caps and native is None and not home_presentation.household_function(e, alias, functions):
                    caps = []
                if caps:
                    if alias:
                        named_control = True
                    attrs=native.attributes() if native else {}
                    if native and e.kind == 'cover':
                        attrs.update(native.cover_display())
                    o=control_readings.get(e.id)
                    state=control_states.get(e.id)
                    controls.append(dict(id=e.id,name=alias.get('name') or control_name(e.name,device.name),
                        kind=alias.get('kind')or e.kind,capabilities=caps,state_version=e.state_version,
                        value=o.value if o else None,available=native.online if native else bool(o and o.transport_health=='online' and o.value not in (None,'unknown','unavailable')),
                        quality=state.quality if state else 'unknown',
                        attributes={k:attrs[k]for k in ('brightness','color_temp_kelvin','color_temp','temperature','current_temperature','current_position','current_tilt_position','cover_diagnostic','cover_status_code','reported_position','position_semantics','feedback_quality','requested_position','percentage','hvac_modes','fan_modes','fan_mode','hvac_action','unit_of_measurement','volume_level','is_volume_muted','media_title','source','humidity','current_humidity','mode','operation_mode','operation_list')if k in attrs}))
                    if native and native.online and native.waiting_for_control(pending):
                        controls[-1].update(available=False, pending=True)
                native_iid = next((b.external_id for b in e.bindings if b.source == 'miloco-iid'), '') if scope else ''
                native_reading = native_iid and e.kind == 'sensor'
                if automation and live and native_reading:
                    spec = self.core.adapter.display.devices.get(native_did, {}).get("spec", {}).get(native_iid, {})
                    if spec.get("format") in {"float", "int8", "uint8", "int16", "uint16", "int32", "uint32", "uint64"}:
                        numeric_entities.append(e.id)
                push_only = native_iid.startswith('prop.') and all(c.access != 'read' for c in e.capabilities)
                for cap in e.capabilities:
                    passive = push_only and cap.access == 'event'
                    if not passive and (cap.access != 'read' or (not native_reading and cap.name not in
                            ('temperature','humidity','sensor.state','binary_sensor.state','media_player.state'))):
                        continue
                    o=observations.get((e.id,cap.name))
                    if o:
                        value=o.value
                        available=o.transport_health=='online' and value not in (None,'unknown','unavailable')
                        if not isinstance(value, (str, int, float, bool, type(None))):continue
                        if isinstance(value,str) and (len(value)>128 or value.lstrip().startswith(('[','{','http:','https:'))):continue
                        if any(word in e.name for word in ('ui支持控制的品类','搭配appconfig','接入设备列表','外部 IP')):continue
                        device_class=None
                        if e.kind=='binary_sensor' and value in ('on','off'):
                            value='已触发' if value=='on' else '未触发'
                        label=re.sub(r'[（(].*?[）)]','',e.name.rsplit(' ',1)[-1]).strip() or e.name
                        # 播放器状态是只读观测，不以音量或播放控制授权为显示条件。
                        if cap.name=='media_player.state':
                            label='播放状态'
                            value={'idle':'待机','playing':'正在播放','paused':'已暂停','buffering':'正在缓冲',
                                   'off':'已关闭','on':'已开启','standby':'待机'}.get(value,value)
                            device_class='media_player'
                        basis = 'reported'
                        if passive:
                            basis = o.ingest_source.removeprefix('miloco:') if o.source_reported_at else 'awaiting_report'
                        readings.append(dict(id=e.id,name=label,value=value if available else None,available=available,
                            unit=o.unit,device_class=device_class,reported_at=o.source_reported_at or o.integration_written_at,
                            measured_at=o.measured_at,basis=basis,transport=o.transport_health,
                            on_demand=bool(live and native_did and native_iid and not passive
                                           and native_iid not in self.core.adapter.display.summary.get(native_did, ()))))
            if controls:
                kind = controls[0]['kind']
            elif triggers:
                kind = _primary_kind((f for f in functions if f.id in native_targets and f.kind != 'switch'), 'trigger')
            else:
                kind = 'lock' if '门锁' in device.name else _primary_kind(functions, device.kind)
            if not triggers and not controls and readings and kind in {'light','switch'}:
                kind='binary_sensor' if all(e.kind=='binary_sensor' for e in functions if e.kind in {'sensor','binary_sensor'}) else 'sensor'
            if snapshot.mode == 'simulator' and device.simulated and not controls and len(functions) == 1:
                # 示例灯的写能力与电源读数分开，门磁只给出开合状态。两者都不派生控制权。
                function = functions[0]
                capabilities = {c.name for c in function.capabilities}
                if 'climate.set' in capabilities:
                    kind = 'climate'
                elif 'contact' in capabilities or 'light.set' in capabilities:
                    contact = 'contact' in capabilities
                    kind = 'binary_sensor' if contact else 'light'
                    state = observations.get((function.id, 'contact' if contact else 'power'))
                    if state and state.simulated:
                        states = {'open': '已打开', 'closed': '已关闭'} if contact else {'on': '已开启', 'off': '已关闭'}
                        value = states.get(state.value) if isinstance(state.value, str) and state.transport_health == 'online' else None
                        readings.append(dict(id=function.id, name='门状态' if contact else '电源',
                            value=value, available=value is not None, unit=None, device_class='door' if contact else 'power',
                            reported_at=state.source_reported_at or state.integration_written_at,
                            measured_at=state.measured_at, basis='reported', transport=state.transport_health))
            if kind=='camera':
                continue # real camera owner supplies a single preview-based item
            name=device.name
            if not triggers and len(controls) == 1 and named_control:
                name=controls[0]['name']
            if re.fullmatch(r'[a-z0-9]+(?:_[a-z0-9]+)+',name or '') and controls:
                name=controls[0]['name']
            known=[observations[(e.id,c.name)] for e in functions for c in e.capabilities
                   if c.access=='read' and (e.id,c.name) in observations]
            available=(any(o.transport_health=='online' and o.value not in (None,'unknown','unavailable') for o in known)
                       or any(r['available'] for r in readings))
            if native_did and scope and kind == 'trigger' and triggers:
                # 纯按键可能只发事件；以本轮目录的在线回报判断，不依赖电量等可读属性。
                available = not any(reason in device.limitations for reason in
                                    ('miloco_device_offline', 'miloco_device_availability_unknown'))
            if pending:
                # 目录已确认在线但采样尚未返回，不能显示为离线或将未知电源当作关闭。
                if not available:
                    available = None
                for control in controls:
                    if not available or control['value'] is None:
                        control.update(available=False, pending=True)
            online = None
            if native_did and scope:
                online = False if 'miloco_device_offline' in device.limitations else (
                    None if 'miloco_device_availability_unknown' in device.limitations else True)
            fallback = {}
            if re.fullmatch(r'(?:[a-z0-9]+[._-]){2,}[a-z0-9]+|[0-9a-f]{10,}', name or '', re.I):
                fallback['source_name'] = name
                kind_name = {'light':'灯光','switch':'开关','sensor':'传感器','binary_sensor':'传感器',
                             'cover':'窗帘','climate':'空调','trigger':'按键','media_player':'影音设备'}.get(kind)
                label = next((r['name'] for r in readings if re.fullmatch(r'[一-龥]{2,9}', r['name'])
                              and r['name'] not in {'电量','电池','开关','状态','设备名称'}), None)
                name = (label + '传感器' if label and kind_name=='传感器' else kind_name or '未命名设备')
                for control in controls:
                    if control['name'] == fallback['source_name']:
                        control['name'] = name
            devices.append(dict(id=device.id,name=name,room=room_name(device.room),kind=kind,controls=controls,
                online=online,**fallback,
                readings=readings,triggers=triggers,available=available,bindings=[b.model_dump(mode='json')for b in device.bindings]))
            if projection:
                projection.card = cards[device.id] = _DisplayCard(
                    key, devices[-1], projection.samples, adapter.display.devices[native_did]["spec"])
        devices.sort(key=lambda d: ({'light':0,'cover':1,'climate':2,'camera':3,'sensor':4,'binary_sensor':5,'media_player':6}.get(d['kind'],9),d['room'],d['name']))
        cameras=self.embodied.cameras()
        for did, native in camera_catalog.items():
            if did in paused_dids:
                live_fields.setdefault("paused_cameras", []).append({
                    "name": native.name, "room": room_name(native.room),
                })
        if not capture_enabled:
            camera_sessions = {c["id"]: "paused" for c in cameras}
        for camera in cameras:
            did=camera_ids.get(camera['id'])
            native=camera_catalog.get(did)
            bindings=[b.model_dump(mode='json') for b in native.bindings] if native else []
            if did and not native:
                bindings.append(dict(source='xiaomi-identity',external_id='cn_'+did))
            devices.append(dict(id=camera['id'],name=camera['name'],room=room_name(camera['room']),kind='camera',
                                controls=[],readings=[],camera=camera,camera_state=camera_sessions.get(camera['id'],'unknown'),
                                bindings=bindings,layout_device_id=native.id if native else camera['id']))
        try: profile=home_presentation.load()
        except (OSError,ValueError): profile=home_presentation.Profile()
        devices=[home_presentation.project(d,profile) for d in devices]
        from . import home_spatial
        from .home_layout import LayoutStore
        try:
            layout=LayoutStore(PRIVATE/'home-layout.json').current()
        except (OSError,ValueError):
            layout=None
        if live and not automation:
            # 房间投影与传给首页的图纸必须属于同一份已校验文档，不能在第二次请求中混入另一版。
            if layout and layout.source.get('miloco_scope') not in (None, scope):
                layout = None
            live_fields['_view_layout'] = layout.model_dump_json().encode() if layout else b'null'
        try:
            membership=home_spatial.load(PRIVATE/'home-room-membership.json',layout)
        except (OSError,ValueError):
            membership=None
        devices=home_spatial.project(devices,layout,membership,scope=scope)
        return dict(**live_fields,home_name=HOME_NAME,devices=devices,layout_scope=scope,preferences=self.preferences,presentation=profile.model_dump(),
                    rooms=sorted({d['room']for d in devices if d['room']!='其他'} | {r.name for r in layout.rooms} if layout else {d['room']for d in devices if d['room']!='其他'}),
                    connected=self.connection_health().get('transport')=='online',
                    generated_at=snapshot.generated_at,simulated=snapshot.mode=='simulator',
                    control_count=len(authorized))


def create_router(core, lock, settings, embodied, archive, runtime, *, file_source_status=None, household_mode=None):
    router=APIRouter(prefix='/api/home')
    owner=HomeExperience(core,settings,embodied,archive,runtime,household_mode=household_mode)
    router.home_owner=owner
    from .automation_actions import create_router as automation_actions_router
    if getattr(runtime,'manager',None) is not None:
        router.include_router(automation_actions_router(runtime.manager,runtime,lock))
    from .storage_preparation import create_router as storage_router
    router.include_router(storage_router(owner.storage))

    from .embodied.interaction import Configuration, load as interactions_load, save as interactions_save, GESTURES
    from .embodied.household import DeviceCommands
    device_commands=DeviceCommands(core,lock,embodied)
    from .home_layout import LayoutStore,LayoutError,normalize_layout
    from .miloco_home import MilocoHome
    from .embodied.paths import PRIVATE
    layout_store=LayoutStore(PRIVATE/'home-layout.json')

    @router.get('/presentation')
    async def presentation_read():
        try:return home_presentation.load()
        except (OSError,ValueError):raise HTTPException(409,detail='presentation_profile_unavailable')from None

    @router.post('/presentation')
    async def presentation_edit(edit:PresentationEdit):
        devices=(await owner.overview())['devices']
        kinds={}
        for d in devices:
            for identity in [d['id'],*[b['external_id']for b in d.get('bindings',[])]]:
                kinds[identity]=d['kind']
            kinds.update({c['id']:c['kind']for c in d['controls']})
        for identity,style in edit.profile.overrides.items():
            kind=kinds.get(identity)
            allowed=({'ceiling_vent','wall_unit','generic'}if kind=='climate'else
                     {'main_light','pendant','led_strip','downlight','spotlight','accent_light','power_supply','switch_panel','generic'}if kind in {'light','switch'}else
                     {'generic', {'cover':'curtain','camera':'camera','lock':'door_lock','sensor':'sensor',
                                  'binary_sensor':'sensor','media_player':'speaker'}.get(kind,'generic')})
            if identity not in kinds or style.fixture not in allowed:
                raise HTTPException(422,detail='presentation_target_invalid')
        try:return home_presentation.save(edit.profile,edit.expected_revision)
        except (OSError,ValueError)as exc:raise HTTPException(409,detail='presentation_profile_changed')from None

    @router.get('/layout')
    async def layout_read():
        try:
            with stage_span('home.layout'):
                layout = layout_store.current()
                return Response(layout.model_dump_json() if layout else 'null', media_type='application/json')
        except (OSError,ValueError):raise HTTPException(409,detail='layout_unavailable')from None

    def selected_scope():
        return core.adapter.scope if isinstance(core.adapter, MilocoHome) else None

    from .home_furniture import create_router as furniture_router
    router.include_router(furniture_router(owner, embodied, layout_store, selected_scope, PRIVATE/'home-furniture.json'))

    async def scoped_layout(request):
        from .home_spatial import load
        layout = normalize_layout(request.layout)
        scope = legacy_floor = None
        adapter = core.adapter
        if isinstance(adapter, MilocoHome):
            # 导入只需要家庭目录，无需逐设备读取全部属性。
            try:
                catalog = await adapter.service.catalog()
            except (OSError, ValueError):
                raise HTTPException(503, detail='layout_home_unavailable') from None
            scope = catalog['scope']
            if core.adapter is not adapter or not scope or layout.source.get('miloco_scope', scope) != scope:
                raise LayoutError('layout_home_changed')
            layout.source['miloco_scope'] = scope
            try:
                membership = load(PRIVATE/'home-room-membership.json', layout)
            except (OSError, ValueError):
                membership = None
            if membership and membership.home_id == catalog['home_id']:
                legacy_floor = membership.floor_id
        if 'expected_scope' in request.model_fields_set and scope != request.expected_scope:
            raise LayoutError('layout_home_changed')
        return layout, scope, legacy_floor

    @router.post('/layout/preview')
    async def layout_preview(request:LayoutInput):
        try:
            layout,scope,legacy_floor=await scoped_layout(request)
            return {**layout_store.preview(layout,legacy_floor=legacy_floor), 'expected_scope': scope}
        except LayoutError as exc:
            if exc.code=='layout_home_changed':raise HTTPException(409,detail=exc.code)from None
            raise HTTPException(422,detail='layout_invalid_import')from None
        except (OSError,ValueError):raise HTTPException(422,detail='layout_invalid_import')from None

    @router.post('/layout/import')
    async def layout_import(request:LayoutInput):
        if request.expected_revision is None:raise HTTPException(422)
        try:
            layout,_,legacy_floor=await scoped_layout(request)
            return layout_store.apply(layout,request.expected_revision,accept_device_changes=request.accept_device_changes,
                                      legacy_floor=legacy_floor)
        except LayoutError as exc:raise HTTPException(409,detail=exc.code)from None
        except (OSError,ValueError):raise HTTPException(422,detail='layout_invalid_import')from None

    @router.post('/layout/device-position')
    async def device_position(request:DevicePosition):
        current=layout_store.current()
        if current is None:raise HTTPException(409,detail='layout_not_imported')
        snapshot=await owner.overview()
        scope=selected_scope()
        if (snapshot['layout_scope'] != scope or 'expected_scope' in request.model_fields_set and request.expected_scope != scope
                or current.source.get('miloco_scope') and current.source['miloco_scope'] != scope):
            raise HTTPException(409,detail='layout_home_changed')
        matches=[]
        for d in snapshot['devices']:
            ids=set(d.get('layout_ids', ()))
            native=next((b['external_id'] for b in d.get('bindings', ()) if b['source']=='miloco-device'), None)
            if ids and (request.device_id in ids or native is not None and request.device_id in {native,d['id']}):
                matches.append((d, ids, native))
        if len(matches)!=1:raise HTTPException(422,detail='layout_device_unknown')
        d,ids,native=matches[0]
        # 原生设备的手动位置始终保存家庭范围内的稳定 ID，同时替换同一设备的旧位置。
        identity=d.get('layout_device_id',d['id']) if native is not None else request.device_id
        aliases=ids | {request.device_id}
        devices=[p.model_dump() for p in current.devices if p.id not in aliases]
        devices.append(dict(id=identity,room_id=request.room_id,position=request.position))
        try:return layout_store.replace_devices(devices,request.expected_revision,replaced_ids=aliases)
        except LayoutError as exc:raise HTTPException(409,detail=exc.code)from None
        except (OSError,ValueError):raise HTTPException(422,detail='layout_invalid_position')from None

    @router.post('/layout/restore')
    async def restore_layout(request:Preferences):
        try:return layout_store.restore(request.expected_revision)
        except (OSError,ValueError):raise HTTPException(409,detail='layout_restore_unavailable')from None


    @router.get('/interactions')
    async def interactions():
        config=interactions_load()
        return dict(config=config.model_dump(),gestures=GESTURES)

    @router.post('/interactions')
    async def interactions_edit(edit:Configuration):
        inventory={i['id']:i for i in await device_commands.inventory() if i['controllable']}
        try:
            return interactions_save(edit,inventory,{c['id'] for c in embodied.cameras()}).model_dump()
        except ValueError as exc:
            raise HTTPException(409,detail=str(exc))from None

    @router.get('/updates')
    async def updates():
        adapter = core.adapter
        if not isinstance(adapter, MilocoHome):
            return Response(status_code=204)
        display = adapter.display

        async def revisions():
            loop = asyncio.get_running_loop()
            next_send = 0
            while not owner.closed and core.adapter is adapter and not display.closed:
                changed = display.changed
                # 只通知版本号。重新进入总览时再核对家庭、设备、凭据与授权。
                yield f"data: {display.revision}\n\n"
                while not changed.is_set():
                    try:
                        await asyncio.wait_for(changed.wait(), 15)
                    except TimeoutError:
                        if owner.closed or core.adapter is not adapter or display.closed:
                            return
                        yield ": keepalive\n\n"
                # 空闲后的首个变化立即发出，连续变化合并到下一次发送，取最新版本。
                delay = next_send - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                next_send = loop.time() + .4

        return StreamingResponse(revisions(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @router.get('/health')
    async def health():
        # 读取当前会话的已知状态，不拉取家庭属性，不检查录像或相机。
        state = owner.connection_health()
        return {'connected': state.get('transport') == 'online', 'simulated': state.get('simulated') is True}

    @router.get('/overview')
    async def overview(request: Request):
        passive = request.headers.get('x-friday-refresh') == 'passive'
        if passive and request.headers.get('x-friday-view') == 'automations':
            payload = await owner._encode_overview(passive=True, automation=True)
        else:
            payload = await owner.display_bytes(passive=passive, known=request.headers.get("x-friday-base"),
                                                with_layout=request.headers.get("x-friday-view") == "home")
        return Response(payload, media_type='application/json', headers={'Cache-Control': 'no-store'})

    @router.post('/preferences')
    async def preferences(edit:Preferences):
        try:
            return await owner.update_preferences(edit)
        except ValueError as exc:
            raise HTTPException(409,detail=str(exc)) from None

    # 同一控制项的重复请求等待原回执。等待期间不占用其他设备的派发锁。
    confirmations = WeakValueDictionary()

    @router.post('/control')
    async def control(request:Control):
        # 排队时间计入指令有效期。到期后仍允许查询已有回执。
        expires_at = datetime.now(UTC) + timedelta(seconds=15)
        confirmation = confirmations.setdefault(request.target, asyncio.Lock())
        async with confirmation, AsyncExitStack() as dispatch:
            await dispatch.enter_async_context(lock)
            try:
                existing=core.store.light_action(key=request.event_id)
                if existing is not None:
                    previous=existing.request
                    if previous.target!=request.target or getattr(previous,'operation','light.set')!=request.operation or previous.desired!=request.desired or previous.expected_state_version!=request.expected_state_version:
                        raise ValueError('source_conflict')
                    # 重复请求只能查回执。中断的计划不能补发，也不能延长手动接管。
                    if existing.status == 'planned':
                        raise ValueError('interrupted_plan')
                    return existing
                if datetime.now(UTC) >= expires_at:
                    raise ValueError('expired')
                await runtime.hold_for_manual()
                plan=DevicePlanRequest(target=request.target,operation=request.operation,desired=request.desired,
                    expected_state_version=request.expected_state_version,expires_at=expires_at,
                    idempotency_key=request.event_id)
                return await core.actions.manual(plan, before_readback=dispatch.aclose)
            except ValueError:
                raise HTTPException(409,detail='device_control_unavailable') from None

    @router.get('/connections')
    async def connections():
        nas=dict(connected=False,configured=bool(settings.config.nas_path or settings.config.nas_url))
        try:
            root=await archive._root()
            # Bounded metadata only; no media read on the connections screen.
            from .settings import scan_directory
            report=await asyncio.wait_for(asyncio.to_thread(scan_directory,root),3)
            nas.update(connected=report.get('readable')is True,status=report.get('status'))
        except (ValueError,OSError,TimeoutError):
            pass
        direct=file_source_status() if file_source_status is not None else None
        return dict(home=owner.connection_health(),cameras=dict(configured=embodied.configured(),count=len(embodied.cameras())),
                    nas=nas,file_source=direct.model_dump(mode='json') if hasattr(direct,'model_dump') else direct)

    @router.get('/automatic-status')
    async def automatic_status():
        return dict(revision=owner.preferences['revision'],
                    enabled=owner.preferences.get('automatic_running',False),runtime=runtime.status(),
                    mode_source=household_mode.status() if household_mode is not None else None)

    class HouseholdModeEdit(BaseModel):
        model_config=ConfigDict(extra='forbid',strict=True)
        mode: str = Field(pattern='^(awake|sleep|manual|unknown)$')
        expected_context: str = Field(pattern=r'^[a-f0-9]{64}$')

    @router.post('/mode')
    async def mode(edit:HouseholdModeEdit):
        if household_mode is None:raise HTTPException(409,detail='household_mode_unavailable')
        try:
            return await household_mode.select(edit.mode,expected_context=edit.expected_context)
        except (ValueError,OSError,sqlite3.Error):
            raise HTTPException(409,detail='household_mode_unavailable') from None

    @router.get('/recordings')
    async def recordings(request:Request,folder:str|None=None,date:str|None=None,refresh:bool=False,
                         camera:str|None=Query(default=None,pattern=r'^cam_[a-f0-9]{10}$')):
        if folder is not None and camera is not None:
            raise HTTPException(422, detail='invalid_recording_camera_filter')
        async def read(**options):
            try:
                result = await owner.recordings.browse(folder, date, camera=camera, refresh=refresh, **options)
                return dict(**result, names=owner.preferences['recording_names'])
            except (ValueError, OSError, TimeoutError) as exc:
                code = 'recordings_temporarily_unavailable'
                if isinstance(exc, ValueError):
                    if str(exc) in {'archive_mount_required', 'archive_not_configured'}:
                        code = 'recordings_mount_required'
                    elif str(exc) in {'recording_camera_mapping_required', 'recording_camera_folder_unavailable'}:
                        code = str(exc)
                return dict(connected=False, files=[], folders=[], code=code, names=owner.preferences['recording_names'])

        if camera or folder or request.headers.get('accept') != 'application/x-ndjson':
            return await prepare_for_viewer(request, read)

        async def pages():
            # 流式响应由 Starlette 监听断开，避免与普通请求的监听器争用同一条消息。
            first = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(read(preview=first))
            try:
                await asyncio.wait((first, task), return_when=asyncio.FIRST_COMPLETED)
                if not task.done():
                    yield _json_bytes(dict(**first.result(), names=owner.preferences['recording_names'])) + b'\n'
                yield _json_bytes(await task) + b'\n'
            finally:
                first.cancel()
                task.cancel()
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))

        return StreamingResponse(pages(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "Vary": "Accept"})

    @router.get('/recordings/privacy')
    async def recording_privacy():
        import importlib.util
        return {**owner.recordings.privacy.configuration_report(),
                'runtime_available':all(importlib.util.find_spec(name) is not None
                                        for name in ('av','cv2','numpy')),
                'detector_runtime_available':all(importlib.util.find_spec(name) is not None
                                                 for name in ('onnxruntime','PIL')),
                'model_inference_attempted':False}

    @router.post('/recordings/play')
    async def play(request:RecordingRequest,http_request:Request):
        try:
            return await prepare_for_viewer(http_request,lambda:owner.recordings.prepare(request.id,request.offset_seconds),
                                            discard=lambda plan:owner.recordings.revoke(plan['token']))
        except ValueError as exc:
            allowed={'recording_refresh_required','recording_source_changed','recording_expired',
                     'archive_privacy_busy','archive_privacy_budget','archive_privacy_unavailable',
                     'archive_preview_cancelled'}
            allowed.add('recording_invalid_offset')
            code=str(exc) if str(exc) in allowed else 'recording_refresh_required'
            raise HTTPException(409,detail=code)from None
        except (OSError,TimeoutError):
            raise HTTPException(503,detail='archive_privacy_unavailable')from None

    @router.post('/recordings/stop')
    async def stop_recording(request:RecordingStopRequest):
        return owner.recordings.revoke(request.token)

    @router.get('/recordings/media/{token}')
    async def media(token:str,request:Request):
        if request.headers.get('sec-fetch-site')not in (None,'same-origin','none'):
            raise HTTPException(403)
        try:
            reader=await owner.recordings.media(token,request.headers.get('range'))
            headers={'Content-Length':str(reader.length),'Accept-Ranges':'bytes','Cache-Control':'no-store',
                     'Cross-Origin-Resource-Policy':'same-origin','Referrer-Policy':'no-referrer',
                     'Content-Disposition':'inline; filename="protected-preview.mp4"'}
            if reader.partial:
                headers['Content-Range']=f'bytes {reader.start}-{reader.start+reader.length-1}/{reader.lease.binding["size_bytes"]}'
            return StreamingResponse(reader.chunks(),media_type='video/mp4',headers=headers,
                                     status_code=206 if reader.partial else 200,
                                     background=BackgroundTask(reader.close))
        except (ValueError,OSError,TimeoutError):
            raise HTTPException(416,detail='recording_unavailable')from None

    return router
