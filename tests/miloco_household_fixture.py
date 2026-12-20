"""通过内存 HTTP 传输提供独立的合成米家，支持真实规格、授权、状态与事件入口。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from homeplane.actions import ActionController
from homeplane.core import HomeCore
from homeplane.miloco_device_access import MilocoAccess
from homeplane.miloco_home import MilocoHome
from homeplane.store import TraceStore
from tests.test_miloco_devices import Upstream
from tests.test_miloco_household_controls import prop


def fields(kind):
    on = (prop("on", "bool"), False)
    return {
        "light": ("light", [on, (prop("brightness", "uint8", unit="percentage", scale=[1, 100, 1]), 40),
                            (prop("color-temperature", "uint16", unit="kelvin", scale=[2000, 6500, 50]), 3000)]),
        "switch": ("outlet", [on]),
        "fan": ("fan", [on, (prop("speed-level", "uint8", unit="percentage", scale=[0, 100, 25]), 25)]),
        "climate": ("air-conditioner", [on, (prop("mode", "uint8", choices={"cool": 2, "heat": 1}), 1),
                    (prop("target-temperature", "float", unit="celsius", scale=[16, 30, .5]), 23),
                    (prop("fan-level", "uint8", choices={"auto": 2, "low": 1, "high": 0}), 2)]),
        "cover": ("curtain", [
            (prop("target-position", "uint8", unit="percentage", scale=[0, 100, 1]), 0),
            (prop("current-position", "uint8", write=False, unit="percentage", scale=[0, 100, 1]), 0),
            (prop("target-angle", "uint8", unit="percentage", scale=[0, 100, 1]), 20),
            (prop("current-angle", "uint8", write=False, unit="percentage", scale=[0, 100, 1]), 20)]),
        "humidifier": ("humidifier", [on, (prop("target-humidity", "uint8", unit="percentage", scale=[30, 70, 1]), 60),
                       (prop("mode", "uint8", choices={"auto": 5, "quiet": 9}), 5)]),
        "water_heater": ("water-heater", [on, (prop("mode", "uint8", choices={"low": 9, "high": 2}), 2)]),
        "sensor": ("environment", [(prop("temperature", "float", write=False, unit="celsius"), 24)]),
        "contact": ("door-sensor", [(prop("contact-state", "string", write=False), "off")]),
    }[kind]


def device(kind, *, did=None, name=None):
    service, props = fields(kind)
    spec = {}
    values = {}
    for i, (field, value) in enumerate(props, 1):
        iid = f"prop.7.{i}"
        spec[iid] = dict(field, service_type_name=service, notify=True, description="SIMULATED " + field["type_name"])
        values[iid] = value
    return {"did": did or kind, "name": name or "SIMULATED " + kind, "kind": kind, "online": True,
            "spec": spec, "values": values, "room": "SIMULATED room", "room_id": "room"}


class Household(Upstream):
    def __init__(self, root, kinds, *, second_light=False):
        super().__init__(root)
        self.rows = [device(kind) for kind in kinds]
        if second_light:
            self.rows.append(device("light", did="light-second", name="SIMULATED second light"))
        self.calls = []
        self.fault = {}
        self.adapter = MilocoHome(self.devices)
        self.adapter.fixture = self
        self.path = root / "synthetic-authority.json"
        self.core = HomeCore(self.adapter, TraceStore(root / "synthetic-traces.sqlite"))
        self.core.actions = ActionController(self.core, self.path)
        self.seq = 0
        self.devices.changes = self.changes

    def row(self, did):
        return next(row for row in self.rows if row["did"] == did)

    def status(self, did, iids):
        values = self.row(did)["values"]
        return {"properties": [{"iid": iid, "value": values[iid], "code": 0} for iid in iids if iid in values]}

    async def serve(self, req):
        assert req.url.host == "127.0.0.1" and req.headers["Authorization"] == "Bearer synthetic-token"
        route = req.url.path.removeprefix("/api/miot/")
        if self.fault.get("offline"):
            return httpx.Response(503)
        if route == "home":
            data = {"home_name": "SIMULATED", "devices": [
                {**{k: r[k] for k in ("did", "name", "room", "online", "spec")},
                 "category": "device", "model": "sample." + r["kind"], "home": "SIMULATED"} for r in self.rows]}
        elif route == "device_list":
            data = [{"did": r["did"], "home_id": self.home, "room_id": r["room_id"], "room_name": r["room"],
                     "home_name": "SIMULATED", "model": "sample." + r["kind"]} for r in self.rows]
        elif route == "user_info":
            data = {"uid": self.uid}
        elif route == "friday/device/status":
            assert req.method == "GET" and req.url.params["home_id"] == self.home
            assert req.url.params["scope"] == self.adapter.scope
            data = self.status(req.url.params["did"], req.url.params["iid"].split(","))
        elif route == "friday/device/status-batch":
            assert req.method == "POST" and req.url.params["home_id"] == self.home
            if self.calls and self.fault.get("readback") == "unavailable":
                return httpx.Response(503)
            data = {"scope": req.url.params["scope"], "devices": {
                did: self.status(did, iids) for did, iids in json.loads(req.content).items()}}
        else:
            _, did, command = route.split("/")
            row = self.row(did)
            if command == "status":
                if self.calls and self.fault.get("readback") == "unavailable":
                    return httpx.Response(503)
                data = self.status(did, req.url.params["iid"].split(","))
            else:
                assert command == "control" and req.method == "POST"
                self.calls.append(req)
                if barrier := self.fault.get("barrier"):
                    barrier[0].set()
                    await barrier[1].wait()
                if self.fault.get("send") == "timeout":
                    raise httpx.ReadTimeout("synthetic timeout", request=req)
                if self.fault.get("send") == "cancel":
                    raise asyncio.CancelledError()
                code = -1 if self.fault.get("send") == "deny" else 0
                props = json.loads(req.content)["properties"]
                if not code and not self.fault.get("mismatch") and self.fault.get("readback") != "mismatch":
                    for field in props:
                        iid, value = field["iid"], field["value"]
                        row["values"][iid] = value
                        if self.adapter.connection_id:
                            self.push(did, iid, value)
                        if did == "cover":
                            row["values"][{"prop.7.1": "prop.7.2", "prop.7.3": "prop.7.4"}[iid]] = value
                data = {"results": [{"did": did, "siid": int(p["iid"].split(".")[1]),
                                     "piid": int(p["iid"].split(".")[2]), "code": code} for p in props]}
        return httpx.Response(200, json={"code": 0, "data": data})

    async def grants(self, enabled=True, *, did=None):
        catalog = await self.devices.catalog()
        access = MilocoAccess(self.settings.path.parent)
        for dev in catalog["devices"]:
            if did is None or dev["did"] == did:
                for iid, spec in dev["spec"].items():
                    if spec.get("writeable"):
                        access.grant(catalog["scope"], dev["did"], iid, spec["revision"], enabled)

    async def changes(self):
        # 应用已接管事件接收函数。保持上游连接并持续接收本夹具产生的真实格式事件。
        if self.adapter.connection_id is None:
            catalog = await self.devices.catalog()
            self.seq += 1
            yield dict(kind="open", stream_id=str(uuid4()), seq=self.seq, scope=catalog["scope"])
        await asyncio.Event().wait()

    async def start_stream(self):
        await self.core.snapshot()
        self.adapter._event_sink = self.core.store.append_events
        self.seq += 1
        self.adapter._receive(dict(kind="open", stream_id=str(uuid4()), seq=self.seq, scope=self.adapter.scope))
        for row in self.rows:
            for iid, value in row["values"].items():
                self.push(row["did"], iid, value)

    def push(self, did, iid, value, age=0):
        self.row(did)["values"][iid] = value
        self.seq += 1
        stamp = datetime.now(UTC) - timedelta(seconds=age)
        self.adapter._receive(dict(kind="property", did=did, iid=iid, source="iot_push", value=value,
                                   seq=self.seq, scope=self.adapter.scope, stream_id=self.adapter.connection_id,
                                   received_at_ms=int(stamp.timestamp() * 1000)))
        return self.adapter._events[-1]


def written(request, iid):
    return next((p["value"] for p in json.loads(request.content)["properties"] if p["iid"] == iid), None)
