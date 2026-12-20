"""用合成网关回放固定版的事件线协议、授权变化与规则入口。"""
import asyncio
import json
import threading
from contextlib import aclosing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from homeplane.core_rules import CoreRuleRuntime
from homeplane.miloco_device_changes import _frames
from homeplane.miloco_home import MilocoHome
from integrations.miloco_recovery import friday_device_changes as bridge
from tests.test_miloco_device_changes import _install_fixture
from tests.test_miloco_devices import Upstream


@pytest.mark.asyncio
@pytest.mark.parametrize("lamp", [False, True])
async def test_home_card_groups_registered_button_gestures_and_keeps_alarm_off_the_card(tmp_path, lamp):
    from tests.test_miloco_household_controls import House, prop

    house = House(tmp_path, "light" if lamp else "button", [(prop("on", "bool"), True)] if lamp else [])
    adapter = house.home_adapter
    try:
        if lamp:
            await house.grant_all()
        await adapter.snapshot()
        head = dict(stream_id="synthetic-buttons", scope=adapter.scope)
        adapter._receive(dict(head, kind="open", seq=1))
        events = [dict(iid=iid, name=name, service=service, type="urn:synthetic:event:" + name,
                       description=name, arguments=[]) for iid, name, service in [
            ("event.4.1", "click", "button"), ("event.4.2", "long-press", "button"),
            ("event.4.3", "alarm", "button"), ("event.6.1", "double-click", "switch"),
            ("event.8.1", "click", "alarm")]]
        adapter._receive(dict(head, kind="event_catalog", seq=2, did=house.did, model=house.model,
                              room_id=adapter._event_members[house.did][1], urn="urn:synthetic:buttons", events=events))
        overview = await house.app.state.home_experience.overview()
        card = next(d for d in overview["devices"] if any(
            b["source"] == "miloco-device" and b["external_id"] == house.did for b in d["bindings"]))
        assert card["kind"] == ("light" if lamp else "trigger") and bool(card["controls"]) == lamp
        if lamp:
            assert card["presentation"]["fixture"] != "switch_panel"
        assert [t["role"] for t in card["triggers"]] == ["event", "event"]
        assert [[v["iid"] for v in t["events"]] for t in card["triggers"]] == [
            ["event.4.1", "event.4.2"], ["event.6.1"]]
        assert all(v["entity"] == card["id"] + ":" + v["iid"] for t in card["triggers"] for v in t["events"])
        assert len({t["name"] for t in card["triggers"]}) == 2
        assert card["available"] is True
        if not lamp:
            for house.online in (False, None, True):
                refreshed = await house.app.state.home_experience.overview()
                button = next(d for d in refreshed["devices"] if d["id"] == card["id"])
                assert button["available"] is (house.online is True)
                assert button["triggers"] == card["triggers"] and not button["controls"]
        adapter._receive(dict(head, kind="gap", seq=3))
        refreshed = await house.app.state.home_experience.overview()
        assert not next(d for d in refreshed["devices"] if d["id"] == card["id"])["triggers"]
    finally:
        await adapter.close()
        house.close()


class Mqtt:
    def __init__(self):
        self.connection = object()
        self.issued = []
        self.withdrawn = []
        self.on_message = None

    def socket(self):
        return self.connection

    def subscribe(self, topic, qos):
        self.issued.append(topic)
        return 0, len(self.issued)

    def unsubscribe(self, topic):
        self.withdrawn.append(topic)


