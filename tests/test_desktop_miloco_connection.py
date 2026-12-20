"""用本地合成中枢检查桌面恢复、授权版本变化和逐项控制。"""
import asyncio
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_miloco_devices import Upstream

from homeplane.arl import ARLRuntime
from homeplane.settings import SettingsService


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("FRIDAY_HOME", str(tmp_path))
    monkeypatch.setenv("FRIDAY_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setenv("FRIDAY_EMBODIED_DATA", str(tmp_path / "embodied"))
    monkeypatch.setenv("FRIDAY_INTELLIGENCE_DIRECTORY", str(tmp_path / "intelligence"))
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    path = Path(__file__).resolve().parents[1] / "native/FridayDesktop/backend/desktop_backend.py"
    spec = importlib.util.spec_from_file_location("desktop_miloco_checks", path)
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    upstream = Upstream(tmp_path)

    async def reply(request):
        if request.url.path == "/api/miot/status":
            return httpx.Response(200, json={"code": 0, "data": getattr(upstream, "binding", {})})
        if request.url.path == "/api/miot/friday/changes":
            return httpx.Response(404)
        return await upstream.serve(request)

    settings = SettingsService(tmp_path / "settings.json", transport=httpx.MockTransport(reply))
    monkeypatch.setattr(backend, "home_settings", lambda: settings)
    monkeypatch.setattr(backend, "arl_runtime", lambda: ARLRuntime(lambda: tmp_path / "no-arl"))
    return backend, backend.DesktopService(), upstream


@pytest.mark.asyncio
async def test_restoration_waits_for_upstream_credential_replacement_after_rejection(desktop, monkeypatch):
    backend, wrapper, upstream = desktop
    upstream.rejected = True
    original = backend.connection_configuration()["authorizationRevision"]
    token = upstream.settings.miloco_config_path
    contents = token.read_bytes()
    attempts = []
    original_connect = wrapper._connect

    async def connect():
        result = await original_connect()
        attempts.append(result["connection"])

    async def advance(_seconds):
        if len(checks) == 0:
            assert attempts == ["failed"] and token.read_bytes() == contents
            assert not upstream.controls
            upstream.rejected = False
        elif len(checks) == 1:
            assert attempts == ["failed"]
            changed = token.with_suffix(".new")
            changed.write_bytes(contents)
            changed.chmod(0o600)
            changed.replace(token)
            assert backend.connection_configuration()["authorizationRevision"] != original
        else:
            assert attempts == ["failed", "connected"]
            raise asyncio.CancelledError
        checks.append(True)

    checks = []
    monkeypatch.setattr(wrapper, "_connect", connect)
    # 只替换本机恢复循环的等待，设备报告与 ASGI 的调度仍使用正式事件循环。
    class Clock:
        sleep = staticmethod(advance)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(backend, "asyncio", Clock())
    try:
        with pytest.raises(asyncio.CancelledError):
            await wrapper.restore_home()
        assert not upstream.controls and token.read_bytes() == contents
    finally:
        # 直接运行恢复循环会启动跨家庭会话的 SDK 心跳。模拟服务退出，连同它一起关闭。
        events = asyncio.Queue()
        events.put_nowait({"type": "lifespan.shutdown"})
        await wrapper({"type": "lifespan"}, events.get, events.put)
        assert events.get_nowait() == {"type": "lifespan.shutdown.complete"}
        assert wrapper.arl_runtime.application.status()["state"] == "closed"


@pytest.mark.asyncio
async def test_desktop_grants_and_exact_action_reach_native_transport_once(desktop):
    backend, wrapper, upstream = desktop
    path = upstream.settings.miloco_config_path
    saved = path.read_bytes()
    base = "/api/home/miloco/devices"
    headers = {"Origin": backend.ORIGIN}
    try:
        async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
            assert (await client.get(base)).status_code == 503
            status = (await client.post("/desktop/connect", headers=headers)).json()
            assert status["homeReadable"] and status["deviceWrites"] == "disabled"
            realm = (await client.get(base)).json()
            iid = "prop.7.1"
            device = base + "/" + upstream.did
            grant_url = device + "/grants/" + iid
            grant = {"enabled": True, "revision": realm["devices"][0]["spec"][iid]["revision"], "scope": realm["scope"]}
            command = {"values": {iid: 4}, "request_id": str(uuid4()), "scope": realm["scope"]}
            assert (await client.post(device + "/control", headers=headers, json=command)).status_code == 403
            assert (await client.put(grant_url, headers={"Origin": "http://different.invalid"}, json=grant)).status_code == 403
            assert (await client.put(grant_url, headers=headers, json=grant)).status_code == 200
            for _ in range(2):
                result = await client.post(device + "/control", headers=headers, json=command)
                assert result.status_code == 200 and result.json()["status"] == "accepted"
            assert (await client.put(grant_url, headers=headers, json={**grant, "enabled": False})).status_code == 200
            assert (await client.post(device + "/control", headers=headers, json={
                **command, "request_id": str(uuid4())})).status_code == 403
        assert len(upstream.controls) == 1
        assert upstream.controls[0]["properties"] == [{"iid": iid, "value": 4}]
        assert path.read_bytes() == saved
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_desktop_home_can_configure_care_archive_through_its_owner_route(desktop, tmp_path):
    backend, wrapper, upstream = desktop
    target = tmp_path / "SYNTHETIC archive"
    target.mkdir()
    path = "/api/archive/care/target"
    headers = {"Origin": backend.ORIGIN}
    try:
        async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
            assert (await client.post("/desktop/connect", headers=headers)).json()["homeReadable"]
            page = await client.get("/")
            assert 'data-console-read-only="true"' in page.text
            assert 'data-care-owner-writes="true"' in page.text
            assert (await client.put(path, json={"path": str(target)})).status_code == 403
            configured = await client.put(path, headers=headers, json={"path": str(target)})
            assert configured.status_code == 200 and configured.json()["destination"] == str(target)
            paused = await client.put(path, headers=headers, json={"path": None})
            assert paused.status_code == 200 and paused.json()["destination"] is None
            assert not upstream.controls
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_desktop_owner_can_save_and_clear_care_sensing_sources(desktop):
    backend, wrapper, upstream = desktop
    path = "/api/archive/care/sensing/wechat"
    origin = {"Origin": backend.ORIGIN}
    payload = {"groups": ["合成照护交接群"]}
    try:
        async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
            assert (await client.post("/desktop/connect", headers=origin)).json()["homeReadable"]
            page = await client.get("/")
            assert 'data-care-owner-writes="true"' in page.text
            assert (await client.get(path)).json() == {"groups": []}
            saved = await client.put(path, headers=origin, json=payload)
            assert saved.status_code == 200 and saved.json() == payload
            assert (await client.get(path)).json() == payload
            assert (await client.put(path, json={"groups": []})).status_code == 403
            assert (await client.put(path, headers={"Origin": "https://example.test"}, json={"groups": []})).status_code == 403
            assert (await client.put(path + "/elsewhere", headers=origin, json={"groups": []})).status_code == 409
            async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(
                    wrapper, client=("192.0.2.10", 22000))) as remote:
                assert (await remote.put(path, headers=origin, json={"groups": []})).status_code == 403
            assert (await client.get(path)).json() == payload
            assert (await client.put(path, headers=origin, json={"groups": []})).json() == {"groups": []}
            assert (await client.get(path)).json() == {"groups": []}
            assert not upstream.controls
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_desktop_owner_can_save_notification_channels_without_exposing_credentials(desktop, tmp_path, monkeypatch):
    backend, wrapper, upstream = desktop
    endpoint = "/api/archive/care/delivery/settings"
    origin = {"Origin": backend.ORIGIN}
    token = "xoxb-synthetic-credential"
    monkeypatch.setenv("FRIDAY_CARE_SLACK_TOKEN", token)
    options = dict(enabled=True, slack_channel="C123SAMPLE", wecom_group="合成家庭群",
                   telegram_chat="@friday_family", telegram_video=True,
                   notion_data_source="d9824bdc-8445-4327-be8b-5b47500af6ce",
                   report_at="07:30:00", open_url="https://friday.example.test/console/",
                   fault_after_seconds=50, request_acknowledgment=["face_obscured"])
    try:
        async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
            assert (await client.post("/desktop/connect", headers=origin)).json()["homeReadable"]
            current = await client.get(endpoint)
            assert current.status_code == 200 and current.json()["enabled"] is False
            assert (await client.put(endpoint, json=options)).status_code == 403
            saved = await client.put(endpoint, headers=origin, json=options)
            assert saved.status_code == 200
            assert all(saved.json()[key] == value for key, value in options.items())
            assert (await client.get(endpoint)).json() == saved.json()
            config_file, = tmp_path.rglob("care-notifications.json")
            assert json.loads(config_file.read_text()) == saved.json()
            assert config_file.stat().st_mode & 0o777 == 0o600
            assert token not in saved.text and token not in config_file.read_text()

            wrong = dict(options, slack_channel="invalid")
            assert (await client.put(endpoint, headers=origin, json=wrong)).status_code == 422
            async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(
                    wrapper, client=("192.0.2.10", 22000))) as remote:
                assert (await remote.put(endpoint, headers=origin, json=dict(options, enabled=False))).status_code == 403
            assert (await client.get(endpoint)).json()["enabled"] is True
            paused = await client.put(endpoint, headers=origin, json=dict(options, enabled=False))
            assert paused.json()["enabled"] is False
            assert (await client.get("/api/archive/care/delivery")).json()["state"] == "disabled"
            assert not upstream.controls
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_legacy_probe_and_oauth_cannot_qualify_a_new_source(desktop, tmp_path):
    backend, wrapper, upstream = desktop
    upstream.settings.miloco_config_path.unlink()
    old = tmp_path / "data/credentials/home-assistant.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"access_token":"synthetic-old-credential"}')
    (tmp_path / "READ-ONLY-HA-STATUS.json").write_text(json.dumps({"failure": "ha_authorization_rejected"}))
    async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
        facts = (await client.get("/desktop/status")).json()
        assert facts["connection"] == "not_connected" and not facts["credentialAvailable"] and facts["failure"] is None
        public = (await client.get("/api/settings/miloco/status")).json()
        assert public["authorization_state"] == "login_required" and not public["home_readable"]
        landing = await client.get("/desktop/authorization")
        assert landing.status_code == 303 and landing.headers["location"] == "/desktop/setup"
        assert "synthetic-old-credential" not in json.dumps([facts, public])
    assert not upstream.requests and old.read_text() == '{"access_token":"synthetic-old-credential"}'


