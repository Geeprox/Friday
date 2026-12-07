"""连接向导只使用合成设置，检查未绑定、登录恢复和来源变化。"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from homeplane.onboarding import SetupConfiguration, setup_report
from homeplane.settings import SettingsService

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'http://127.0.0.1:8740'


def test_setup_inventory_is_passive_and_does_not_expose_camera_id(tmp_path):
    settings = SettingsService(tmp_path / 'settings.json')
    settings.update({'miloco_url': 'http://127.0.0.1:1812', 'camera_id': 'SYNTHETIC-PRIVATE-ID'})
    report = setup_report(settings, {'transport': 'simulated', 'simulated': True})
    assert not report['home_readable'] and report['simulated']
    assert report['camera_id_configured'] is True
    assert 'SYNTHETIC-PRIVATE-ID' not in str(report)
    assert report['device_writes'] == 'unchanged'
    with pytest.raises(ValueError):
        SetupConfiguration.model_validate({'ha_url': 'http://home.example', 'token': 'not-a-real-secret'})


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv('FRIDAY_HOME', str(tmp_path))
    monkeypatch.setenv('FRIDAY_SETTINGS', str(tmp_path / 'settings.json'))
    monkeypatch.setenv('FRIDAY_EMBODIED_DATA', str(tmp_path / 'embodied'))
    spec = importlib.util.spec_from_file_location('setup_test_backend', ROOT / 'native/FridayDesktop/backend/desktop_backend.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv('MILOCO_HOME', str(tmp_path / 'miloco'))
    backend = module.DesktopService()
    assert backend.inner is None
    return backend, module


@pytest.mark.asyncio
async def test_fresh_desktop_setup_is_reachable_without_real_adapter(fresh):
    backend, _ = fresh
    async with httpx.AsyncClient(transport=httpx.ASGITransport(backend), base_url=ORIGIN) as client:
        assert (await client.get('/')).headers['location'] == '/desktop/setup'
        page = await client.get('/desktop/setup')
        assert page.status_code == 200 and 'connection-setup-page.js' in page.text
        for name in ['style.css', 'interface.css', 'connection-setup.css', 'connection-setup.js', 'connection-setup-page.js']:
            assert (await client.get('/desktop/setup/assets/' + name)).status_code == 200
        assert (await client.get('/desktop/setup/assets/settings.json')).status_code == 404
        report = (await client.get('/api/settings/setup')).json()
        assert report['desktop'] and report['miloco_url'] == 'http://127.0.0.1:1810' and not report['home_readable']
        assert backend.inner is None


@pytest.mark.asyncio
async def test_setup_configure_validates_origin_and_preserves_unrelated_values(fresh):
    backend, module = fresh
    backend.setup_settings().update({'nas_path': '/synthetic/storage'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(backend), base_url=ORIGIN) as client:
        payload = {'miloco_url': 'http://127.0.0.1:1812'}
        for origin in [None, 'https://cross-site.example']:
            headers = {'Origin': origin} if origin else {}
            assert (await client.post('/api/settings/setup', json=payload, headers=headers)).status_code == 403
        response = await client.post('/api/settings/setup', json=payload, headers={'Origin': ORIGIN})
        assert response.status_code == 200 and response.json()['miloco_url'] == payload['miloco_url']
        assert backend.setup_settings().config.nas_path == '/synthetic/storage'
        auth = await client.get('/api/settings/miloco/status')
        assert auth.status_code == 200 and auth.json()['credential_available'] is False
        for bad in [{'miloco_url': 'http://user:password@127.0.0.1'}, {'miloco_url': 'http://127.0.0.1/?token=x'}, {'device_writes': True}]:
            assert (await client.post('/api/settings/setup', json=bad, headers={'Origin': ORIGIN})).status_code == 400
        assert (await client.post('/api/settings/setup', content=b'x' * 2049, headers={'Origin': ORIGIN})).status_code == 413
        assert backend.inner is None and module.home_settings().miloco_origin == payload['miloco_url']


@pytest.mark.asyncio
async def test_passive_status_does_not_select_a_home_or_scan_the_network(fresh, monkeypatch):
    backend, _ = fresh
    async def unexpected(*args, **kwargs):
        raise AssertionError("passive_read_started_a_connection")
    monkeypatch.setattr(backend, "_connect", unexpected)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(backend), base_url=ORIGIN) as client:
        report = (await client.get('/api/settings/setup')).json()
        assert report['desktop'] and not report['home_readable']
        assert (await client.get('/api/settings/miloco/status')).json()['authorization_state'] == 'login_required'
        assert backend.inner is None


@pytest.mark.asyncio
async def test_changed_address_is_not_reported_as_readable(fresh):
    backend, _ = fresh
    backend.setup_settings().update({'miloco_url': 'http://127.0.0.1:1812'})
    backend.inner = SimpleNamespace(state=SimpleNamespace(
        home_experience=SimpleNamespace(connection_health=lambda: {'transport': 'online'}),
        core=SimpleNamespace(adapter=SimpleNamespace(url='http://127.0.0.1:1810'),actions=SimpleNamespace(policy_report=lambda:{'enabled':False})),
        embodied=SimpleNamespace(configured=lambda: False)))
    report = await backend.setup_status()
    assert b'"home_readable":false' in report.body
