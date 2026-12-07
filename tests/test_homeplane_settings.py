"""Simulated endpoint and filesystem fixtures only; never household credentials."""
import json
import stat
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from homeplane.api import create_app
from homeplane.settings import SettingsService, resolve_smb_path

ORIGIN = "http://127.0.0.1:8740"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    # 只使用当前用例的米家来源。模拟激活不启动 ARL 宿主。
    monkeypatch.setattr('homeplane.arl.ARLRuntime.start_application', AsyncMock(return_value=None))
    monkeypatch.setenv('MILOCO_HOME', str(tmp_path / 'miloco'))
    exchanges = []
    def handler(request):
        exchanges.append(request)
        return httpx.Response(503)
    service = SettingsService(tmp_path / "settings/settings.json", token_path=tmp_path / "camera.json",
                              transport=httpx.MockTransport(handler))
    app = create_app(db_path=tmp_path / "traces.sqlite", settings_service=service)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        yield client, service, app, exchanges


def test_saved_settings_private_partial_and_masked(setup):
    client, service, _, _ = setup
    response = client.put("/api/settings", json={"nas_url": "smb://simulated.local/share/Monitor/",
                                               "camera_id": "SIMULATED-private-did"}, headers={"origin": ORIGIN})
    assert response.status_code == 200
    assert "SIMULATED-private-did" not in response.text
    assert response.json()["config"]["camera_id_configured"] is True
    assert stat.S_IMODE(service.path.stat().st_mode) == 0o600
    assert client.put("/api/settings", json={"miloco_url": "http://127.0.0.1:1812"},
                      headers={"origin": ORIGIN}).status_code == 200
    assert service.config.camera_id == "SIMULATED-private-did"
    assert service.config.nas_url
    assert SettingsService(service.path).config.camera_id == "SIMULATED-private-did"
    assert not SettingsService(service.path).checks


def test_retired_source_is_preserved_only_in_existing_private_settings(tmp_path):
    path = tmp_path / "settings.json"
    legacy = {"ha_url": "http://synthetic.invalid:8123", "ha_instance": "synthetic-instance"}
    path.write_text(json.dumps({"schema_version": 1, "config": {**legacy, "camera_id": "private-id"}}))
    service = SettingsService(path)
    assert service.config.camera_id == "private-id"
    for key in legacy:
        assert key not in service.get_public()["config"]
    assert "ha" not in service.get_public()["credentials"]
    service.update({"miloco_url": "http://127.0.0.1:1812"})
    saved = json.loads(path.read_text())["config"]
    assert {key: saved[key] for key in legacy} == legacy
    assert SettingsService(path).miloco_origin == "http://127.0.0.1:1812"


@pytest.mark.parametrize("patch", [
    {"ha_url": "http://retired.invalid"}, {"ha_instance": "old-instance"},
    {"ha_url": "http://user:SIMULATED-secret@host/"}, {"nas_url": "smb://server/share/../private"},
    {"nas_path": "relative"}, {"camera_service_url": "http://192.168.50.1:1810"},
    {"nas_path": "/tmp/fixtures", "nas_url": "smb://server/share"}, {"ha_token": "SIMULATED-secret"},
])
def test_invalid_or_secret_settings_not_echoed(setup, patch):
    client, service, _, _ = setup
    response = client.put("/api/settings", json=patch, headers={"origin": ORIGIN})
    assert response.status_code in {400, 422}
    assert "SIMULATED-secret" not in response.text
    assert not service.path.exists()


