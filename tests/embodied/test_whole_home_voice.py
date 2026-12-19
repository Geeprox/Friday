"""各路摄像头收音到实际云台发送的合成回归。"""

import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from homeplane.embodied import home_service
from homeplane.embodied import voice_activity
from homeplane.embodied.camera_audio import AudioIngress, PCMFramer, deliver_audio
from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.intent import address
from homeplane.embodied.interaction_fleet import InteractionFleet
from homeplane.embodied.party_camera import PartyCamera
from homeplane.embodied.voice_routing import Utterance, VoiceRouting
from tests.embodied.test_camera_audio import CAMERA, actual, voice_service
from tests.embodied.test_wake_camera_motion import (
    SESSION, WORKER, cue_source, current_frame, dispatch_for,
)


OTHER = dict(id='cam_2222222222', device={'did': 'synthetic-other-camera'})


def clock_at(at=0.0):
    clock = SimpleNamespace(at=at)
    clock.monotonic, clock.time = lambda: clock.at, lambda: 1000 + clock.at
    return clock


def voice_at(camera, session, routing, *, owner=None, text='Friday'):
    service = voice_service(home_service)
    service.camera_id, service.camera_session = camera['id'], session
    service.voice_routing = routing
    service.voice_owner = owner
    if owner is not None:
        service.attention.latest = {owner: True}
    service.voice_preferences = lambda: SimpleNamespace(wake_word='Friday', revision=0)
    service.runtime_log = SimpleNamespace(record=Mock())
    service.transcribe = home_service.HomeService.transcribe.__get__(service)
    service.spawn = home_service.HomeService.spawn.__get__(service)
    service.request = AsyncMock(return_value=dict(text=text, address=address(text)))
    service.speaker = SimpleNamespace(say=AsyncMock())

    def measure(pcm):
        samples = np.frombuffer(pcm, dtype='<i2').astype(float) / 32768
        rms = float(np.sqrt(np.mean(samples ** 2)))
        return rms > .003, 1.0 if rms > .003 else 0.0, rms

    service.activity = SimpleNamespace(probability=.9, measure=measure)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize('winner', ['primary', 'secondary'])
