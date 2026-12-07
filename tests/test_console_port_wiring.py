"""通过合成来源核对端口绑定、米家连接设置和跨来源请求。"""

import pytest
from fastapi.testclient import TestClient

from homeplane.api import create_app
from homeplane.settings import SettingsService


@pytest.mark.parametrize('port', [80, 8740, 18744])
def test_actual_console_alias_keeps_the_declared_origin_and_privacy_boundary(tmp_path, monkeypatch, port):
    monkeypatch.setenv('MILOCO_HOME', str(tmp_path/'miloco'))
    authority = '' if port == 80 else f':{port}'
    origin = 'http://127.0.0.1' + authority
    alias = 'localhost' + authority
    settings = SettingsService(tmp_path/'settings.json', token_path=tmp_path/'absent-token.json')
    app = create_app(db_path=tmp_path/'synthetic-traces.sqlite', settings_service=settings, console_port=port)
    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        response = client.get('/?code=SYNTHETIC-NOT-FORWARDED',
                              headers={'Host':alias, 'X-Forwarded-Host':'evil.invalid'})
        assert response.status_code == 303 and response.headers['location'] == origin + '/'
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['referrer-policy'] == 'no-referrer'
        assert client.head('/', headers={'Host':alias}).status_code == 200
        assert client.get('/', headers={'Host':'localhost:9999'}).status_code == 200
        assert client.post('/api/settings/miloco/activate',
                           headers={'Host':alias, 'Origin':'http://' + alias}).status_code == 403
        for headers in ({}, {'Origin':'http://evil.invalid'},
                        {'Origin':origin, 'Sec-Fetch-Site':'cross-site'}):
            assert client.put('/api/settings', json={}, headers=headers).status_code == 403
        assert client.get('/api/settings', headers={'Sec-Fetch-Site':'cross-site'}).status_code == 403
        assert not settings.path.exists()
        base = 'http://127.0.0.1:1812'
        saved = client.post('/api/settings/setup', json={'miloco_url': base}, headers={'Origin': origin})
        assert saved.status_code == 200 and saved.json()['miloco_url'] == base
        status = client.get('/api/settings/miloco/status').json()
        assert not status['credential_available'] and not status['home_readable']
        assert client.get('/api/settings/ha/status').status_code == 404
        assert client.post('/api/settings/ha/connect', headers={'Origin': origin}).status_code == 405
        assert client.get('/auth/ha/callback').status_code == 404


@pytest.mark.parametrize('port', [0, 65536, True, '18744'])
def test_invalid_console_ports_fail_before_any_runtime_is_created(port):
    with pytest.raises(ValueError, match='invalid_console_port'):
        create_app(console_port=port)


def test_cli_passes_same_declared_port_to_console_and_listener(monkeypatch, tmp_path):
    import uvicorn

    from homeplane import api, cli
    calls = []
    adapter, application = object(), object()
    monkeypatch.setenv('FRIDAY_INTELLIGENCE_DIRECTORY', str(tmp_path / 'intelligence'))
    monkeypatch.setattr('sys.argv', ['home','serve','--port','18744'])
    monkeypatch.setattr(cli, 'adapter_from_env', lambda _args: adapter)
    def build(value, **kwargs):
        assert value is adapter
        calls.append(('create',kwargs))
        return application
    def serve(value, **kwargs):
        assert value is application
        calls.append(('serve',kwargs))
    monkeypatch.setattr(api, 'create_app', build)
    monkeypatch.setattr(uvicorn, 'run', serve)
    cli.main()
    assert calls[0] == ('create', {'console_port':18744, 'intelligence_directory':tmp_path / 'intelligence'})
    assert calls[1][1]['port'] == 18744 and calls[1][1]['host'] == '127.0.0.1'
    assert calls[1][1]['proxy_headers'] is False
