"""家庭展示专用的逐属性读数。控制、问答、自动化始终走自己的读回。"""
from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from .miloco_protocol import MilocoError, valid_miot_value
from .runtime_log import observe


@dataclass(frozen=True)
class Sample:
    row: dict
    received: float
    accepted: float
    wall_time: datetime
    notice: tuple | None = None


def _batches(devices, plan):
    # 先覆盖更多房间，避免几十个诊断属性排在另一台设备的电源状态之前。
    primary = ('on', 'power', 'current-position', 'temperature', 'relative-humidity',
               'contact-state', 'motion-state', 'occupancy-status', 'status', 'mode')
    tail = []
    for did, iids in plan.items():
        if len(iids) <= 2:
            yield did, iids, False
            continue
        spec = devices[did]['spec']
        first = next((iid for name in primary for iid in iids if spec[iid].get('type_name') == name), iids[0])
        yield did, [first], False
        tail.append((did, [iid for iid in iids if iid != first]))
    for did, iids in sorted(tail, key=lambda item: -len(item[1])):
        yield did, iids, True


class DisplayReadings:
    """单个家庭会话内的增量读数和变更通知。只在有展示请求时启动补读。"""

    def __init__(self):
        self.devices = {}
        self.binding = None
        self.samples = {}
        self.blocked = set()
        self.task = None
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
        self.blocked.clear()
        if self.task and not self.task.done() and not self.task.cancelling():
            self.task.cancel()
        self.signal()

    async def close(self):
        self.closed = True
        self.clear()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)

    def availability(self, did, online):
        if did not in self.devices:
            return
        if online:
            self.blocked.discard(did)
        else:
            self.blocked.add(did)
        self.samples.pop(did, None)
        self.signal()

    def push(self, did, iid, notice, spec):
        value, reported, _, _, now = notice
        age = (now - reported).total_seconds()
        if not 0 <= age < 30 or did in self.blocked or not self.binding:
            return
        if spec.get("format") and not valid_miot_value(spec["format"], value):
            return
        self.apply(did, {"iid": iid, "value": value, "code": 0}, time.monotonic() - age, notice)

    def apply(self, did, row, received, notice=None):
        values = self.samples.setdefault(did, {})
        prior = values.get(row["iid"])
        if prior and prior.received > received:
            return
        now = time.monotonic()
        values[row["iid"]] = Sample(row, received, now, notice[4] if notice else datetime.now(UTC), notice)
        if (prior is None or now - prior.received >= 30 or prior.row != row or type(prior.row.get("value")) is not type(row.get("value"))
                or (prior.notice is None) != (notice is None)):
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
            self.apply(did, row, received)

    def bind(self, catalog, credential):
        # 目录中授权、房间、规格和在线状态都属于绑定，禁止跨范围沿用状态。
        binding = catalog["scope"], credential
        if self.binding != binding:
            self.clear()
            self.binding = binding
        devices = {d["did"]: d for d in catalog["devices"]}
        for did, old in self.devices.items():
            if old != devices.get(did):
                self.samples.pop(did, None)
                self.blocked.discard(did)
        self.devices = devices

    def pending(self, did):
        device = self.devices.get(did)
        if not device or not device.get("online") or did in self.blocked or not device.get("addressable"):
            return False
        values = self.samples.get(did, {})
        now = time.monotonic()
        return any(spec.get("readable") and (key not in values or now - values[key].received >= 30)
                   for key, spec in device["spec"].items())

    def read(self, device):
        did = device["did"]
        if not device.get("online") or did in self.blocked:
            return [], {}, {}
        now = time.monotonic()
        rows, reports, stamps = [], {}, {}
        for iid, sample in self.samples.get(did, {}).items():
            if not 0 <= now - sample.received < 30:
                continue
            stamps[iid] = sample.wall_time
            if device["spec"][iid].get("readable"):
                rows.append(sample.row)
            if sample.notice:
                reports[did, iid] = sample.notice
        return rows, reports, stamps

    def refresh(self, service, *, continuous, excluded):
        if self.closed or not self.binding or self.task and not self.task.done() and not self.task.cancelling():
            return
        due = {}
        now = time.monotonic()
        if now < self.retry_after:
            return
        for did, device in self.devices.items():
            if (did in excluded or did in self.blocked or not device.get("online")
                    or device.get("addressable") is False):
                continue
            values = self.samples.setdefault(did, {})
            for iid, spec in device["spec"].items():
                if spec.get("readable") is not True:
                    continue
                sample = values.get(iid)
                interval = 20 if continuous and spec.get("notify") else 10
                if not sample or now - sample.received >= interval:
                    due.setdefault(did, []).append(iid)
        if due:
            self.task = asyncio.create_task(self._fill(service, due), name="miloco-display-reconcile")

    @observe("miloco.reconcile", upstream="miloco")
    async def _fill(self, service, plan):
        pending = _batches(self.devices, plan)
        scheduled = time.monotonic()
        scope, credential = self.binding
        devices = self.devices
        session = self.samples

        # 先给短请求八个槽。后续长属性列表降至四个，且同设备最多一路。
        secondary = asyncio.Semaphore(4)
        locks = {did: asyncio.Lock() for did in plan}

        async def worker(read):
            for did, iids, deferred in pending:
                async with locks[did], secondary if deferred else nullcontext():
                    # 大设备分段交付，避免上百个串行属性共用一次 HTTP 超时。
                    for offset in range(0, len(iids), 16):
                        if not await reconcile(read, did, iids[offset:offset + 16]):
                            break

        async def reconcile(read, did, iids):
            device = devices[did]
            values = session.get(did)
            if self.samples is not session or values is None or device != self.devices.get(did):
                return
            iids = [iid for iid in iids if iid not in values or values[iid].accepted < scheduled]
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
            if self.samples.get(did) is not values or device != self.devices.get(did):
                return
            self.accept(device, rows, started, time.monotonic())
            return True

        async def backfill(batch, deferred, *, sync):
            before = {did: session.get(did) for did in deferred}
            try:
                results = await batch(deferred, sync=sync)
            except MilocoError as exc:
                if str(exc) not in {"miloco_batch_unavailable", "miloco_unavailable"}:
                    raise
                # 不把服务短时不可用解释为已有属性或家庭失效。下一轮重新核对。
                return
            received = time.monotonic()
            for did, rows in results.items():
                if self.samples is session and self.samples.get(did) is before[did]:
                    self.accept(devices[did], rows, scheduled, received)

        try:
            async with service.display_reader(scope, credential) as read, asyncio.TaskGroup() as group:
                # 主要状态逐台交付。大设备留在网关，避免它的云端超时拖住其他家庭成员。
                if hasattr(read, "batch"):
                    parts = list(pending)
                    deferred = {did: iids for did, iids, later in parts if later}
                    if len(deferred) > 1 and sum(map(len, deferred.values())) >= 32:
                        for sync in (True, False):
                            part = {did: iids for did, iids in deferred.items() if (len(iids) < 32) == sync}
                            if part:
                                group.create_task(backfill(read.batch, part, sync=sync))
                        pending = iter(item for item in parts if not item[2])
                    else:
                        pending = iter(parts)
                for _ in range(min(8, len(plan))):
                    group.create_task(worker(read))
        except* (ValueError, OSError, httpx.HTTPError):
            if self.samples is session and self.binding == (scope, credential):
                self.samples = {}
                self.retry_after = time.monotonic() + 5
                self.signal()