def test_settings_mutations_require_origin_and_no_crosssite_reads(setup):
    client, service, _, _ = setup
    assert client.put("/api/settings", json={}).status_code == 403
    assert client.put("/api/settings", json={}, headers={"origin": "http://evil.invalid"}).status_code == 403
    assert client.get("/api/settings", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert not service.path.exists()


def test_console_localhost_alias_redirects_before_setup_and_never_uses_forwarded_host(setup):
    client, _, _, _ = setup
    response = client.get("/", headers={"host": "localhost:8740", "x-forwarded-host": "evil.invalid"})
    assert response.status_code == 303
    assert response.headers["location"] == ORIGIN + "/"
    assert "no-store" in response.headers["cache-control"]
    assert client.post("/api/settings/miloco/activate", headers={"host": "localhost:8740",
                       "origin": "http://localhost:8740"}).status_code == 403


def test_miloco_status_is_passive_and_does_not_change_saved_url(setup):
    client, service, _, requests = setup
    assert client.get("/api/settings/miloco/status", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    result = client.get("/api/settings/miloco/status")
    assert result.status_code == 200 and result.json()["credential_available"] is False
    assert not requests and not service.path.exists()


def test_chunked_body_budget_and_password_validation_never_echo(setup):
    client, _, _, _ = setup
    response = client.post("/api/settings/geek/credential", content=iter([b"x" * 9000, b"y" * 9000]),
                           headers={"origin": ORIGIN})
    assert response.status_code == 413
    response = client.post("/api/settings/geek/credential", json={"passcode": "SIMULATED-secret" * 20},
                           headers={"origin": ORIGIN})
    assert response.status_code == 422 and "SIMULATED-secret" not in response.text


def test_geek_passcode_private_and_never_returned(setup):
    client, service, _, _ = setup
    response = client.post("/api/settings/geek/credential", json={"passcode": "SIMULATED-passcode"},
                           headers={"origin": ORIGIN})
    assert response.status_code == 200 and "SIMULATED-passcode" not in response.text
    secret = service.path.parent / "geek-passcode"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert client.get("/api/settings").json()["credentials"]["geek"]["credential_available"]
    assert client.post("/api/settings/geek/probe", headers={"origin": ORIGIN}).json()["status"] == "pairing_required"


def test_retired_ha_callback_cannot_use_an_external_origin(setup):
    client, _, _, requests = setup
    result = client.get("/auth/ha/callback", params={"code": "fixture", "state": "fixture"},
                        headers={"sec-fetch-site": "cross-site"})
    assert result.status_code == 403 and not requests


def test_failed_activation_preserves_source_and_success_is_explicit(setup, monkeypatch, tmp_path):
    from test_miloco_devices import Upstream

    client, settings, app, _ = setup
    original = app.state.core.adapter
    failure = client.post("/api/settings/miloco/activate", headers={"origin": ORIGIN})
    assert failure.status_code >= 400 and failure.json()["source_unchanged"]
    assert app.state.core.adapter is original
    mock = Upstream(tmp_path)
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    settings.transport = mock.settings.transport
    success = client.post("/api/settings/miloco/activate", headers={"origin": ORIGIN})
    assert success.status_code == 200 and success.json()["mode"] == "miloco"
    candidate = app.state.core.adapter
    assert candidate is not original and not mock.controls
    assert client.post("/api/source/simulator", headers={"origin": ORIGIN}).status_code == 200
    assert candidate.health()["transport"] == "offline"


def test_exact_smb_mount_resolution_not_assumed_volume_name():
    mounts = "//SIMULATED-user@example.invalid/homes on /Volumes/homes-2 (smbfs, nodev, nosuid, mounted by simulated)"
    assert str(resolve_smb_path("smb://example.invalid/homes/Monitor", mounts)) == "/Volumes/homes-2/Monitor"
    assert resolve_smb_path("smb://other.local/homes/Monitor", mounts) is None


def test_probe_evidence_expires_and_settings_change_discards_late_probe(setup):
    _, service, _, _ = setup
    revision = service.revision
    service.checks["nas"] = {"status": "readable", "readable": True,
                             "checked_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()}
    assert service.get_public()["checks"]["nas"]["status"] == "check_expired"
    assert service.get_public()["checks"]["nas"]["readable"] is False
    service.update({"nas_path": "/tmp/simulated"})
    assert service._record("nas", {"status": "readable"}, revision)["status"] == "discarded_configuration_changed"
    assert not service.checks


@pytest.mark.asyncio
async def test_camera_probe_no_media_and_redacted(tmp_path):
    token = tmp_path / "camera.json"
    token.write_text(json.dumps({"server": {"token": "SIMULATED-token"}}))
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"is_bound": False}})
    service = SettingsService(tmp_path / "settings.json", token_path=token, transport=httpx.MockTransport(handler))
    service.update({"camera_service_url": "http://127.0.0.1:1810", "camera_id": "SIMULATED-private"})
    result = await service.probe_camera()
    assert result["status"] == "account_login_required" and result["stream_verified"] is False
    assert len(calls) == 1 and calls[0].method == "GET" and calls[0].url.path == "/api/miot/status"
    assert "SIMULATED-token" not in json.dumps(result)
