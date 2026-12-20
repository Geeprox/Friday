"""从订阅入口验证目录恢复。所有 HTTP 请求使用内存传输。"""
import asyncio

import httpx
import pytest

from tests.miloco_household_fixture import Household
from homeplane.miloco_protocol import MilocoError


class Directory(Household):
    def __init__(self, root):
        super().__init__(root, ["light", "switch", "fan"])
        self.row("light")["online"] = False
        self.refreshes = 0
        self.requests = []
        self.frames = asyncio.Queue()
        self.refreshed = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.failures = 0
        self.recover = True
        self.bound = True

    async def serve(self, req):
        route = req.url.path.removeprefix("/api/miot/")
        self.requests.append((req.method, route))
        if route == "refresh_miot_devices":
            assert req.method == "GET" and not req.content and not req.url.query
            self.refreshes += 1
            self.refreshed.set()
            await self.release.wait()
            if self.failures:
                self.failures -= 1
                return httpx.Response(503)
            if self.recover:
                for row in self.rows:
                    row["online"] = True
            return httpx.Response(200, json={"code": 0, "data": True})
        if route == "status":
            return httpx.Response(200, json={"code": 0, "data": {
                "is_bound": self.bound, "auth_state": "ok" if self.bound else "degraded"}})
        response = await super().serve(req)
        if route == "device_list":
            payload = response.json()
            for d in payload["data"]:
                d["online"] = self.row(d["did"])["online"]
            return httpx.Response(200, json=payload)
        return response

    async def changes(self):
        while True:
            frame, accepted = await self.frames.get()
            yield frame
            accepted.set()

    async def emit(self, kind, **extra):
        self.seq += 1
        accepted = asyncio.Event()
        await self.frames.put((dict(kind=kind, stream_id="live", seq=self.seq, scope=self.adapter.scope,
                                    **extra), accepted))
        await asyncio.wait_for(accepted.wait(), 2)

    async def open(self, connected=True):
        await self.emit("open", cloud_connected=connected, property_reports="miot_proxy")


@pytest.fixture
async def directory(tmp_path, monkeypatch):
    monkeypatch.setattr("homeplane.embodied.paths.configuration", lambda: {"cameras": []})
    h = Directory(tmp_path)
    try:
        await h.grants()
        await h.adapter.display_snapshot(warm=False)
        await h.adapter.subscribe(event_sink=h.core.store.append_events)
        yield h
    finally:
        await h.adapter.close()
        h.core.store.close()


@pytest.mark.asyncio
async def test_stale_roster_recovers_without_polling_hardware_or_replaying_commands(directory):
    h = directory
    await h.open()
    signal = h.adapter.display.changed
    await asyncio.wait_for(signal.wait(), 4)
    assert h.refreshes == 1 and not h.calls
    assert all(method == "GET" and route in {"home", "device_list", "user_info", "status",
                                              "refresh_miot_devices"} for method, route in h.requests)
    _, controls = await h.adapter.display_snapshot(warm=False)
    assert next(t for t in controls.values() if t.did == "light").online
    assert h.adapter.connection_id == "live"
    assert not h.adapter.display.samples


@pytest.fixture
def quick(monkeypatch):
    from homeplane import miloco_directory as recovery
    monkeypatch.setattr(recovery, "SETTLE", .02)
    monkeypatch.setattr(recovery, "MIN_INTERVAL", .01)
    monkeypatch.setattr(recovery, "RECHECK", (.04, 60))


@pytest.mark.asyncio
async def test_cloud_gap_reconnect_and_retry_do_not_block_the_subscription(directory, quick):
    h = directory
    await h.open(connected=False)
    await asyncio.sleep(.06)
    assert h.refreshes == 0
    await h.emit("gap", reason="cloud_reconnected")
    h.failures = 1
    await h.open()
    signal = h.adapter.display.changed
    await asyncio.wait_for(signal.wait(), 2)
    assert h.refreshes == 2 and h.adapter.health()["continuous_subscription"]
    await asyncio.sleep(.08)
    assert h.refreshes == 2 and not h.calls
    assert all(method == "GET" for method, _ in h.requests)