class Gateway:
    """固定版按主题注册，重复登记不替换原回调，交给事件循环的回调允许稍后到达。"""

    def __init__(self):
        self._did = "synthetic-gateway"
        self._broadcasts, self._broadcasts_lock = {}, threading.Lock()
        self._mqtt, self.is_connected = Mqtt(), True
        self._mqtt.on_message = self.dispatch
        self.loop = asyncio.get_running_loop()

    def topic(self, did, siid, eiid):
        return f"{self._did}/appMsg/notify/iot/{did}/event/" + ("#" if siid is None else f"{siid}.{eiid}")

    def sub_event(self, did, handler, siid=None, eiid=None, handler_ctx=None):
        topic = self.topic(did, siid, eiid)
        if topic not in self._broadcasts:
            self._mqtt.subscribe(topic, qos=2)
            self._broadcasts[topic] = SimpleNamespace(handler=handler, handler_ctx=handler_ctx)
        return True

    def unsub_event(self, did, siid=None, eiid=None):
        topic = self.topic(did, siid, eiid)
        self._broadcasts.pop(topic)
        self._mqtt.unsubscribe(topic)

    def dispatch(self, mqtt, userdata, packet):
        for key, bc in self._broadcasts.items():
            if packet.topic == key or key.endswith("#") and packet.topic.startswith(key[:-1]):
                self.loop.call_soon_threadsafe(bc.handler, packet.payload, bc.handler_ctx)


def device_fixture(did, home, model, gateway):
    device = SimpleNamespace(home_id=home, model=model, room_id="synthetic-room", urn="urn:synthetic:fixture")
    argument = SimpleNamespace(iid=6, format="uint16", name="counter", unit=None)
    notice = SimpleNamespace(iid=4, type_="urn:synthetic:event:button", description_trans="样例按键",
                             name="button-press", description="button", arguments=[argument])
    parser = SimpleNamespace(parse_async=AsyncMock(return_value=SimpleNamespace(
        urn=device.urn, services=[SimpleNamespace(iid=7, name="sensor", events=[notice])])))
    hub = SimpleNamespace(enabled=True, can_push=lambda d: d == did and gateway.is_connected,
                          local_device=lambda d: {"group_id": "synthetic"}, _clients={"synthetic": gateway})
    return SimpleNamespace(cached_devices={did: device, "foreign": SimpleNamespace(home_id="different")},
                           miot_client=SimpleNamespace(spec_parser=parser, central_hub=hub))


def message(did):
    return {"did": did, "siid": 7, "eiid": 4, "arguments": [{"piid": 6, "value": 0}]}


def send(gateway, did, body=None, *, dup=False, retain=False, suffix="7.4", encode=None):
    body = body if body is not None else message(did)
    packet = SimpleNamespace(topic=f"{gateway._did}/appMsg/notify/iot/{did}/event/{suffix}", dup=dup, retain=retain,
                             payload=encode(body) if encode else body)
    gateway._mqtt.on_message(gateway._mqtt, None, packet)


