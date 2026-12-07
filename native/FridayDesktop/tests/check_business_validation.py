"""Decisive business counterexamples through the actual desktop/domain consumer.
Synthetic owned fixtures only; no networks, credentials, models or effects.
"""
import asyncio
import importlib.util
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

APP = Path(sys.argv[sys.argv.index("--app") + 1]).resolve() if "--app" in sys.argv else None
if APP:
    product = APP / "Contents/Resources/product"
    sys.path[:0] = [str(product / "vendor"), str(product / "app")]

spec = importlib.util.spec_from_file_location("business_base", Path(__file__).with_name("check_desktop_consumer.py"))
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
if APP:
    consumer = APP / "Contents/Resources/backend/desktop_backend.py"
    actual_spec = importlib.util.spec_from_file_location("business_packaged_backend", consumer)
    actual = importlib.util.module_from_spec(actual_spec)
    sys.modules[actual_spec.name] = actual
    actual_spec.loader.exec_module(actual)
    base.backend = actual
    assert actual.PRODUCT.resolve() == product.resolve()
    import homeplane.miloco_home as actual_source
    assert Path(actual_source.__file__).resolve() == (product / "app/homeplane/miloco_home.py").resolve()
    print("CONSUMER: actual packaged backend and homeplane source", APP)
from types import SimpleNamespace
from unittest.mock import AsyncMock
from homeplane.miloco_home import MilocoHome
from homeplane.home_flow import Operation
from homeplane.query_contracts import HomeQuery
from homeplane.core_rule_contracts import CoreRuleProposal

class BusinessChecks(base.ConsumerChecks):
    async def test_expired_cancel_waits_for_original_owned_child(self):
        sid = await self.ready()
        flow = self.inner.state.home_flow
        session = flow.sessions[sid]
        release, entered = asyncio.Event(), asyncio.Event()
        async def slow_child():
            entered.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
        child = asyncio.create_task(slow_child())
        await entered.wait()
        operation = Operation("control", task=child)
        session.operations["operation:one"] = operation
        session.deadline = flow.monotonic() - 1
        request = self.request(sid, kind="cancel", turn_id="cancel:first", idempotency_key="cancel:first")
        cancelled = asyncio.create_task(self.client.post("/api/home-flow/cancel", json=request))
        try:
            await asyncio.sleep(.03)
            self.assertFalse(cancelled.done(), "cancel returned before its expired session child settled")
            cleanup = operation.cancel_task
            self.assertIsNotNone(cleanup)
            release.set()
            result = await asyncio.wait_for(cancelled, 1)
            self.assertEqual(result.json()["phase"], "cancelled")
            again = await self.client.post("/api/home-flow/turn", json={**request,
                "turn_id":"cancel:again", "idempotency_key":"cancel:again"})
            self.assertEqual(again.json()["phase"], "cancelled")
            self.assertIs(operation.cancel_task, cleanup)
            self.assertTrue(child.done())
            refused = await self.client.post("/api/home-flow/turn", json=self.request(sid, kind="turn", text="灯的状态"))
            self.assertEqual(refused.json()["code"], "flow_session_unavailable")
        finally:
            release.set()
            await asyncio.gather(child, cancelled, return_exceptions=True)

    async def test_miloco_identifiers_remain_queryable_and_only_subscribed_changes_trigger(self):
        original = self.inner.state.core.adapter
        for did, notify in (("家庭网关", True), ("长" * 90, False)):
            scope = "a" * 64
            spec = {"prop.2.1": {"type_name": "contact-state", "format": "bool", "readable": True, "notify": notify}}
            service = SimpleNamespace(settings=SimpleNamespace(miloco_origin="http://127.0.0.1:1810"),
                catalog=AsyncMock(return_value={"home_id": "sample", "scope": scope, "devices": [{
                    "did": did, "home_id": "sample", "room": "样例房间", "room_id": "room",
                    "name": "模拟门磁", "online": True, "spec": spec}]}),
                read=AsyncMock(return_value=[{"iid": "prop.2.1", "code": 0, "value": False}]),
                authorized_operations=lambda: set())
            adapter = MilocoHome(service)
            self.inner.state.core.adapter = adapter
            try:
                snap = await adapter.snapshot()
                identity = snap.entities[0].id
                selected = HomeQuery(kind="state", entities=[identity])
                report = await self.client.post("/api/query", json=selected.model_dump(mode="json"))
                self.assertEqual(report.status_code, 200, report.text)
                self.assertEqual((await adapter.snapshot()).entities[0].id, identity)
                self.assertEqual(any(c.access == "event" for c in snap.entities[0].capabilities), notify)
                adapter._receive(dict(kind="open", seq=1, stream_id="sample", scope=scope))
                for n, value in enumerate([False, True], 2):
                    adapter._receive(dict(kind="property", seq=n, did=did, iid="prop.2.1", value=value,
                                     source="iot_push", stream_id="sample", scope=scope,
                                     received_at_ms=int(datetime.now(UTC).timestamp() * 1000)))
                event = adapter._events[-1]
                self.assertEqual(event.payload["entity_id"], identity)
                self.assertEqual(event.payload["trigger_eligible"], notify)
            finally:
                self.inner.state.core.adapter = original
                await adapter.close()

    async def test_domain_valid_multiaction_preview_reaches_consumer(self):
        rule = {"id":"owned:preview", "revision":1, "intent":"玄关开门后的提醒",
            "trigger":{"type":"state_transition", "entity":"ha:home:door", "capability":"binary_sensor.state",
                       "from_value":"off", "to_value":"on"},
            "actions":[{"type":"feedback.speak", "id":f"feedback:{i}", "route":"local_tts", "endpoint":"endpoint:local", "text":"提醒" * 128} for i in range(12)],
            "execution":{"preferred_backend":"home_core"}, "simulated":False}
        request = {"rule":rule, "expected_context":"0" * 64, "idempotency_key":"bounded-preview",
                   "expires_at":(datetime.now(UTC) + timedelta(seconds=30)).isoformat()}
        CoreRuleProposal.model_validate(request)
        raw = json.dumps(request, ensure_ascii=False).encode()
        self.assertGreater(len(raw), 8192)
        self.assertLess(len(raw), 16384)
        result = await self.client.post("/api/rules/core/plans", content=raw,
                                        headers={"Content-Type":"application/json"})
        self.assertNotEqual(result.status_code, 413, result.text)
        self.assertEqual(result.status_code, 400, result.text)  # existing real-source/plan gate, not an effect
        held = await self.client.post("/api/rules/core/plans/apply", json=request)
        self.assertEqual(held.status_code, 409)
        oversized = await self.client.post("/api/rules/core/plans", content=b"x" * 16385)
        self.assertEqual(oversized.status_code, 413)

if __name__ == "__main__":
    suite = unittest.TestSuite(BusinessChecks(n) for n in [
        "test_expired_cancel_waits_for_original_owned_child",
        "test_miloco_identifiers_remain_queryable_and_only_subscribed_changes_trigger",
        "test_domain_valid_multiaction_preview_reaches_consumer"])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(not result.wasSuccessful())
