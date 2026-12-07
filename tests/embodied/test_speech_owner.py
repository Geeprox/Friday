"""Owned speech with actual HTTP/parser/producer paths and silent transports."""

import asyncio
import json
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from homeplane.embodied import airplay, panel_speech, speech, synthesis
from homeplane.werewolf_effects import HostEffects
from homeplane.werewolf_service import Join, WerewolfService
from tests.test_miloco_devices import Upstream
from tests.test_werewolf_service import SilentLights


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    fixture = Upstream(tmp_path)
    fixture.spec["action.7.1"].update(type_name="play-text", service_type_name="intelligent-speaker")
    fixture.spec["action.7.2"] = {**fixture.spec["action.7.1"], "type_name": "execute-text-directive"}
    await fixture.grant(await fixture.devices.catalog(), "action.7.1")
    [choice] = await panel_speech.panels(fixture.devices)
    config = {"speech_output": "panel", "speaker_miloco": choice["target"]}
    for module in (speech, synthesis, airplay, panel_speech):
        monkeypatch.setattr(module, "PRIVATE", tmp_path)
    for module in (speech, airplay):
        monkeypatch.setattr(module, "configuration", lambda: dict(config))
    monkeypatch.setattr(speech, "VOICE_PAUSED", tmp_path / "voice-paused")
    monkeypatch.setattr(synthesis, "DATA", tmp_path)
    monkeypatch.setattr(synthesis, "_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(airplay, "_play_lock", asyncio.Lock())
    state = SimpleNamespace(
        config=config,
        private=tmp_path,
        fixture=fixture,
        active=fixture.devices,
        calls=[],
        hook=None,
        audio=tmp_path / "SYNTHETIC.wav",
    )

    async def handle(request):
        if request.method == "POST":
            state.calls.append(request)
            if state.hook:
                result = await state.hook(request)
                if result is not None:
                    return result
        return await fixture.serve(request)

    fixture.settings.transport = httpx.MockTransport(handle)
    state.speaker = lambda: speech.Speaker(lambda: state.active)

    async def synth(text, **options):
        state.audio.write_bytes(b"SYNTHETIC audio")
        return state.audio, "fixture"

    state.synthesizer = synth
    return state


@pytest.mark.asyncio
async def test_panel_dispatches_only_native_granted_play_text(rig, monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", Mock(side_effect=AssertionError("unowned thread")))
    result = await rig.speaker().say("合成主持语句")
    assert result["status"] == "accepted" and result["physical_audio_verified"] is False
    assert json.loads(rig.calls[0].content) == {
        "type": "call_action",
        "iid": "action.7.1",
        "params": ["合成主持语句"],
    }
    assert len(rig.calls) == 1
    rig.fixture.spec["action.7.1"]["type_name"] = "execute-text-directive"
    assert (await rig.speaker().say("下一句"))["status"] == "unavailable"
    assert len(rig.calls) == 1


@pytest.mark.asyncio
async def test_expired_scope_never_starts_an_output(rig):
    assert (await rig.speaker().say("合成主持语句", current=lambda: False))["status"] == "expired"
    assert not rig.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["scope", "selection", "owner"])
async def test_revoked_owner_or_changed_selection_cannot_send_after_discovery(rig, change):
    current = [True]
    async with rig.fixture.devices._catalog_lock:
        work = asyncio.create_task(rig.speaker().say("合成主持语句", current=lambda: current[0]))
        await asyncio.sleep(0.02)
        if change == "scope":
            current[0] = False
        if change == "selection":
            rig.config["speaker_miloco"] = {**rig.config["speaker_miloco"], "did": "other"}
        if change == "owner":
            rig.active = None
    assert (await asyncio.wait_for(work, 1))["status"] == "expired"
    assert not rig.calls


@pytest.mark.asyncio
async def test_cancelled_send_retains_output_slot_until_actual_transport_cleanup(rig):
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hook(request):
        if not entered.is_set():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
                raise

    rig.hook = hook
    task = asyncio.create_task(rig.speaker().say("合成主持语句"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.wait_for(cleaning.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await rig.speaker().say("下一句"))["status"] == "busy"
        assert len(rig.calls) == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.02)
    assert (await rig.speaker().say("下一句"))["status"] == "accepted"


@pytest.mark.asyncio
async def test_partial_device_response_is_not_reported_as_completed(rig):
    async def broken(request):
        return httpx.Response(200, json={"code": 0, "data": {}})

    rig.hook = broken
    result = await rig.speaker().say("合成主持语句")
    assert result["status"] == "unconfirmed"
    assert "http" not in str(result) and "合成主持语句" not in str(result)


@pytest.mark.asyncio
async def test_old_notify_and_media_targets_cannot_enable_different_speaker(rig):
    del rig.config["speaker_miloco"]
    rig.config["speaker_notify"] = "notify.synthetic"
    for mode in ("panel", "jbl", "media_player"):
        rig.config["speech_output"] = mode
        assert (await rig.speaker().say("合成主持语句"))["status"] == "unavailable"
    assert not rig.calls


@pytest.mark.asyncio
async def test_local_speech_completion_releases_owned_wav(rig, monkeypatch):
    rig.config["speech_output"] = "local"
    monkeypatch.setattr(synthesis, "synthesize", rig.synthesizer)
    monkeypatch.setattr(synthesis, "SPEECH_PLATFORM", "darwin")
    calls = []

    class Child:
        reaper = None

        def __init__(self, command, slots):
            calls.append(command)

        async def start(self):
            return SimpleNamespace(wait=AsyncMock(return_value=0))

        async def close(self):
            calls.append("closed")

    monkeypatch.setattr(synthesis, "LocalChild", Child)
    result = await rig.speaker().say("合成主持语句")
    assert (
        result["status"] == "accepted"
        and result["backend_completed"]
        and not result["physical_audio_verified"]
    )
    assert calls == [("/usr/bin/afplay", str(rig.audio)), "closed"] and not rig.audio.exists()
    assert not rig.calls


@pytest.mark.asyncio
async def test_homepod_stream_is_owned_and_revoked_without_optional_runtime(rig, monkeypatch):
    target = rig.private / "homepod.json"
    target.write_text(json.dumps(dict(host="192.168.50.123", identifier="SYNTHETIC-homepod")))
    target.chmod(0o600)
    rig.config["speech_output"] = "homepod"
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def stream(path):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    device = SimpleNamespace(stream=SimpleNamespace(stream_file=stream))
    closed = []

    @asynccontextmanager
    async def receiver():
        try:
            yield device
        finally:
            closed.append(True)

    monkeypatch.setattr(airplay, "_receiver", receiver)
    monkeypatch.setattr(airplay, "status", lambda: dict(configured=True, dependency_available=True))
    monkeypatch.setattr(airplay, "_availability", AsyncMock(return_value="ready"))
    monkeypatch.setattr(synthesis, "synthesize", rig.synthesizer)
    current = [True]
    task = asyncio.create_task(rig.speaker().say("合成主持语句", current=lambda: current[0]))
    await asyncio.wait_for(entered.wait(), 1)
    current[0] = False
    result = await asyncio.wait_for(task, 1)
    assert result["status"] == "unconfirmed" and cancelled.is_set() and closed == [True]
    assert not rig.audio.exists()


@pytest.mark.asyncio
async def test_late_native_spawn_is_reaped_before_its_temporary_files_are_removed(rig, monkeypatch):
    # 此处固定原生命令布局，Linux 合成命令在专属用例中验证。
    monkeypatch.setattr(synthesis, "SPEECH_PLATFORM", "darwin")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def spawn(*command, **options):
        entered.set()
        await release.wait()
        process = await original(
            sys.executable,
            "-B",
            "-c",
            "import sys,time;from pathlib import Path;Path(sys.argv[1]).write_bytes(b'SYNTHETIC');time.sleep(30)",
            command[4],
            **options,
        )
        processes.append(process)
        deadline = time.monotonic() + 2
        while not Path(command[4]).exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(synthesis.synthesize("合成主持语句"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert synthesis._SLOTS.acquire(blocking=False) is False
    finally:
        release.set()
    deadline = time.monotonic() + 3
    while (
        not processes or processes[0].returncode is None or list((rig.private / "speech").glob("reply-*"))
    ) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert processes and processes[0].returncode is not None
    assert not list((rig.private / "speech").glob("reply-*"))
    assert synthesis._SLOTS.acquire(blocking=False)
    synthesis._SLOTS.release()


@pytest.mark.asyncio
async def test_synthesis_does_not_delete_an_old_file_it_does_not_own(rig, monkeypatch):
    folder = rig.private / "speech"
    folder.mkdir(mode=0o700)
    old = folder / "reply-unowned.aiff"
    old.write_bytes(b"keep")
    os.utime(old, (0, 0))
    monkeypatch.setattr(synthesis.secrets, "token_hex", lambda _: "a" * 32)
    collision = folder / ("reply-" + "a" * 32 + ".wav")
    collision.write_bytes(b"keep")
    with pytest.raises(ValueError, match="speech_temporary_collision"):
        await synthesis.synthesize("合成主持语句")
    assert old.read_bytes() == collision.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_another_process_holds_the_same_speech_output_slot(rig):
    marker = rig.private / "lock-held"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-c",
        "import fcntl,sys,time;from pathlib import Path;"
        "f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);Path(sys.argv[2]).touch();time.sleep(30)",
        str(rig.private / "speech-output.lock"),
        str(marker),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert marker.exists()
        # The inert lock holder follows the production private-file contract.
        (rig.private / "speech-output.lock").chmod(0o600)
        assert (await rig.speaker().say("合成主持语句"))["status"] == "busy"
        assert not rig.calls
    finally:
        process.terminate()
        await process.wait()
    assert (await rig.speaker().say("合成主持语句"))["status"] == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux", "darwin"])
async def test_native_tts_gil_stall_is_killed_reaped_and_does_not_block_parent(rig, monkeypatch, platform):
    # 子进程由下方无声桩替代；引擎发现不能依赖 CI 宿主是否安装语音工具。
    monkeypatch.setattr(synthesis, "SPEECH_PLATFORM", platform)
    monkeypatch.setattr(synthesis.shutil, "which", lambda name: "/synthetic/bin/" + name)
    original = asyncio.create_subprocess_exec
    marker = rig.private / "native-entered"
    processes = []

    async def spawn(*command, **options):
        process = await original(
            sys.executable,
            "-B",
            "-c",
            "import ctypes,signal,sys;from pathlib import Path;"
            "signal.signal(signal.SIGTERM,signal.SIG_IGN);Path(sys.argv[1]).touch();ctypes.PyDLL(None).sleep(30)",
            str(marker),
            **options,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(synthesis.synthesize("合成主持语句"))
    try:
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert marker.exists()
        task.cancel()
        heartbeats = 0
        while not task.done() and heartbeats < 100:
            heartbeats += 1
            await asyncio.sleep(0.01)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert heartbeats >= 2 and processes[0].returncode is not None
        assert not list((rig.private / "speech").glob("reply-*"))
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.wait()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_fast_phase_changes_do_not_cancel_prior_output_cleanup_twice():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, repeated = [], []

    async def speak(text, *, current):
        assert current()
        calls.append(text)
        if len(calls) == 1:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    repeated.append(True)
                    raise
                raise
        return dict(status="accepted")

    effects = HostEffects(
        SilentLights(), speak=speak, speech_status=lambda: dict(quiet=False, configured=True)
    )
    service = WerewolfService(effects)
    try:
        await service.create(6, narration=True)
        service.pump.cancel()
        await asyncio.gather(service.pump, return_exceptions=True)
        service.pump = None
        tokens = []
        for seat in range(1, 7):
            joined = await service.join(Join(code=service.join_code, seat=seat, name=f"合成玩家{seat}"))
            tokens.append(joined["token"])
            await service.ready(joined["token"], True)
        await service.control("start")
        await asyncio.wait_for(entered.wait(), 1)
        assert service.game.phase == "identity"
        for token in tokens:
            await service.confirm_identity(token, service.game.revision)
        await service.control("advance")
        await asyncio.wait_for(cleaning.wait(), 1)
        await service.control("pause")
        await service.control("resume")
        await asyncio.sleep(0.01)
        await service.control("advance")
        await asyncio.sleep(0.01)
        assert not repeated and len(calls) == 1
        expected = service.game.public()["host_script"]["text"]
        release.set()
        await asyncio.wait_for(asyncio.shield(service.effect_task), 1)
        assert calls[-1] == expected and len(calls) == 2 and not repeated
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected", [("unconfirmed", "unconfirmed"), ("expired", "cancelled"), ("muted", "paused")]
)
async def test_safety_retains_uncertain_output_without_claiming_success(tmp_path, status, expected):
    from homeplane.embodied.safety import SafetyPolicy, SafetyRuntime, SafetyStore

    store = SafetyStore(tmp_path / "safety.sqlite")
    policy = store.configure(SafetyPolicy(enabled=True, announce=True))
    runtime = SafetyRuntime(store, speaker=SimpleNamespace(say=AsyncMock(return_value={"status": status})))
    event = store.create(
        dict(
            kind="fall",
            severity="test",
            simulated=True,
            status="test",
            camera=None,
            session=None,
            track=None,
            person_id=None,
            person_name=None,
            message="合成提醒",
            basis="synthetic",
            detector=None,
        )
    )
    try:
        await runtime.announce(event, revision=policy.revision)
        receipt = store.event(event["id"])["announcement"]
        assert receipt == {"status": expected, "physical_audio_confirmed": False}
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_completed_audio_is_removed_if_cancellation_wins_before_handoff(rig, monkeypatch):
    consumer = None

    async def produce(*args, **kwargs):
        rig.audio.write_bytes(b"SYNTHETIC")
        asyncio.get_running_loop().call_soon(consumer.cancel)
        return rig.audio, "SYNTHETIC"

    monkeypatch.setattr(synthesis, "_synthesize", produce)
    consumer = asyncio.create_task(synthesis.synthesize("合成主持语句"))
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert not rig.audio.exists()
