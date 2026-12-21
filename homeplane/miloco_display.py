"""家庭展示专用的逐属性读数。控制、问答、自动化始终走自己的读回。"""
from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from .miloco_household import control_input
from .miloco_protocol import MilocoError, valid_miot_value
from .runtime_log import observe, stage_span


# 可见页每 10 秒检查一次，另为补读和调度留 5 秒，避免等到过期才核对。
MAX_AGE = 30
PAGE_INTERVAL = 10
NOTIFY_REFRESH = MAX_AGE - PAGE_INTERVAL - 5
GATEWAY_SLOTS = 4
GATEWAY_REPLY_WINDOW = .9
CONTROL_BATCH_TIMEOUT = 4


@dataclass
class DisplayProjection:
    """只保留当前设备这一版。失效时同时释放卡片和编码结果。"""
    key: tuple
    result: tuple
    samples: DisplaySamples
    properties: dict
    card: object | None = None

    def renew(self, samples):
        """同值轮询只更新接收时间。推送、属性缺失、类型或错误变化走完整投影。"""
        previous = self.samples.by_iid
        if previous.keys() != samples.keys():
            return None
        changed = {}
        for iid, current in samples.items():
            old = previous[iid]
            if old.notice is not None or current.notice is not None:
                return None
            if current is old:
                continue
            row = current.row
            if (type(row.get("code")) is not int or row["code"] != 0
                    or type(old.row.get("code")) is not int or old.row != row
                    or type(old.row.get("value")) is not type(row.get("value"))
                    or type(row.get("value")) not in (str, int, bool, float)
                    or (type(row["value"]) is float and row["value"].hex() != old.row["value"].hex())
                    or iid not in self.properties):
                return None
            changed[iid] = current.wall_time
        # 不修改已经交给其他窗口的对象，也不让一个属性的更新给同设备其他属性续期。
        product, functions, observations, states, targets = self.result
        properties = self.properties.copy()
        reports, values = {}, {}
        for iid, stamp in changed.items():
            entity, report, state = properties[iid]
            if report is not None:
                reports[entity.id] = report.model_copy(update={"received_at": stamp})
                values[state.id] = state.model_copy(update={"as_of": stamp})
                properties[iid] = entity, reports[entity.id], values[state.id]
        # 组合状态取所依赖读数中最早的时刻。没有完整依据时由原逻辑重算。
        for target in targets:
            required = target.latch_iids()
            if not required or not all(iid in samples for iid in required):
                return None
            if any(iid in changed for iid in required):
                stamp = min(samples[iid].wall_time for iid in required)
                original = next(o for o in observations if o.entity_id == target.id)
                reports[target.id] = original.model_copy(update={"received_at": stamp})
        result = (product, functions, [reports.get(o.entity_id, o) for o in observations],
                  [values.get(s.id, s) for s in states], targets)
        return DisplayProjection(self.key, result, DisplaySamples(samples), properties, self.card)

    def unchanged_properties(self, samples):
        # 只有同一批已核验样本才能复用。时间戳相同的新上报也会产生新样本。
        previous = self.samples.by_iid
        return {iid: part for iid, part in self.properties.items()
                if samples.get(iid) is previous.get(iid)}


@dataclass(frozen=True)
class Sample:
    row: dict
    received: float
    accepted: float
    wall_time: datetime
    notice: tuple | None = None
    read_started: float | None = None

    def newer_than(self, received, notice):
        if notice and self.notice:
            # 流已经核验序号，同毫秒内按上报顺序覆盖，不比较两次校时的舍入误差。
            return self.notice[1] > notice[1]
        if notice and notice[2] == "iot_push" and self.read_started is not None:
            # 读回没有设备采样时间。与读取重叠的推送先到、后到都要保留。
            return self.read_started > received
        return self.received > received

    @property
    def origin(self):
        return self.notice[1] if self.notice else self.wall_time

    def fresh(self, now, wall, interval=MAX_AGE):
        # 单调时钟在休眠期间可能停走。两种时钟都必须支持本次展示。
        return 0 <= now - self.received < interval and 0 <= (wall - self.origin).total_seconds() < interval


