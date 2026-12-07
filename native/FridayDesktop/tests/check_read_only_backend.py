"""Necessary invariants for a real read-only desktop, not simulated product acceptance."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('desktop_backend', ROOT / 'backend/desktop_backend.py')
backend = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = backend
spec.loader.exec_module(backend)


class ReadOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_home_is_unavailable_and_controls_are_closed(self):
        import httpx
        service = backend.DesktopService()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service), base_url='http://127.0.0.1:8740',
                                     headers={'Origin': 'http://127.0.0.1:8740'}) as client:
            result = await client.get('/api/snapshot')
            self.assertEqual(result.status_code, 503)
            self.assertFalse(result.json()['simulated'])
            result = await client.post('/api/actions/execute', json={})
            self.assertEqual(result.status_code, 409)
            self.assertEqual(result.json()['code'], 'desktop_read_only')
            result = await client.post('/desktop/connect', headers={'Origin': 'https://example.invalid'})
            self.assertEqual(result.status_code, 403)

    async def test_exact_upstream_sdk_is_importable(self):
        import arl
        import importlib.metadata
        self.assertEqual(arl.PROTOCOL, 'arl/1')
        manifest = json.loads((ROOT / 'Resources/ARL-SDK-MANIFEST.json').read_text())
        self.assertEqual(importlib.metadata.version('arl-runtime'), manifest['sdk_version'])
        from arl.friday_planning_client import plan_removal, ReviewedRemoval
        self.assertTrue(callable(plan_removal) and callable(ReviewedRemoval))


if __name__ == '__main__':
    unittest.main(verbosity=2)
