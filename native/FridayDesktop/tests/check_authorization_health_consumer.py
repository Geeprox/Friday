"""Actual desktop ASGI authorization/resources, synthetic owned inputs only."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('auth_health_fixture', HERE/'check_local_consumers.py')
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)


class AuthorizationConsumerChecks(fixture.LocalConsumerChecks):
    async def test_current_health_failure_reaches_authorization_status(self):
        await self.connect()
        old_health = self.wrapper.adapter.health()
        failure = 'miloco_authorization_required'
        with patch.object(self.wrapper.adapter, 'health', return_value={**old_health, 'transport': 'offline', 'failure': failure}):
            report = (await self.client.get('/desktop/status')).json()
            public = (await self.client.get('/api/settings/miloco/status')).json()
            self.assertEqual(report['connection'], 'failed')
            self.assertEqual(report['failure'], failure)
            self.assertFalse(public['home_readable'])
            self.assertEqual(public['server_acceptance'], 'unavailable')
        self.assertFalse((self.data / 'miloco/config.json').exists())

    async def test_production_asgi_serves_changed_resource_bytes_without_effects(self):
        await self.connect()
        root = Path(__file__).resolve().parents[3]
        for route,rel in [('/static/app.js','homeplane/static/app.js'),
                          ('/static/copy-layout.js','homeplane/static/copy-layout.js'),
                          ('/static/home-conversation.js','homeplane/static/home-conversation.js'),
                          ('/static/file-steward.js','homeplane/static/file-steward.js')]:
            response = await self.client.get(route)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.content,(root/rel).read_bytes())
        entry = await self.client.get('/')
        self.assertIn('data-console-read-only="true"',entry.text)
        self.assertIn('/static/copy-layout.js',entry.text)
        self.assertEqual((await self.client.post('/api/actions/execute',json={})).status_code,409)
        self.assertFalse((self.data/'miloco/config.json').exists())

    async def test_malformed_diagnostics_return_no_private_evidence(self):
        for evidence in [None, {'phase': {'SYNTHETIC-PRIVATE': []}}, {'httpReads': ['SYNTHETIC-PRIVATE']}]:
            self.wrapper.failure_evidence = evidence
            public = await self.client.get('/api/settings/miloco/status')
            self.assertEqual(public.status_code, 200)
            self.assertIsNone(public.json()['connection_phase'])
            self.assertNotIn('SYNTHETIC-PRIVATE', public.text)


if __name__ == '__main__':
    names = [name for name in AuthorizationConsumerChecks.__dict__ if name.startswith('test_')]
    suite = unittest.TestSuite(AuthorizationConsumerChecks(name) for name in names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