class LocalSSE(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        async for text in self.stream:
            yield text.encode()

    async def aclose(self):
        await self.stream.aclose()


@pytest.mark.asyncio
async def test_normal_http_frames_device_receipts_gaps_and_event_rule(tmp_path, monkeypatch):
    api = Upstream(tmp_path)
    manager, missing, asgi = _install_fixture(api, monkeypatch)
    gateway = Gateway()
    proxy = device_fixture(api.did, api.home, api.model, gateway)
    manager.miot_proxy = proxy
    proxy.get_devices = AsyncMock(return_value=proxy.cached_devices)
    relay = bridge.LocalEventReports()
    previous = gateway._mqtt.on_message

    async def serve(req):
        if req.url.path.endswith("/friday/changes"):
            query = req.url.params
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=LocalSSE(
                bridge._stream(manager, query["scope"], api.home, manager.scope_is_aligned, lambda: None,
                               missing, local_events=relay, event_session=query["event_session"], heartbeat=.1)))
        return await api.serve(req)

    api.settings.transport = httpx.MockTransport(serve)
    adapter = MilocoHome(api.devices)
    await adapter.snapshot()
    catalog = await api.devices.catalog()
    async with aclosing(_frames(api.devices, catalog)) as stream:
        async def read():
            frame = await asyncio.wait_for(anext(stream), 2)
            adapter._receive(frame)
            return frame

        assert (await read())["raw_events"] == "local_central"
        assert (await read())["kind"] == "event_catalog"
        def status():
            return relay.status(catalog["scope"], api.did, "event.7.4")["delivery"]
        assert status() == "local_requested"
        send(gateway, api.did, dup=True)
        send(gateway, api.did, retain=True)
        send(gateway, api.did, {**message(api.did), "did": "foreign"})
        send(gateway, api.did, {**message(api.did), "arguments": [{"piid": 8, "value": "private"}]})
        send(gateway, api.did)
        first = await read()
        assert first["seq"] == 3 and first["arguments"] == {"prop.7.6": 0} and first["live_packet"] is True
        event = adapter._events[-1]
        assert adapter.owns_event(event) and event.payload["trigger_eligible"] is True
        assert event.kind == "source-report" and event.payload["ingest_source"] == "local_central"
        assert status() == "local_report"
        assert CoreRuleRuntime._live_trigger(event)
        adapter._receive(first)
        assert list(adapter._events) == [event]
        # 同一个已认证订阅内收到错误值，只消耗这条消息的序号。
        before = adapter.query_generation
        adapter._reports[(api.did, "prop.7.1")] = retained = (1, datetime.now(UTC), "iot_push", 1, datetime.now(UTC))
        for count, (value, wire) in enumerate([(False, "bool"), (65536, "int"), ("private", "str")], 1):
            send(gateway, api.did, {**message(api.did), "arguments": [{"piid": 6, "value": value}]})
            dropped = await read()
            assert dropped == {"kind": "rejected_event", "scope": catalog["scope"], "seq": count + 3,
                               "stream_id": first["stream_id"], "expected": "uint16", "received": wire}
            adapter._receive(dropped)
            assert adapter.health()["rejected_events"] == {"count": count, "expected": "uint16", "received": wire}
            assert list(adapter._events) == [event] and adapter.query_generation == before
            assert adapter._reports[(api.did, "prop.7.1")] is retained
            assert adapter.health()["continuous_subscription"] and CoreRuleRuntime._current_connection(adapter, event)
        send(gateway, api.did)
        await read()
        assert len(adapter._events) == 2 and adapter._events[-1].source_seq == f"{adapter.connection_id}:7"
        assert adapter._events[-1].payload["trigger_eligible"]
        snapshot = await adapter.snapshot()
        entity = next(e for e in snapshot.entities if e.id == event.payload["entity_id"])
        assert [(cap.name, cap.access) for cap in entity.capabilities] == [("button-press", "event"), ("prop.7.6", "event")]
        from homeplane.rule_compiler import evaluate_rule
        from homeplane.rule_contracts import RuleTrial
        from tests.test_homeplane_rule_compiler import rule

        trigger = {"type": "event", "entity": entity.id, "capability": "button-press", "value": True}
        prepared = rule(simulated=False, trigger=trigger, actions=[{"type": "feedback.speak", "id": "receipt",
                            "endpoint": "synthetic-output", "route": "local_tts", "text": "合成回执"}],
                        execution={"preferred_backend": "home_core", "replay_policy": "never_actuate", "max_event_age_ms": 3000})
        evaluated = evaluate_rule(prepared, snapshot, RuleTrial(event=event), now=datetime.now(UTC), allow_core=True)
        assert "output_endpoint_unqualified" in evaluated.reasons
        for value, matches in [(0, True), (1, False), (False, False)]:
            by_arg = prepared.model_copy(update={"trigger": prepared.trigger.model_copy(update={"capability": "prop.7.6", "value": value})})
            tested = evaluate_rule(by_arg, snapshot, RuleTrial(event=event), now=datetime.now(UTC), allow_core=True)
            assert ("output_endpoint_unqualified" in tested.reasons) is matches
        replay = evaluate_rule(prepared, snapshot, RuleTrial(event=event, replay=True), now=datetime.now(UTC), allow_core=True)
        assert replay.reasons == ["replay_never_actuates"]
        with monkeypatch.context() as clock:
            clock.setattr(bridge.time, "time_ns", lambda: 1_000_000_000)
            send(gateway, api.did)
        stale = await read()
        assert stale["received_at_ms"] == 1000 and adapter._events[-1].payload["trigger_eligible"] is False
        send(gateway, api.did)
        gateway._mqtt.connection = object()
        gap = await read()
        assert gap["kind"] == "gap" and gap["reason"] == "local_routes_changed"
        assert not adapter.connection_id and not CoreRuleRuntime._current_connection(adapter, event)
        assert not any(e.id == entity.id for e in (await adapter.snapshot()).entities)
    assert gateway._mqtt.on_message is previous and not gateway._broadcasts
    assert not relay.topics and not relay.dispatchers and not api.controls
    async with httpx.AsyncClient(transport=asgi, base_url=api.settings.miloco_origin) as http:
        manager.denied.add(api.did + ":ch1")
        response = await http.get("/api/miot/friday/device/events", headers={"Authorization": "Bearer synthetic-token"},
                                  params={"scope": catalog["scope"], "home_id": api.home, "did": api.did})
        assert response.json()["data"]["delivery"] == "scope_disabled" and not gateway._broadcasts
        manager.config.server.token = ""
        response = await http.get("/api/miot/friday/device/events", headers={"Authorization": "Bearer synthetic-token"},
                                  params={"scope": catalog["scope"], "home_id": api.home, "did": api.did})
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_existing_exact_subscription_two_readers_revoke_home_and_stale_callbacks():
    gateway = Gateway()
    did, home = "parent/child", "synthetic-home"
    proxy = device_fixture(did, home, "synthetic-device", gateway)
    outsider, a, b = [], [], []
    gateway.sub_event(did, lambda body, ctx: outsider.append(body), 7, 4, handler_ctx=object())
    relay = bridge.LocalEventReports()
    first = bridge.LocalEventStream(relay, proxy, "scope", home, lambda: True, a.append)
    second = bridge.LocalEventStream(relay, proxy, "scope", home, lambda: True, b.append)
    await first.start()
    await second.start()
    send(gateway, did)
    first.close()
    await asyncio.sleep(0)
    assert len(outsider) == 1 and [f["kind"] for f in a] == ["event_catalog"]
    assert [f["kind"] for f in b] == ["event_catalog", "device_event"]
    assert len(gateway._mqtt.issued) == 2 and not gateway._mqtt.withdrawn
    send(gateway, did)
    proxy.cached_devices[did].home_id = "another"
    await asyncio.sleep(0)
    assert len(b) == 2 and second.changed()
    second.close()
    assert set(gateway._broadcasts) == {gateway.topic(did, 7, 4)}
    assert gateway._mqtt.withdrawn == [gateway.topic(did, None, None)]
    assert not relay.topics and not relay.dispatchers


