"""通过 Miloco 的正式设备接口读取当前家庭及 MIoT 能力。"""
from __future__ import annotations

import asyncio
import math
import re
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from urllib.parse import quote

import httpx
from pydantic_core import to_json

from .miloco_protocol import MilocoError, device_control_revision, index_rows, miloco_digest, service_token, valid_miot_value
from .miloco_scope import active_home
from .settings import SettingsService
from .runtime_log import observe, slow_stage, stage_span

IID = re.compile(r"(prop|action)\.([1-9]\d*)\.([1-9]\d*)", re.ASCII)
FIELDS = ("description", "format", "readable", "writeable", "notify", "type_name", "service_type_name",
          "service_description", "prop_description", "unit", "value_list", "value_range", "in_params")


def _catalog_identity(origin, user, registered, empty_home=None):
    home_id = empty_home
    for row in registered.values():
        value = row.get("home_id")
        if not isinstance(value, str) or not value or (home_id is not None and home_id != value):
            raise MilocoError("miloco_scope_changed")
        home_id = value
    uid = user.get("uid") if isinstance(user, dict) else None
    if not isinstance(uid, str) or not uid:
        raise MilocoError("miloco_authorization_required")
    return (miloco_digest([origin, uid, home_id]) if home_id else None), home_id


def _path_addressable(value):
    return (isinstance(value, str) and bool(value) and value not in {".", ".."}
            and not any(ord(c) < 32 or ord(c) == 127 or c in "/\\?#%" for c in value))


def _iid(value):
    match = IID.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise MilocoError("miloco_invalid_iid")
    return match[1]


def _check_value(spec, value):
    if not valid_miot_value(spec.get("format"), value):
        raise MilocoError("miloco_invalid_value")
    if "value_list" in spec:
        allowed = spec["value_list"]
        if not isinstance(allowed, list) or not any(
            isinstance(choice, dict) and type(choice.get("value")) is type(value) and choice["value"] == value
            for choice in allowed
        ):
            raise MilocoError("miloco_invalid_value")
    if "value_range" in spec:
        limits = spec["value_range"]
        if (not isinstance(limits, list) or len(limits) != 3 or type(value) not in (int, float)
                or any(type(n) not in (int, float) for n in limits)):
            raise MilocoError("miloco_invalid_value")
        if any(type(n) is float and not math.isfinite(n) for n in limits):
            raise MilocoError("miloco_invalid_value")
        # 整数规格直接做精确整数运算。小数步长仍按协议的十进制表示核验。
        if type(value) is int and all(type(n) is int for n in limits):
            actual, (low, high, step) = value, limits
        else:
            actual, low, high, step = (Fraction(str(n)) for n in (value, *limits))
        if not low <= actual <= high or step <= 0 or (actual - low) % step:
            raise MilocoError("miloco_invalid_value")


def _capabilities(raw, identity):
    if not isinstance(raw, dict):
        raise MilocoError("miloco_invalid_response")
    result = {}
    for iid, entry in raw.items():
        _iid(iid)
        if not isinstance(entry, dict):
            raise MilocoError("miloco_invalid_response")
        spec = {key: entry[key] for key in FIELDS if key in entry}
        signature = {key: spec[key] for key in ("type_name", "service_type_name", "format", "readable",
                     "writeable", "notify", "unit", "value_range", "value_list", "in_params") if key in spec}
        spec["revision"] = miloco_digest([identity, iid, signature])
        result[iid] = spec
    return result


@dataclass(frozen=True)
class _DisplayFallback:
    retry_at: float
    timeout_recovered: bool


# 首次网关超时仍在两分钟后复核。同一属性复核仍超时且云端两次有效，错开两次空闲目录复核。
FIRST_RECHECK = 120
REPEATED_RECHECK = 1200


def _valid_route_value(row, spec):
    if type(row.get("code")) is not int or row["code"] != 0:
        return False
    try:
        _check_value(spec, row.get("value"))
    except MilocoError:
        return False
    return True