@pytest.mark.asyncio
async def test_adapter_failure_and_recovery_reach_desktop_status_without_another_probe(desktop, monkeypatch):
    backend, wrapper, upstream = desktop
    original = upstream.serve
    outage = None

    async def fail_or_reply(request):
        if outage is not None:
            if outage == 503:
                raise httpx.ConnectError("synthetic-private-upstream-detail", request=request)
            return httpx.Response(outage)
        return await original(request)

    monkeypatch.setattr(upstream, "serve", fail_or_reply)
    token = upstream.settings.miloco_config_path
    saved = token.read_bytes()
    try:
        async with httpx.AsyncClient(base_url=backend.ORIGIN, transport=httpx.ASGITransport(wrapper)) as client:
            status = await client.post("/desktop/connect", headers={"Origin": backend.ORIGIN})
            assert status.json()["homeReadable"]
            for outage, failure in [(401, "miloco_authorization_required"), (403, "miloco_authorization_required"),
                                    (503, "miloco_unavailable")]:
                with pytest.raises(ValueError, match=failure):
                    await wrapper.adapter.snapshot()
                seen = len(upstream.requests)
                for _ in range(2):
                    report = (await client.get("/desktop/status")).json()
                    assert not report["homeReadable"] and report["failure"] == failure
                    assert report["deviceWrites"] == "disabled" and not report["simulated"]
                assert len(upstream.requests) == seen
            export = (await client.get("/api/diagnostics/runtime")).json()
            assert "synthetic-private-upstream-detail" not in json.dumps(export)
            assert [row["code"] for row in export["events"] if row["stage"] == "desktop.health"].count("miloco_unavailable") == 1
            outage = None
            await wrapper.adapter.snapshot()
            assert (await client.get("/desktop/status")).json()["homeReadable"]
        assert not upstream.controls and token.read_bytes() == saved
    finally:
        await wrapper.close()