@pytest.mark.asyncio
async def test_retry_after_late_spec_and_failed_gateway_registration():
    gateway = Gateway()
    did = "synthetic-device"
    proxy = device_fixture(did, "selected", "example", gateway)
    parser = proxy.miot_client.spec_parser.parse_async
    parser.side_effect = [None, parser.return_value]
    relay, rows = bridge.LocalEventReports(), []
    session = bridge.LocalEventStream(relay, proxy, "scope", "selected", lambda: True, rows.append)
    register = gateway.sub_event
    gateway.sub_event = lambda *args, **kwargs: False
    try:
        await session.start()
        await session.start()
        assert rows == [] and not gateway._mqtt.withdrawn
        assert relay.status("scope", did, "event.7.4")["delivery"] == "local_unregistered"
        gateway.sub_event = register
        await session.start()
        await session.start()
        assert [r["kind"] for r in rows] == ["event_catalog"] and parser.await_count == 2
        assert relay.status("scope", did, "event.7.4")["delivery"] == "local_requested"
    finally:
        session.close()
    assert not gateway._broadcasts and gateway._mqtt.issued == gateway._mqtt.withdrawn


@pytest.mark.asyncio
async def test_authenticated_sequence_from_old_request_and_wrong_argument_cannot_enter(tmp_path):
    api = Upstream(tmp_path)
    catalog = await api.devices.catalog()
    scope = catalog["scope"]
    args = [{"iid": "prop.7.6", "format": "uint16", "name": "sample", "unit": None}]
    row = {"iid": "event.7.4", "type": "urn:test", "name": "press", "description": "合成", "arguments": args}
    for stale in (True, False):
        async def serve(req):
            head = {"scope": scope, "stream_id": "fixture"}
            nonce = "previous-request" if stale else req.url.params["event_session"]
            frames = [
                {**head, "seq": 1, "kind": "open", "delivery": "state_changes", "raw_events": "local_central",
                 "event_session": nonce},
                {**head, "seq": 2, "kind": "event_catalog", "did": api.did, "urn": "urn:fixture", "model": api.model,
                 "room_id": "synthetic-room", "events": [row]},
                {**head, "seq": 3, "kind": "device_event", "did": api.did, "iid": "event.7.4", "live_packet": True,
                 "source": "local_central", "received_at_ms": 100, "arguments": {"prop.7.9": False}},
            ]
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="".join(bridge._data(f) for f in frames))
        api.settings.transport = httpx.MockTransport(serve)
        async with aclosing(_frames(api.devices, catalog)) as stream:
            await anext(stream)
            if not stale:
                await anext(stream)
            with pytest.raises(ValueError, match="event_catalog_changed" if stale else "invalid_event_arguments"):
                await anext(stream)


