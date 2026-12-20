"""接收受管 Miloco 的状态变更，重连空档保持可见。"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import aclosing
from uuid import uuid4

import httpx

from .miloco_protocol import MilocoError, valid_miot_value


_GAP_REASONS = frozenset({
    "bridge_unavailable", "authorization_changed", "scope_changed", "device_state_removed",
    "event_catalog_changed", "invalid_property_frame", "cloud_disconnected", "cloud_reconnected",
    "catalog_changed", "slow_consumer", "sequence_gap", "stream_interrupted", "local_routes_changed",
    "invalid_frame", "invalid_event_source", "invalid_event_arguments", "stream_ended", "stream_protocol",
    "stream_read_timeout", "stream_timeout", "stream_http_status", "stream_transport", "stream_encoding",
})


def gap_reason(reason):
    """只接受固定原因码，禁止把上游响应、URL 或事件内容带入日志。"""
    return reason if isinstance(reason, str) and reason in _GAP_REASONS else "stream_interrupted"


def _failure_reason(error):
    if isinstance(error, MilocoError):
        return gap_reason(str(error))
    if isinstance(error, httpx.ReadTimeout):
        return "stream_read_timeout"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "stream_timeout"
    if isinstance(error, httpx.ProtocolError):
        return "stream_protocol"
    if isinstance(error, httpx.HTTPStatusError):
        return "stream_http_status"
    if isinstance(error, (json.JSONDecodeError, UnicodeError, httpx.DecodingError)):
        return "stream_encoding"
    if isinstance(error, httpx.HTTPError):
        return "stream_transport"
    return "invalid_frame"


def _invalid_argument(spec, arguments):
    expected = spec["arguments"]
    if not isinstance(arguments, dict) or not arguments.keys() <= expected.keys():
        raise MilocoError("invalid_event_arguments")
    for key, value in arguments.items():
        fmt = expected[key]["format"]
        if not valid_miot_value(fmt, value):
            # 只保留固定的类型名。标识、值及厂商自定义格式不进入健康摘要。
            if not re.fullmatch(r"bool|string|float|u?int(?:8|16|32|64)?|array|struct", fmt):
                fmt = "other"
            return {"expected": fmt, "received": type(value).__name__}


def event_specifications(frame):
    """采用指定服务下的事件和参数 IID，保留能力绑定所需的原始规格。"""
    rows = frame.get("events")
    if not isinstance(rows, list) or not isinstance(frame.get("urn"), str) or not frame["urn"]:
        raise MilocoError("invalid_frame")
    result = {}
    for row in rows:
        iid = row.get("iid") if isinstance(row, dict) else None
        match = re.fullmatch(r"event\.([1-9][0-9]*)\.[1-9][0-9]*", iid or "") if isinstance(iid, str) else None
        if (not match or iid in result or not isinstance(row.get("name"), str) or not row["name"]
                or not isinstance(row.get("type"), str) or not isinstance(row.get("arguments"), list)):
            raise MilocoError("invalid_frame")
        arguments = {}
        for arg in row["arguments"]:
            key = arg.get("iid") if isinstance(arg, dict) else None
            if (not isinstance(key, str) or not re.fullmatch(rf"prop\.{match[1]}\.[1-9][0-9]*", key)
                    or key in arguments or not isinstance(arg.get("format"), str)):
                raise MilocoError("invalid_frame")
            arguments[key] = {k: arg.get(k) for k in ("format", "name", "unit")}
        result[iid] = {"type_name": row["name"], "description": row.get("description"), "type": row["type"],
                       "service_type_name": row.get("service"), "arguments": arguments, "urn": frame["urn"]}
    return result


async def _frames(service, catalog):
    origin, scope, home = service.settings.miloco_origin, catalog["scope"], catalog["home_id"]
    generation = getattr(service, "stream_generation", 0)
    timeout = httpx.Timeout(15.0, read=40.0)
    stream_id, seq, previous = None, 0, None
    raw_events = {}
    challenge = uuid4().hex
    current_events = False
    if not scope or not home:
        raise MilocoError("scope_unselected")
    async with service._client(expected_origin=origin) as client:
        async with client.stream("GET", "/api/miot/friday/changes", params={"home_id": home, "scope": scope,
                                                                           "event_session": challenge},
                                 timeout=timeout, headers={"Accept": "text/event-stream"}) as response:
            if response.status_code == 404:
                raise MilocoError("bridge_unavailable")
            if response.status_code in {401, 403}:
                raise MilocoError("authorization_changed")
            if response.status_code == 409:
                raise MilocoError("scope_changed")
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";")[0] != "text/event-stream":
                raise MilocoError("bridge_unavailable")
            service.property_channel = ((origin, scope)
                                        if response.headers.get("X-Friday-Property-Reads") == "1" else None)
            async for line in response.aiter_lines():
                if (getattr(service, "stream_generation", 0) != generation or service._scope != scope
                        or service.settings.miloco_origin != origin):
                    raise MilocoError("scope_changed")
                if not line.startswith("data: "):
                    continue
                frame = json.loads(line[6:])
                if not isinstance(frame, dict) or frame.get("scope") != scope or type(frame.get("seq")) is not int:
                    raise MilocoError("invalid_frame")
                if stream_id is not None and frame.get("stream_id") == stream_id and frame == previous:
                    continue
                if frame["seq"] != seq + 1:
                    raise MilocoError("sequence_gap")
                seq, previous = frame["seq"], frame
                kind = frame.get("kind")
                if stream_id is None:
                    stream_id = frame.get("stream_id")
                    if not isinstance(stream_id, str) or not stream_id or kind not in ("open", "gap"):
                        raise MilocoError("invalid_frame")
                    if kind == "open" and frame.get("delivery") == "state_changes":
                        current_events = frame.get("raw_events") == "local_central" and frame.get("event_session") == challenge
                        yield frame
                        continue
                if frame.get("stream_id") != stream_id:
                    raise MilocoError("sequence_gap")
                if kind == "gap":
                    yield {"kind": "gap", "reason": gap_reason(frame.get("reason")), "scope": scope}
                    return
                device = service._devices.get(frame.get("did"))
                if not device or device["home_id"] != home:
                    raise MilocoError("catalog_changed")
                if kind == "event_catalog":
                    if (not current_events or frame.get("model") != device.get("model")
                            or frame.get("room_id") != device.get("room_id")):
                        raise MilocoError("event_catalog_changed")
                    entries = raw_events.setdefault(device["did"], {})
                    additions = event_specifications(frame)
                    if entries.keys() & additions.keys():
                        raise MilocoError("invalid_frame")
                    entries.update(additions)
                    yield frame
                    continue
                if type(frame.get("received_at_ms")) is not int:
                    raise MilocoError("invalid_frame")
                if kind == "property":
                    iid = frame.get("iid")
                    if (frame.get("source") not in {"iot_push", "iot_align", "iot_reconcile"}
                            or "value" not in frame or not isinstance(iid, str)
                            or not re.fullmatch(r"prop\.[1-9][0-9]*\.[1-9][0-9]*", iid)):
                        raise MilocoError("invalid_property_frame")
                    entry = device["spec"].get(iid)
                    if entry is None or not (entry.get("notify") is True or entry.get("readable") is True):
                        # 已核实成员的未公开或只写属性只占用序号，标识与值均不进入家庭状态。
                        yield {"kind": "unmapped_property", "stream_id": stream_id, "scope": scope, "seq": seq}
                        continue
                elif kind == "device_event":
                    iid = frame.get("iid")
                    spec = isinstance(iid, str) and raw_events.get(device["did"], {}).get(iid)
                    if not spec or frame.get("source") != "local_central" or type(frame.get("live_packet")) is not bool:
                        raise MilocoError("invalid_event_source")
                    fault = _invalid_argument(spec, frame.get("arguments"))
                    if fault:
                        # 已核实来源与参数归属。拒绝整条事件，保留同一连接上其他设备的有效上报。
                        yield {"kind": "rejected_event", "scope": scope, "stream_id": stream_id, "seq": seq, **fault}
                        continue
                elif kind != "availability" or type(frame.get("online")) is not bool:
                    raise MilocoError("invalid_frame")
                yield frame
    raise MilocoError("stream_ended")


async def changes(service):
    delay = .5
    last_gap = None
    while True:
        scope = opened_at = None
        try:
            catalog = await service.catalog()
            scope = catalog["scope"]
            opened_at = asyncio.get_running_loop().time()
            async with aclosing(_frames(service, catalog)) as frames:
                async for frame in frames:
                    if frame["kind"] == "gap":
                        last_gap = (scope, frame["reason"])
                    else:
                        last_gap = None
                    yield frame
        except (httpx.HTTPError, TypeError, ValueError, TimeoutError) as exc:
            reason = _failure_reason(exc)
            if last_gap != (scope, reason):
                last_gap = (scope, reason)
                yield {"kind": "gap", "reason": reason, "scope": scope}
        # 收到 open 后立即断开的连接仍然在失败。稳定运行后才恢复快速重试。
        if opened_at is not None and asyncio.get_running_loop().time() - opened_at >= 30:
            delay = .5
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30.0)
