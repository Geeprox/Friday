"""用合成米家设备核对桌面连接、状态与退出行为。"""
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("connection_fixture", HERE / "check_local_consumers.py")
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
backend, httpx = fixture.backend, fixture.httpx
cleanup_spec = importlib.util.spec_from_file_location('real_cleanup_checks', HERE/'check_consumed_lifespan.py')
real_cleanup = importlib.util.module_from_spec(cleanup_spec)
sys.modules[cleanup_spec.name] = real_cleanup
cleanup_spec.loader.exec_module(real_cleanup)


class HealthChecks(fixture.LocalConsumerChecks):
    async def test_source_health_and_invalid_response_are_visible_without_network(self):
        await self.connect()
        good = self.wrapper.adapter.health()
        for value, code in [
            ({**good, "transport": "offline", "failure": "miloco_authorization_required"}, "miloco_authorization_required"),
            ({"mode": "miloco", "transport": "offline"}, "miloco_unavailable"),
            ({"mode": "missing"}, "miloco_configuration_or_protocol_error"),
            (None, "miloco_configuration_or_protocol_error"),
        ]:
            with patch.object(self.wrapper.adapter, "health", return_value=value):
                result = (await self.client.get("/desktop/status")).json()
                self.assertEqual(result["connection"], "failed")
                self.assertEqual(result["failure"], code)
                self.assertFalse(result["homeReadable"])
        with patch.object(self.wrapper.adapter, "health", side_effect=ValueError("SYNTHETIC-PRIVATE")):
            self.assertEqual(self.wrapper.connection_failure(), "miloco_configuration_or_protocol_error")

    async def test_healthy_reconnect_is_idempotent(self):
        inner = await self.connect()
        for _ in range(2):
            await self.connect()
        self.assertIs(self.wrapper.inner, inner)
        self.assertEqual(len(self.adapters), 1)

    async def test_unhealthy_reconnect_reaps_original_domain_before_new_provider(self):
        old = await self.connect()
        adapter = self.wrapper.adapter
        original_provider = backend.real_adapter
        async def checked_provider():
            self.assertTrue(adapter.closed)
            self.assertFalse(old.state.home_flow.tasks)
            self.assertFalse(old.state.home_flow.bootstrap_tasks)
            with self.assertRaises(fixture.sqlite3.ProgrammingError):
                old.state.people.connection.execute("SELECT 1")
            return await original_provider()
        with patch.object(adapter, "health", return_value={**adapter.health(), "transport": "offline"}), \
             patch.object(backend, "real_adapter", checked_provider):
            new = await self.connect()
        self.assertIsNot(new, old)
        self.assertEqual(len(self.adapters), 2)

    async def asyncTearDown(self):
        if getattr(self.wrapper, '_cleanup_state', None) == 'failed':
            self.assertTrue(self.test_store_disposed)
            await self.client.aclose()
            for p in reversed(self.patches):
                p.stop()
            self.directory.cleanup()
        else:
            await super().asyncTearDown()

    async def test_cleanup_failure_keeps_owner_and_does_not_create_provider(self):
        await real_cleanup.CleanupChecks.failed_exit(self, RuntimeError('SYNTHETIC-PRIVATE-CLEANUP'))

    async def test_cleanup_cancel_keeps_gate_until_owner_cleanup_completes(self):
        await real_cleanup.CleanupChecks.test_repeated_caller_cancel_waits_for_single_real_generator_exit(self)


if __name__ == "__main__":
    names = [name for name in HealthChecks.__dict__ if name.startswith("test_")]
    names += ["test_actual_construction_mounts_empty_people_and_unconfigured_files",
              "test_exact_read_routes_keep_origin_budget_schema_and_effect_gates"]
    suite = unittest.TestSuite(HealthChecks(name) for name in names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