@pytest.mark.asyncio
@pytest.mark.parametrize("occupied", [False, True])
async def test_fixed_sdk_decodes_binary_mips_packet_without_network(occupied):
    """可选的发行包回放，仅构造 SDK 本地对象和内存 MQTT，从不执行 connect。"""
    import base64
    import hashlib
    import importlib.metadata
    from pathlib import Path

    sdk = pytest.importorskip("miot.mips_local")
    release = next((d for d in importlib.metadata.distributions(name="miloco-miot") if d.version == "2026.10.16"), None)
    if release is None:
        pytest.skip("该原始协议回放针对 Miloco MIoT 2026.10.16")
    official = next(f for f in release.files if str(f) == "miot/mips_local.py").hash
    actual = hashlib.sha256(Path(sdk.__file__).read_bytes()).digest()
    assert official.mode == "sha256" and base64.urlsafe_b64encode(actual).decode().rstrip("=") == official.value
    client = sdk.MipsLocalClient("synthetic-reader", "invalid.local", "group", "", "", "")
    client._connected, client._mqtt = True, Mqtt()
    client._mqtt.on_message = client._on_message
    original = client._mqtt.on_message
    received = {"exact": [], "wildcard": []}
    if occupied:
        def external(message, context):
            received[context].append(message)
        client.sub_event("child", external, 7, 4, handler_ctx="exact")
        client.sub_event("child", external, handler_ctx="wildcard")
    before = {k: (v, v.handler, v.handler_ctx) for k, v in client._broadcasts.items()}
    proxy = device_fixture("child", "sample", "synthetic-model", client)
    relay, data = bridge.LocalEventReports(), []
    events = bridge.LocalEventStream(relay, proxy, "s", "sample", lambda: True, data.append)
    try:
        await events.start()
        for dup, retain in ((True, False), (False, True), (False, False)):
            await asyncio.to_thread(send, client, "child", dup=dup, retain=retain,
                                    encode=lambda body: sdk._MipsMessage.pack(11, json.dumps(body)))
        await asyncio.sleep(0)
        assert [d["kind"] for d in data] == ["event_catalog", "device_event"]
        assert data[-1]["arguments"] == {"prop.7.6": 0} and data[-1]["live_packet"] is True
        issued = ["master/appMsg/notify/iot/child/event/7.4"]
        assert client._mqtt.issued == (issued + ["master/appMsg/notify/iot/child/event/#"] if occupied else issued)
    finally:
        events.close()
    assert client._mqtt.on_message is original and not relay.borrowed
    if occupied:
        assert not client._mqtt.withdrawn and client._broadcasts.keys() == before.keys()
        for key, (record, callback, context) in before.items():
            assert client._broadcasts[key] is record and record.handler is callback and record.handler_ctx == context
        await asyncio.to_thread(send, client, "child", encode=lambda body: sdk._MipsMessage.pack(12, json.dumps(body)))
        await asyncio.sleep(0)
        assert all(values == [message("child")] * 4 for values in received.values())
        assert [d["kind"] for d in data] == ["event_catalog", "device_event"]
    else:
        assert client._mqtt.withdrawn == client._mqtt.issued and not client._broadcasts