class DisplaySamples:
    """同一份投影的样本共享一段有效期。只有越界时才逐项检查。"""

    def __init__(self, samples):
        self.by_iid = samples
        if samples:
            ticks = [s.received for s in samples.values()]
            clocks = [s.origin for s in samples.values()]
            self.start, self.end = max(ticks), min(ticks) + MAX_AGE
            self.earliest, self.latest = min(clocks), max(clocks)

    def matches(self, stamps, values):
        return len(self.by_iid) == len(stamps) and all(self.by_iid.get(iid) is values[iid] for iid in stamps)

    def expired(self, now, wall):
        if not self.by_iid or (self.start <= now < self.end and self.latest <= wall
                                and (wall - self.earliest).total_seconds() < MAX_AGE):
            return ()
        return [iid for iid, sample in self.by_iid.items() if not sample.fresh(now, wall)]


# 一个设备可以按区域重复上报几十组状态和持续时间。总览按语义选择，
# 所有分区仍接收事件，原始属性页按需查看完整读数。
SUMMARY_NAMES = (
    "occupancy-status", "contact-state", "motion-state", "submersion-state",
    "smoke-concentration", "gas-concentration", "water-leakage", "door-state",
    "lock-state", "temperature", "relative-humidity", "humidity", "pm2.5-density",
    "illumination", "on", "power", "status", "battery-level",
)


def summary_keys(device):
    readable = {key: p for key, p in device["spec"].items() if p.get("readable") is True}
    if not readable:
        return ()
    controls = [key for key, p in readable.items() if control_input(key, p)]
    # 总体服务通常同时提供照度、温湿度等信息。分区读数不合并为总体状态。
    services = {}
    for key, prop in readable.items():
        services.setdefault(key.rpartition(".")[0], set()).add(prop.get("type_name"))
    chosen = {}
    for key, prop in readable.items():
        name = prop.get("type_name")
        if name in SUMMARY_NAMES:
            previous = chosen.get(name)
            if previous is None or len(services[key.rpartition(".")[0]]) > len(services[previous.rpartition(".")[0]]):
                chosen[name] = key
    selected = dict.fromkeys(controls + [chosen[name] for name in SUMMARY_NAMES if name in chosen])
    return tuple(selected) or (next(iter(readable)),)


def _batches(devices, plan, *, known=()):
    # 先覆盖更多房间，避免几十个诊断属性排在另一台设备的电源状态之前。
    primary = ('occupancy-status', 'motion-state', 'contact-state', 'on', 'power',
               'current-position', 'temperature', 'relative-humidity', 'status', 'mode')
    tail = []
    for did, iids in plan.items():
        spec = devices[did]['spec']
        # 传感器自身也可能带有 on。只有规格确认是控制所需的读数才提前。
        controls = [iid for iid in iids if control_input(iid, spec[iid])]
        # 同设备至多四个本地槽。路径已知时同时安排各项，网关和已核验的云端补读分别交付。
        if known and 0 < len(controls) <= 4 and all((did, k) in known for k in controls):
            yield did, controls, False
            other = [k for k in iids if k not in controls]
            if other:
                if len(iids) <= 2:
                    yield did, other, False
                else:
                    tail.append((did, other))
            continue
        if len(iids) <= 2:
            yield did, iids, False
            continue
        candidates = controls or iids
        first = next((iid for name in primary for iid in candidates
                      if spec[iid].get('type_name') == name), candidates[0])
        yield did, [first], False
        tail.append((did, [iid for iid in iids if iid != first]))
    for did, iids in sorted(tail, key=lambda item: -len(item[1])):
        yield did, iids, True


def _gateway_groups(parts, fallbacks, devices, recovered):
    # 网关按整批交付，读数慢的传感器不能占住同一批开关。只依据本次请求的规格分组。
    controls, sensors, cloud = [], [], {}
    for did, keys, later in parts:
        if later:
            continue
        # 只分出确实由云端补齐的超时属性。同设备的其他读数仍走原来的网关。
        if recovered:
            retry = [k for k in keys if (did, k) in recovered]
            if retry:
                cloud.setdefault(did, []).extend(retry)
                keys = [k for k in keys if (did, k) not in recovered]
        if keys:
            spec = devices[did]["spec"]
            group = controls if any(control_input(iid, spec[iid]) for iid in keys) else sensors
            group.append((did, keys))
    return _first_local_groups(controls, sensors, fallbacks), _split_controls(devices, cloud)


