"""Demo-owned preset search. Native patrol/tracking are disabled during the lease.

Video and decisions stay local. This prototype's small control messages use the
official MiOT HTTP API; an acknowledgement is never proof of physical movement.
"""

import asyncio
import base64
import fcntl
import json
import logging
import math
import os
import secrets
import stat
import time

from homeplane.embodied.camera_provenance import camera_source_context
from homeplane.embodied.camera_state import RELEASED, atomic, read_lease
from homeplane.embodied.paths import PRIVATE, camera, camera_storage

FLAGS = dict.fromkeys(('cruise', 'human_tracking', 'pet_tracking', 'human_close_up'))
logging.getLogger("miot").setLevel(logging.CRITICAL)


def alive(pid):
    try:
        if isinstance(pid, bool) or int(pid) <= 0:return False
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True


class Transport:
    def __init__(self, camera_id=None, *, session=None, http_factory=None):
        from .miot_spec import camera_properties

        selected = camera(camera_id)
        self.selected = selected
        self.source_context = camera_source_context(selected)
        self.refs = camera_properties(selected)
        self.did = selected["device"]["did"]
        self.region = selected.get('region', 'cn')
        if session is None:
            from .miot_session import MiSession
            session = MiSession(PRIVATE)
        self.session = session
        self.http_factory = http_factory or session.http
        self.api, self._token, self._closed = None, None, False
        self._io_lock = asyncio.Lock()

    async def _current_api(self):
        if self._closed:
            raise RuntimeError("camera_transport_closed")
        # Reuse the existing saved grant/renewal owner. A new transport does not
        # log in, open a camera, widen its scope, or replay an earlier write.
        saved = await self.session.current()
        token = saved.get("access_token")
        if not token or saved.get("cloud_server", self.region) != self.region:
            raise RuntimeError("camera_authorization_changed")
        if self.api is None or self._token != token:
            if self.api is not None:
                await self.api.deinit_async()
                self.api, self._token = None, None
            self.api = self.http_factory(cloud_server=self.region, access_token=token)
            self._token = token
        return self.api

    async def read(self):
        from miot.types import MIoTGetPropertyParam

        async with self._io_lock, asyncio.timeout(18):
            api = await self._current_api()
            result = await api.get_props_async(
                [MIoTGetPropertyParam(did=self.did, siid=s, piid=p) for s, p in self.refs.values()]
            )
        values = {}
        for name, (siid, piid) in self.refs.items():
            rows = [r for r in result if isinstance(r, dict)
                    and str(r.get("did")) == str(self.did)
                    and (r.get("siid"), r.get("piid")) == (siid, piid)]
            if len(rows) != 1 or type(rows[0].get("code")) is not int or rows[0]["code"] != 0:
                raise RuntimeError("incomplete_camera_readback")
            values[name] = rows[0].get("value")
        return values

    async def write(self, name, value):
        from miot.types import MIoTSetPropertyParam

        if name not in FLAGS and name not in ("active_preset", "camera_power"):
            raise ValueError("property_not_allowed")
        s, p = self.refs[name]
        async with self._io_lock, asyncio.timeout(12):
            api = await self._current_api()
            result = await api.set_prop_async(
                MIoTSetPropertyParam(did=self.did, siid=s, piid=p, value=value))
        if result.get("code") != 0:
            raise RuntimeError("camera_write_code_" + str(result.get("code")))
        return {"code": 0, "property": name, "value": value}

    async def recall(self, preset, before_send):
        from .miloco_preset import recall

        async with self._io_lock:
            if self._closed:
                raise RuntimeError("camera_transport_closed")
            await recall(self.selected, self.refs, preset, before_send)

    async def close(self):
        async with self._io_lock:
            self._closed = True
            if self.api is not None:
                await self.api.deinit_async()
                self.api, self._token = None, None