@pytest.mark.parametrize('text, voiced_frames', [('Friday', 2), ('Friday', 6), ('Friday，打开玄关灯', 6)])
async def test_offscreen_caller_gets_the_original_motor_even_when_other_room_is_occupied(
        tmp_path, monkeypatch, winner, text, voiced_frames):
    clock = clock_at()
    monkeypatch.setattr(home_service, 'time', clock)
    monkeypatch.setattr(home_service, 'DATA', tmp_path)
    monkeypatch.setattr(home_service, 'VOICE_INPUT_PAUSED', tmp_path / 'voice-paused')
    monkeypatch.setattr(home_service, 'VOICE_PAUSED', tmp_path / 'voice-quiet')
    device = AsyncMock(return_value=dict(status='reported_match', reached_target=True, acknowledged=True))
    monkeypatch.setattr(home_service.bridge, 'command', device)
    routing = VoiceRouting(lambda: True, clock=clock.monotonic)
    routing.COLLECT_SECONDS = .01
    fleet = InteractionFleet(voice_revoked=routing.discard)
    primary, secondary = (CAMERA, OTHER) if winner == 'primary' else (OTHER, CAMERA)
    services = {
        CAMERA['id']: voice_at(CAMERA, SESSION, routing, text=text),
        OTHER['id']: voice_at(OTHER, 'SYNTHETIC-other-view', routing, owner=7, text=text),
    }
    receivers, framer, ingress = {}, {}, {}
    for camera, generation in ((CAMERA, 'a' * 32), (OTHER, 'b' * 32)):
        cid = camera['id']
        fleet.session(cid, services[cid].camera_session)
        framer[cid] = PCMFramer(camera, generation)
        ingress[cid] = AudioIngress(camera, generation)
        # 使用两个原收音入口和同一收音调度器。
        scope = dict(time=clock, deliver_audio=deliver_audio, fleet=fleet, home=services[cid],
                     safety=SimpleNamespace(observe_audio=Mock()), SELECTED=camera,
                     secondary_homes={cid: services[cid]}, asyncio=asyncio, json=json, capture=None,
                     generation=1, my_generation=1, state={'status': 'live'},
                     primary_capture_closed=AsyncMock(), audio_ingress=ingress[cid],
                     wall_epoch=1, primary_wall_epoch=1, queue=Mock(), offer_frame=Mock())
        if camera == primary:
            receive = actual(WORKER, 'receive', scope)

            async def on_packet(packet, admission, *, port=scope, loop=receive):
                port['capture'] = SimpleNamespace(stdout=SimpleNamespace(
                    readline=AsyncMock(side_effect=[json.dumps(packet).encode(), b''])))
                await loop()
                assert port['primary_capture_closed'].call_args.args[-2:] == ('source_closed', None)
        else:
            assert camera == secondary
            receive = actual(WORKER, 'secondary_audio', scope)

            async def on_packet(packet, admission, *, camera_id=cid, loop=receive):
                await loop(camera_id, admission())
        receivers[cid] = on_packet

    for index in range(voiced_frames + 4):
        for camera in (primary, secondary):
            cid = camera['id']
            home, gate = services[cid], ingress[cid]
            clock.at = index * .2 + (0.02 if camera == secondary else 0)
            home.last_video = clock.at
            home.audio_allowed = fleet.voice(cid, clock.at, enabled=True, session=home.camera_session)
            assert home.audio_allowed
            frame = dict(type='frame', received_at=clock.time(),
                         capture_session=gate.session, camera_source_context=gate.context)
            assert gate.observe_frame(frame, wall=clock.time(), mono=clock.at)
            amplitude = (1200 if camera == CAMERA else 400) if index < voiced_frames else 0
            raw = np.full(3200, amplitude, dtype='<i2').tobytes()
            packet, = framer[cid].push(raw, received=clock.time(), decoded=clock.time(),
                                       wall=clock.time(), mono=clock.at)
            await receivers[cid](packet, lambda: gate.accept(packet, wall=clock.time(), mono=clock.at))
            if home.audio_task is not None:
                await home.audio_task

    assert routing.task is not None
    await routing.task
    home = services[CAMERA['id']]
    home.request.assert_awaited_once()
    assert home.request.await_args.kwargs['wake_only'] == (voiced_frames == 2)
    services[OTHER['id']].request.assert_not_awaited()
    assert services[OTHER['id']].wake_camera is None
    source = ingress[CAMERA['id']].session, ingress[CAMERA['id']].context
    assert home.wake_camera.source == source and not home.attention.latest
    if '灯' in text:
        device.assert_awaited_once()
        assert device.await_args.kwargs['camera_id'] == CAMERA['id']
        assert home.state['voice_command']['state'] == 'readback'
        assert not routing.listening(clock.at)
    else:
        device.assert_not_awaited()

    cue, safety = cue_source(home, clock, winner)
    director = CameraDirector()
    director.apply_mode('auto', 'original')
    party = PartyCamera()
    frame = {}

    def choose(at):
        clock.at = at
        frame.update(current_frame(at, source))
        if winner == 'primary':
            frame['party_camera'] = party.status(camera=CAMERA['id'], session=SESSION, frame_mono=at, now=at)
        return director.choose(frame, at, sound_cue=cue(CAMERA['id'], frame, director.sound_search_cue))

    director.choose(current_frame(1.0, source), 1.0)
    assert choose(clock.at + .1) == 'right'
    send, sent = dispatch_for(winner, frame, clock, director, home, cue, safety, party)
    await send('right')
    assert [(row['action'], row['direction']) for row in sent] == [('motor_step', 'right')]


def candidate(at):
    return Utterance(b'SYNTHETIC', None, at, False, 1, ('a'*32, 'b'*64), at-1.3, at-.7, .04)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['first_unheard', 'backup_without_wake', 'backup_revoked', 'write_uncertain'])