def _local_chunks(items):
    """组合读数按属性数分配网关的 16 个槽，同设备的一组读数不跨批。"""
    # 单、双属性设备沿用原来的 16 台合批，避免简单场景多发请求。
    if all(len(keys) <= 2 for _, keys in items):
        for i in range(0, len(items), 16):
            yield items[i:i + 16]
        return
    chunk, count = [], 0
    for did, keys in items:
        if count + len(keys) > 16:
            yield chunk
            chunk, count = [], 0
        chunk.append((did, keys))
        count += len(keys)
    if chunk:
        yield chunk


def _first_local_groups(controls, sensors, fallbacks):
    # 在各组内分离已知慢属性，避免把分散在全屋的偶发超时集中给网关。
    retries = []
    chunks = ((chunk, sensor) for items, sensor in ((controls, False), (sensors, True))
              for chunk in _local_chunks(items))
    for chunk, sensor in chunks:
        direct, retry = {}, {}
        for did, keys in chunk:
            for key in keys:
                group = retry if (did, key) in fallbacks else direct
                group.setdefault(did, []).append(key)
        if direct:
            yield direct, sensor
        if retry:
            retries.append((retry, sensor))
            # 第四个慢组排在全部正常组之后，让出一个槽。正常组发完即恢复四组并行。
            if len(retries) < GATEWAY_SLOTS:
                yield retry, sensor
    yield from retries[GATEWAY_SLOTS - 1:]


def _split_controls(devices, tail):
    controls, other = {}, {}
    for did, keys in tail.items():
        for key in keys:
            group = controls if control_input(key, devices[did]["spec"][key]) else other
            group.setdefault(did, []).append(key)
    return controls, other


def _control_groups(deferred, fallbacks, *, prefer_cloud):
    """次批控制独立于传感器交付。每个本地批次最多占一轮网关读槽。"""
    local, retry = {}, {}
    size = 0
    for did, keys in deferred.items():
        for key in keys:
            if prefer_cloud or (did, key) in fallbacks:
                retry.setdefault(did, []).append(key)
            else:
                if size == 16:
                    yield local, False
                    local, size = {}, 0
                local.setdefault(did, []).append(key)
                size += 1
    if local:
        yield local, False
    # 已回退的控制项不再拖慢其他控件，也不排在电量和照度之后。
    if retry:
        yield retry, True


async def _prefer_cloud(primary, fallbacks):
    # 已经排满四组时，原本也得等待空槽。若最先回来的一批全部走云端，合并后续请求。
    if not primary:
        return True
    done, _ = await asyncio.wait(primary, timeout=GATEWAY_REPLY_WINDOW, return_when=asyncio.FIRST_COMPLETED)
    # 网关一轮都无响应时，不再排队等慢设备。同步批读仍可由 SDK 复核缺失的属性。
    return all((did, key) in fallbacks for task in done
               for did, keys in (task.result() or {}).items() for key in keys)


