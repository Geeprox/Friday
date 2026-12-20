"""在 Miloco 当前家庭的状态容器上提供只读变更流。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import struct
import time
import weakref
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from pydantic_core import to_json

_packet = ContextVar("friday_local_event_packet", default=None)


def _scope(origin, uid, home_id):
    return hashlib.sha256(json.dumps([origin, uid, home_id], ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _data(frame):
    return "data: " + json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n\n"


class PropertyReports:
    """每个中枢代理仅注册一次；代理及每个 SSE 接收方都只留下弱引用。"""

    def __init__(self):
        self._listeners = weakref.WeakKeyDictionary()

    def listen(self, proxy, callback, on_reconnect):
        if not callable(getattr(proxy, "add_device_props_listener", None)):
            return None
        bucket = self._listeners.get(proxy)
        if bucket is None:
            readers, reconnects = weakref.WeakSet(), weakref.WeakSet()

            async def forward(message):
                for reader in tuple(readers):
                    reader(message)

            def reconnected():
                for notify in tuple(reconnects):
                    notify()

            proxy.add_device_props_listener(forward)
            if callable(getattr(proxy, "add_mips_connect_listener", None)):
                proxy.add_mips_connect_listener(reconnected)
            self._listeners[proxy] = readers, reconnects
        else:
            readers, reconnects = bucket
        readers.add(callback)
        reconnects.add(on_reconnect)

        def stop():
            readers.discard(callback)
            reconnects.discard(on_reconnect)

        return stop


def _routes(proxy, did):
    """读取固定版 SDK 当下的本地通道与已登记的属性订阅，不发起订阅或设备请求。"""
    result = {
        "hub_enabled": None,
        "local_control": None,
        "local_push": None,
        "local_cooldown": None,
        "subscription_state": "unknown",
        "subscription_source": None,
        "cloud_push_connected": None,
    }
    missing = object()
    try:
        client = proxy.miot_client
    except (AttributeError, RuntimeError):
        return result
    hub = getattr(client, "central_hub", missing)
    enabled = False if hub is None else getattr(hub, "enabled", None)
    if type(enabled) is bool:
        result["hub_enabled"] = enabled
        for name, method in (
            ("local_control", "can_control"),
            ("local_push", "can_push"),
            ("local_cooldown", "in_local_cooldown"),
        ):
            if not enabled:
                result[name] = False
                continue
            check = getattr(hub, method, None)
            if callable(check):
                value = check(did)
                result[name] = value if type(value) is bool else None
    # SDK 在 SUBACK 后记入此表，重建/退订时移除。意图集合与估算来源不能证明订阅成功。
    registered = getattr(client, "_props_sub_sources", None)
    if isinstance(registered, dict):
        channel = registered.get(did)
        if channel in ("local_central", "cloud"):
            result.update(subscription_state="registered", subscription_source=channel)
            if channel == "cloud":
                connected = getattr(client, "mips_connected", None)
                result["cloud_push_connected"] = connected if type(connected) is bool else None
        elif did not in registered:
            result["subscription_state"] = "none"
    return result


def _gateway(proxy, did):
    """固定版本由中枢路由表选择连接。保留套接字身份以区分同一客户端的快速重连。"""
    if not isinstance(did, str) or not did or any(c in did for c in ("+", "#", "\0")):
        return None
    try:
        hub = proxy.miot_client.central_hub
        if not hub or not hub.enabled or not hub.can_push(did):
            return None
        info = hub.local_device(did)
        client = hub._clients.get(info["group_id"]) if info else None
        sock = client._mqtt.socket() if client and client._mqtt else None
        if sock is not None and client.is_connected:
            return client, sock
    except (AttributeError, KeyError, RuntimeError):
        pass
    return None


def _event_rows(full):
    return [{"iid": f"event.{service.iid}.{event.iid}", "type": event.type_, "name": event.name,
             "description": event.description_trans or event.description, "service": service.name,
             "arguments": [{"iid": f"prop.{service.iid}.{prop.iid}", "format": prop.format,
                            "name": prop.name, "unit": prop.unit} for prop in event.arguments]}
            for service in full.services for event in service.events]


class LocalEventReports:
    """同一个本地主题由全部 Friday 读者共享，原有 SDK 读者继续持有各自的注册。"""

    def __init__(self):
        self.topics = {}
        self.dispatchers = {}
        self.borrowed = {}
        self.sessions = weakref.WeakSet()

    def observe_packets(self, mqtt):
        """SDK 回调经 call_soon_threadsafe 继承此消息的上下文。保留 paho 原处理器及其所有订阅。"""
        entry = self.dispatchers.get(mqtt)
        if entry is None:
            previous = mqtt.on_message
            if not callable(previous):
                return lambda: None

            def dispatch(client, userdata, message):
                if "/event/" not in message.topic:
                    return previous(client, userdata, message)
                borrowers = self.borrowed.get((mqtt, message.topic), ())
                token = _packet.set((mqtt.socket(), message.topic, message.dup, message.retain,
                                     time.time_ns() // 1_000_000))
                try:
                    return previous(client, userdata, message)
                finally:
                    try:
                        for notify in borrowers:
                            notify(message.payload)
                    finally:
                        _packet.reset(token)

            mqtt.on_message = dispatch
            self.dispatchers[mqtt] = entry = [dispatch, previous, 0]
        entry[2] += 1

        def stop():
            entry[2] -= 1
            if entry[2] == 0:
                self.dispatchers.pop(mqtt)
                if mqtt.on_message is entry[0]:
                    mqtt.on_message = entry[1]

        return stop

    @staticmethod
    def owns(key, owner):
        client, did, siid, eiid = key
        suffix = "#" if siid is None else f"{siid}.{eiid}"
        topic = f"{client._did}/appMsg/notify/iot/{did}/event/{suffix}"
        with client._broadcasts_lock:
            return getattr(client._broadcasts.get(topic), "handler_ctx", None) is owner

    def borrow(self, client, did, siid, eiid, reader):
        """两个主题均有读者时，旁听已到达 paho 的那一包，原注册与原回调均保持原有所有权。"""
        mqtt = client._mqtt
        if mqtt is None or not callable(mqtt.on_message):
            return None
        prefix = f"{client._did}/appMsg/notify/iot/{did}/event/"
        topic = prefix + f"{siid}.{eiid}"
        with client._broadcasts_lock:
            upstream = {k: client._broadcasts[k] for k in (topic, prefix + "#") if k in client._broadcasts}
        if not upstream:
            return None
        from miot.mips_local import _MipsMessage

        key = mqtt, topic
        loop = asyncio.get_running_loop()

        def registered():
            with client._broadcasts_lock:
                return any(client._broadcasts.get(k) is record for k, record in upstream.items())

        def decode(payload):
            if notify not in self.borrowed.get(key, ()) or not registered():
                return
            try:
                message = json.loads(_MipsMessage.unpack(payload).payload)
            except (ValueError, TypeError, IndexError, OverflowError, RecursionError, struct.error):
                return
            if isinstance(message, dict):
                message.setdefault("arguments", [])
                reader(message)

        def notify(payload):
            try:
                loop.call_soon_threadsafe(decode, payload)
            except RuntimeError:
                # paho 已取到回调而读者循环恰好关闭，原处理器仍按原有行为返回。
                pass

        self.borrowed[key] = (*self.borrowed.get(key, ()), notify)

        def stop():
            remaining = tuple(n for n in self.borrowed[key] if n is not notify)
            if remaining:
                self.borrowed[key] = remaining
            else:
                self.borrowed.pop(key)

        return stop, registered

    def listen(self, client, did, siid, eiid, reader):
        # 固定版 sub_event 遇到已有主题也返回 True，既不替换处理器也不确认 SUBACK。
        # 精确主题已被外部使用时，再尝试共享本设备的通配主题；绝不退订别人的处理器。
        for key in ((client, did, siid, eiid), (client, did, None, None)):
            entry = self.topics.get(key)
            if entry is None or not self.owns(key, entry[0]):
                owner, readers = object(), set()

                def forward(message, ctx, *, key=key, owner=owner, readers=readers):
                    if ctx is owner and self.owns(key, owner):
                        for receive in tuple(readers):
                            receive(message)

                if not client.sub_event(did, forward, key[2], key[3], handler_ctx=owner) or not self.owns(key, owner):
                    continue
                self.topics[key] = entry = owner, readers
            owner, readers = entry
            readers.add(reader)

            def stop():
                readers.discard(reader)
                if not readers and self.topics.get(key) is entry:
                    self.topics.pop(key)
                    if self.owns(key, owner):
                        client.unsub_event(*key[1:])

            return stop, lambda: self.owns(key, owner)
        return self.borrow(client, did, siid, eiid, reader)

    def status(self, scope, did, iid):
        delivery = "local_available"
        receipts = []
        for session in self.sessions:
            row = session.status.get((did, iid))
            if session.scope == scope and row and session.current(did):
                if row.get("owned") and row["owned"]():
                    delivery = "local_requested"
                    if row.get("last_report"):
                        receipts.append(row["last_report"])
                elif delivery == "local_available":
                    delivery = "local_unregistered"
        if receipts:
            return {"delivery": "local_report", "last_report": max(receipts, key=lambda r: r["received_at_ms"])}
        return {"delivery": delivery}


class LocalEventStream:
    """持有一代家庭连接的注册、规格和当前路由，网关或成员变化后整代撤回。"""

    def __init__(self, relay, proxy, scope, home, permitted, enqueue, device_allowed=None):
        self.relay, self.proxy, self.scope, self.home = relay, proxy, scope, home
        self.permitted, self.enqueue = permitted, enqueue
        self.device_allowed = device_allowed
        self.routes = self.roster()
        self.pending = set(self.routes)
        self.specs = {}
        self.status = {}
        self.stops = ExitStack()
        self.gateways = set()

    def route(self, did, device):
        if (device is None or device.home_id != self.home or not getattr(device, "urn", None)
                or self.device_allowed and not self.device_allowed(did)):
            return None
        gateway = _gateway(self.proxy, did)
        if gateway:
            return (*gateway, device.urn, device.model, device.room_id)
        return None

    def roster(self):
        return {did: route for did, device in self.proxy.cached_devices.items()
                if (route := self.route(did, device)) is not None}

    def current(self, did):
        return (self.permitted() and did in self.routes and
                self.route(did, self.proxy.cached_devices.get(did)) == self.routes[did])

    def listen(self, did, row):
        _, siid, eiid = row["iid"].split(".")
        siid, eiid = int(siid), int(eiid)
        expected = {arg["iid"] for arg in row["arguments"]}
        state = self.status[(did, row["iid"])] = {"owned": None}

        def receive(msg):
            if (not isinstance(msg, dict) or msg.get("did") != did or type(msg.get("siid")) is not int
                    or type(msg.get("eiid")) is not int or (msg["siid"], msg["eiid"]) != (siid, eiid)
                    or not isinstance(msg.get("arguments"), list) or not self.current(did)):
                return
            client, sock = self.routes[did][:2]
            packet = _packet.get()
            if packet and (packet[0] is not sock or packet[1] != f"{client._did}/appMsg/notify/iot/{did}/event/{siid}.{eiid}"
                           or packet[2] or packet[3]):
                return
            arguments = {}
            for arg in msg["arguments"]:
                if not isinstance(arg, dict) or type(arg.get("piid")) is not int or "value" not in arg:
                    return
                iid = f"prop.{siid}.{arg['piid']}"
                if iid not in expected or iid in arguments or ("siid" in arg and arg["siid"] != siid):
                    return
                arguments[iid] = arg["value"]
            try:
                json.dumps(arguments, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                return
            report = {"arguments": arguments, "received_at_ms": packet[4] if packet else time.time_ns() // 1_000_000,
                      "live_packet": packet is not None}
            state["last_report"] = report
            self.enqueue({"kind": "device_event", "did": did, "iid": row["iid"], "source": "local_central", **report})

        handle = self.relay.listen(self.routes[did][0], did, siid, eiid, receive)
        if handle:
            mqtt = self.routes[did][0]._mqtt
            if mqtt not in self.gateways:
                self.stops.callback(self.relay.observe_packets(mqtt))
                self.gateways.add(mqtt)
            self.stops.callback(handle[0])
            state["owned"] = handle[1]
        return bool(handle)

    async def start(self):
        self.relay.sessions.add(self)
        attempted = set()
        for did, (_, _, urn, model, room_id) in self.routes.items():
            if did not in self.pending or not self.current(did):
                continue
            if urn not in self.specs and urn not in attempted:
                attempted.add(urn)
                try:
                    full = await self.proxy.miot_client.spec_parser.parse_async(urn=urn)
                    if full and full.urn == urn:
                        self.specs[urn] = _event_rows(full)
                except Exception:
                    continue
            if urn not in self.specs or not self.current(did):
                continue
            events = []
            for row in self.specs[urn]:
                if not self.status.get((did, row["iid"]), {}).get("owned") and self.listen(did, row):
                    events.append(row)
            if events:
                self.enqueue({"kind": "event_catalog", "did": did, "model": model, "room_id": room_id,
                              "urn": urn, "events": events})
            if all(self.status[(did, row["iid"])]["owned"] for row in self.specs[urn]):
                self.pending.discard(did)

    def changed(self):
        return self.routes != self.roster() or any(
            state.get("owned") and not state["owned"]() for state in self.status.values()
        )

    def close(self):
        self.relay.sessions.discard(self)
        self.stops.close()
        self.status.clear()


@asynccontextmanager
async def _batch_slot(queue, slots):
    # 只有队首的批读参加槽位竞争。单设备读直接排在它后面，批读拿到槽就放行下一批。
    async with queue:
        await slots.acquire()
    try:
        yield
    finally:
        slots.release()


class PropertyReader:
    """已授权只读接口共用的网关调度器。保持 SDK 的写操作和动作路径原样。"""

    # 只用于可增量补齐的展示批次。严格读回、控制前校验和单设备查询沿用原路径。
    SYNC_LOCAL_AFTER = 2.2
    SYNC_DEADLINE = 4.0

    def __init__(self):
        self.local = asyncio.Semaphore(16)
        self.cloud = asyncio.Semaphore(4)
        self._local_queue = asyncio.Lock()
        self._cloud_queue = asyncio.Lock()
        self.stalls = {}

    @staticmethod
    def supported(proxy):
        client = getattr(proxy, "miot_client", None)
        return callable(getattr(getattr(client, "_http_client", None), "get_props_async", None))

    def gateway(self, client, did):
        hub = getattr(client, "central_hub", None)
        if not hub or not hub.enabled or not hub.can_control(did) or hub.in_local_cooldown(did):
            return None
        info = hub.local_device(did)
        gw = hub._clients.get(info["group_id"]) if info else None
        stalled = self.stalls.get(id(gw))
        if stalled and stalled[0] > time.monotonic() and len(stalled[1]) >= 4:
            return None
        return gw

    def observe(self, gateway, did, code):
        # 只在同一网关多台设备连续无应答时短暂回退。个别属性超时不能影响整屋或写操作。
        key = id(gateway)
        if code != -10006:
            self.stalls.pop(key, None)
            return
        now = time.monotonic()
        self.stalls = {k: v for k, v in self.stalls.items() if v[0] > now}
        self.stalls.setdefault(key, (now + 10, set()))[1].add(did)

    async def read(self, mgr, permitted, did, iids):
        if not self.supported(mgr.miot_proxy):
            return await mgr.miot_service.get_device_status(did, iids)
        return (await self.read_many(mgr, permitted, {did: iids}, single=True))[did]

    async def read_many(self, mgr, permitted, plan, *, sync=False, single=False):
        from miot.types import MIoTGetPropertyParam

        proxy, service = mgr.miot_proxy, mgr.miot_service
        client = proxy.miot_client

        def validate():
            if not permitted() or proxy.miot_client is not client:
                raise HTTPException(409, "miloco_scope_changed")

        # 长列表先进入队列，按剩余工作量分配空闲通道，避免最后串行等待大设备。
        queues = {}
        for did, iids in plan.items():
            queues[did] = []
            for iid in reversed(iids):
                kind, siid, piid = iid.split(".")
                if kind != "prop":
                    raise HTTPException(409, "miloco_device_spec_changed")
                queues[did].append(MIoTGetPropertyParam(did=did, siid=int(siid), piid=int(piid)))
        active = dict.fromkeys(plan, 0)
        completed, misses = {}, {}
        cloud_rows = {} if sync else completed

        def needs_local(key):
            return cloud_rows.get(key, {}).get("code") in (None, -704083036, -704220043)

        async def worker():
            while True:
                did = max((d for d in queues if active[d] < 4), key=lambda d: len(queues[d]), default=None)
                if did is None:
                    return
                param = queues[did].pop()
                if not queues[did]:
                    del queues[did]
                active[did] += 1
                try:
                    async with self.local if single else _batch_slot(self._local_queue, self.local):
                        validate()
                        key = did, param.siid, param.piid
                        if sync and not needs_local(key):
                            continue
                        gateway = self.gateway(client, did)
                        if gateway is None:
                            misses[key] = param, None
                            continue
                        # 由 MIPS 自己的计时器回收消息 ID，晚到回复不能污染下一次读取。
                        try:
                            reply = await gateway.get_prop_async(did, param.siid, param.piid, timeout_ms=900)
                        except Exception:
                            misses[key] = param, None
                            continue
                        validate()
                        code = reply.get("code") if isinstance(reply, dict) else None
                        self.observe(gateway, did, code)
                        if (type(code) is int and code in (0, 1) and reply.get("value") is not None
                                and self.gateway(client, did) is gateway):
                            completed[key] = {"code": 0, "value": reply["value"], "route": "local"}
                        else:
                            misses[key] = param, code if type(code) is int else None
                finally:
                    active[did] -= 1

        async def backfill(keys):
            async with self.cloud if single else _batch_slot(self._cloud_queue, self.cloud):
                validate()
                try:
                    rows = await client._http_client.get_props_async([misses[key][0] for key in keys])
                except Exception:
                    rows = []
                validate()
            # 同次已核验请求内合并回退。只接受精确三元组，重排、漏回、重复均不能串值。
            found = {}
            for row in rows or []:
                if (not isinstance(row, dict) or not isinstance(row.get("did"), str)
                        or type(row.get("siid")) is not int or type(row.get("piid")) is not int):
                    continue
                key = row["did"], row["siid"], row["piid"]
                if key in keys:
                    found[key] = row if key not in found else {}
            for key in keys:
                row = found.get(key, {})
                code = row.get("code")
                if type(code) is not int or (code == 0 and row.get("value") is None):
                    code = None
                cloud_rows[key] = {"code": code, "value": row.get("value") if code == 0 else None,
                                   "route": "cloud", "local_code": misses[key][1]}

        def cloud_batches(group):
            pending = list(misses)
            return [group.create_task(backfill(pending[start:start + 100]))
                    for start in range(0, len(pending), 100)]

        async def local_reads():
            async with asyncio.TaskGroup() as group:
                for _ in range(min(16, sum(map(len, queues.values())))):
                    group.create_task(worker())

        async def sync_read():
            for did, params in queues.items():
                for param in reversed(params):
                    misses[did, param.siid, param.piid] = param, None
            queues.clear()
            async with asyncio.TaskGroup() as group:
                batches = cloud_batches(group)
                if batches:
                    await asyncio.wait(batches, timeout=self.SYNC_LOCAL_AFTER)
                validate()
                # 只复核缺失、超时的属性。等待网关时仍可接收慢批次，纯云设备也有机会返回。
                for key, (param, _) in misses.items():
                    if needs_local(key):
                        queues.setdefault(param.did, []).append(param)
                await local_reads()
                if all(key in completed or key in cloud_rows for key in misses):
                    for task in batches:
                        task.cancel()

        try:
            if sync:
                # SDK 的默认云超时长于调用方等待。连同排队一并限时，只交付已核验的结果。
                try:
                    async with asyncio.timeout(self.SYNC_DEADLINE):
                        await sync_read()
                except TimeoutError:
                    logging.getLogger(__name__).warning("Friday 家庭展示补读超时，保留已确认的属性")
                validate()
                for key in misses:
                    # 迟到的云端旧值不覆盖后发网关的有效值，明确拒绝仍以云端为准。
                    cloud = cloud_rows.get(key)
                    if key not in completed or cloud and cloud["code"] != 0 and not needs_local(key):
                        completed[key] = cloud or {"code": None, "value": None, "route": "unknown"}
            else:
                await local_reads()
                async with asyncio.TaskGroup() as group:
                    cloud_batches(group)
        except ExceptionGroup as exc:
            error = exc
            while isinstance(error, ExceptionGroup):
                error = error.exceptions[0]
            raise error from None
        validate()
        output = {}
        for did, iids in plan.items():
            service._safe_lru_touch(did, iids)
            properties = []
            for iid in iids:
                _, siid, piid = iid.split(".")
                properties.append({"iid": iid, **completed[did, int(siid), int(piid)]})
            output[did] = {"properties": properties}
        return output


def mount(router, get_manager, verify_token):
    from miloco.config import get_settings
    from miloco.miot.filter import denied_camera_dids, is_home_allowed, physical_camera_did
    from miloco.state.types import MISSING

    reports, local_events = PropertyReports(), LocalEventReports()
    reader = PropertyReader()

    async def selected(request, home_id, scope, *, aligned=False):
        mgr = get_manager()
        generation, proxy = mgr.current_scope(), mgr.miot_proxy

        def permitted():
            return (mgr.miot_proxy is proxy and mgr.current_scope() == generation and (not aligned or mgr.scope_is_aligned())
                    and is_home_allowed(mgr.kv_repo, home_id))

        if not permitted():
            raise HTTPException(409, "miloco_scope_changed")
        user = await mgr.miot_service.get_miot_user_info()
        if scope != _scope(str(request.base_url).rstrip("/"), user.uid, home_id) or not permitted():
            raise HTTPException(409, "miloco_scope_changed")
        return mgr, permitted

    async def member(mgr, permitted, home_id, did):
        device = (await mgr.miot_proxy.get_devices()).get(did)
        if not permitted() or device is None or device.home_id != home_id:
            raise HTTPException(409, "miloco_scope_changed")
        return device

    def authenticated(request: Request):
        # 固定版上游允许无服务令牌运行；家庭变更流与 Friday 客户端要求同一份有效 Bearer。
        if not get_settings().server.token:
            raise HTTPException(401, "miloco_authorization_required")
        verify_token(request)

    auth = [Depends(authenticated)]

    def event_allowed(denied, did):
        # 原始设备事件只有 DID。多镜头相机整机上报时无法证明事件来自哪路镜头。
        return (did not in denied and physical_camera_did(did) not in denied and
                not any(physical_camera_did(item) == did for item in denied))

    @router.get("/friday/changes", dependencies=auth)
    async def changes(request: Request, home_id: str, scope: str, event_session: str | None = None):
        mgr, permitted = await selected(request, home_id, scope, aligned=True)
        return StreamingResponse(
            _stream(mgr, scope, home_id, permitted, lambda: authenticated(request), MISSING,
                    reports=reports, local_events=local_events, event_session=event_session,
                    device_allowed=lambda did: event_allowed(denied_camera_dids(mgr.kv_repo), did)),
            media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Friday-Property-Reads": "1"},
        )

    def capabilities(mgr, permitted, home_id, scope, rooms):
        data = {"scope": scope, "query_ids": True, "property_reads": 1, "catalog_revision": 1}
        if rooms:
            # 同一次同步遍历共用停用清单，结束前复核。不跨请求或事件保留。
            denied = set(denied_camera_dids(mgr.kv_repo))
            # 官方列表只公开房间名。基于当前同一家庭的代理缓存补充事件所用的稳定标识。
            data["rooms"] = {
                did: {"model": device.model, "room_id": device.room_id}
                for did, device in mgr.miot_proxy.cached_devices.items()
                if device.home_id == home_id and event_allowed(denied, did)
                and isinstance(getattr(device, "room_id", None), str) and device.room_id
                and isinstance(getattr(device, "model", None), str)
            }
            if denied != denied_camera_dids(mgr.kv_repo):
                raise HTTPException(409, "miloco_scope_changed")
        if not permitted():
            raise HTTPException(409, "miloco_scope_changed")
        return data

    @router.get("/friday/device/features", dependencies=auth)
    async def features(request: Request, home_id: str, scope: str, rooms: bool = False):
        mgr, permitted = await selected(request, home_id, scope)
        return {"code": 0, "data": capabilities(mgr, permitted, home_id, scope, rooms)}

    @router.get("/friday/device/scene-directory", dependencies=auth)
    async def scene_directory(request: Request, home_id: str, scope: str):
        """仅读取已启用的唯一家庭的一键场景。授权和执行仍独立查验。"""
        from miloco.miot.filter import allowed_home_ids

        mgr, permitted = await selected(request, home_id, scope, aligned=True)

        def check():
            if not permitted() or allowed_home_ids(mgr.kv_repo) != {home_id}:
                raise HTTPException(409, "miloco_scope_changed")

        check()
        home = await mgr.miot_service.get_home_info(refresh=False)
        user = await mgr.miot_service.get_miot_user_info()
        authenticated(request)
        check()
        if scope != _scope(str(request.base_url).rstrip("/"), user.uid, home_id):
            raise HTTPException(409, "miloco_scope_changed")
        rows = json.loads(to_json(home.get("scenes"))) if isinstance(home, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HTTPException(502, "miloco_invalid_response")
        scenes = [{"scene_id": row.get("scene_id"), "scene_name": row.get("scene_name")} for row in rows]
        return JSONResponse({"code": 0, "data": {"scope": scope, "home_id": home_id, "scenes": scenes}},
                            headers={"Cache-Control": "no-store"})

    @router.get("/friday/device/catalog", dependencies=auth)
    async def catalog(request: Request, home_id: str, scope: str, rooms: bool = False):
        """只返回当前授权目录的内容指纹。使用与官方只读接口相同的过滤和序列化。"""
        mgr, permitted = await selected(request, home_id, scope)
        home = await mgr.miot_service.get_home_info(refresh=False)
        roster = await mgr.miot_service.get_miot_device_list()
        features = capabilities(mgr, permitted, home_id, scope, rooms)
        revision = hashlib.sha256(to_json([home, roster, features])).hexdigest()
        authenticated(request)
        return JSONResponse({"code": 0, "data": {"scope": scope, "revision": revision}},
                            headers={"Cache-Control": "no-store"})

    @router.get("/friday/device/routes", dependencies=auth)
    async def routes(request: Request, home_id: str, scope: str, did: str):
        mgr, permitted = await selected(request, home_id, scope)
        await member(mgr, permitted, home_id, did)
        return {"code": 0, "data": {"scope":scope,"did":did,**_routes(mgr.miot_proxy,did)}}

    @router.get("/friday/device/status", dependencies=auth)
    async def status(request: Request, home_id: str, scope: str, did: str, iid: str):
        mgr, permitted = await selected(request, home_id, scope)
        await member(mgr, permitted, home_id, did)
        iids = iid.split(",")
        if hasattr(mgr.miot_proxy, "get_readable_prop_iids"):
            readable = await mgr.miot_proxy.get_readable_prop_iids(did)
            if len(set(iids)) != len(iids) or not set(iids).issubset(readable):
                raise HTTPException(409, "miloco_device_spec_changed")
            data = await reader.read(mgr, permitted, did, iids)
        else:
            data = await mgr.miot_service.get_device_status(did, iids)
        verify_token(request)
        await member(mgr, permitted, home_id, did)
        return {"code": 0, "data": data}

    @router.post("/friday/device/status-batch", dependencies=auth)
    async def batch_status(request: Request, home_id: str, scope: str, body: dict[str, list[str]], sync: bool = False):
        """只接受本次已核验的家庭、设备和可读属性。"""
        mgr, permitted = await selected(request, home_id, scope)

        async def members():
            devices = await mgr.miot_proxy.get_devices()
            if not permitted() or any(did not in devices or devices[did].home_id != home_id for did in body):
                raise HTTPException(409, "miloco_scope_changed")
            return {did: getattr(devices[did], "urn", None) for did in body}

        initial = await members()
        slots = asyncio.Semaphore(8)

        async def read(did, iids):
            async with slots:
                if not permitted():
                    raise HTTPException(409, "miloco_scope_changed")
                readable = await mgr.miot_proxy.get_readable_prop_iids(did)
                if not iids or len(set(iids)) != len(iids) or not set(iids).issubset(readable):
                    raise HTTPException(409, "miloco_device_spec_changed")
                if not reader.supported(mgr.miot_proxy):
                    return await mgr.miot_service.get_device_status(did, iids)

        if reader.supported(mgr.miot_proxy):
            await asyncio.gather(*(read(did, iids) for did, iids in body.items()))
            combined = await reader.read_many(mgr, permitted, body, sync=sync)
            replies = [combined[did] for did in body]
        else:
            replies = await asyncio.gather(*(read(did, iids) for did, iids in body.items()), return_exceptions=True)
        verify_token(request)
        await selected(request, home_id, scope)
        if initial != await members():
            raise HTTPException(409, "miloco_scope_changed")
        rows = {}
        for did, reply in zip(body, replies):
            if isinstance(reply, HTTPException):
                raise reply
            if isinstance(reply, BaseException) and not isinstance(reply, Exception):
                raise reply
            # 单台离线只使该设备的属性未知，不替其它设备丢弃真实读回。
            rows[did] = {"properties": []} if isinstance(reply, Exception) else reply
        return JSONResponse({"code": 0, "data": {"scope": scope, "devices": rows}})

    @router.post("/friday/device/control", dependencies=auth)
    async def control(request: Request, home_id: str, scope: str, did: str, body: dict):
        from miloco.miot.schema import DeviceControlRequest

        mgr, permitted = await selected(request, home_id, scope)
        await member(mgr, permitted, home_id, did)
        try:
            command = DeviceControlRequest.model_validate(body)
        except ValidationError:
            raise HTTPException(422, "miloco_invalid_command") from None
        data = await mgr.miot_service.control_device(did, command)
        # 在途派发后家庭如已变动，接收端只记结果未知，不复发。
        await member(mgr, permitted, home_id, did)
        return {"code": 0, "data": data}

    @router.get("/friday/device/events", dependencies=auth)
    async def event_specs(request: Request, home_id: str, scope: str, did: str):
        mgr, permitted = await selected(request, home_id, scope, aligned=True)
        device = await member(mgr, permitted, home_id, did)
        full = await mgr.miot_proxy.miot_client.spec_parser.parse_async(urn=device.urn)
        current = await member(mgr, permitted, home_id, did)
        if current.urn != device.urn:
            raise HTTPException(409, "miloco_scope_changed")
        if full is None or full.urn != device.urn:
            raise HTTPException(503, "miloco_spec_unavailable")
        rows = _event_rows(full)
        allowed = event_allowed(denied_camera_dids(mgr.kv_repo), did)
        available = allowed and _gateway(mgr.miot_proxy, did) is not None
        if available:
            for row in rows:
                row.update(local_events.status(scope, did, row["iid"]))
        delivery = "local_available" if available else "unavailable"
        return {"code": 0, "data": {"scope": scope, "did": did, "events": rows,
                                    "delivery": delivery if allowed else "scope_disabled"}}


async def _stream(mgr, scope, home_id, permitted, verify, missing, *, heartbeat=15, reports=None,
                  local_events=None, event_session=None, device_allowed=None):
    stream_id = str(uuid4())
    # 回调不能阻塞 Miloco 自己的状态消费。慢客户端超出在途窗口时明确报告缺口并重新对齐。
    queue = asyncio.Queue(maxsize=1024)
    overflow = False
    active = True

    def enqueue(change):
        nonlocal overflow
        if not active or overflow:
            return
        try:
            queue.put_nowait(change)
        except asyncio.QueueFull:
            overflow = True

    def pushed(message):
        if not permitted() or not isinstance(message.did, str) or type(message.timestamp_ms) is not int:
            return
        for prop in message.changes:
            if type(prop.siid) is int and type(prop.piid) is int:
                enqueue({"did": message.did, "iid": f"prop.{prop.siid}.{prop.piid}", "value": prop.value,
                         "received_at_ms": message.timestamp_ms, "source": "iot_push", "report_kind": "report"})

    reset = object()

    def reconnected():
        enqueue(reset)

    def cloud_connection():
        status = getattr(mgr.miot_proxy, "get_mips_status", None)
        return status().get("connected") if callable(status) else None

    def allowed_local():
        try:
            verify()
        except Exception:
            return False
        return permitted()

    seq = 0
    acquire = None

    def event(kind, **fields):
        nonlocal seq
        seq += 1
        return _data({"kind": kind, "scope": scope, "stream_id": stream_id, "seq": seq, **fields})

    with ExitStack() as subscriptions:
        try:
            remove = reports.listen(mgr.miot_proxy, pushed, reconnected) if reports is not None else None
            if remove is not None:
                subscriptions.callback(remove)
            subscriptions.callback(mgr.state_store.subscribe("iot/device/*/prop/*", enqueue))
            subscriptions.callback(mgr.state_store.subscribe("iot/device/*/status/online", enqueue))
            if not permitted():
                yield event("gap", reason="scope_changed")
                return
            cloud = cloud_connection()
            local = (LocalEventStream(local_events, mgr.miot_proxy, scope, home_id, allowed_local, enqueue, device_allowed)
                     if local_events else None)
            if local:
                subscriptions.callback(local.close)
                if local.routes:
                    acquire = asyncio.create_task(local.start())
            next_check = time.monotonic() + heartbeat
            yield event("open", delivery="state_changes", cloud_connected=cloud,
                        raw_events="local_central" if local and local.routes else "unavailable",
                        event_session=event_session,
                        property_reports="miot_proxy" if remove is not None else "unavailable")
            while True:
                try:
                    change = await asyncio.wait_for(queue.get(), timeout=heartbeat)
                except asyncio.TimeoutError:
                    change = None
                try:
                    verify()
                except Exception:
                    yield event("gap", reason="authorization_changed")
                    return
                if not permitted() or overflow:
                    yield event("gap", reason="slow_consumer" if overflow else "scope_changed")
                    return
                current = cloud_connection()
                if change is reset or cloud is True and current is False:
                    yield event("gap", reason="cloud_reconnected" if change is reset else "cloud_disconnected")
                    return
                cloud = current
                if local and (change is None or time.monotonic() >= next_check):
                    if local.changed():
                        yield event("gap", reason="local_routes_changed")
                        return
                    if local.pending and acquire.done():
                        await acquire
                        acquire = asyncio.create_task(local.start())
                    next_check = time.monotonic() + heartbeat
                if change is None:
                    yield ": heartbeat\n\n"
                    continue
                if isinstance(change, dict):
                    did = change["did"]
                else:
                    path = change.path.split("/")
                    if len(path) != 5 or path[:2] != ["iot", "device"]:
                        continue
                    _, _, did, branch, key = path
                    # 属性推送只有一个来源：接入代理后保留其每次上报，跳过同次写树产生的副本。
                    if remove is not None and branch == "prop" and change.source == "iot_push":
                        continue
                # 中枢原有缓存随成员变化；每帧读它能验证此刻归属，且不会因心跳或上报刷新云端。
                devices = mgr.miot_proxy.cached_devices
                # 成员可在同一代内搬家；起订时的一份名单不能代替发出这一帧前的归属判断。
                if not permitted():
                    yield event("gap", reason="scope_changed")
                    return
                if did not in devices or devices[did].home_id != home_id:
                    continue
                if isinstance(change, dict):
                    kind = change.pop("kind", "property")
                    if kind in ("device_event", "event_catalog") and not local.current(did):
                        yield event("gap", reason="local_routes_changed")
                        return
                    yield event(kind, **change)
                    continue
                if change.new is missing:
                    yield event("gap", reason="device_state_removed")
                    return
                fields = {"did": did, "source": change.source, "received_at_ms": change.at}
                if branch == "prop" and change.source in {"iot_push", "iot_align", "iot_reconcile"}:
                    yield event("property", iid="prop." + key, value=change.new, **fields)
                elif branch == "status" and key == "online" and type(change.new) is bool:
                    yield event("availability", online=change.new, **fields)
        finally:
            active = False
            if acquire is not None:
                acquire.cancel()
                await asyncio.gather(acquire, return_exceptions=True)