class CameraLease:
    def __init__(self, transport, path=None, initial_baseline=None, *, open_privacy=False, restore_native=True,
                 restore_view=True):
        self.io = transport
        self.open_privacy = open_privacy
        # Retain the old argument for callers, but leases always restore their
        # original flags. Permanent vendor-tracking suppression is unsupported.
        self.restore_native = True
        self.restore_view = restore_view
        self.path = path if path is not None else camera_storage() / 'ptz-lease.json'
        self.initial_baseline = initial_baseline
        self.snapshot = None
        self.presets = []
        self.active = None
        self.events = []
        self.lock_fd = None

    @property
    def flags(self):
        refs = getattr(self.io, 'refs', None)
        return tuple(flag for flag in FLAGS if flag != 'human_close_up' or not isinstance(refs, dict) or flag in refs)

    def claim(self):
        if self.lock_fd is not None:return
        fd = os.open(self.path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError('invalid_camera_lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RuntimeError('camera_owned_by_live_process') from None
        except BaseException:
            os.close(fd)
            raise
        self.lock_fd = fd

    def unclaim(self):
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def event(self, kind, **fields):
        self.events.append(dict(at=time.time(), event=kind, **fields))
        self.events = self.events[-100:]
        if self.snapshot:
            self.snapshot["events"] = self.events
            atomic(self.path, self.snapshot)

    @staticmethod
    def _matches(result, expected):
        return all(type(result.get(k)) is type(v) and result[k] == v for k, v in expected.items())

    async def read_until(self, expected, seconds=5, *, verify_control=False):
        deadline = time.monotonic() + seconds
        while True:
            result = await self.io.read()
            if verify_control:
                self._verify_control(result)
            if expected.get("camera_power") is True and result.get("camera_power") is not True:
                raise RuntimeError("privacy_shutter_closed" if result.get("camera_power") is False
                                   else "camera_state_unavailable")
            if self._matches(result, expected):
                return result
            if time.monotonic() >= deadline:
                raise RuntimeError("camera_readback_timeout")
            await asyncio.sleep(0.4)

    async def acquire(self):
        self.claim()
        try:
            await self._acquire()
        except BaseException:
            self.unclaim()
            raise

    async def _acquire(self):
        prior = {}
        if self.path.exists():
            prior = read_lease(self.path)
            if prior.get("status") not in RELEASED:
                # Version 2 uses the OS lock, which survives PID reuse safely.
                if prior.get('version', 1) < 2 and alive(prior.get("pid")) and prior.get("pid") != os.getpid():
                    raise RuntimeError("camera_owned_by_live_process")
                self.snapshot = prior
                self.events = prior.get("events", [])
                if not await self._restore():
                    raise RuntimeError("previous_restore_pending")
        before = await self.io.read()
        if before.get('camera_power') is not True:
            raise RuntimeError('privacy_shutter_closed')
        flags = self.flags
        original = {k: before[k] for k in flags}
        if any(type(value) is not bool for value in original.values()):
            raise RuntimeError('incomplete_camera_readback')
        source = getattr(self.io, "source_context", None)
        if prior.get("status") == "privacy_released" and source and prior.get("source_context") == source:
            # 仅继承本镜头原先开启、被本地接管暂时关闭的开关。不继承旧预置位或开镜意图。
            for name in flags:
                if prior.get("deferred_native", {}).get(name) is True and before[name] is False:
                    original[name] = True
        original["camera_power"] = True
        if self.initial_baseline and not self.path.exists():
            original.update(self.initial_baseline)
        self.snapshot = {
            "version": 2,
            "lease_id": secrets.token_hex(16),
            "source_context": source,
            "owner_token": os.environ.get('FRIDAY_CAMERA_OWNER'),
            "pid": os.getpid(),
            "status": "acquiring",
            "acquired_at": time.time(),
            "before": original,
            "observed_before": {k: before[k] for k in flags},
            "return_preset": before["active_preset"],
            "restore_view": self.restore_view,
            "restore_native": True,
        }
        self.events = []
        atomic(self.path, self.snapshot)
        try:
            current = before
            for name in flags:
                if current.get(name) is True:
                    await self.io.write(name, False)
                    current = await self.io.read()
                    if current.get("camera_power") is not True:
                        raise RuntimeError("privacy_shutter_closed" if current.get("camera_power") is False
                                           else "camera_state_unavailable")
            expected = {name: False for name in flags}
            expected["camera_power"] = True
            after = (current if current is not before and self._matches(current, expected)
                     else await self.read_until(expected))
            raw = after["presets"]
            raw = json.loads(raw) if isinstance(raw, str) else raw
            for p in raw:
                p = dict(p)
                try:
                    p["name"] = base64.b64decode(p["name"]).decode()
                except (ValueError, UnicodeError):
                    pass
                self.presets.append(p)
            self.active = after["active_preset"]
            self.snapshot["status"] = "owned"
            self.event("acquired", disabled=list(flags))
        except BaseException as error:
            if str(error) == "privacy_shutter_closed":
                self._release_closed(dict.fromkeys(flags, False), flags)
            else:
                await self._restore()
            raise

    async def require_cruise_control(self):
        """发送 Friday 巡航步进前重新确认米家自动转向的所有权。"""
        if self.lock_fd is None or not self.snapshot or self.snapshot.get('status') != 'owned':
            raise RuntimeError('camera_not_owned')
        self._verify_control(await self.io.read())

    def _verify_control(self, current):
        if self.lock_fd is None or not self.snapshot or self.snapshot.get('status') != 'owned':
            raise RuntimeError('camera_not_owned')
        if current.get('camera_power') is False:
            self._release_closed(current, self.flags)
            raise RuntimeError('privacy_shutter_closed')
        flags = self.flags
        if current.get('camera_power') is not True or any(type(current.get(flag)) is not bool for flag in flags):
            raise RuntimeError('camera_state_unavailable')
        if any(current[flag] for flag in flags):
            raise RuntimeError('native_camera_control_active')

    async def move(self, preset):
        await self.require_cruise_control()
        # Existing favourite IDs only. Never modify the household's preset definitions.
        if preset not in {p["idx"] for p in self.presets}:
            raise ValueError("unknown_preset")
        began = time.monotonic()
        await self.io.write("active_preset", int(preset))
        self.event("preset_command_accepted", preset=preset)
        await self.read_until({"active_preset": preset}, verify_control=True)
        self.active = preset
        self.event("preset_acknowledged", preset=preset, latency_ms=round((time.monotonic() - began) * 1000))

    async def recall(self, preset, before_send):
        if preset not in {row["idx"] for row in self.presets} or type(preset) is not int:
            raise ValueError("unknown_preset")
        began = time.monotonic()

        def dispatch():
            if self.lock_fd is None or not self.snapshot or self.snapshot.get("status") != "owned":
                raise RuntimeError("camera_not_owned")
            before_send()
            self.event("preset_command_start", preset=preset)

        await self.require_cruise_control()
        await self.io.recall(preset, dispatch)
        self.event("preset_command_accepted", preset=preset, transport="miloco")
        await self.read_until({"active_preset": preset}, verify_control=True)
        self.active = preset
        self.event("preset_acknowledged", preset=preset, latency_ms=round((time.monotonic() - began) * 1000))

    async def release(self, *, shutter_closed=False):
        try:
            if self.snapshot and self.snapshot.get('status') not in RELEASED:
                self.claim()
                current = read_lease(self.path)
                if current.get('lease_id') != self.snapshot.get('lease_id'):
                    raise RuntimeError('stale_camera_lease')
                if current.get("status") in RELEASED:
                    self.snapshot = current
                    return True
                # 采集侧已读回遮蔽，不能用另一条可能滞后的状态再次恢复控制。
                if shutter_closed and self.snapshot.get("status") == "owned":
                    return self._release_closed(dict.fromkeys(self.flags, False), self.flags)
                return await self._restore()
            return True
        finally:
            self.unclaim()

    def _release_closed(self, current, flags):
        """确认遮蔽即交还控制，不向遮蔽中的设备写入开关、位置或电源。"""
        original = self.snapshot["before"]
        deferred = {k: True for k in flags if original[k] is True and current.get(k) is False}
        self.snapshot.update(status="privacy_released", restore_errors=[], deferred_native=deferred,
                             source_context=getattr(self.io, "source_context", None),
                             manual_preview_close_preserved=True, restore_view=False)
        self.event("privacy_released", deferred=len(deferred))
        return True

    async def _restore(self):
        if not self.snapshot or self.snapshot.get("status") in RELEASED:
            return True
        before = self.snapshot.get("before", {})
        flags = tuple(name for name in self.flags if name != "human_close_up" or name in before)
        if any(type(before.get(name)) is not bool for name in flags):
            raise ValueError("invalid_camera_lease")
        self.snapshot.update(restore_native=True, status="restoring")
        atomic(self.path, self.snapshot)
        errors = []
        current = {}

        async def refresh():
            nonlocal current
            current = await self.io.read()
            if current.get("camera_power") is not True:
                raise RuntimeError("privacy_shutter_closed" if current.get("camera_power") is False
                                   else "camera_state_unavailable")

        async def write(name, value):
            try:
                await self.io.write(name, value)
            except Exception as error:
                errors.append(name + ":" + type(error).__name__)
            # 一次写入期间也可能发生隐私切换。后续动作不能沿用第一次读数。
            await refresh()

        try:
            if self.snapshot.get("source_context") not in (None, getattr(self.io, "source_context", None)):
                raise ValueError("camera_source_changed")
            await refresh()
            expected = {name: before[name] for name in flags}
            if self.snapshot.get("restore_view", True):
                for name in ("cruise", "human_tracking", "pet_tracking"):
                    if current.get(name) is True:
                        await write(name, False)
                if (not errors and all(current.get(k) is False for k in ("cruise", "human_tracking", "pet_tracking"))
                        and current.get("active_preset") != self.snapshot["return_preset"]):
                    await write("active_preset", self.snapshot["return_preset"])
                    expected["active_preset"] = self.snapshot["return_preset"]
            for name in reversed(flags):
                if current.get(name) is not before[name]:
                    await write(name, before[name])
            expected["camera_power"] = True
            if before.get("camera_power") is False:
                # 兼容旧版临时开镜。新的明确开启指令优先，绝不代用户重新开启。
                intent_path = self.path.parent / "power-intent.json"
                intent = read_lease(intent_path) if intent_path.exists() else {}
                if (intent.get("enabled") is True and type(intent.get("at")) in (int, float)
                        and intent["at"] > self.snapshot.get("acquired_at", 0)):
                    self.snapshot["newer_explicit_open_preserved"] = True
                else:
                    await self.io.write("camera_power", False)
                    expected["camera_power"] = False
            if not errors:
                result = current if self._matches(current, expected) else await self.read_until(expected)
                self.snapshot["restored_readback"] = {k: result[k] for k in expected}
        except Exception as error:
            if current.get("camera_power") is False:
                return self._release_closed(current, flags)
            if str(error) == "privacy_shutter_closed":
                return self._release_closed(dict(current, camera_power=False), flags)
            errors.append("camera_readback_unavailable")
        self.snapshot.update(status="restore_pending" if errors else "restored", restore_errors=errors)
        self.event("restore", ok=not errors)
        return not errors


class SearchPlanner:
    """No native tracking: local detections pause or advance our own view search."""

    def __init__(self, presets, now, current):
        self.ids = [p["idx"] for p in presets]
        self.current = current
        self.last_move = now
        self.last_person = now
        self.person_since = None
        self.mode = "auto"
        self.intent_revision = 0
        self.intent_status = 'default'
        self.phase = "observing"
        self.reason = "启动观察"
        self.visited = set()
        self.views = {}
        self.edge_since = None

    def choose(self, state, now, reference=None):
        if self.mode == "hold":
            self.phase = "held"
            self.reason = "手动停留"
            return None
        if state.get("status") != "live" or now - state.get("_local_received", now) > 1.5:
            self.phase = "waiting_video"
            self.reason = "等待新鲜画面"
            return None
        reg = (state.get("room") or {}).get("registration") or {}
        if reg.get("status") in ("moving", "settling") or now - self.last_move < 3:
            self.phase = "settling"
            self.reason = "等待镜头稳定"
            return None
        if reference and reg.get("status") == "locked":
            self.views[self.current] = reference
        people = state.get("people", [])
        if not people:
            scene = state.get("scene") or {}
            if time.time() - scene.get("observed_at", 0) < 1.2:
                people = [
                    o
                    for o in scene.get("objects", [])
                    if o.get("class") == "person" and o.get("confidence", 0) >= 0.5
                ]
        if any(len(h.get("joints", {})) >= 12 for h in state.get("hands", [])):
            self.last_person = now
            self.phase = "observing"
            self.reason = "手部可见，保持识别"
            return None
        if people:
            self.last_person = now
            self.person_since = self.person_since or now
            self.phase = "observing"
            self.reason = "玩家可见，保持识别"
            if state.get("hands") or len(people) > 1:
                self.edge_since = None
                return None
            p = people[0]
            b = p["box"]
            x = b["x"] + b["w"] / 2
            if 0.12 < x < 0.88:
                self.edge_since = None
                return None
            self.edge_since = self.edge_since or now
            if now - self.edge_since < 2 or now - self.last_move < 6:
                return None
            # Move only to another *observed* view that centers this same reference ray.
            if reference and reference.get("target"):
                target = reference["target"]
                here = math.dist(target, reference["center"])
                ranked = [
                    (math.dist(target, v["center"]), k) for k, v in self.views.items() if k != self.current
                ]
                distance, k = min(ranked, default=(math.inf, None))
                if k is not None and distance < here * 0.65:
                    self.phase = "following"
                    self.reason = "切换到更居中的已知视角"
                    return k
            self.reason = "玩家临近边缘，尚无更佳已知视角"
            return None
        self.person_since = None
        self.edge_since = None
        if now - self.last_person < 8 or now - self.last_move < 12:
            self.phase = "observing"
            self.reason = "短暂丢失，保留当前视角"
            return None
        self.phase = "searching"
        self.reason = "无人可见，分区搜索"
        if self.mode == "survey" and len(self.visited) >= len(self.ids):
            self.mode = "hold"
            self.phase = "held"
            self.reason = "一轮分区搜索完成"
            return None
        index = (self.ids.index(self.current) + 1) if self.current in self.ids else 0
        return self.ids[index % len(self.ids)] if self.ids else None

    def moved(self, k, now):
        self.current = k
        self.last_move = now
        self.visited.add(k)

    def public(self, presets):
        return {
            "owner": "friday",
            "mode": self.mode,
            "intent_status": self.intent_status,
            "phase": self.phase,
            "reason": self.reason,
            "preset": self.current,
            "preset_name": next((p["name"] for p in presets if p["idx"] == self.current), "当前视角"),
            "presets": [{"id": p["idx"], "name": p["name"]} for p in presets],
            "native_tracking": False,
            "native_patrol": False,
            "control_transport": "MiOT HTTP",
            "known_views": len(self.views),
        }


class LocalFollower:
    """Image-feedback controller. One bounded impulse, then wait for settling.

    C700 impulses are relatively large, so use a wide dead band and no backlog.
    Horizontal-only following preserves the calibrated pitch and floor visibility.
    """

    def __init__(self):
        self.last = -10.0
        self.edge_since = None
        self.last_direction = None

    def choose(self, state, now):
        if state.get("status") != "live" or now - state.get("_local_received", now) > 1.5:
            return None
        if (state.get("room") or {}).get("registration", {}).get("status") != "locked":
            self.edge_since = None
            return None
        people = state.get("people", [])
        if not people:
            self.edge_since = None
            return None
        left = min(p["box"]["x"] for p in people)
        right = max(p["box"]["x"] + p["box"]["w"] for p in people)
        # Never center one person at the expense of clipping another visible player.
        if len(people) > 1 and right - left > 0.65:
            self.edge_since = None
            return None
        if (
            (state.get("game") or {}).get("status") in ("playing", "calibrating")
            and left > 0.04
            and right < 0.96
        ):
            self.edge_since = None
            return None
        error = (left + right) / 2 - 0.5
        if abs(error) < 0.22:
            self.edge_since = None
            return None
        direction = "right" if error > 0 else "left"
        if direction != self.last_direction:
            self.edge_since = now
        self.last_direction = direction
        self.edge_since = self.edge_since or now
        if now - self.edge_since < 0.5 or now - self.last < 2:
            return None
        return direction

    def sent(self, now):
        self.last = now
        self.edge_since = None


async def restore_camera(camera_id=None, *, path=None, owner_token=None, transport_factory=Transport):
    path = path if path is not None else camera_storage(camera_id) / 'ptz-lease.json'
    if not path.exists():return True
    lease = CameraLease(None, path)
    lease.claim()
    io = None
    try:
        data = read_lease(path)
        if data.get('status') in RELEASED or owner_token is not None and data.get('owner_token') != owner_token:
            return True
        if data.get('version', 1) < 2 and alive(data.get('pid')):
            raise RuntimeError('camera_owner_still_running')
        io = transport_factory(camera_id)
        lease.io, lease.snapshot, lease.events = io, data, data.get('events', [])
        return await lease._restore()
    finally:
        try:
            if io is not None:await asyncio.wait_for(io.close(), 5)
        finally:lease.unclaim()


async def restore_only():
    ok = await restore_camera()
    print(json.dumps({'camera_settings_restored': ok}))
    if not ok:raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(restore_only())
