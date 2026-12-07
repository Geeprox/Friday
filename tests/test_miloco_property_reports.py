"""通过家庭首页和设备详情验证纯通知属性的原值与时间依据。"""
from datetime import UTC, datetime

import httpx
import pytest

from test_miloco_household_controls import House, prop


@pytest.mark.asyncio
async def test_push_only_values_on_home_and_device_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("FRIDAY_HOME", str(tmp_path))
    monkeypatch.setenv("FRIDAY_EMBODIED_DATA", str(tmp_path / "embodied"))
    house = House(tmp_path, "vendor-sensor", [
        ({**prop("presence", "bool", read=False, write=False), "notify": True}, False),
        ({**prop("counter", "uint8", read=False, write=False), "notify": True}, 0),
    ])
    house.app.state.settings.update({"miloco_url": house.settings.miloco_origin})
    adapter = house.home_adapter
    transport = httpx.ASGITransport(app=house.app, client=("127.0.0.1", 12410))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as http:
            async def overview():
                reply = await http.get("/api/home/overview")
                assert reply.status_code == 200, reply.text
                return next(d for d in reply.json()["devices"] if d["name"] == "样例传感器")

            initial = await overview()
            assert not initial["available"]
            assert len(initial["readings"]) == 2
            assert all(r["value"] is None and not r["available"] for r in initial["readings"])
            scope = adapter.scope
            path = f"/api/home/miloco/devices/{house.did}/reports"
            params = {"scope": scope, "home_id": house.home}

            async def reports():
                reply = await http.get(path, params=params)
                assert reply.status_code == 200, reply.text
                return reply.json()["reports"]

            def frame(kind, seq, **fields):
                adapter._receive(dict(kind=kind, seq=seq, stream_id="test-stream", scope=scope, **fields))

            stamp = int(datetime.now(UTC).timestamp() * 1000)
            def push(seq, iid, value):
                frame("property", seq, did=house.did, iid=iid, value=value,
                      source="iot_push", received_at_ms=stamp)

            assert await reports() == []
            frame("open", 0)
            push(1, "prop.7.1", False)
            push(2, "prop.7.2", 0)
            rows = {r["iid"]: r for r in await reports()}
            assert rows["prop.7.1"]["value"] is False
            assert type(rows["prop.7.2"]["value"]) is int and rows["prop.7.2"]["value"] == 0
            for r in rows.values():
                upstream = datetime.fromisoformat(r["source_reported_at"])
                received = datetime.fromisoformat(r["received_at"])
                assert upstream == datetime.fromtimestamp(stamp / 1000, UTC) and received >= upstream
                assert r["source"] == "iot_push" and r["measured_at"] is None
            overview_device = await overview()
            assert overview_device["available"]
            readings = {r["name"]: r for r in overview_device["readings"]}
            assert readings["presence"]["value"] is False and readings["presence"]["available"]
            assert readings["counter"]["value"] == 0 and readings["counter"]["available"]
            assert all(r["basis"] == "iot_push" and r["measured_at"] is None for r in readings.values())
            assert all(not route.endswith("/status") for route in house.requests)

            frame("property", 3, did=house.did, iid="prop.7.2", value=1,
                  source="iot_align", received_at_ms=stamp)
            assert next(r for r in await reports() if r["iid"] == "prop.7.2")["source"] == "iot_align"
            assert not adapter._events[-1].payload["trigger_eligible"]
            frame("gap", 4)
            assert await reports() == []
            assert all(not r["available"] for r in (await overview())["readings"])
            frame("open", 0)
            push(1, "prop.7.1", True)
            frame("availability", 2, did=house.did, online=False)
            assert await reports() == []
            push(3, "prop.7.1", True)
            house.model = "example.replacement"
            assert await reports() == []
            house.model = "example.sensor"
            assert await reports() == []
            push(4, "prop.7.1", True)
            house.uid = "another-account"
            assert (await http.get(path, params=params)).status_code == 409
            house.uid = "resident-example"
            assert await reports() == []
            assert house.controls == []
    finally:
        await adapter.close()
        house.close()