@pytest.mark.asyncio
async def test_healthy_directory_idle_then_many_offline_events_coalesce(directory, quick):
    h = directory
    h.row("light")["online"] = True
    await h.open()
    await asyncio.sleep(.06)
    assert not h.refreshes
    for did in ["light", "switch", "fan", "switch"]:
        await h.emit("availability", did=did, online=False)
    assert h.adapter.display.blocked == {"light", "switch", "fan"}
    await asyncio.wait_for(h.adapter.display.changed.wait(), 2)
    assert not h.adapter.display.blocked and h.refreshes == 1
    assert not h.adapter.display.samples and not h.calls


@pytest.mark.asyncio
async def test_late_reply_does_not_clear_newer_offline_event_or_stop_another_read(directory, quick):
    h = directory
    h.release.clear()
    await h.open()
    await asyncio.wait_for(h.refreshed.wait(), 2)
    await h.emit("availability", did="switch", online=False)
    await asyncio.wait_for(h.adapter.display_snapshot(warm=False), 2)
    assert not h.release.is_set() and "switch" in h.adapter.display.blocked
    h.release.set()
    await asyncio.wait_for(h.adapter.display.changed.wait(), 2)
    assert h.refreshes == 2 and not h.adapter.display.blocked


@pytest.mark.asyncio
async def test_new_outage_interrupts_long_backoff_and_closing_cancels_wait(directory, quick, monkeypatch):
    from homeplane import miloco_directory as recovery
    monkeypatch.setattr(recovery, "RECHECK", (60,))
    h = directory
    h.recover = False
    await h.open()
    await asyncio.wait_for(h.refreshed.wait(), 2)
    await asyncio.sleep(.06)
    assert h.refreshes == 1
    h.refreshed.clear()
    h.release.clear()
    await h.emit("availability", did="fan", online=False)
    await asyncio.wait_for(h.refreshed.wait(), 2)
    await asyncio.wait_for(h.adapter.close(), 2)
    assert h.refreshes == 2 and h.row("light")["online"] is False
    assert not any(t.get_name() == "miloco-directory-recovery" for t in asyncio.all_tasks())


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["token", "account", "home", "auth", "generation", "malformed"])
async def test_refresh_rejects_stale_identity_and_invalid_status(directory, case):
    h = directory
    if case == "token":
        h.settings.miloco_config_path.write_text('{"server":{"token":"new-synthetic-token"}}')
    elif case == "account":
        h.uid = "other"
    elif case == "home":
        h.home = "other"
    elif case == "auth":
        h.bound = False
    elif case == "malformed":
        h.recover = False
        h.row("light")["online"] = 1
    elif case == "generation":
        h.release.clear()
    task = asyncio.create_task(h.devices.refresh_directory(h.adapter.scope))
    if case == "generation":
        await asyncio.wait_for(h.refreshed.wait(), 2)
        h.devices.invalidate_stream()
        h.release.set()
    with pytest.raises(MilocoError):
        await task
    assert h.refreshes == int(case in {"generation", "malformed"})
    assert not h.calls


@pytest.mark.asyncio
async def test_recovered_switch_requires_new_attributes_before_use(directory, quick):
    h = directory
    await h.open()
    await asyncio.wait_for(h.adapter.display.changed.wait(), 2)
    # 目录恢复只能开启补读，旧页上的开关读数不作为新设备状态。
    _, controls = await h.adapter.display_snapshot(warm=True)
    light = next(t for t in controls.values() if t.did == "light")
    assert not light.raw
    await h.adapter.display.task
    _, controls = await h.adapter.display_snapshot(warm=False)
    fresh = next(t for t in controls.values() if t.did == "light")
    assert fresh.online and fresh.raw["prop.7.1"] is False
    assert not light.raw and not h.calls


@pytest.mark.asyncio
async def test_gap_cancels_outstanding_refresh_before_replacing_stream(directory, quick):
    h = directory
    h.release.clear()
    await h.open()
    await asyncio.wait_for(h.refreshed.wait(), 2)
    await h.emit("gap", reason="cloud_disconnected")
    assert not h.adapter.connection_id and not h.adapter.display.samples
    h.release.set()
    await h.open(connected=False)
    await asyncio.sleep(.06)
    assert h.refreshes == 1 and not h.row("light")["online"]
    h.refreshed.clear()
    await h.emit("gap", reason="cloud_reconnected")
    await h.open()
    await asyncio.wait_for(h.adapter.display.changed.wait(), 2)
    assert h.refreshes == 2 and h.row("light")["online"]
    assert not h.calls