async def test_voice_fallback_requires_its_own_wake_and_never_retries_a_write(tmp_path, monkeypatch, failure):
    clock = clock_at(10)
    monkeypatch.setattr(home_service, 'time', clock)
    monkeypatch.setattr(home_service, 'VOICE_INPUT_PAUSED', tmp_path / 'input-paused')
    monkeypatch.setattr(home_service, 'VOICE_PAUSED', tmp_path / 'output-paused')
    device = AsyncMock(return_value=dict(status='reported_match', reached_target=True, acknowledged=True))
    monkeypatch.setattr(home_service.bridge, 'command', device)
    routing = VoiceRouting(lambda: True, clock=clock.monotonic)
    routing.COLLECT_SECONDS = 0
    command = 'Friday，打开玄关灯'
    first = voice_at(CAMERA, SESSION, routing, text=command)
    backup = voice_at(OTHER, 'SYNTHETIC-backup', routing, owner=7, text=command)
    first.last_video = backup.last_video = clock.at

    async def transcribe_first(*_, **__):
        if failure == 'backup_revoked':
            backup.epoch += 1
        return dict(text='', address=address(''))

    async def transcribe_backup(*_, attending, **__):
        text = command if failure != 'backup_without_wake' else '打开玄关灯'
        return dict(text=text, address=address(text, attending))

    backup.request.side_effect = transcribe_backup
    if failure == 'write_uncertain':
        device.side_effect = TimeoutError()
    else:
        first.request.side_effect = transcribe_first
    phrase = candidate(clock.at)
    assert routing.offer(first, replace(phrase, level=.12))
    assert routing.offer(backup, replace(phrase, owner=7, attending=True))
    await routing.task

    first.request.assert_awaited_once()
    if failure in {'first_unheard', 'backup_without_wake'}:
        backup.request.assert_awaited_once()
        assert backup.request.await_args.kwargs['attending'] is False
    else:
        backup.request.assert_not_awaited()
    if failure == 'first_unheard':
        device.assert_awaited_once()
        assert device.await_args.kwargs['camera_id'] == OTHER['id']
        assert backup.state['voice_command']['state'] == 'readback'
    elif failure == 'write_uncertain':
        device.assert_awaited_once()
        assert first.state['voice_command']['state'] == 'unknown_outcome'
    else:
        device.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('short_first, detected', [(False, False), (True, False), (True, True)])
async def test_short_cue_only_deduplicates_complete_audio_after_confirmed_wake(short_first, detected):
    clock = clock_at(10)
    route = VoiceRouting(lambda: True, clock=clock.monotonic)
    route.COLLECT_SECONDS = 0
    short = SimpleNamespace(camera_id=CAMERA['id'], current=Mock(return_value=True),
                            spawn=asyncio.create_task, transcribe=AsyncMock(return_value=detected))
    full = SimpleNamespace(camera_id=OTHER['id'], current=Mock(return_value=True),
                           spawn=asyncio.create_task, transcribe=AsyncMock())
    phrase = candidate(clock.at)
    route.offer(short, replace(phrase, wake_only=True, level=.08))
    if short_first:
        await route.task
        clock.at += .5
    route.offer(full, replace(phrase, captured=clock.at))
    if route.task:
        await route.task
    assert short.transcribe.await_count == int(short_first)
    assert full.transcribe.await_count == int(not detected)


@pytest.mark.asyncio
async def test_short_fragment_does_not_replace_a_pending_full_utterance_from_the_same_camera():
    clock = clock_at(10)
    route = VoiceRouting(lambda: True, clock=clock.monotonic)
    route.COLLECT_SECONDS = 0
    service = SimpleNamespace(camera_id=CAMERA['id'], current=Mock(return_value=True),
                              spawn=asyncio.create_task, transcribe=AsyncMock())
    full = candidate(clock.at)
    route.offer(service, full)
    clock.at += 1.25
    route.offer(service, replace(candidate(clock.at), wake_only=True, pcm=b'SYNTHETIC-short'))
    await route.task
    service.transcribe.assert_awaited_once()
    assert service.transcribe.await_args.args[0] == full.pcm


@pytest.mark.asyncio
async def test_late_echo_of_the_same_phrase_cannot_reach_asr_twice():
    clock = clock_at(10)
    route = VoiceRouting(lambda: True, clock=clock.monotonic)
    route.COLLECT_SECONDS = 0
    first = SimpleNamespace(camera_id=CAMERA['id'], current=Mock(return_value=True),
                            spawn=asyncio.create_task, transcribe=AsyncMock())
    second = SimpleNamespace(camera_id=OTHER['id'], current=Mock(return_value=True),
                             spawn=asyncio.create_task, transcribe=AsyncMock())
    phrase = candidate(clock.at)
    route.offer(first, phrase)
    await route.task
    clock.at += .8
    route.offer(second, replace(phrase, captured=clock.at, level=.08))
    assert route.task is None
    first.transcribe.assert_awaited_once()
    second.transcribe.assert_not_awaited()
    clock.at += 1.2
    route.offer(second, candidate(clock.at))
    await route.task
    second.transcribe.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('revocation', ['source', 'input', 'reply'])