class DisplayReadings:
    """单个家庭会话内的增量读数和变更通知。只在有展示请求时启动补读。"""

    def __init__(self):
        self.epoch = object()
        self.projections = {}
        self.devices = {}
        self.summary = {}
        self.failures = {}
        self.binding = None
        self.samples = {}
        self.blocked = set()
        self.task = None
        self._flights = {}
        self._reads = asyncio.Semaphore(8)
        self._secondary = asyncio.Semaphore(4)
        self._batches = asyncio.Semaphore(GATEWAY_SLOTS)
        self.retry_after = 0
        self.changed = asyncio.Event()
        self.revision = uuid4().hex
        self.closed = False

    def signal(self):
        self.revision = uuid4().hex
        self.changed.set()
        self.changed = asyncio.Event()

    def clear(self):
        self.binding = None
        self.retry_after = 0
        self.samples = {}
        self.devices = {}
        self.epoch = object()
        self.projections.clear()
        self.summary.clear()
        self.failures.clear()
        self.blocked.clear()
        self._cancel_reads()
        self.signal()

    def _cancel_reads(self):
        for task in self._flights:
            if not task.done() and not task.cancelling() and task is not asyncio.current_task():
                task.cancel()

    async def close(self):
        self.closed = True
        self.clear()
        await asyncio.gather(*self._flights, return_exceptions=True)

    def availability(self, did, online):
        if did not in self.devices:
            return
        if online:
            self.blocked.discard(did)
        else:
            self.blocked.add(did)
        self.projections.pop(did, None)
        self.samples.pop(did, None)
        self.failures.pop(did, None)
        self.signal()

    def reconcile_availability(self, pending, online):
        # 只解除本次复核覆盖的离线标记。所有设备仍从目录和当前属性重新判定可用性。
        self.blocked.difference_update(did for did in pending if online.get(did) is True)
        self.signal()

    def push(self, did, iid, notice, spec):
        value, reported, _, _, now = notice
        age = (now - reported).total_seconds()
        if not 0 <= age < MAX_AGE or did in self.blocked or not self.binding:
            return
        if spec.get("format") and not valid_miot_value(spec["format"], value):
            return
        self.apply(did, {"iid": iid, "value": value, "code": 0}, time.monotonic() - age, notice)

    def apply(self, did, row, received, notice=None, *, read_started=None):
        values = self.samples.setdefault(did, {})
        prior = values.get(row["iid"])
        if prior and prior.newer_than(received, notice):
            return
        now = time.monotonic()
        key = row["iid"]
        if row.get("code") in {-704010000, -704002000}:
            # 属性级拒绝不等于账号失效。只退避该属性，通知、换家庭、规格变化和成功均可立即恢复。
            attempts = min(6, self.failures.get(did, {}).get(key, (0, 0))[0] + 1)
            self.failures.setdefault(did, {})[key] = (attempts, now + min(900, 30 * 2 ** attempts))
        else:
            self.failures.get(did, {}).pop(key, None)
        values[key] = Sample(row, received, now, notice[4] if notice else datetime.now(UTC), notice, read_started)
        # 同值推送也会更新页面的读数时刻。相同时间的重放无需再通知，补读仍沿用原节奏。
        if (prior is None or not prior.fresh(now, values[key].wall_time)
                or prior.row != row or type(prior.row.get("value")) is not type(row.get("value"))
                or (prior.notice is None) != (notice is None)
                or (notice and notice[2] == "iot_push" and notice[1] > prior.origin)):
            self.signal()

    def accept(self, device, rows, started, received):
        did = device["did"]
        if device != self.devices.get(did) or did in self.blocked:
            return
        for row in rows:
            prior = self.samples.get(did, {}).get(row["iid"])
            # 按本机收到通知的时刻保护进行中的读回，不能用上游时钟与请求排序。
            if prior and prior.accepted >= started:
                continue
            self.apply(did, row, received, read_started=started)

    def bind(self, catalog, credential):
        # 目录中授权、房间、规格和在线状态都属于绑定，禁止跨范围沿用状态。
        binding = catalog["scope"], credential
        if self.binding != binding:
            self.clear()
            self.binding = binding
        devices = {d["did"]: d for d in catalog["devices"]}
        for did, old in self.devices.items():
            if old != devices.get(did):
                self.projections.pop(did, None)
                self.samples.pop(did, None)
                self.blocked.discard(did)
                self.summary.pop(did, None)
                self.failures.pop(did, None)
        for did, device in devices.items():
            if did not in self.summary:
                self.summary[did] = summary_keys(device)
        self.devices = devices

    def pending(self, did):
        """保留具体缺项，避免一个通道的轮询阻断同设备上已经就绪的其他通道。"""
        device = self.devices.get(did)
        if not device or not device.get("online") or did in self.blocked or not device.get("addressable"):
            return frozenset()
        values = self.samples.get(did, {})
        now, wall = time.monotonic(), datetime.now(UTC)
        failures = self.failures.get(did, {})
        return frozenset(key for key in self.summary.get(did, ())
                         if (key not in values or not values[key].fresh(now, wall))
                         and failures.get(key, (0, 0))[1] <= now)

    def read(self, device):
        did = device["did"]
        if not device.get("online") or did in self.blocked:
            return [], {}, {}
        now, wall = time.monotonic(), datetime.now(UTC)
        rows, reports, stamps = [], {}, {}
        for iid, sample in self.samples.get(did, {}).items():
            if not sample.fresh(now, wall):
                continue
            stamps[iid] = sample.wall_time
            if device["spec"][iid].get("readable"):
                rows.append(sample.row)
            if sample.notice:
                reports[did, iid] = sample.notice
        return rows, reports, stamps

    def refresh(self, service, *, continuous, excluded):
        now = time.monotonic()
        if self.closed or not self.binding or now < self.retry_after:
            return
        # 慢批次尚未结束时，给新上线或刚到期的其他设备留一次补读机会。
        active = [plan for task, plan in self._flights.items() if not task.done() and not task.cancelling()]
        if len(active) >= 2:
            return
        busy = active[0] if active else ()
        due = {}
        wall = datetime.now(UTC)
        for did, device in self.devices.items():
            if (did in busy or did in excluded or did in self.blocked or not device.get("online")
                    or device.get("addressable") is False):
                continue
            values = self.samples.setdefault(did, {})
            for iid in self.summary[did]:
                sample = values.get(iid)
                if self.failures.get(did, {}).get(iid, (0, 0))[1] > now:
                    continue
                interval = NOTIFY_REFRESH if continuous and device["spec"][iid].get("notify") else PAGE_INTERVAL
                if not sample or not sample.fresh(now, wall, interval):
                    due.setdefault(did, []).append(iid)
        if due:
            sources = {did: self.samples[did] for did in due}
            self.task = asyncio.create_task(self._fill(service, due, self.devices, sources, now),
                                            name="miloco-display-reconcile")
            self._flights[self.task] = due
            self.task.add_done_callback(self._flights.pop)

    @observe("miloco.reconcile", upstream="miloco")
    async def _fill(self, service, plan, devices, sources, scheduled):
        scope, credential = self.binding
        session = self.samples

        def current(did):
            return (self.samples is session and session.get(did) is sources[did]
                    and devices[did] == self.devices.get(did) and did not in self.blocked)

        def remaining(did, keys):
            # 排队期间的推送和主动读回都比计划新，原设备被替换时整组作废。
            if not current(did):
                return []
            values = sources[did]
            return [iid for iid in keys if iid not in values or values[iid].accepted < scheduled]

        # 先给短请求八个槽。后续长属性列表降至四个，且同设备最多一路。
        locks = {did: asyncio.Lock() for did in plan}

        async def worker(read, jobs):
            for did, iids, deferred in jobs:
                async with locks[did], self._secondary if deferred else nullcontext():
                    # 大设备分段交付，避免上百个串行属性共用一次 HTTP 超时。
                    for offset in range(0, len(iids), 16):
                        async with self._reads:
                            if not await reconcile(read, did, iids[offset:offset + 16]):
                                break

        async def reconcile(read, did, iids):
            device = devices[did]
            iids = remaining(did, iids)
            if not iids:
                return True
            started = time.monotonic()
            try:
                rows = await read(did, iids, home_id=device["home_id"])
            except (httpx.TransportError, TimeoutError):
                return
            except MilocoError as exc:
                if str(exc) == "miloco_unavailable":
                    return
                raise
            if not current(did):
                return
            self.accept(device, rows, started, time.monotonic())
            return True

        async def backfill(read, part, *, sync, secondary=False):
            part = {did: due for did, keys in part.items() if (due := remaining(did, keys))}
            if not part:
                return
            started = time.monotonic()
            try:
                # 只有原走云端同步的控制项沿用四秒预算，旧版逐台读取不受影响。
                stage = "miloco.display.sync" if sync else (
                    "miloco.display.controls" if secondary else "miloco.display.local")
                with stage_span(stage, upstream="miloco") as outcome:
                    async with asyncio.timeout(CONTROL_BATCH_TIMEOUT) if secondary else nullcontext():
                        results = await read.batch(part, sync=sync)
                    confirmed = sum(row["code"] == 0 and row.get("value") is not None
                                    for rows in results.values() for row in rows)
                    if confirmed != sum(map(len, part.values())):
                        outcome.result = "unavailable"
                        outcome.code = "partial_readback" if confirmed else "unavailable_readback"
            except (httpx.TransportError, TimeoutError):
                return
            except MilocoError as exc:
                if str(exc) == "miloco_batch_unavailable":
                    # 组件切换期间旧端点可能消失。只有明确不支持批读才转为逐台只读。
                    await worker(read, ((d, keys, True) for d, keys in part.items()))
                elif str(exc) != "miloco_unavailable":
                    raise
                return
            received = time.monotonic()
            for did, rows in results.items():
                if current(did):
                    self.accept(devices[did], rows, started, received)
            return part

        async def local(chunk, *, secondary=False):
            async with self._batches:
                return await backfill(read, chunk, sync=False, secondary=secondary)

        async def schedule(parts, tail):
            fallbacks = getattr(read, "fallbacks", ())
            recovered = getattr(read, "recovered_timeouts", ())
            local_groups, retries = _gateway_groups(parts, fallbacks, devices, recovered)
            controls, other = _split_controls(devices, tail)
            primary, later = [], []
            count = 0
            for chunk, sensor in local_groups:
                count += 1
                # 首批空槽照常供环境读数使用。满载以后优先排入尚缺的控制依据。
                if controls and sensor and count > GATEWAY_SLOTS:
                    later.append(chunk)
                    continue
                job = group.create_task(local(chunk))
                # 传感器可能只支持云端，不能据此决定灯和空调的读取路径。
                if controls and not sensor and any((d, k) not in fallbacks for d, keys in chunk.items() for k in keys):
                    primary.append(job)
            for chunk in (*retries, other):
                if chunk:
                    group.create_task(backfill(read, chunk, sync=True))
            prefer_cloud = count >= GATEWAY_SLOTS and await _prefer_cloud(primary, fallbacks)
            for chunk, sync in _control_groups(controls, fallbacks, prefer_cloud=prefer_cloud):
                if sync:
                    group.create_task(backfill(read, chunk, sync=True))
                else:
                    group.create_task(local(chunk, secondary=True))
            for chunk in later:
                group.create_task(local(chunk))

        try:
            async with service.display_reader(scope, credential) as read, asyncio.TaskGroup() as group:
                supports_batch = hasattr(read, "batch") and len({devices[d]["home_id"] for d in plan}) == 1
                known = ()
                if supports_batch and len(plan) >= 16:
                    known = set(getattr(read, "local", ())).union(getattr(read, "recovered_timeouts", ()))
                pending = _batches(devices, plan, known=known)
                if supports_batch:
                    parts = list(pending)
                    deferred = {did: keys for did, keys, later in parts if later}
                    tail = {}
                    # 合批只改变本地调度，不因控制项提前就把次批环境读数退回到逐台请求。
                    if (deferred and (len(deferred) > 1 or known)
                            and sum(len(v) - 1 for v in plan.values() if len(v) > 2) >= 32):
                        large = {did: keys for did, keys in deferred.items() if len(keys) >= 32}
                        if large:
                            group.create_task(backfill(read, large, sync=False))
                        tail = {did: keys for did, keys in deferred.items() if did not in large}
                        parts = [item for item in parts if not item[2]]
                    # 全屋进入时按网关的 16 个读槽分组交付。少量增量直接读。
                    if len(plan) >= 16:
                        await schedule(parts, tail)
                        parts = [item for item in parts if item[2]]
                    elif tail:
                        group.create_task(backfill(read, tail, sync=True))
                    pending = iter(parts)
                for _ in range(min(8, len(plan))):
                    group.create_task(worker(read, pending))
        except* (ValueError, OSError, httpx.HTTPError):
            if self.samples is session and self.binding == (scope, credential):
                self._cancel_reads()
                self.projections.clear()
                self.samples = {}
                self.retry_after = time.monotonic() + 5
                self.signal()