class MilocoDevices:
    """同一服务实例管理一次家庭目录及其属性读回，构造时不连接设备。"""

    def __init__(self, settings: SettingsService):
        self.settings = settings
        self.stream_generation = 0
        self._clear_catalog()
        self._catalog_lock = asyncio.Lock()
        self._local_http_context = None

    @asynccontextmanager
    async def _client(self, *, expected_origin=None):
        origin = self.settings.miloco_origin
        if not origin:
            raise MilocoError("miloco_not_configured")
        if expected_origin is not None and expected_origin != origin:
            raise MilocoError("miloco_scope_changed")
        with slow_stage('miloco.client'):
            token = service_token(self.settings.miloco_config_path)
            # HTTPX 访问本机明文端点也会重载证书库。只复用这部分初始化，令牌和会话逐次隔离。
            verify = True
            if origin.startswith("http://") and self.settings.transport is None:
                if self._local_http_context is None:
                    self._local_http_context = httpx.create_ssl_context(trust_env=False)
                verify = self._local_http_context
            client = httpx.AsyncClient(base_url=origin, transport=self.settings.transport, timeout=15,
                                       follow_redirects=False, trust_env=False, verify=verify,
                                       headers={"Authorization": "Bearer " + token})
        async with client:
            yield client

    @staticmethod
    async def _request(client, method, path, *, fingerprints=None, **options):
        batch_read = path == "friday/device/status-batch"
        unknown = "miloco_write_outcome_unknown" if method == "POST" and not batch_read else "miloco_unavailable"
        try:
            response = await client.request(method, "/api/miot/" + path, **options)
            if response.status_code in (401, 403):
                raise MilocoError("miloco_authorization_required")
            if batch_read and response.status_code in (404, 405, 501):
                raise MilocoError("miloco_batch_unavailable")
            if (batch_read or path == "friday/device/scene-directory") and response.status_code == 409:
                raise MilocoError("miloco_scope_changed")
            if response.status_code in (404,501) and path == "friday/device/routes":
                raise MilocoError("miloco_route_bridge_required")
            if response.status_code == 404 and path == "friday/device/events":
                raise MilocoError("miloco_event_bridge_required")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0:
                raise MilocoError(unknown)
            if fingerprints is not None:
                fingerprints[path] = sha256(response.content).digest()
            return payload["data"]
        except MilocoError:
            raise
        except (httpx.HTTPError, TypeError, KeyError, ValueError, TimeoutError):
            raise MilocoError(unknown) from None

    async def binding_state(self):
        """只读官方绑定状态。单独的 is_bound=false 也可能来自网络超时。"""
        async with self._client() as client:
            state = await self._request(client, "GET", "status", timeout=4)
        if isinstance(state, dict):
            if state.get("auth_state") == "degraded":
                return "renewal_rejected" if state.get("is_bound") is True else "login_required"
            if state.get("auth_state") == "ok" and state.get("is_bound") is True:
                return "bound"
        return "unknown"

    def _clear_catalog(self):
        self.property_channel = None
        self.invalidate_stream()
        self._origin = self._scope = None
        self._devices = {}
        self._display_fallbacks = {}
        self._display_local = set()
        self._catalog_view = self._catalog_grants = None
        self._catalog_revision = self._catalog_credential = self._catalog_check = None

    async def catalog(self):
        # 外部调用者可以自由排序、修改目录。授权检查只访问服务内部的独立规格。
        return deepcopy(await self.snapshot_catalog())

    async def display_catalog(self):
        return await self.snapshot_catalog(passive=True)

    async def display_scenes(self, client, origin):
        """只为展示尝试受管组件。目录切换或凭据变化时不能交付旧结果。"""
        view = self._catalog_view
        credential = sha256(client.headers["Authorization"].encode()).digest()
        if (not view or self.property_channel != (origin, view["scope"])
                or credential != self._catalog_credential):
            return None
        params = {"scope": view["scope"], "home_id": view["home_id"]}
        try:
            reply = await self._request(client, "GET", "friday/device/scene-directory", params=params, timeout=1)
        except MilocoError as exc:
            if str(exc) == "miloco_unavailable":
                return None
            raise
        if (self._scope != view["scope"] or self._catalog_credential != credential
                or self._origin != origin or self.settings.miloco_origin != origin
                or client.headers["Authorization"] != "Bearer " + service_token(self.settings.miloco_config_path)
                or not isinstance(reply, dict) or any(reply.get(k) != v for k, v in params.items())):
            raise MilocoError("miloco_scope_changed")
        return reply

    async def _unchanged(self, client):
        params, digest = self._catalog_check
        with slow_stage('miloco.proof'):
            try:
                proof = await self._request(client, "GET", "friday/device/catalog", params=params, timeout=1)
            except MilocoError as exc:
                if str(exc) == "miloco_authorization_required":
                    raise
                proof = None
        if (self._origin != self.settings.miloco_origin or
                client.headers["Authorization"] != "Bearer " + service_token(self.settings.miloco_config_path)):
            raise MilocoError("miloco_scope_changed")
        return isinstance(proof, dict) and proof.get("scope") == self._scope and proof.get("revision") == digest

    @observe('miloco.catalog', upstream='miloco')
    async def snapshot_catalog(self, *, passive=False):
        """仅被动展示允许用当前授权目录指纹复核，未命中时重新读取官方目录。"""
        async with self._catalog_lock:
            origin = self.settings.miloco_origin
            try:
                fingerprints = {}
                async with self._client() as client:
                    credential = sha256(client.headers["Authorization"].encode()).digest()
                    if (passive and self._catalog_check and self._origin == origin
                            and credential == self._catalog_credential and await self._unchanged(client)):
                        return self._view_with_grants(self._catalog_view)
                    with slow_stage('miloco.directory'):
                        home, roster, user = await asyncio.gather(*(
                            self._request(client, "GET", route, fingerprints=fingerprints)
                            for route in ("home", "device_list", "user_info")
                        ))
                        empty_home = None
                        if roster == []:
                            empty_home = active_home(await self._request(client, "GET", "scope/homes"), allow_empty=True)
                if self.settings.miloco_origin != origin:
                    raise MilocoError("miloco_scope_changed")
                devices = index_rows(home["devices"], "did")
                registered = index_rows(roster, "did")
                if devices.keys() != registered.keys():
                    raise MilocoError("miloco_scope_changed")
                scope, home_id = _catalog_identity(origin, user, registered, empty_home)
                query_addressable = False
                needs_bridge = any(not _path_addressable(did) for did in devices)
                missing_rooms = any("room_id" not in row for row in registered.values())
                rooms = {}
                supports_revision = False
                if needs_bridge or missing_rooms:
                    channel = None
                    params = {"scope": scope, "home_id": home_id}
                    if missing_rooms:
                        params["rooms"] = "true"
                    async with self._client(expected_origin=origin) as client:
                        if sha256(client.headers["Authorization"].encode()).digest() != credential:
                            raise MilocoError("miloco_scope_changed")
                        with slow_stage('miloco.features'):
                            try:
                                features = await self._request(client, "GET", "friday/device/features",
                                                               params=params, fingerprints=fingerprints)
                            except MilocoError as exc:
                                if str(exc) == "miloco_authorization_required":
                                    raise
                                features = {}
                    if self.settings.miloco_origin != origin:
                        raise MilocoError("miloco_scope_changed")
                    if isinstance(features, dict) and features.get("scope") == scope:
                        query_addressable = features.get("query_ids") is True
                        supports_revision = features.get("catalog_revision") == 1
                        if features.get("property_reads") == 1:
                            channel = (origin, scope)
                        if missing_rooms and isinstance(features.get("rooms"), dict):
                            rooms = features["rooms"]
                    self.property_channel = channel
                # 每次核对桥接能力。响应指纹包含本轮特性接口，卸载、失联或路由变化都会失效。
                revision = (origin, credential, fingerprints, empty_home, query_addressable)
                if revision == self._catalog_revision and self._catalog_view is not None:
                    return self._view_with_grants(self._catalog_view)
                check = (params, sha256(to_json([home, roster, features])).hexdigest()) if supports_revision else None
                result = {}
                for did, row in devices.items():
                    detail = registered[did]
                    if detail.get("model") != row.get("model") or detail.get("home_name") != row.get("home"):
                        raise MilocoError("miloco_scope_changed")
                    if not isinstance(row.get("name"), str):
                        raise MilocoError("miloco_invalid_response")
                    # 不按名称推断归属，也不覆盖上游明确返回的空房间。
                    room_id = detail.get("room_id")
                    if "room_id" not in detail and did in rooms:
                        mapping = rooms[did]
                        if (not isinstance(mapping, dict) or mapping.get("model") != row.get("model")
                                or not isinstance(mapping.get("room_id"), str) or not mapping["room_id"]):
                            raise MilocoError("miloco_scope_changed")
                        room_id = mapping["room_id"]
                    addressing = "path" if _path_addressable(did) else "query" if query_addressable else None
                    result[did] = {
                        "addressable": addressing is not None, "addressing": addressing,
                        "did": did, "name": row["name"], "model": row.get("model"), "room": row.get("room"),
                        "home_id": home_id, "room_id": room_id, "category": row.get("category"),
                        "online": row.get("online") if type(row.get("online")) is bool else None,
                        "sub_devices": row.get("sub_devices"),
                        "spec": _capabilities(row["spec"], [scope, did, row.get("model")]),
                    }
                scenes = [{"scene_id": key, "scene_name": row.get("scene_name")}
                          for key, row in index_rows(home.get("scenes", []), "scene_id").items()]
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                self._clear_catalog()
                if isinstance(exc, MilocoError):
                    raise
                raise MilocoError("miloco_invalid_response") from None
            # 目录指纹包含场景和厂商元数据。只继承未变设备的路径，旧请求只能写入原集合。
            stable = set()
            if (self.property_channel == (origin, scope) and self._catalog_credential == credential
                    and self._scope == scope and self._origin == origin):
                stable = {did for did, device in result.items()
                          if device["online"] is True and device["addressable"] and device == self._devices.get(did)}
            self._display_local = {key for key in self._display_local if key[0] in stable}
            self._display_fallbacks = {k: v for k, v in self._display_fallbacks.items() if k[0] in stable}
            self._devices, self._scope, self._origin = result, scope, origin
            self._catalog_credential = credential
            self._catalog_revision = revision
            self._catalog_check = check
            self._catalog_grants = None
            self._catalog_view = {"home_id": home_id, "home_name": home.get("home_name"), "scope": scope,
                                  "devices": [], "scenes": scenes}
            return self._view_with_grants(self._catalog_view)

    def _view_with_grants(self, view):
        with slow_stage('miloco.grants'):
            granted = self.authorized_operations()
            if granted != self._catalog_grants:
                devices = deepcopy(list(self._devices.values()))
                for device in devices:
                    for iid, spec in device["spec"].items():
                        spec["authorized"] = (device["did"], iid) in granted
                self._catalog_view = {**view, "devices": devices}
                self._catalog_grants = granted
        return self._catalog_view

    def authorized_operations(self) -> set[tuple[str, str]]:
        """仅返回最后一次核对的家庭、设备及规格版本仍然吻合的住户授权。"""
        return set(self.grant_state()[1])

    def grant_state(self, *, include_paused=False):
        from .miloco_device_access import MilocoAccess

        if not self._scope or self._origin != self.settings.miloco_origin:
            return 0, {}
        epoch, grants = MilocoAccess(self.settings.path.parent).state(self._scope,include_paused=include_paused)
        return epoch, {(did, iid): revision for (did, iid), revision in grants.items()
                       if (spec := self._devices.get(did, {}).get("spec", {}).get(iid, {})).get("writeable") is True
                       and spec["revision"] == revision}

    def household_policy(self):
        from .miloco_device_access import MilocoAccess

        if not self._scope or self._origin != self.settings.miloco_origin:
            return None
        epoch, _, paused, grants = MilocoAccess(self.settings.path.parent).permissions(
            self._scope, include_paused=True, include_domains=True)
        counts = {"devices": 0, "scenes": 0, "native_requests": 0}
        for (storage, did, iid), revision in grants.items():
            if storage == self._scope:
                spec = self._devices.get(did, {}).get("spec", {}).get(iid, {})
                if spec.get("writeable") and spec.get("revision") == revision:
                    counts["devices"] += 1
            elif storage.startswith("scene:"):
                counts["scenes"] += 1
            else:
                counts["native_requests"] += 1
        return {"epoch": epoch, "paused": paused, "counts": counts,
                "revision": miloco_digest(["household-control", self._scope, epoch])}

    def set_paused(self, scope, paused, *, expected_epoch=None):
        from .miloco_device_access import MilocoAccess

        if not scope or scope != self._scope or self._origin != self.settings.miloco_origin:
            raise MilocoError("miloco_scope_changed")
        MilocoAccess(self.settings.path.parent).set_paused(scope,paused,expected_epoch=expected_epoch)

    async def _device(self, did, home_id):
        if self._origin is None or self._origin != self.settings.miloco_origin:
            await self.catalog()
        item = self._devices.get(did)
        if not item or home_id is not None and item["home_id"] != home_id:
            raise MilocoError("miloco_scope_changed")
        return item

    def invalidate_stream(self):
        # 同一家庭在心跳前恢复时，旧连接也必须重新握手。
        self.stream_generation += 1

    @observe("miloco.directory.refresh", upstream="miloco")
    async def refresh_directory(self, scope):
        """主动更新 Miloco 的云端目录。普通 device_list 可能只会返回进程内缓存。"""
        origin, credential, generation = self._origin, self._catalog_credential, self.stream_generation

        def check_binding():
            if (not scope or self._scope != scope or self.settings.miloco_origin != origin
                    or self.stream_generation != generation or not credential
                    or self._catalog_credential != credential
                    or sha256(("Bearer " + service_token(self.settings.miloco_config_path)).encode()).digest() != credential):
                raise MilocoError("miloco_scope_changed")

        async def directory(client):
            user = await self._request(client, "GET", "user_info")
            rows = index_rows(await self._request(client, "GET", "device_list"), "did")
            if _catalog_identity(origin, user, rows)[0] != scope:
                raise MilocoError("miloco_scope_changed")
            check_binding()
            return rows

        check_binding()
        async with asyncio.timeout(12), self._client(expected_origin=origin) as client:
            state = await self._request(client, "GET", "status")
            if (not isinstance(state, dict) or state.get("is_bound") is not True
                    or state.get("auth_state") != "ok"):
                raise MilocoError("miloco_authorization_required")
            await directory(client)
            if await self._request(client, "GET", "refresh_miot_devices") is not True:
                raise MilocoError("miloco_unavailable")
            check_binding()
            rows = await directory(client)
            if any(type(row.get("online")) is not bool for row in rows.values()):
                raise MilocoError("miloco_invalid_response")
            return {did: row["online"] for did, row in rows.items()}

    def changes(self):
        """订阅已选家庭的 Miloco 状态变更；关闭迭代器即关闭连接。"""
        from .miloco_device_changes import changes

        return changes(self)

    def confirmation_current(self, target, credential):
        """动作回读只接受发送时的账号、家庭、设备规格和房间。"""
        device = self._devices.get(target.did)
        return (self._scope == target.scope and self._origin == self.settings.miloco_origin
                and device is not None and device["home_id"] == target.home_id
                and device_control_revision(device) == target.device_spec
                and credential == self._catalog_credential
                and credential == sha256(("Bearer " + service_token(self.settings.miloco_config_path)).encode()).digest())

    async def read(self, did, iids, *, home_id=None):
        device = await self._device(did, home_id)
        async with self._client(expected_origin=self._origin) as client:
            return await self._read(client, device, iids)

    @property
    def display_credential(self):
        return self._catalog_credential

    @asynccontextmanager
    async def display_reader(self, scope, credential):
        """逐设备独立交付，连接池、账号和家庭绑定只在本轮有效。"""
        origin = self._origin
        async with self._client(expected_origin=origin) as client:
            def validate():
                if (not scope or scope != self._scope or origin != self.settings.miloco_origin
                        or credential != self._catalog_credential
                        or sha256(client.headers["Authorization"].encode()).digest() != credential
                        or client.headers["Authorization"] != "Bearer " + service_token(self.settings.miloco_config_path)):
                    raise MilocoError("miloco_scope_changed")

            async def read(did, iids, *, home_id):
                validate()
                device = await self._device(did, home_id)
                if device["online"] is not True or not device["addressable"]:
                    raise MilocoError("miloco_scope_changed")
                rows = await self._read(client, device, iids)
                validate()
                if self._devices.get(did) != device:
                    raise MilocoError("miloco_scope_changed")
                return rows

            async def batch(plan, *, sync):
                validate()
                devices = {did: self._devices.get(did) for did in plan}
                homes = {d["home_id"] for d in devices.values() if d}
                if len(homes) != 1:
                    raise MilocoError("miloco_scope_changed")
                for did, device in devices.items():
                    if not device or device["online"] is not True or not device["addressable"]:
                        raise MilocoError("miloco_scope_changed")
                    self._check_read(device, plan[did])
                params = {"scope": scope, "home_id": homes.pop(), "sync": "true" if sync else "false"}
                try:
                    reply = await self._request(client, "POST", "friday/device/status-batch", json=plan, params=params)
                    validate()
                    if any(self._devices.get(did) != device for did, device in devices.items()):
                        raise MilocoError("miloco_scope_changed")
                    data = reply.get("devices") if isinstance(reply, dict) else None
                    if not isinstance(data, dict) or reply.get("scope") != scope or data.keys() != plan.keys():
                        raise MilocoError("miloco_invalid_response")
                    results = {did: self._read_rows(data[did], iids) for did, iids in plan.items()}
                except (MilocoError, httpx.TransportError, TimeoutError):
                    # 云端整批不可用时，下次展示恢复网关优先，不等回退记录自然到期。
                    if sync:
                        for did, keys in plan.items():
                            for iid in keys:
                                fallbacks.pop((did, iid), None)
                    raise
                # 按请求集合处理，缺报也要撤销路径。同步云读不会自行延长本地复核间隔。
                now = time.monotonic()
                for did, keys in plan.items():
                    rows = {row["iid"]: row for row in data[did]["properties"]}
                    for iid in keys:
                        key = did, iid
                        local.discard(key)
                        row = rows.get(iid, {})
                        valid = _valid_route_value(row, devices[did]["spec"][iid])
                        if row.get("route") == "local" and valid:
                            local.add(key)
                            fallbacks.pop(key, None)
                        elif row.get("route") == "cloud" and not sync:
                            code = row.get("local_code")
                            recovered = type(code) is int and code == -10006 and valid
                            delay = REPEATED_RECHECK if recovered and key in probes else FIRST_RECHECK
                            fallbacks[key] = _DisplayFallback(now + delay, recovered)
                        elif not valid or row.get("route") != "cloud":
                            fallbacks.pop(key, None)
                return results

            validate()
            if self.property_channel == (origin, scope):
                fallbacks = self._display_fallbacks
                local = self._display_local
                read.local = frozenset(local)
                now = time.monotonic()
                expired = {k for k, route in fallbacks.items() if route.retry_at <= now}
                probes = {k for k in expired if fallbacks[k].timeout_recovered
                          and now - fallbacks[k].retry_at < REPEATED_RECHECK}
                for key in expired:
                    del fallbacks[key]
                read.fallbacks = fallbacks
                read.recovered_timeouts = {k for k, route in fallbacks.items() if route.timeout_recovered}
                read.batch = batch
            yield read

    @asynccontextmanager
    async def snapshot_reader(self, scope, *, plan=None):
        """同一轮家庭状态读取复用一个连接池，在返回前再次核验当前凭据。"""
        origin, devices, credential = self._origin, self._devices, self._catalog_credential
        revision, grants = self._catalog_revision, self._catalog_grants
        async with self._client(expected_origin=origin) as client:
            if scope != self._scope or sha256(client.headers["Authorization"].encode()).digest() != credential:
                raise MilocoError("miloco_scope_changed")

            restricted = plan is not None
            if plan is None:
                plan = {did: iids for did, device in devices.items() if device["online"] and device["addressable"]
                        and (iids := [iid for iid, spec in device["spec"].items() if spec.get("readable") is True])}
            for did, iids in plan.items():
                device = devices.get(did)
                if not device or device["online"] is not True or not device["addressable"]:
                    raise MilocoError("miloco_scope_changed")
                self._check_read(device, iids)
            batch = None
            if len(plan) > 1:
                home_id = devices[next(iter(plan))]["home_id"]
                try:
                    with stage_span("miloco.batch", upstream="miloco"):
                        reply = await self._request(client, "POST", "friday/device/status-batch", json=plan,
                                                    params={"home_id": home_id, "scope": scope})
                except MilocoError as exc:
                    # 老版本没有批读接口；传输失败也可独立重读这种幂等的状态查询。
                    if str(exc) not in {"miloco_batch_unavailable", "miloco_unavailable"}:
                        raise
                else:
                    if (not isinstance(reply, dict) or reply.get("scope") != scope or
                            not isinstance(reply.get("devices"), dict) or reply["devices"].keys() != plan.keys()):
                        raise MilocoError("miloco_invalid_response")
                    batch = reply["devices"]

            async def read(did, iids, *, home_id):
                device = devices.get(did)
                if not device or device["home_id"] != home_id or restricted and plan.get(did) != iids:
                    raise MilocoError("miloco_scope_changed")
                if batch is not None and plan.get(did) == iids:
                    return self._read_rows(batch[did], iids)
                return await self._read(client, device, iids)

            yield read
            if restricted and plan:
                # 设备读取期间可能改变家庭成员、房间或规格。交付之前核对原目录版本。
                await self.snapshot_catalog()
            token = service_token(self.settings.miloco_config_path)
            if (self.settings.miloco_origin != origin or self._scope != scope or self._catalog_revision != revision
                    or self.authorized_operations() != grants
                    or client.headers["Authorization"] != "Bearer " + token):
                raise MilocoError("miloco_scope_changed")

    @staticmethod
    def _check_read(device, iids):
        if (not isinstance(iids, (tuple, list)) or not iids or any(not isinstance(i, str) for i in iids)
                or len(set(iids)) != len(iids)):
            raise MilocoError("miloco_invalid_iid")
        if any(_iid(iid) != "prop" or device["spec"].get(iid, {}).get("readable") is not True for iid in iids):
            raise MilocoError("miloco_not_readable")

    async def _read(self, client, device, iids):
        self._check_read(device, iids)
        scope = self._scope
        reply = await self._device_request(client, device, "status", params={"iid": ",".join(iids)})
        if scope != self._scope or self._origin != self.settings.miloco_origin:
            raise MilocoError("miloco_scope_changed")
        return self._read_rows(reply, iids)

    @staticmethod
    def _read_rows(reply, iids):
        if not isinstance(reply, dict):
            raise MilocoError("miloco_invalid_response")
        rows = index_rows(reply.get("properties"), "iid")
        if rows.keys() - set(iids):
            raise MilocoError("miloco_invalid_response")
        # 缺报保留未知。设备响应中的 0、False、空字符串均为有效读数。
        out = []
        for iid in iids:
            row = rows.get(iid, {})
            code = row.get("code")
            code = code if type(code) is int else None
            out.append({"iid": iid, "value": row.get("value") if code == 0 else None, "code": code})
        return out

    async def _device_request(self, client, device, operation, *, params=None, **options):
        params = dict(params or {})
        method = "GET" if operation == "status" else "POST"
        if operation == "status" and self.property_channel == (self._origin, self._scope):
            # 受管组件通过已认证的目录或事件流声明分属性读能力。保留上游兼容路径。
            path = "friday/device/status"
            params.update(did=device["did"], home_id=device["home_id"], scope=self._scope)
        elif device["addressing"] == "path":
            path = "devices/" + quote(device["did"], safe="") + "/" + operation
        elif device["addressing"] == "query":
            path = "friday/device/" + operation
            params.update(did=device["did"], home_id=device["home_id"], scope=self._scope)
        else:
            raise MilocoError("miloco_device_path_unsupported")
        return await self._request(client, method, path, params=params, **options)

    async def routes(self, did, *, home_id, scope):
        """仅在打开设备的通道详情时询问已运行的中枢。"""
        await self.catalog()
        await self._device(did, home_id)
        if self._scope != scope or not scope:
            raise MilocoError("miloco_scope_changed")
        fields = ("hub_enabled", "local_control", "local_push", "local_cooldown", "cloud_push_connected")
        unknown = {
            "scope": scope,
            "did": did,
            **dict.fromkeys(fields),
            "subscription_state": "unknown",
            "subscription_source": None,
            "status": "bridge_unavailable",
        }
        bridge_missing = False
        try:
            async with self._client(expected_origin=self._origin) as client:
                reply = await self._request(
                    client,
                    "GET",
                    "friday/device/routes",
                    params={"scope": scope, "home_id": home_id, "did": did},
                )
        except MilocoError as exc:
            if str(exc) != "miloco_route_bridge_required":
                raise
            bridge_missing = True
            reply = None
        if self._scope != scope or self.settings.miloco_origin != self._origin:
            raise MilocoError("miloco_scope_changed")
        if bridge_missing:
            return unknown
        if not isinstance(reply, dict) or reply.get("scope") != scope or reply.get("did") != did:
            raise MilocoError("miloco_scope_changed")
        state, source = reply.get("subscription_state"), reply.get("subscription_source")
        if (
            any(k not in reply or reply[k] is not None and type(reply[k]) is not bool for k in fields)
            or state not in ("unknown", "none", "registered")
            or (state == "registered" and source not in ("local_central", "cloud"))
            or (state != "registered" and source is not None)
            or (source != "cloud" and reply["cloud_push_connected"] is not None)
        ):
            raise MilocoError("miloco_invalid_response")
        return {
            "scope": scope,
            "did": did,
            "status": "available",
            **{k: reply[k] for k in fields},
            "subscription_state": state,
            "subscription_source": source,
        }

    async def event_specs(self, did, *, home_id):
        await self.catalog()
        device = await self._device(did, home_id)
        scope, origin = self._scope, self._origin
        async with self._client(expected_origin=origin) as client:
            reply = await self._request(client, "GET", "friday/device/events",
                                        params={"scope": scope, "home_id": home_id, "did": device["did"]})
        if (self._scope != scope or self.settings.miloco_origin != origin or not isinstance(reply, dict)
                or reply.get("scope") != scope
                or reply.get("did") != did or not isinstance(reply.get("events"), list)):
            raise MilocoError("miloco_scope_changed")
        return reply

    async def authorize(self, did, iid, *, scope, revision, enabled):
        from .miloco_device_access import MilocoAccess

        if enabled:
            await self.catalog()
            spec = self._writable(did, iid, scope)
            if revision != spec["revision"]:
                raise MilocoError("miloco_capability_changed")
        MilocoAccess(self.settings.path.parent).grant(scope, did, iid, revision, enabled)
        return {"iid": iid, "enabled": enabled, "revision": revision}

    def _writable(self, did, iid, scope):
        if not self._scope or scope != self._scope:
            raise MilocoError("miloco_scope_changed")
        _iid(iid)
        device = self._devices.get(did, {})
        if device and not device["addressable"]:
            raise MilocoError("miloco_device_path_unsupported")
        spec = device.get("spec", {}).get(iid)
        if not spec or spec.get("writeable") is not True:
            raise MilocoError("miloco_not_writable")
        return spec

    async def control(self, did, *, scope, request_id, values=None, action=None, params=None,
                      expected_revisions=None, expected_epoch=None, expected_device_spec=None, dispatch_guard=None, on_dispatch=None,
                      before_dispatch=None):
        from .miloco_device_access import MilocoAccess, control_result

        if (values is None) == (action is None):
            raise MilocoError("miloco_invalid_command")
        await self.snapshot_catalog()
        revisions = {}
        if action is not None:
            spec = self._writable(did, action, scope)
            arguments = [] if params is None else params
            declared = spec.get("in_params", [])
            if (_iid(action) != "action" or not isinstance(arguments, list) or not isinstance(declared, list)
                    or len(arguments) != len(declared)):
                raise MilocoError("miloco_invalid_value")
            for argument, field in zip(arguments, declared):
                if not isinstance(field, dict):
                    raise MilocoError("miloco_invalid_response")
                _check_value(field, argument)
            body = {"type": "call_action", "iid": action, "params": arguments}
            revisions[action] = spec["revision"]
        else:
            if not isinstance(values, dict) or not values or params is not None:
                raise MilocoError("miloco_invalid_command")
            for iid, value in values.items():
                spec = self._writable(did, iid, scope)
                if _iid(iid) != "prop":
                    raise MilocoError("miloco_invalid_iid")
                _check_value(spec, value)
                revisions[iid] = spec["revision"]
            body = {"type": "set_properties", "properties": [{"iid": k, "value": v} for k, v in values.items()]}
        store = MilocoAccess(self.settings.path.parent)
        fingerprint = miloco_digest([scope, did, values, action, params or [], revisions])
        async with self._client(expected_origin=self._origin) as client:
            if before_dispatch is not None:
                await before_dispatch()
            if self._scope != scope or self._origin != self.settings.miloco_origin:
                raise MilocoError("miloco_scope_changed")
            if any(self._writable(did, iid, scope)["revision"] != revision for iid, revision in revisions.items()):
                raise MilocoError("miloco_capability_changed")
            if expected_device_spec is not None and device_control_revision(self._devices[did]) != expected_device_spec:
                raise MilocoError("miloco_capability_changed")
            if expected_revisions is not None and revisions != expected_revisions:
                raise MilocoError("miloco_capability_changed")
            if dispatch_guard is not None and dispatch_guard() is not True:
                raise MilocoError("miloco_dispatch_cancelled")
            retry = store.claim(str(request_id), fingerprint, scope, did, revisions, expected_epoch=expected_epoch)
            if retry is not None:
                return retry
            if on_dispatch is not None:
                on_dispatch()
            try:
                reply = await self._device_request(client, self._devices[did], "control", json=body)
                result = control_result(reply, did=did, action=action, iids=list(revisions))
            except MilocoError as exc:
                result = {"status": "rejected" if str(exc) == "miloco_authorization_required" else "unknown"}
            store.finish(str(request_id), result)
        return result