async def test_collected_voice_is_revoked_before_the_shared_transcriber(revocation):
    clock = clock_at(10)
    enabled = True
    route = VoiceRouting(lambda: enabled, clock=clock.monotonic)
    route.COLLECT_SECONDS = 0
    service = SimpleNamespace(camera_id=CAMERA['id'], current=Mock(return_value=True),
                              spawn=asyncio.create_task, transcribe=AsyncMock())
    route.offer(service, candidate(clock.at))
    if revocation == 'source':
        service.current.return_value = False
    elif revocation == 'input':
        enabled = False
    else:
        with route.replying(clock.at + 2):
            assert not route.listening(clock.at + 3)
    await route.task
    assert not route.pending
    service.transcribe.assert_not_awaited()


@pytest.mark.asyncio
async def test_distinct_phrases_use_the_shared_transcriber_in_order():
    clock = clock_at(10)
    route = VoiceRouting(lambda: True, clock=clock.monotonic)
    route.COLLECT_SECONDS = 0
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*_):
        entered.set()
        await release.wait()

    first = SimpleNamespace(camera_id=CAMERA['id'], current=Mock(return_value=True),
                            spawn=asyncio.create_task, transcribe=AsyncMock(side_effect=hold))
    second = SimpleNamespace(camera_id=OTHER['id'], current=Mock(return_value=True),
                             spawn=asyncio.create_task, transcribe=AsyncMock())
    route.offer(first, candidate(clock.at))
    async with asyncio.timeout(1):
        await entered.wait()
        clock.at += 2
        route.offer(second, candidate(clock.at))
        await asyncio.sleep(0)
        second.transcribe.assert_not_awaited()
        release.set()
        await route.task
    second.transcribe.assert_awaited_once()


def test_cameras_share_model_weights_with_independent_voice_state_and_reload_after_failure(monkeypatch):
    initial = SimpleNamespace(run=Mock(side_effect=RuntimeError('SYNTHETIC-inference-fault')))
    recovered = SimpleNamespace(run=Mock(side_effect=lambda _, data: (
        np.array([[.9]], dtype=np.float32), data['state'] + 1)))
    build = Mock(side_effect=[initial, recovered])
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(
        SessionOptions=SimpleNamespace, disable_telemetry_events=Mock(), InferenceSession=build))
    monkeypatch.setattr(voice_activity, '_session', None)
    first, second = voice_activity.VoiceActivity(), voice_activity.VoiceActivity()
    assert build.call_count == 1
    block = np.full(512, 1800, dtype='<i2').tobytes()
    with pytest.raises(RuntimeError, match='SYNTHETIC-inference-fault'):
        first.measure(block)
    assert second.measure(block)[0]
    assert build.call_count == 2
    assert not first.state.any() and (second.state == 1).all()


def test_four_cameras_share_one_cold_load_and_ignore_retired_failures(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    gate = threading.Barrier(4)
    release = threading.Event()
    entered = threading.Event()
    sessions = []

    def load():
        session = object()
        sessions.append(session)
        entered.set()
        assert release.wait(2)
        return session

    def connect(_):
        gate.wait(2)
        return voice_activity.VoiceActivity()

    monkeypatch.setattr(voice_activity, '_session', None)
    monkeypatch.setattr(voice_activity, '_load_model', load)
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(connect, i) for i in range(4)]
        assert entered.wait(2)
        release.set()
        cameras = [job.result(2) for job in jobs]
    assert len(sessions) == 1
    assert len({id(camera.state) for camera in cameras}) == 4
    voice_activity._discard(sessions[0])
    replacement = voice_activity._model_session()
    voice_activity._discard(sessions[0])
    assert replacement is voice_activity._model_session()
    assert len(sessions) == 2


@pytest.mark.parametrize('probability,hidden', [(float('nan'), 0), (1.1, 0), (.95, float('inf'))])
def test_invalid_voice_output_never_enters_a_command(monkeypatch, probability, hidden):
    model = SimpleNamespace(run=lambda _, data: (np.array([probability]), data['state'] + hidden))
    monkeypatch.setattr(voice_activity, '_session', model)
    activity = voice_activity.VoiceActivity()
    with pytest.raises(ValueError, match='invalid_voice_activity'):
        activity.measure(np.full(512, 1800, dtype='<i2').tobytes())
    assert voice_activity._session is None and not activity.state.any()