def test_desktop_reads_the_official_miloco_profile_without_shell(tmp_path, monkeypatch):
    import shlex

    for name in ("MILOCO_HOME", "MILOCO_RUNTIME_ENV", "HERMES_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    pointer = tmp_path / ".config/miloco/default.env"
    pointer.parent.mkdir(parents=True)
    home = tmp_path / "Hermes Miloco"
    pointer.write_text(f"MILOCO_HOME={shlex.quote(str(home))}\nMILOCO_AGENT_PLATFORM=hermes\n")
    settings = SettingsService(tmp_path / "settings.json", token_path=tmp_path / "friday-token.json")
    assert settings.miloco_config_path == home / "config.json"
    explicit = tmp_path / "standalone"
    monkeypatch.setenv("MILOCO_HOME", str(explicit))
    assert settings.miloco_config_path == explicit / "config.json"
    monkeypatch.delenv("MILOCO_HOME")
    pointer.write_text("MILOCO_HOME=/ignored; arbitrary-command\n")
    assert settings.miloco_config_path == tmp_path / ".openclaw/miloco/config.json"

@pytest.mark.asyncio
async def test_cloud_rebind_without_local_credential_rotation(desktop):
    backend, wrapper, upstream = desktop
    revision = backend.connection_configuration()["authorizationRevision"]
    upstream.binding = {"is_bound": False, "auth_state": "degraded", "uid": "private"}
    try:
        await wrapper._restore_revision(revision)
        public = (await wrapper.authorization_status()).body
        assert b"login_required" in public and b"private" not in public
        assert (await wrapper.connect())["failure"] == "miloco_authorization_required"
        assert not upstream.requests
        upstream.binding = {"is_bound": False, "auth_state": "ok"}
        await wrapper._restore_revision(revision)
        assert not upstream.requests
        upstream.binding["is_bound"] = True
        await wrapper._restore_revision(revision)
        assert (await wrapper.status())["homeReadable"]
        assert backend.connection_configuration()["authorizationRevision"] == revision
        owner = wrapper.inner
        upstream.binding["auth_state"] = "degraded"
        await wrapper._restore_revision(revision)
        assert b"renewal_rejected" in (await wrapper.authorization_status()).body
        upstream.binding["is_bound"] = False
        await wrapper._restore_revision(revision)
        assert not (await wrapper.status())["homeReadable"]
        seen = len(upstream.requests)
        upstream.binding = {"is_bound": True, "auth_state": "ok"}
        await wrapper._restore_revision(revision)
        assert (await wrapper.status())["homeReadable"]
        assert len(upstream.requests) > seen
        assert wrapper.inner is owner and not upstream.controls
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_transient_negative_binding_is_not_a_login_refusal(desktop):
    backend, wrapper, upstream = desktop
    upstream.binding = {"is_bound": False, "auth_state": "ok"}
    try:
        await wrapper._restore_revision(backend.connection_configuration()["authorizationRevision"])
        assert (await wrapper.status())["homeReadable"] and not upstream.controls
    finally:
        await wrapper.close()


@pytest.mark.asyncio
async def test_desktop_reuses_structure_but_never_polls_devices_on_background_restore(desktop):
    backend, wrapper, upstream = desktop
    _, adapter, first = await backend.real_adapter()
    try:
        assert first.devices and not adapter.display.task and not adapter.display.samples
        assert not any(r.endswith(("/status", "/status-batch")) for r in upstream.requests)
        before = len(upstream.requests)
        again, _ = await adapter.display_snapshot(warm=False, reuse=True)
        assert len(upstream.requests) > before
        assert first.devices[0] is again.devices[0]
        assert not adapter.display.task and not upstream.controls
    finally:
        await adapter.close()
        await wrapper.close()
