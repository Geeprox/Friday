"""Household perception owner; games and viewers consume shared camera sessions."""

import asyncio
import base64
import collections
import copy
import json
import os
import secrets
import struct
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse

from homeplane.embodied.extensions import ActionBindings, RecognizerRegistry
from homeplane.embodied.home_service import HomeService
from homeplane.embodied.motion_games import MotionGames
from homeplane.embodied.page_recording import PageRecording
from homeplane.embodied.capture_environment import capture_environment
from homeplane.embodied.paths import (
    DATA,
    MODELS,
    PRIVATE,
    PYTHON,
    VISION,
    camera,
    camera_storage,
    configuration,
)
from homeplane.embodied.paths import (
    SOURCE as HERE,
)
from homeplane.embodied.plugins import configure
from homeplane.embodied.previews import PreviewPool, camera_is_open
from homeplane.embodied.interaction import recent_preview_gestures
from homeplane.embodied.ptz_control import CameraLease, LocalFollower, SearchPlanner, Transport
from homeplane.embodied.room_session import RoomSession, close_rooms
from homeplane.embodied.room_protocol import unavailable_layout
from homeplane.embodied.scene_process import SceneProcess
from homeplane.embodied.calibration_save import CalibrationSaver
from homeplane.embodied.calibration_frames import CalibrationFrames
from homeplane.embodied.static_page import static_asset, static_page
from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.party_camera import PartyCamera
from homeplane.embodied.camera_intent import (
    CAMERA_MODES, PET_MODES, CameraIntentStore, camera_intent_readback, finish_camera_survey,
)
from homeplane.embodied.camera_follow_picker import FollowCommand
from homeplane.embodied.frame_sampling import CAPTURE_RECEIVE_TIMEOUT, offer_frame
from homeplane.embodied.camera_wall import CameraWall
from homeplane.embodied.stable_tracks import StableTracks as Tracks
from homeplane.embodied.pet_tracks import PetTracks
from homeplane.embodied.camera_audio import AudioIngress, WakeCameraCue
from homeplane.embodied.camera_interaction import active_revision as camera_input_revision, input_windows
from homeplane.embodied.camera_view_recovery import ViewRecall
from homeplane.embodied.voice_routing import VoiceRouting
from homeplane.embodied.vision_pipe import VisionProcess
from homeplane.people.live import IdentityStore, close_identity
from homeplane.embodied.camera_recognition import frame_identities, registration_masks
from homeplane.people.identity_session import IdentitySession

os.umask(0o077)
KEY_PATH = PRIVATE / "viewer-key"
KEY = KEY_PATH.read_text().strip()
ALLOWED_IPS = set(configuration()["viewer_hosts"])
SELECTED = dict(camera())
wall = CameraWall(configuration()['cameras'], windows=input_windows)
primary_wall_epoch = 0
primary_retired_scope = None
if os.environ.get("FRIDAY_BACKGROUND") == "1":
    SELECTED["takeover"] = True
interaction_enabled = os.environ.get("FRIDAY_INTERACTION_ENABLED", "1") == "1"
CAMERA_STORAGE = camera_storage()
camera_intents = CameraIntentStore(CAMERA_STORAGE, SELECTED)
SESSION = secrets.token_hex(12)
state = {
    "status": "stopped",
    "reason": None,
    "frame": None,
    "processed_frames": 0,
    "frame_counter_id": SESSION,
    "people": [],
    "hands": [],
    "room": None,
    "inference_ms": None,
    "source": "Friday / Miloco local SDK",
    "camera_id": SELECTED["id"],
    "session_id": SESSION,
    "simulated": False,
}
task = None
capture = None
generation = 0
tracks = Tracks()
pet_tracks = PetTracks()
latest = None
last_frame = 0
last_jpeg = b""
last_preview = b""
last_preview_at = 0.0
changed = asyncio.Condition()
room = None
calibration_frames = CalibrationFrames()
processed_times = collections.deque(maxlen=120)
captured_times = collections.deque(maxlen=120)
room_lock = asyncio.Lock()
camera_lease = None
camera_planner = None
motor_waiters = {}
motor_sequence = 0
motion_generation = 0
motor_last_sent = -100.0
games = MotionGames(require_presentation=True)
party_camera = PartyCamera()
recorder = PageRecording(DATA / "recordings")
record_lock = asyncio.Lock()
voice_routing = VoiceRouting(lambda: interaction_enabled and not (PRIVATE / 'voice-input-paused').exists())
home = HomeService(SELECTED['id'], voice_routing=voice_routing, show_cover=lambda: games.selected_mode == "home",
                   input_revision=lambda: camera_input_revision(SELECTED['id'], directory=PRIVATE))
from homeplane.embodied.interaction import InteractionEngine
from homeplane.embodied.interaction_fleet import InteractionFleet
from homeplane.embodied.practice import RecognitionPractice
practice = RecognitionPractice()
interaction = InteractionEngine(SELECTED["id"], SESSION)
fleet = InteractionFleet(voice_revoked=voice_routing.discard)
secondary_homes = {}
identity_store = IdentityStore(PRIVATE / "identities.sqlite")
from homeplane.embodied.safety import SafetyRuntime, SafetyStore
from .care_activity import CareActivity
safety = SafetyRuntime(SafetyStore(PRIVATE / "safety.sqlite"), labels=identity_store.labels,
                       activity=CareActivity.from_capture_environment())
wall.regions = safety.activity.regions if safety.activity is not None else None
identities = IdentitySession(identity_store, SELECTED["id"], SESSION, MODELS)


def interaction_source_current(event):
    if event['camera'] == SELECTED['id']:
        return (state.get('status') in {'connecting', 'live'}
                and event['session'] == identities.session)
    item = previews.sessions.get(event['camera'], {})
    recognizer = item.get('recognizer')
    return bool(recognizer and recognizer.session == event['session']
                and previews.source_current(event['camera'], item.get('process')))


def interaction_game_window(camera_id, now):
    primary = camera_id == SELECTED['id']
    game_room = SELECTED.get('room')
    same_room = primary or bool(game_room and any(
        camera['id'] == camera_id and camera['room'] == game_room for camera in wall.cameras
    ))
    game_window = (games.control_context, games.control_revision) if same_room else None
    party_window = party_camera.window(now) if primary else (None, None, False)
    # 多个镜头可能同时看到体感游戏玩家。同房间共用游戏修订，狼人杀仍按主镜头租约。
    game_active = (same_room and games.mode not in {'off', 'home'}) or party_window[2]
    return game_window, party_window[:2], game_active


def sync_camera_input(service, camera_id, now):
    before = service.input_revision
    revision = service.sync_input()
    if revision != before:
        item = fleet.cameras.get(camera_id)
        if item is not None:
            fleet.clear(camera_id)
            item['engine'].require_release('input_paused', not_before=now)
    return revision


async def dispatch_interactions(events):
    for event in events:
        game, party, _ = interaction_game_window(event['camera'], time.monotonic())
        expected = (event.get('_game_window', game), event.get('_party_window', party))

        async def dispatch(e=event, expected_window=expected):
            game, party, blocked = interaction_game_window(e['camera'], time.monotonic())
            if blocked or expected_window != (game, party):
                return
            service = home if e['camera'] == SELECTED['id'] else secondary_homes.get(e['camera'])
            input_revision = e['_input_revision']
            if not (interaction_enabled and service and service.armed
                    and camera_input_revision(e['camera'], directory=PRIVATE) == input_revision
                    and interaction_source_current(e) and fleet.current(e,time.monotonic())):
                return
            if practice.suppresses(e['camera']):
                return
            from homeplane.embodied.bridge import command
            receipt = await command(None,e['action'],e['event_id'],target=e['target'],camera_id=e['camera'],
                gesture={k:e[k] for k in ('binding','revision','observed_mono')}, input_revision=input_revision)
            action={'open':'打开','close':'关闭','on':'开启','off':'关闭'}.get(e['action'],'设备控制')
            outcome='设备状态已更新' if receipt.get('reached_target') else '指令已发送' if receipt.get('acknowledged') else '未执行'
            wall.notice(e['camera'],action+' · '+outcome)
            fleet.receipts.append(dict(camera=e['camera'],target=e['target'],action=e['action'],
                binding=e['binding'],revision=e['revision'],gesture=e.get('gesture'),scope=e.get('scope'),
                triggered_at=e.get('triggered_at'),
                status=receipt.get('status','unavailable'),acknowledged=bool(receipt.get('acknowledged')),
                reached_target=bool(receipt.get('reached_target')),at=time.time()))
        home.spawn(dispatch())


def clear_interactions(camera_id, *, keep_wake=False):
    fleet.clear(camera_id)
    service=home if camera_id==SELECTED['id'] else secondary_homes.get(camera_id)
    if service:
        service.selected=False;service.epoch+=1;service.vad=[];service.pending_audio=None
        service.armed=False;service.audio_allowed=False;service.speaking=False;service.last_audio=None
        service.camera_session=None;service.camera_focus=None
        if not keep_wake:
            service.wake_camera = None


def clear_camera(camera_id):
    safety.clear(camera_id)
    clear_interactions(camera_id)


def clear_camera_view(camera_id):
    wall.moving(camera_id)
    safety.clear_view(camera_id)
    clear_interactions(camera_id, keep_wake=True)


def camera_motion_cue(camera_id, sample, active):
    safety_active = None if isinstance(active, WakeCameraCue) else active
    cue = safety.sound_search_cue(camera_id, sample.get('session_id'), safety_active)
    if cue is not None or not interaction_enabled:
        return cue
    service = home if camera_id == SELECTED['id'] else secondary_homes.get(camera_id)
    return service.wake_motion_cue(sample, time.monotonic()) if service else None


def calibration_source():
    return dict(worker=SESSION, generation=generation, motion_generation=motion_generation)


def invalidate_calibration():
    global room, motion_generation
    # A committed or uncertain commit must reload the complete durable pair.
    # Do not wait on the old Room's native job/lock before retiring its input.
    motion_generation += 1
    calibration_frames.clear()
    if room is not None:
        room.retire()
    room = None
    tracks.invalidate()
    pet_tracks.clear()
    identities.discard()
    clear_camera(SELECTED['id'])
    wall.clear_observation(SELECTED['id'])
    if camera_planner:
        camera_planner.views.clear()
    games.suspend_source()
    state.update(room=None, people=[], hands=[], _preview_gestures={}, animals=[], animals_current=False, _patrol_view=None,
                 tracking_current=False, scene={'objects': []})


calibration_saver = CalibrationSaver(CAMERA_STORAGE, invalidate_calibration)


def secondary_frame_current(observation, process):
    captured = observation.get('captured_mono')
    return (previews.source_current(observation['camera'], process)
            and type(captured) in (int, float) and 0 <= time.monotonic()-captured <= 1.5)


def close_primary_view():
    global motion_generation
    motion_generation += 1
    calibration_frames.clear()
    state.update(status='shutter_closed',recognition='waiting',reason='privacy_shutter_closed',people=[],hands=[],frame=None,
                 animals=[],animals_current=False,scene={'objects': []},_patrol_view=None)
    pet_tracks.clear()
    wall.clear(SELECTED['id'], primary_wall_epoch, interrupted=False, shutter_closed=True)
    clear_camera(SELECTED['id'])
    identities.discard()
    games.suspend_source()


async def primary_capture_closed(my_generation, wall_epoch, reason, error_class=None, *, stage='capture'):
    """Retire this source before waking its consumer or waiting for recovery."""
    global motion_generation, latest, last_frame, last_jpeg, last_preview, last_preview_at
    global primary_retired_scope
    if (my_generation != generation or wall_epoch != primary_wall_epoch
            or primary_retired_scope == (my_generation, wall_epoch)):
        return
    primary_retired_scope = (my_generation, wall_epoch)
    source_state = state.get('status')
    calibration_frames.clear()
    games.suspend_source()
    motion_generation += 1
    latest, last_frame, last_jpeg, last_preview, last_preview_at = None, 0, b'', b'', 0.0
    state.update(frame=None, recognition='waiting', people=[], hands=[], animals=[], animals_current=False, room=None,
                 scene={'objects': []}, _patrol_view=None)
    if source_state != 'shutter_closed':
        state.update(status='unavailable', reason=reason, error_class=error_class, error_stage=stage)
    home.armed = False
    pet_tracks.clear()
    wall.clear(SELECTED['id'], wall_epoch, interrupted={'live': True, 'shutter_closed': False}.get(source_state),
               shutter_closed=source_state == 'shutter_closed')
    clear_camera(SELECTED['id'])
    identities.discard()
    for future in tuple(motor_waiters.values()):
        if not future.done():
            future.set_exception(RuntimeError(reason))
            # The dispatch coroutine may still be waiting for a room/privacy
            # lock and exit without awaiting this future. Awaiters still raise.
            future.exception()
    await notify()


def primary_frame_current(my_generation, frame_generation, received_at):
    return (my_generation == generation and frame_generation == motion_generation
            and state.get('status') in {'connecting', 'live'}
            and type(received_at) in (int, float) and 0 <= time.time()-received_at <= 1.5)


def scene_frame_current(my_generation, wall_epoch, item, frame_generation, current_item, *, warming=False):
    return (isinstance(item, dict) and isinstance(current_item, dict)
            and item.get('type') == current_item.get('type') == 'frame'
            and wall_epoch == primary_wall_epoch
            and primary_frame_current(my_generation, frame_generation,
                                      current_item.get('received_at') if warming else item.get('received_at'))
            and (warming or 0 <= time.time() - item['received_at'] <= 1.2)
            and item.get('_motion_generation') == frame_generation
            and current_item.get('_motion_generation') == frame_generation
            and isinstance(item.get('capture_session'), str)
            and item['capture_session'] == current_item.get('capture_session')
            and isinstance(item.get('camera_source_context'), str)
            and item['camera_source_context'] == current_item.get('camera_source_context'))


async def secondary_observation(observation, process):
    camera_id=observation['camera']
    if not secondary_frame_current(observation, process):return
    practice.observe(camera_id, observation['session'], observation['people'], observation['hands'],
        observation['registration'], observation['now'], observation['captured_mono'],
        hands_sampled=observation.get('hands_sampled', True))
    safety.offer(camera_id, observation['session'], observation['people'], observation['now'],
        observation['captured_mono'], stable=observation.get('scene_visible', False)
            and observation['registration'].get('status') == 'locked',
        jpeg=observation.get('safety_jpeg', b''), aspect=observation.get('aspect', 16 / 9),
        source_context=observation.get('camera_source_context'),
        source_name=observation.get('camera_source_name'), capture_session=observation.get('capture_session'),
        activity_view=observation.get('scene_visible', False) and observation['registration'].get('status')
        not in {'moving', 'settling', 'lost', 'stale'})
    if not secondary_frame_current(observation, process):return
    wall.observe(camera_id,observation['session'],observation['people'],
        time.time()-(time.monotonic()-observation['captured_mono']),
        hands=observation['hands'],
        moving=observation['registration'].get('status') in {'moving','settling','lost','stale'})
    if camera_id not in secondary_homes:
        secondary_homes[camera_id] = HomeService(
            camera_id, voice_provider=home, voice_routing=voice_routing,
            input_revision=lambda: camera_input_revision(camera_id, directory=PRIVATE),
        )
    service = secondary_homes[camera_id]
    input_revision = sync_camera_input(service, camera_id, observation['now'])
    active = interaction_enabled and input_revision is not None
    game_window, party_window, game_active = interaction_game_window(camera_id, observation['now'])
    events=fleet.update(camera_id,observation['session'],observation['people'],observation['hands'],
        observation['registration'],active and not game_active,observation['now'],
        game_window=(game_window, party_window) if game_window is not None else None,
        game_active=game_active,captured_mono=observation['captured_mono'], hands_sampled=observation.get('hands_sampled', True))
    for event in events:
        event['_game_window'] = game_window
        event['_party_window'] = party_window
        event['_input_revision'] = input_revision
    await dispatch_interactions(events)
    if not secondary_frame_current(observation, process):return
    if active and not service.enabled:await service.enable()
    if not secondary_frame_current(observation, process):return
    service.armed=active
    item=fleet.cameras.get(camera_id,{})
    now = time.monotonic()
    service.audio_allowed=fleet.voice(camera_id, now, session=observation['session'],
        enabled=active and service.armed and 0 <= now-observation['now'] <= 1.5
            and not (PRIVATE/'voice-input-paused').exists())
    await service.observe(observation['people'],observation['faces'],observation['registration'],
        observation['now'],process,active,item.get('owner'),gestures_enabled=False,
        session_id=observation['session'],
        captured_mono=observation['captured_mono'])


async def secondary_audio(camera_id, packet):
    safety.observe_audio(camera_id, packet)
    service=secondary_homes.get(camera_id)
    if service:
        service.audio_allowed = service.audio_allowed and fleet.voice_current(camera_id, time.monotonic())
        service.offer_audio(packet)


previews = PreviewPool(identity_store=identity_store, continuous=True, recognize=True, wall=wall,
    on_observation=secondary_observation,on_audio=secondary_audio,on_clear=clear_camera,
    on_motion=clear_camera_view, on_capture_frame=safety.capture_frame,
    review_pending=safety.review_pending, fall_pending=safety.fall_pending, event_focus=safety.event_focus,
    sound_cue=camera_motion_cue, sound_view=safety.offer_sound_search_frame,
    focus=lambda cid:getattr(secondary_homes.get(cid),'camera_focus',None),
    occupied_elsewhere=lambda cid: (cid!=SELECTED['id'] and bool(state.get('people')) and view(scope='health')['status']=='live')
        or any(other!=cid and previews.status(other)['state']=='live' and item.get('people',0)
               for other,item in previews.sessions.items()))
registry = RecognizerRegistry()
bindings = ActionBindings(registry)
configure(registry, bindings, games, home)


async def motor_step(direction, observed=None, expected_intent=None, decision_current=None, *, recall_started=None):
    global motor_sequence
    reference = direction if not isinstance(direction, str) and isinstance(direction, ViewRecall) else None
    if reference is None and direction not in ("left", "right", "up", "down"):
        raise ValueError("invalid_motor_direction")
    if reference is not None and (observed is None or decision_current is None or recall_started is None):
        raise ValueError("invalid_room_view_recall")
    if state.get('status')=='shutter_closed':raise RuntimeError('privacy_shutter_closed')
    if (
        not capture
        or not capture.stdin
        or not camera_lease
        or not camera_lease.snapshot
        or camera_lease.snapshot.get("status") != "owned"
    ):
        raise RuntimeError("camera_not_owned")
    owned_capture, owned_lease = capture, camera_lease
    owned_motion_generation = motion_generation
    owned_planner = camera_planner
    # Reserve before the first await. A second request must be recomputed after
    # the first completes; queuing it would retain an obsolete visual decision.
    if motor_waiters:
        raise RuntimeError('motor_busy')
    motor_sequence += 1
    request_id = motor_sequence
    future = asyncio.get_running_loop().create_future()
    motor_waiters[request_id] = future
    correlation = secrets.token_hex(16)
    began = time.monotonic()
    expires = min(began+1.5, observed+1.5) if observed is not None else began+1.5
    sent = False
    home.runtime_log.record('embodied.command','start',correlation=correlation)
    def reserve_motion():
        global motion_generation, motor_last_sent
        # 校验和派发之间不等待，避免旧画面或旧模式仍然推动云台。
        if state.get('status')=='shutter_closed':raise RuntimeError('privacy_shutter_closed')
        if (capture is not owned_capture or getattr(owned_capture, 'returncode', None) is not None
                or camera_lease is not owned_lease
                or not camera_lease.snapshot or camera_lease.snapshot.get('status')!='owned'):
            raise RuntimeError('camera_not_owned')
        if motion_generation != owned_motion_generation:
            raise RuntimeError('capture_source_changed')
        if expected_intent is not None and (camera_planner is not owned_planner
                or not camera_planner or camera_planner.intent_revision != expected_intent):
            raise RuntimeError('camera_intent_changed')
        now = time.monotonic()
        if observed is not None and (not 0 <= now-observed <= 1.5
                or camera_planner and camera_planner.mode=='hold'
                or state.get('status')!='live' or state.get('tracking_current') is not True
                or not 0 <= now-last_frame <= 1.5 or last_frame <= motor_last_sent
                or decision_current is not None and not decision_current()):
            raise RuntimeError('stale_input')
        if now >= expires:
            raise RuntimeError('motor_request_expired')
        patrol = getattr(owned_planner, 'patrol', None)
        if patrol is not None:
            if reference is not None:
                raise RuntimeError('camera_view_limit')
            patrol.dispatched(dict(state, _local_received=last_frame), now, direction, automatic=observed is not None)
        motion_generation += 1
        safety.clear_view(SELECTED['id'])
        calibration_frames.clear()
        motor_last_sent = now
        state['_patrol_view'] = state['room_coverage'] = state['room_view_source'] = None
        state['_coverage_adjusting'] = True
        wall.moving(SELECTED['id'])
        state['scene'] = {'objects': []}
        identities.discard()
        fleet.clear(SELECTED['id'])
        home.selected = False
        home.epoch += 1
        home.vad = []
        home.pending_audio = None
        if room:
            room.expect_motion(now, 2)

    try:
        if not await camera_is_open(SELECTED):
            close_primary_view()
            raise RuntimeError('privacy_shutter_closed')
        if reference is not None:
            def dispatch_recall():
                nonlocal sent
                reserve_motion()
                recall_started(time.monotonic())
                sent = True

            await owned_lease.recall(reference.preset, dispatch_recall)
            home.runtime_log.record('embodied.command', 'result', correlation=correlation,
                elapsed_ms=round((time.monotonic() - began) * 1000))
            return {'status': 'acknowledged'}
        async with room_lock:
            try:
                if observed is not None:
                    await asyncio.wait_for(owned_lease.require_cruise_control(),
                                           max(0.0, expires - time.monotonic()))
                elif not await camera_is_open(SELECTED):
                    raise RuntimeError('privacy_shutter_closed')
            except RuntimeError as error:
                if str(error) == 'privacy_shutter_closed':
                    close_primary_view()
                raise
            reserve_motion()
            capture.stdin.write((json.dumps(dict(action='motor_step', direction=direction,
                request_id=request_id, expires_mono=expires))+'\n').encode())
            sent = True
        await capture.stdin.drain()
        result = await asyncio.wait_for(future, 3)
        if result.get('error_code') == 'motor_request_expired':
            raise RuntimeError('motor_request_expired')
        if result.get("error_class") or result.get("native_code") != 0:
            raise RuntimeError("local_motor_rejected")
        state["local_motor"] = dict(result, at=time.time())
        home.runtime_log.record('embodied.command','result',correlation=correlation,
            elapsed_ms=round((time.monotonic()-began)*1000))
        return result
    except asyncio.CancelledError:
        home.runtime_log.record('embodied.command','result',correlation=correlation,
            result='cancelled',code='control_cancelled_after_send' if sent else 'control_cancelled_before_dispatch',
            elapsed_ms=round((time.monotonic()-began)*1000))
        raise
    except Exception:
        home.runtime_log.record('embodied.command','result',correlation=correlation,
            result='unavailable',code='runtime_error',elapsed_ms=round((time.monotonic()-began)*1000))
        raise
    finally:
        motor_waiters.pop(request_id, None)
        if not future.done():future.cancel()


async def camera_search():
    global camera_lease, camera_planner
    io = Transport()
    lease = CameraLease(io, open_privacy=False, restore_native=True, restore_view=False)
    camera_lease = lease
    planner = None
    try:
        await lease.acquire()
        planner = SearchPlanner(lease.presets, time.monotonic(), lease.active)
        intent = camera_intents.load()
        planner.mode, planner.intent_revision = intent.mode, intent.revision
        planner.intent_status = intent.status
        if os.environ.get("FRIDAY_CAMERA_HOLD")=="1":planner.mode="hold"
        camera_planner = planner
        director = CameraDirector(presets=lease.presets, selected=SELECTED)
        planner.patrol = director.patrol
        from homeplane.embodied.camera_follow_picker import CameraFollowPicker

        planner.follow_picker = CameraFollowPicker(director, lambda: primary_follow_sample(),
            lambda: (planner.mode, planner.intent_revision), lambda mode: set_primary_camera_mode(mode))
        if not await camera_is_open(SELECTED):
            close_primary_view()
            return
        while state.get('status') != 'shutter_closed':
            now = time.monotonic()
            sample = dict(state, _local_received=last_frame, game=games.public,
                party_camera=party_camera.status(camera=SELECTED['id'],session=state.get('session_id'),
                    frame_mono=last_frame,now=now))
            elsewhere = any(item.get('people',0) and previews.status(cid)['state']=='live'
                            for cid,item in previews.sessions.items())
            if director.patrol is not None:
                director.patrol.observe(sample, now)
            director.apply_mode(planner.mode, planner.intent_revision)
            direction = director.choose(sample, now, focus=getattr(home,'camera_focus',None),
                                        event_focus=safety.event_focus(SELECTED['id'], sample.get('session_id')),
                                        occupied_elsewhere=elsewhere,
                                        review_pending=safety.review_pending(SELECTED['id'], sample.get('session_id')),
                                        fall_pending=safety.fall_pending(SELECTED['id'], sample.get('session_id')),
                                        sound_cue=camera_motion_cue(SELECTED['id'], sample,
                                                                    director.sound_search_cue)) if planner.mode!='hold' else None
            if planner.mode == 'hold':director.hold()
            if proof := director.take_sound_view():
                def source_current(owner=capture, source_generation=generation,
                                   session=sample['session_id'], revision=planner.intent_revision):
                    return (owner is not None and owner is capture and owner.returncode is None
                            and source_generation == generation and state.get('status') == 'live'
                            and state.get('session_id') == session and camera_planner is planner
                            and planner.mode in {'auto', 'survey'} and planner.intent_revision == revision)

                safety.offer_sound_search_frame(SELECTED['id'], proof, last_jpeg, source_current=source_current)
            state['camera_control'] = dict(planner.public(lease.presets), **director.public())
            if direction is not None:
                try:
                    def decision_current():
                        current = dict(state, _local_received=last_frame, game=games.public,
                            party_camera=party_camera.status(camera=SELECTED['id'],session=state.get('session_id'),
                                frame_mono=last_frame,now=time.monotonic()))
                        occupied = any(item.get('people',0) and previews.status(cid)['state']=='live'
                                       for cid,item in previews.sessions.items())
                        return director.decision_current(current, time.monotonic(), direction,
                            focus=getattr(home,'camera_focus',None), occupied_elsewhere=occupied,
                            event_focus=safety.event_focus(SELECTED['id'], current.get('session_id')),
                            review_pending=safety.review_pending(SELECTED['id'], current.get('session_id')),
                            fall_pending=safety.fall_pending(SELECTED['id'], current.get('session_id')),
                            sound_cue=camera_motion_cue(SELECTED['id'], current, director.sound_search_cue))
                    if isinstance(direction, str):
                        await motor_step(direction, sample['_local_received'], expected_intent=planner.intent_revision,
                                         decision_current=decision_current)
                        director.sent(time.monotonic())
                        lease.event('local_follow_impulse', direction=direction)
                    else:
                        await motor_step(direction, sample['_local_received'], expected_intent=planner.intent_revision,
                                         decision_current=decision_current, recall_started=director.reference_dispatched)
                except (RuntimeError, ValueError, OSError, TimeoutError) as error:
                    if not isinstance(direction, str):
                        director.view_recovery.refused(time.monotonic(), error)
                        state['camera_control'] = dict(planner.public(lease.presets), **director.public())
                        await asyncio.sleep(.3)
                        continue
                    # Capture connection is not ready during startup; retry only
                    # after a new fresh observation, with no queued motor commands.
                    if str(error) == 'native_camera_control_active':
                        director.yield_to_native(time.monotonic())
                    elif str(error) not in {'stale_input', 'camera_intent_changed', 'motor_busy', 'motor_request_expired', 'capture_source_changed', 'camera_view_limit'}:
                        state['camera_control']['phase'] = 'motor_unavailable'
                        director.failed(time.monotonic())
            await asyncio.sleep(.3)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if planner is None or planner.mode != 'survey':
            state["camera_control"] = {
                "owner": "none",
                "phase": "unavailable",
                "reason": "接管失败",
                "error_class": type(error).__name__,
            }
    finally:
        survey_ended = planner is not None and planner.mode == 'survey'
        if survey_ended:
            readback = camera_intent_readback(state.get('camera_control') or {}, mode='survey',
                                             revision=planner.intent_revision, status=planner.intent_status)
            state['camera_control'] = finish_camera_survey(dict(readback, owner='none'))
        camera_planner = None
        try:
            # No queued motor command may run after vendor tracking is restored.
            try:
                await reap(capture)
            finally:
                if state.get("status") == "shutter_closed":
                    restored = await lease.release(shutter_closed=True)
                else:
                    restored = await lease.release()
                released = dict(owner='none', phase='restored' if restored else 'restore_pending',
                                reason='镜头已释放' if restored else '镜头待释放')
                state['camera_control'] = dict(state['camera_control'], **released) if survey_ended else released
        finally:
            try:await io.close()
            finally:camera_lease = None


def rate(times):
    return (
        round((len(times) - 1) / (times[-1] - times[0]), 1) if len(times) > 1 and times[-1] > times[0] else 0
    )


async def notify():
    async with changed:
        changed.notify_all()


def view(*, scope='full', history=False):
    """在同一时刻判定画面新鲜度。健康探针、预览和看护采样无需生成全屋交互状态。"""
    now = time.monotonic()
    received = state.get('received_at')
    age = time.time() - received if last_frame and type(received) in (float, int) else None
    stale = state['status'] == 'live' and (age is None or not 0 <= age <= 1.5
                                           or not 0 <= now - last_frame <= 1.5)
    status = 'unavailable' if stale else state['status']
    if scope == 'health':
        return {'status': status}
    result = dict(state)
    result.pop('_patrol_view', None)
    result.pop('room_coverage', None)
    result.pop('room_view_source', None)
    result.pop('_preview_gestures', None)
    result.pop('_wake_source', None)
    result.pop('frame_counter_id', None)
    adjusting_view = result.pop('_coverage_adjusting', False)
    result["frame_age_ms"] = round(age * 1000) if age is not None and abs(age) < float("inf") else None
    if stale:
        result.update(status=status, reason='stream_stale', frame=None, people=[], hands=[], room=None)
    if camera_planner and result.get('camera_control'):
        result['camera_control'] = camera_intent_readback(result['camera_control'], mode=camera_planner.mode,
            revision=camera_planner.intent_revision, status=camera_planner.intent_status)
    if result['status'] != 'live' and result.get('camera_control'):
        result['camera_control'] = dict(result['camera_control'], view_usable=False, target_locked=False, event_focus=None)
    pet_current = (result['status'] == 'live' and camera_planner and camera_planner.mode in PET_MODES
                   and result.get('animals_intent') == camera_planner.intent_revision
                   and result.get('animals_current') is True)
    if not pet_current:
        result.update(animals=[],animals_current=False)
        if result.get('pet_tracking'):result['pet_tracking'] = dict(result['pet_tracking'],current=False)
    primary_state = 'stale' if stale else status
    recognizing = primary_state == 'live'
    recognition = ('running' if recognizing else 'recovering'
                   if primary_state == 'connecting' and state.get('recognition') == 'recovering' else 'waiting')
    result['recognition'] = recognition
    if scope == 'primary':
        return dict(status=status, recognition=recognition, camera_control=result.get('camera_control'),
                    pet_tracking=result.get('pet_tracking'))
    from homeplane.embodied.camera_provenance import camera_source_context
    layout = result.get('room') or {}
    registration = (layout.get('registration') or {}).get('status')
    scene = result.get('scene_visible')
    view_state = 'unknown'
    if recognizing:
        if adjusting_view or registration in ('moving', 'settling'):
            view_state = 'adjusting'
        elif layout and scene is not None:
            view_state = 'usable' if scene else 'limited'
    primary = dict(camera=SELECTED['id'], state=primary_state, frames=state['processed_frames'],
                   frame_counter_id=state.get('frame_counter_id'), recognition=recognition,
                   source_context=camera_source_context(SELECTED),
                   recognition_at=state.get('received_at') if recognizing else None,
                   view_state=view_state, error_stage=state.get('error_stage'),
                   latency_ms=state.get('pipeline_ms') if recognizing else None,
                   capture_progress=state.get('capture_progress'), capture_audio=state.get('capture_audio'),
                   camera_control=result.get('camera_control'))
    result['camera_sessions'] = [primary, *[previews.status(c['id'])
        for c in configuration()['cameras'] if c['id'] != SELECTED['id']]]
    # 预览在采集侧发布；识别超时不代表镜头失去了新画面。
    interrupted = getattr(wall, 'capture_interrupted_at', {})
    recovered_preview = getattr(wall, 'capture_preview_at', {})
    for session in result['camera_sessions']:
        preview = wall.frame(session['camera']) if session['state'] not in {'stopped', 'shutter_closed'} else None
        session['preview_fresh'] = preview is not None
        session['preview_at'] = preview[1] if preview is not None else None
        if scope == 'coverage' and history:
            session['frame_history'] = wall.history[session['camera']].snapshot(time.time())
        session['capture_gaps'] = list(wall.capture_gaps.get(session['camera'], ()))
        session['capture_interrupted_at'] = interrupted.get(session['camera'])
        session['capture_preview_at'] = recovered_preview.get(session['camera'])
        activity = getattr(safety, 'activity', None)
        if activity is not None and session.get('view_state') == 'usable':
            session['care_regions'] = activity.regions(session['camera'])
    if scope == 'coverage':
        fields = ('camera', 'state', 'recognition', 'source_context', 'frames', 'frame_counter_id',
                  'recognition_at', 'view_state', 'error_stage', 'latency_ms', 'care_regions',
                  'preview_fresh', 'preview_at', 'frame_history', 'capture_gaps', 'capture_interrupted_at', 'capture_preview_at')
        return dict(status=status, camera_sessions=[{key: row[key] for key in fields if key in row}
                                                    for row in result['camera_sessions']])
    result['party_camera'] = party_camera.status(camera=SELECTED['id'],session=state.get('session_id'),
        frame_mono=last_frame,now=now)
    result["game"] = games.viewer_state()
    result["recording"] = recorder.public()
    result['safety_recording'] = safety.recording_status()
    result["home"] = home.public()
    result["voice_sessions"] = [
        dict(camera=cid, **{key: snapshot.get(key) for key in (
            "enabled", "voice", "reason", "last_transcript", "last_event", "voice_command",
            "audio_input", "audio_analysis")})
        for cid, snapshot in [(SELECTED["id"], result["home"]),
                              *((cid, service.public()) for cid, service in secondary_homes.items())]]
    result['interactions'] = fleet.public(now)
    result['voice_input'] = not (PRIVATE/'voice-input-paused').exists()
    if result['status'] != 'live':
        result['game'] = dict(result['game'], players=[])
        if stale or (result['game'].get('mode') != 'off' and result['game'].get('status') != 'complete'):
            result['game'].update(status='paused', reason='实时画面已过期')
        if result['game']['source_recovery']['required']:
            result['game']['source_recovery'] = dict(result['game']['source_recovery'],ready=False,phase='camera')
    return result


def authorized(client, key):
    return bool(client and client.host in ALLOWED_IPS and secrets.compare_digest(key or "", KEY))


async def reap(process):
    if process and process.returncode is None:
        try:process.terminate()
        except ProcessLookupError:pass
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            try:process.kill()
            except ProcessLookupError:pass
            await process.wait()


async def run_source(my_generation):
    from homeplane.embodied.media_packet import media_bytes, media_text
    global capture, latest, last_frame, tracks, pet_tracks, last_jpeg, room, primary_wall_epoch
    global last_preview, last_preview_at
    primary_wall_epoch = wall.begin(SELECTED['id'])
    wall_epoch = primary_wall_epoch
    identities.session = f"{SESSION}_{my_generation}_{secrets.token_hex(3)}"
    state.update(session_id=identities.session, capture_progress=None, capture_audio=None)
    games.begin_source()
    source_scope = object()
    room_ok = False
    if room is not None:room.retire()
    room = None
    home.armed = False
    home.selected = False
    home.epoch += 1
    home.vad = []
    home.pending_audio = None
    home.wake_camera = None
    fleet.clear(SELECTED['id'])
    home.gesture.reset()
    tracks = Tracks()
    pet_tracks = PetTracks()
    processed_times.clear()
    captured_times.clear()
    # 已关闭的镜头核对开关时，保持上次读回，避免每次轮询都短暂显示为连接中。
    closed = state.get('status') == 'shutter_closed'
    state.update(
        status="shutter_closed" if closed else "connecting",
        recognition="waiting",
        reason="privacy_shutter_closed" if closed else None,
        frame=None,
        people=[],
        hands=[],
        animals=[],animals_current=False,animals_intent=None,pet_tracking=pet_tracks.public(),
        room=None,
        _patrol_view=None,
        game={"mode": games.mode, "status": "paused", "reason": "实时画面已过期", "players": []},
    )
    camera_task = None
    vision = None
    stage = "source_start"

    def recognition_failed(error_class):
        global latest, last_frame, last_jpeg, last_preview, last_preview_at
        nonlocal room_ok
        if (my_generation != generation or primary_wall_epoch != wall_epoch
                or state['status'] not in {'connecting', 'live'}):
            return
        if state.get('recognition') != 'recovering':
            # 撤销依赖识别的旧画面、跟踪和动作。原采集继续更新未标注预览。
            invalidate_calibration()
            room_ok = False
            latest, last_frame, last_jpeg, last_preview, last_preview_at = None, 0, b'', b'', 0.0
            identities.session = f"{SESSION}_{my_generation}_{secrets.token_hex(3)}"
        state.update(status='connecting', recognition='recovering', session_id=identities.session, frame=None,
                     reason='recognition_recovering', error_stage='vision_request', error_class=error_class)
    try:
        stage = 'shutter_readback'
        is_open = await camera_is_open(SELECTED)
        wall.shutter_readback(SELECTED['id'], wall_epoch, closed=not is_open)
        if not is_open:
            state.update(status='shutter_closed', reason='privacy_shutter_closed')
            await notify()
            return
        state.update(status='connecting', reason=None)
        stage = 'source_start'
        camera_task = asyncio.create_task(camera_search()) if SELECTED.get('takeover') else None
        # Preview may have been physically shuttered before this lease. Wait
        # for its read-back-confirmed takeover before asking the SDK for video.
        ready_by = time.monotonic() + 30
        while camera_task and not (
            camera_lease and camera_lease.snapshot and camera_lease.snapshot.get("status") == "owned"
        ):
            if camera_task.done() or time.monotonic() > ready_by:
                raise RuntimeError("camera_takeover_not_ready")
            await asyncio.sleep(0.1)
        stage = 'shutter_readback'
        if not await camera_is_open(SELECTED):
            wall.shutter_readback(SELECTED['id'], wall_epoch, closed=True)
            state.update(status='shutter_closed', reason='privacy_shutter_closed')
            await notify()
            return
        stage = 'source_start'
        capture_session = secrets.token_hex(16)
        audio_ingress = AudioIngress(SELECTED, capture_session)
        capture = await asyncio.create_subprocess_exec(
            str(PYTHON),
            "-B",
            "-m",
            "homeplane.embodied.capture_worker",
            env=capture_environment(SELECTED['id']),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=6_000_000,
        )
        vision = VisionProcess(VISION)
        capture.stdin.write(
            (
                json.dumps(
                    {"source": "miloco", "camera": SELECTED["id"], "motor": bool(camera_task),
                     "audio": True, "identity": False, "capture_session": capture_session}
                )
                + "\n"
            ).encode()
        )
        await capture.stdin.drain()
        queue = asyncio.Queue(maxsize=1)
        latest_item = None
        last_selection = None
        scene_data = {"objects": [], "observed_at": 0}

        async def observe_scene():
            nonlocal scene_data
            detector = SceneProcess(MODELS / "yolov8n.onnx")
            processed_at = None
            try:
                while my_generation == generation:
                    item = latest_item
                    frame_generation = item.get('_motion_generation') if isinstance(item, dict) else None
                    current = lambda i=item, m=frame_generation: scene_frame_current(
                        my_generation, wall_epoch, i, m, latest_item)
                    key = ((item['received_at'], item['capture_session'],
                            item['camera_source_context'], frame_generation) if current() else None)
                    if key is not None and key != processed_at:
                        processed_at = key
                        try:
                            result = await detector.analyze(media_bytes(item, 'jpeg'),
                                context=dict(generation=my_generation, wall_epoch=wall_epoch,
                                    motion_generation=frame_generation, capture_session=item['capture_session'],
                                    camera_source_context=item['camera_source_context']), current=current,
                                active=lambda i=item, m=frame_generation: scene_frame_current(
                                    my_generation, wall_epoch, i, m, latest_item, warming=True))
                        except Exception:
                            result = None
                        if result is not None and current():
                            source = {k: item[k] for k in ('type', 'received_at', '_motion_generation',
                                                          'capture_session', 'camera_source_context')}
                            scene_data = dict(result, observed_at=item['received_at'], _source=source)
                    if not scene_frame_current(my_generation, wall_epoch, scene_data.get('_source'),
                                               frame_generation, latest_item):
                        scene_data = {'objects': [], 'observed_at': 0}
                    if my_generation == generation:
                        state['scene_service'] = detector.status()
                    await asyncio.sleep(0.7)
            finally:
                scene_data = {'objects': [], 'observed_at': 0}
                await detector.close()
                if my_generation == generation:
                    state['scene_service'] = detector.status()

        last_video_lease=0.0
        async def receive():
            from homeplane.embodied.capture_output import read_packet
            nonlocal latest_item,last_video_lease
            reason, error_class = None, None
            try:
                while (item := await read_packet(capture.stdout)) is not None:
                    if my_generation != generation or state.get('status') == 'shutter_closed':return
                    if item.get("type") == "diagnostic":
                        state["capture_diagnostic"] = dict(
                            stage=item.get("stage"),
                            at=time.time(),
                            categories=item.get("categories"),
                            codes=item.get("codes"),
                        )
                        state.setdefault("capture_stages", []).append(state["capture_diagnostic"])
                        state["capture_stages"] = state["capture_stages"][-30:]
                        continue
                    if item.get('type') == 'capture_progress':
                        state['capture_progress'] = item
                        state['capture_audio'] = audio_ingress.status()
                        continue
                    if item.get("type") == "audio":
                        home.audio_allowed = home.audio_allowed and fleet.voice_current(SELECTED["id"], time.monotonic())
                        admission = (audio_ingress.reject('camera_paused') if state.get('status') == 'shutter_closed'
                            else audio_ingress.accept(item,wall=time.time(),mono=time.monotonic()))
                        safety.observe_audio(SELECTED['id'], admission)
                        home.offer_audio(admission)
                        continue
                    if item.get("type") == "motor_result":
                        future = motor_waiters.get(item.get("request_id"))
                        if future and not future.done():
                            future.set_result(item)
                        continue
                    if item.get('type')=='video':
                        if state.get('status')!='shutter_closed':wall.offer(SELECTED['id'],wall_epoch,item)
                        continue
                    if item.get("type") == "frame":
                        # Bind queued pixels to the motion epoch at receipt, before any await.
                        item['_motion_generation'] = motion_generation
                    latest_item = item
                    if item.get("type") == "frame":
                        audio_ingress.observe_frame(item,wall=time.time(),mono=time.monotonic())
                        if state.get('status') in {'connecting', 'live'}:
                            requested = safety.capture_frame(
                                SELECTED['id'], audio_ingress.session, audio_ingress.context,
                                audio_ingress.frame_at) is True
                            audio_ingress.renew_care_audio(
                                capture.stdin, now=time.monotonic(), requested=requested)
                        if time.monotonic()-last_video_lease>.7:
                            last_video_lease=time.monotonic()
                            capture.stdin.write((json.dumps(dict(action='video_window',enabled=wall.video[SELECTED['id']].subscribers>0))+'\n').encode())
                        captured_times.append(time.monotonic())
                        if state.get('status') != 'shutter_closed':wall.offer(SELECTED['id'], wall_epoch, item)
                    offer_frame(queue, item)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                reason, error_class = 'capture_stream_unavailable', type(error).__name__
            else:
                reason = 'source_closed'
            finally:
                if reason is not None and my_generation == generation:
                    latest_item = None
                    try:
                        await primary_capture_closed(my_generation, wall_epoch, reason, error_class)
                    finally:
                        if my_generation == generation and wall_epoch == primary_wall_epoch:
                            offer_frame(queue, dict(type='error', reason=reason, error_class=error_class))

        async def watch_primary():
            # 即使本路没有云台能力或处于手动保持，也必须独立核对隐私状态。
            from homeplane.embodied.previews import monitor_shutter
            nonlocal latest_item
            def active():
                return (my_generation == generation and primary_wall_epoch == wall_epoch
                        and primary_retired_scope != (my_generation, wall_epoch))
            reason, error = await monitor_shutter(SELECTED, camera_is_open, active)
            if not reason or not active():
                return
            latest_item = None
            if reason == 'privacy_shutter_closed':
                state.update(status='shutter_closed', reason=reason)
            receiver.cancel()
            try:
                await primary_capture_closed(my_generation, wall_epoch, reason, error, stage='shutter_readback')
            finally:
                if camera_task:
                    camera_task.cancel()
                offer_frame(queue, dict(type='error', reason=reason, error_class=error))

        receiver = asyncio.create_task(receive())
        privacy_task = asyncio.create_task(watch_primary(), name='friday-primary-privacy')
        scene_task = asyncio.create_task(observe_scene())
        try:
            while my_generation == generation:
                if camera_task and camera_task.done():
                    if state['status']=='shutter_closed':return
                    raise RuntimeError('camera_owner_unavailable')
                stage = "waiting_frame"
                item = await asyncio.wait_for(queue.get(), CAPTURE_RECEIVE_TIMEOUT)
                if item["type"] != "frame":
                    if state['status'] == 'shutter_closed':return
                    state.update(
                        status="unavailable",
                        reason=item.get("reason", "source_unavailable"),
                        error_class=item.get("error_class"),
                        error_stage="capture",
                        frame=None,
                        people=[],
                        hands=[],
                        room=None,
                        game={
                            "mode": games.mode,
                            "status": "paused",
                            "reason": "实时画面已过期",
                            "players": [],
                        },
                    )
                    await notify()
                    break
                frame_motion_generation = item.get('_motion_generation', motion_generation)
                if frame_motion_generation != motion_generation:
                    continue
                if not 0 <= time.time() - item['received_at'] <= 1.5:
                    safety.clear(SELECTED['id'])
                    fleet.clear(SELECTED['id'])
                    home.selected = False
                    home.epoch += 1
                    identities.discard()
                    continue
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    continue
                phase_at = time.monotonic()
                timings = dict(queue_age_ms=round((time.time()-item['received_at'])*1000,1))
                # Pixel data remains exclusively in local process pipes and memory.
                frame_scene = scene_data
                current_scene = ({k: frame_scene[k] for k in ('objects', 'scene_ms', 'observed_at')}
                    if scene_frame_current(my_generation, wall_epoch, frame_scene.get('_source'),
                                           frame_motion_generation, item) else {'objects': []})
                if room is not None and room.reg_info.get("status") in ("moving", "settling"):
                    current_scene = {"objects": []}
                rois = [
                    o["box"]
                    for o in current_scene["objects"]
                    if o["class"] == "person" and o["confidence"] >= 0.5
                ]
                pet_owner = camera_planner
                pet_revision = pet_owner.intent_revision if pet_owner and pet_owner.mode in PET_MODES else None
                stage = "vision_request"
                detection = await vision.detect({
                    "jpeg": media_text(item, "jpeg"),
                    "face_jpeg": media_text(item, "face_jpeg"),
                    "person_rois": rois,
                    "hand_interval_ms": 140 if games.mode not in ("off", "home") else 80,
                    "attention_enabled": True,
                    "animals_enabled": pet_revision is not None,
                }, on_failure=recognition_failed)
                if detection is None:
                    continue
                timings['vision_ms'] = round((time.monotonic()-phase_at)*1000,1)
                phase_at = time.monotonic()
                if my_generation != generation:
                    break
                if state.get('status') == 'shutter_closed':return
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_vision')
                    if frame_motion_generation == motion_generation:
                        safety.clear(SELECTED['id'])
                        fleet.clear(SELECTED['id']);home.selected=False;home.epoch+=1;identities.discard()
                    continue
                now = time.monotonic()
                picture = media_bytes(item, 'jpeg')
                if room is None:
                    room = RoomSession(CAMERA_STORAGE, scope=source_scope)
                hands = detection.get("hands", [])
                async with room_lock:
                    frame_room = room
                    frame_current = lambda: primary_frame_current(my_generation, frame_motion_generation, item['received_at'])
                    if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                        continue
                    masks = registration_masks(detection)
                    source_active = lambda: scene_frame_current(my_generation, wall_epoch, item,
                        frame_motion_generation, latest_item, warming=True)
                    registered = await frame_room.register(picture, masks, now, current=frame_current, active=source_active)
                    if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                        continue
                    people = tracks.update(detection, now, transform=frame_room.registration,
                        camera_moving=not registered or now < frame_room.command_until or frame_room.reg_info.get('status') in {'moving','settling'})
                    pet_active = (pet_revision is not None and camera_planner is pet_owner
                        and pet_owner.mode in PET_MODES and pet_owner.intent_revision == pet_revision)
                    animals = pet_tracks.update(detection, now, intent=pet_revision if pet_active else None,
                        transform=frame_room.registration,
                        camera_moving=not registered or now < frame_room.command_until or frame_room.reg_info.get('status') in {'moving','settling'})
                    if not scene_frame_current(my_generation, wall_epoch, frame_scene.get('_source'),
                                               frame_motion_generation, item):
                        current_scene = {'objects': []}
                    layout = (await frame_room.update(picture, people, hands, now, item['width'], item['height'],
                        current_scene['objects'], current=frame_current, active=source_active,
                        hands_sampled=detection.get('hands_sampled', True))) if registered else None
                    if layout is None:
                        if room_ok:games.suspend_source()
                        room_ok=False
                        tracks.invalidate();pet_tracks.clear();identities.discard()
                        people,hands,animals=[],[],[]
                        layout=unavailable_layout()
                    elif not room_ok:
                        games.begin_source()
                        room_ok=True
                    state['room_service']=frame_room.status()
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_layout')
                    continue
                if layout["registration"]["status"] in ("moving", "settling"):
                    for p in people:
                        p["motion"] = "camera_moving"
                    pet_tracks.clear()
                    animals = []
                timings['layout_ms'] = round((time.monotonic()-phase_at)*1000,1)
                phase_at = time.monotonic()
                identity_rows = await frame_identities(
                    identities, item, picture, people, detection,
                    now < frame_room.command_until or layout["registration"]["status"] in ("moving", "settling"))
                timings['identity_ms'] = round((time.monotonic()-phase_at)*1000,1)
                phase_at = time.monotonic()
                scene_visible = frame_room.scene_visible
                timings['visibility_ms'] = round((time.monotonic()-phase_at)*1000,1)
                state['pipeline_timing'] = dict(timings)
                if state.get('status')=='shutter_closed':return
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing']['dropped_stage'] = 'after_identity'
                    if frame_motion_generation == motion_generation:
                        safety.clear(SELECTED['id'])
                        fleet.clear(SELECTED['id'])
                        home.selected = False
                        home.epoch += 1
                        identities.discard()
                    continue
                by_track = {r["track"]: r for r in identity_rows}
                for person in people:
                    person["identity"] = by_track.get(str(person["id"]), dict(state="unknown", person_id=None))
                state["identity"] = dict(reason=identities.reason, tracks=identity_rows)
                safety.offer(SELECTED['id'], identities.session, people, now,
                    time.monotonic() - (time.time() - item['received_at']),
                    stable=scene_visible and layout['registration'].get('status') == 'locked'
                        and now >= frame_room.command_until,
                    jpeg=picture, aspect=item['width'] / max(1, item['height']),
                    source_context=item.get('camera_source_context'), source_name=item.get('camera_source_name'),
                    capture_session=item.get('capture_session'),
                    activity_view=scene_visible and now >= frame_room.command_until
                    and layout['registration'].get('status') not in {'moving', 'settling', 'lost', 'stale'})
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_safety')
                    continue
                wall.observe(SELECTED['id'],identities.session,people,item['received_at'],
                    hands=hands,
                    moving=layout['registration'].get('status') in {'moving','settling','lost','stale'})
                if practice.suppresses(SELECTED['id']):
                    # Practising OK must neither join nor start a game. Keep its
                    # latch closed until the person releases after the lesson.
                    games.gesture_latched = True
                    games.gesture_last = now
                    games.gesture_release = None
                    game = games.public
                else:
                    game_now = time.monotonic()
                    game = games.update(people, layout["registration"], game_now if games.mode == 'beam' else now,
                                        hands, captured_at=game_now-(time.time()-item['received_at']),
                                        aspect=item['width']/max(1, item['height']))
                extension_events = registry.observe(
                    camera=SELECTED["id"], session=identities.session, people=people, hands=hands, game=game, now=now
                )
                for event in extension_events:
                    home.spawn(
                        bindings.dispatch(
                            event,
                            camera=SELECTED["id"],
                            session=identities.session,
                            bound_track=games.preferred_track,
                            now=now,
                            current=lambda e=event, g=my_generation, m=frame_motion_generation, at=item['received_at']: (
                                primary_frame_current(g, m, at)
                                and interaction_enabled
                                and not practice.suppresses(SELECTED['id'])
                                and games.preferred_track == e.track
                                and 0 <= time.monotonic() - e.observed_mono <= 1.5
                            ),
                        )
                    )
                state["extension_events"] = [e.model_dump() for e in extension_events]
                phase_at = time.monotonic()
                if interaction_enabled:
                    await home.enable()
                elif not interaction_enabled:
                    home.armed = False
                if state.get('status')=='shutter_closed':return
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_enable')
                    continue
                last_selection = games.selected_mode
                game_window, party_window, game_active = interaction_game_window(SELECTED['id'], time.monotonic())
                input_revision = sync_camera_input(home, SELECTED['id'], now)
                camera_active = interaction_enabled and input_revision is not None
                gesture_active = camera_active and not game_active
                practice.observe(SELECTED['id'], identities.session, people, hands,
                    layout['registration'], now, now-(time.time()-item['received_at']),
                    hands_sampled=detection.get('hands_sampled', True))
                interaction_events=fleet.update(SELECTED['id'],identities.session,people,hands,
                    layout['registration'],gesture_active,now,game_window=(game_window,party_window),
                    game_active=game_active, hands_sampled=detection.get('hands_sampled', True),
                    captured_mono=time.monotonic()-(time.time()-item['received_at']))
                for event in interaction_events:
                    event['_game_window'] = game_window
                    event['_party_window'] = party_window
                    event['_input_revision'] = input_revision
                voice_now = time.monotonic()
                voice_captured_mono = voice_now - (time.time() - item['received_at'])
                home.audio_allowed=fleet.voice(SELECTED['id'],voice_now,session=identities.session,
                    enabled=camera_active and home.armed and 0 <= voice_now-now <= 1.5
                        and not (PRIVATE/'voice-input-paused').exists())
                await home.observe(
                    people,
                    detection.get("faces", []),
                    layout["registration"],
                    now,
                    capture,
                    camera_active and home.armed,
                    fleet.cameras.get(SELECTED['id'], {}).get('owner'),
                    gestures_enabled=False,
                    session_id=identities.session,
                    captured_mono=voice_captured_mono,
                )
                if state.get('status')=='shutter_closed':return
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_home')
                    continue
                await dispatch_interactions(interaction_events)
                if not primary_frame_current(my_generation, frame_motion_generation, item['received_at']):
                    if my_generation != generation:return
                    state['pipeline_timing'] = dict(timings, dropped_stage='after_dispatch')
                    continue
                timings['interaction_ms'] = round((time.monotonic()-phase_at)*1000,1)
                state['pipeline_timing'] = dict(timings)
                processed_times.append(time.monotonic())
                if item.get("preview"):
                    last_preview = media_bytes(item, 'preview')
                    last_preview_at = item["preview_at"]
                last_jpeg = picture
                last_frame = time.monotonic()-(time.time()-item['received_at'])
                if not scene_frame_current(my_generation, wall_epoch, frame_scene.get('_source'),
                                           frame_motion_generation, item):
                    current_scene = {'objects': []}
                calibration_frames.publish(frame_room.draft, picture,
                    dict(width=item['width'],height=item['height'],room=layout,people=[],hands=[],status='live'),
                    calibration_source(),item['received_at'])
                state.update(
                    status="live",
                    recognition="running",
                    _preview_gestures=recent_preview_gestures(
                        state.get('_preview_gestures', {}) if state.get('status') == 'live' else {},
                        hands, item['received_at']),
                    tracking_current=tracks.input_valid,
                    animals=animals,animals_current=pet_tracks.current,
                    animals_intent=pet_revision if pet_active else None,pet_tracking=pet_tracks.public(),
                    scene_visible=scene_visible, _coverage_adjusting=False,
                    _patrol_view=getattr(frame_room, 'patrol_view', None) if registered else None,
                    room_coverage=getattr(frame_room, 'room_coverage', None) if registered else None,
                    room_view_source=getattr(frame_room, 'nonce', None) if registered else None,
                    _wake_source=(item.get('capture_session'), item.get('camera_source_context')),
                    reason=None,
                    frame=item["jpeg"],
                    width=item["width"],
                    height=item["height"],
                    error_class=None,
                    error_stage=None,
                    received_at=item["received_at"],
                    processed_frames=state["processed_frames"] + 1,
                    people=people,
                    hands=hands,
                    room=layout,
                    game=game,
                    scene=current_scene,
                    inference_ms=round(detection.get("inference_ms", 0), 1),
                    body_ms=round(detection.get("body_ms", 0), 1),
                    hand_ms=round(detection.get("hand_ms", 0), 1),
                    animal_ms=round(detection.get("animal_ms", 0), 1),
                    capture_fps=rate(captured_times),
                    processed_fps=rate(processed_times),
                    capture_encode_ms=item.get("capture_encode_ms"),
                    native_size=item.get("native_size"),
                    stream_quality=item.get("stream_quality"),
                    host_decode_ms=item.get("host_decode_ms"),
                    raw_fps=item.get("raw_fps"),
                    decoded_fps=item.get("decoded_fps"),
                    hardware_decoding=item.get("hardware_decoding"),
                    pipeline_ms=round((time.time() - item["received_at"]) * 1000, 1),
                )
                registration = (layout.get('registration') or {}).get('status')
                published_view = ('adjusting' if registration in ('moving', 'settling') else
                                  'unknown' if not layout or scene_visible is None else
                                  'usable' if scene_visible else 'limited')
                wall.recognition_published(SELECTED['id'], wall_epoch, received_at=item['received_at'],
                                           view=published_view)
                latest = now
                await notify()
        finally:
            receiver.cancel()
            scene_task.cancel()
            privacy_task.cancel()
            await asyncio.gather(receiver, scene_task, privacy_task, return_exceptions=True)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if my_generation == generation:
            if stage == 'shutter_readback' and wall_epoch == primary_wall_epoch:
                state.update(status='unavailable')
            await primary_capture_closed(my_generation, wall_epoch, 'source_or_detector_unavailable',
                                         type(error).__name__, stage=stage)
    finally:
        try:
            await primary_capture_closed(my_generation, wall_epoch, 'source_closed')
        finally:
            wall.clear(SELECTED['id'], wall_epoch)
            safety.clear(SELECTED['id'])
            try:
                state['identity_cleanup_pending'] = await close_identity(identities) is False
            finally:
                try:
                    try:
                        await close_rooms(source_scope)
                    finally:
                        if camera_task:
                            camera_task.cancel()
                            await asyncio.gather(camera_task, return_exceptions=True)
                finally:
                    try:await reap(capture)
                    finally:
                        try:
                            if vision is not None:await vision.close()
                        finally:capture = None


async def supervised_source(my_generation):
    retry = 0
    while my_generation == generation:
        previous_frames = state.get('processed_frames', 0)
        await run_source(my_generation)
        if my_generation != generation:
            return
        if state['status'] == 'shutter_closed':
            retry, delay = 0, 15
        else:
            # 正常关闭不累计故障；本轮重新识别到画面后重置连续失败退避。
            recovered = state.get('processed_frames', 0) > previous_frames
            retry = 1 if recovered else retry + 1
            delay = min(30, 2 ** min(retry, 5))
        state["reconnect_attempt"] = retry
        await asyncio.sleep(delay)


async def start():
    global task, generation, last_frame
    if task and not task.done():
        return
    generation += 1
    last_frame = 0
    task = asyncio.create_task(supervised_source(generation))
    for selected in configuration()["cameras"]:
        if selected["id"] != SELECTED["id"]:
            await previews.start(selected["id"])


async def stop():
    global task, generation, last_frame
    home.selected = False
    home.armed = False
    home.vad = []
    home.pending_audio = None
    home.gesture.reset()
    generation += 1
    wall.cancel_capture_interruption(SELECTED['id'])
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        task = None
    await previews.close()
    for camera_id in list(fleet.cameras):clear_camera(camera_id)
    for service in secondary_homes.values():
        service.armed=False
        await service.close()
    secondary_homes.clear()
    last_frame = 0
    games.reset("off")
    state.update(
        status="stopped",
        recognition="waiting",
        reason=None,
        frame=None,
        people=[],
        hands=[],
        room=None,
        _patrol_view=None,
        game={"mode": games.mode, "status": "paused", "reason": "实时画面已过期", "players": []},
    )
    await notify()


@asynccontextmanager
async def lifespan(app):
    await safety.start()
    if os.environ.get("FRIDAY_START_IDLE") != "1":
        await start()
    else:
        state["camera_control"] = {"owner": "none", "phase": "idle", "reason": "识别尚未启动"}
    yield
    try:
        await calibration_saver.close()
    finally:
        await stop()
    await previews.close()
    await home.close()
    await safety.close()
    identity_store.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get('/api/safety/status')
async def safety_status():
    return safety.status()


@app.post('/api/safety/policy')
async def safety_policy_changed():
    await safety.sync_policy()
    return {'revision': safety.policy_revision}


def identity_authorized(request):
    if request.client.host not in {"127.0.0.1", "::1"} or not secrets.compare_digest(
        request.headers.get("x-friday-worker", ""), (PRIVATE / "control-key").read_text().strip()
    ):
        raise HTTPException(403)


@app.get("/api/internal/identity")
async def identity_status(request: Request):
    identity_authorized(request)
    status = view(scope='health')['status']
    primary=dict(camera=SELECTED["id"], session=identities.session, state=status,
                reason=identities.reason, diagnostics=identities.diagnostics(), tracks=identities.public() if status=='live' else [])
    sessions=[dict(primary)]
    for camera_id,item in previews.sessions.items():
        recognizer=item.get('recognizer')
        report=previews.status(camera_id)
        sessions.append(dict(recognizer.identity_status(),state=report['state']) if recognizer and report['state']=='live'
            else dict(camera=camera_id,state=report['state'],tracks=[]))
    return dict(primary,sessions=sessions)


@app.post("/api/internal/identity/register")
async def identity_register(request: Request):
    identity_authorized(request)
    body = await request.json()
    if set(body) != {"camera", "session", "track", "person"}:
        raise HTTPException(409, "identity_session_changed")
    pipeline=identities if body['camera']==SELECTED['id'] and view(scope='health')['status']=='live' else None
    if pipeline is None:
        entry=previews.sessions.get(body['camera'],{})
        recognizer=entry.get('recognizer')
        if recognizer and previews.status(body['camera'])['state']=='live':pipeline=recognizer.identities
    if pipeline is None or body['session']!=pipeline.session:raise HTTPException(409,'identity_session_changed')
    try:
        return await asyncio.to_thread(pipeline.enroll, body["track"], body["person"])
    except (TypeError, ValueError) as error:
        raise HTTPException(409, str(error)) from None


@app.middleware("http")
async def privacy(request, call_next):
    audio_access = (
        request.url.path.startswith("/audio/")
        and request.client.host in configuration().get("speaker_hosts", [])
        and secrets.compare_digest(request.query_params.get("k", ""), KEY)
    )
    if (
        request.url.path not in {"/health", "/", "/games"}
        and not request.url.path.startswith("/assets/")
        and not audio_access
        and not authorized(request.client, request.query_params.get("k"))
    ):
        return JSONResponse({"error": "viewer_access_required"}, status_code=403)
    limit = (
        8 * 1024 * 1024
        if request.url.path == "/api/record/chunk"
        else 3_000_000
        if request.url.path == "/api/calibration"
        else 16384
    )
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                return JSONResponse({"code": "request_budget_exceeded"}, status_code=413)
        request._body = bytes(body)
        origin = request.headers.get("origin")
        if origin and origin != "http://" + request.headers.get("host", ""):
            return JSONResponse({"code": "unauthorized"}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors "+configuration()['main_origin']
    )
    return response


@app.post('/api/interaction')
async def interaction_policy(request: Request):
    global interaction_enabled
    body = await request.json()
    if set(body) != {'enabled'} or type(body['enabled']) is not bool:
        raise HTTPException(422)
    interaction_enabled = body['enabled']
    if not interaction_enabled:
        for camera_id in list(fleet.cameras):
            clear_interactions(camera_id)
        for service in [home, *secondary_homes.values()]:
            service.armed = service.selected = False
            service.epoch += 1
            service.vad = []
            service.pending_audio = None
            service.wake_camera = None
    return dict(enabled=interaction_enabled)


@app.get("/assets/{name:path}")
async def asset(name: str, request: Request):
    from .game_assets import game_asset_path
    path = game_asset_path(name)
    if path is None:
        raise HTTPException(404)
    return static_asset(path,request.headers)


@app.get("/audio/{token}")
async def speech_audio(token: str):
    import re

    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise HTTPException(404)
    path = DATA / "speech" / ("reply-" + token + ".m4a")
    if not path.is_file() or time.time() - path.stat().st_mtime > 180:
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/mp4")


@app.post("/api/voice")
async def voice_control(request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    data = await request.json()
    if set(data) not in ({'quiet'},{'input'}) or type(next(iter(data.values()),None)) is not bool:
        raise HTTPException(400)
    is_input='input' in data
    marker = PRIVATE / ('voice-input-paused' if is_input else 'voice-paused')
    paused=not data['input'] if is_input else data['quiet']
    if paused:
        marker.touch(mode=0o600)
    else:
        marker.unlink(missing_ok=True)
    if is_input:
        if paused:
            await safety.pause_sound()
        armed=home.armed
        for service in [*secondary_homes.values(),home]:await service.close()
        if armed:await home.enable()
    return {'quiet':(PRIVATE/'voice-paused').exists(),'voice_input':not (PRIVATE/'voice-input-paused').exists()}


@app.post("/api/previews/{camera_id}")
async def start_preview(camera_id: str, request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    if camera_id == SELECTED["id"]:
        return {"state": view(scope="health")["status"], "camera": camera_id, "primary": True}
    return await previews.start(camera_id)


def primary_recovery_frame():
    if (state.get('status') == 'connecting' and state.get('recognition') == 'recovering'
            and capture is not None and capture.returncode is None):
        return wall.frame(SELECTED['id'])
    return None


@app.get("/api/previews/{camera_id}")
async def preview_status(camera_id: str, request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    if camera_id == SELECTED["id"]:
        report = view(scope='primary')
        return {
            "state": report["status"],
            "camera": camera_id,
            "frames": state["processed_frames"],
            "primary": True,
            "recognition": report['recognition'],
            "hand_gestures": [name for name, stamp in state.get("_preview_gestures", {}).items()
                              if 0 <= time.time() - stamp < 2] if report["recognition"] == "running" else [],
            "frame_available": report['recognition'] == 'recovering' and bool(primary_recovery_frame()),
            "camera_control": report.get('camera_control'),
            "pet_tracking": report.get('pet_tracking'),
            "follow_target_available": report['status'] == 'live' and (report.get('camera_control') or {}).get('owner') == 'friday',
        }
    return previews.status(camera_id)


@app.get("/api/previews/{camera_id}/frame")
async def preview_frame(camera_id: str, request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    if camera_id == SELECTED['id']:
        recovery_frame = primary_recovery_frame()
        frame = recovery_frame[0] if recovery_frame else last_preview if view(scope='health')['status'] == 'live' else None
    else:
        frame = previews.frame(camera_id)
    if not frame:
        raise HTTPException(409, detail="camera_frame_unavailable")
    return Response(frame, media_type="image/jpeg")


def primary_follow_sample():
    if capture is None or capture.returncode is not None:
        return {}
    now = time.monotonic()
    return dict(state, _local_received=last_frame, game=games.public,
                _follow_motion=motion_generation, _follow_stable=not motor_waiters and last_frame > motor_last_sent,
                party_camera=party_camera.status(camera=SELECTED['id'], session=state.get('session_id'),
                                                 frame_mono=last_frame, now=now))


def follow_picker(camera_id, request):
    if request.client.host not in {'127.0.0.1', '::1'}:
        raise HTTPException(403)
    origin = request.headers.get('origin')
    if origin and origin != 'http://' + request.headers.get('host', ''):
        raise HTTPException(403)
    if camera_id != SELECTED['id']:
        return previews.follow_picker(camera_id)
    if (camera_planner is None or camera_lease is None or not camera_lease.snapshot
            or camera_lease.snapshot.get('status') != 'owned'):
        raise ValueError('follow_target_unavailable')
    return camera_planner.follow_picker


@app.get('/api/previews/{camera_id}/follow-target')
async def follow_target_view(camera_id: str, request: Request):
    try:
        result = follow_picker(camera_id, request).snapshot()
    except ValueError:
        raise HTTPException(409, detail='follow_target_unavailable') from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@app.post('/api/previews/{camera_id}/follow-target')
async def follow_target_command(camera_id: str, command: FollowCommand, request: Request):
    try:
        return follow_picker(camera_id, request).command(command)
    except (ValueError, RuntimeError, OSError):
        raise HTTPException(409, detail='follow_target_unavailable') from None


@app.post('/api/party-camera')
async def party_camera_control(request: Request):
    try:
        return party_camera.command(await request.json(),dict(view(),_local_received=last_frame),
            time.monotonic(),motor_busy=bool(motor_waiters),motor_last_sent=motor_last_sent)
    except ValueError as error:
        raise HTTPException(409,detail=str(error))from None


@app.get('/api/practice/capabilities')
async def practice_capabilities():
    return practice.capabilities()


@app.post('/api/practice/start')
async def practice_start(request: Request):
    data = await request.json()
    context = {}
    if data.get('request_id') is not None:
        try:context = practice.request_context(data['request_id'],data.get('expected_scope'))
        except ValueError:raise HTTPException(409,detail='practice_source_changed') from None
    if games.mode not in {'off', 'home'}:
        return dict(phase='blocked', reason='game_active',**context)
    if not any(s['state'] == 'live' for s in view()['camera_sessions']):
        return dict(phase='blocked', reason='camera_not_ready',**context)
    try:
        if context:
            return practice.begin_request(data.get('gesture'),[c['id'] for c in configuration()['cameras']],
                data['request_id'],data.get('expected_scope'),data.get('not_after'),data.get('lease_deadline'))
        return practice.begin(data.get('gesture'), [c['id'] for c in configuration()['cameras']])
    except ValueError:
        raise HTTPException(409, detail='practice_not_ready') from None


@app.post('/api/practice/status')
async def practice_status(request: Request):
    data = await request.json()
    if data.get('request_id') is not None:
        try:return practice.status_request(data['request_id'],data.get('expected_scope'))
        except ValueError:raise HTTPException(409,detail='practice_source_changed') from None
    if not isinstance(data.get('token'), str):
        raise HTTPException(422)
    return practice.status(data['token'])


@app.post('/api/practice/stop')
async def practice_stop(request: Request):
    data = await request.json()
    if data.get('request_id') is not None:
        try:return practice.stop_request(data['request_id'],data.get('expected_scope'))
        except ValueError:raise HTTPException(409,detail='practice_source_changed') from None
    if not isinstance(data.get('token'), str):
        raise HTTPException(422)
    return practice.stop(data['token'])


@app.get('/api/wall')
async def camera_wall_status():
    primary = view()
    states = {c['id']: previews.status(c['id']) for c in configuration()['cameras'] if c['id'] != SELECTED['id']}
    states[SELECTED['id']] = dict(state=primary['status'],
        recognition='running' if primary['status']=='live' else 'waiting',
        people=len(primary.get('people', [])), hands=len(primary.get('hands', [])))
    result=wall.view(states)
    names=identity_store.labels()
    for camera in result['cameras']:
        observation=camera.get('overlay')
        if observation:
            camera['overlay']=dict(observation,people=[dict(p,**({'name':names[p['person_id']]}
                if p.get('person_id') in names else {})) for p in observation['people']])
    return JSONResponse(result, headers={'Cache-Control':'no-store'})


@app.get('/api/wall/{camera_id}/frame')
async def camera_wall_frame(camera_id: str):
    if camera_id not in wall.epochs:raise HTTPException(404)
    value = wall.frame(camera_id)
    if value is None:raise HTTPException(409, detail='camera_frame_unavailable')
    return Response(value[0], media_type='image/jpeg', headers={'Cache-Control':'no-store',
        'X-Friday-Frame-Age-Ms':str(max(0, round((time.time()-value[1])*1000))),
        'X-Friday-Frame-At':str(value[1])})


@app.get('/api/wall/{camera_id}/video')
async def camera_wall_video(camera_id: str):
    relay=wall.video.get(camera_id)
    if relay is None:raise HTTPException(404)
    if relay.subscribers>=2:raise HTTPException(429)
    return StreamingResponse(relay.stream(),media_type='application/octet-stream',
        headers={'Cache-Control':'no-store','X-Friday-Video':'annex-b-v1'})


@app.get('/api/wall/{camera_id}/still')
async def camera_wall_still(camera_id: str):
    if camera_id not in wall.epochs:raise HTTPException(404)
    value=wall.still(camera_id)
    if value is None:raise HTTPException(409,detail='camera_frame_unavailable')
    return Response(value[0],media_type='image/jpeg',headers={'Cache-Control':'no-store',
        'X-Friday-Frame-Unix-Ms':str(int(value[1]*1000))})


@app.post('/api/previews/{camera_id}/control')
async def preview_control(camera_id: str, request: Request):
    if request.client.host not in {'127.0.0.1','::1'}:
        raise HTTPException(403)
    origin = request.headers.get('origin')
    if origin and origin != 'http://' + request.headers.get('host', ''):
        raise HTTPException(403)
    data = await request.json()
    if not isinstance(data, dict):raise HTTPException(400)
    direction, mode = data.get('direction'), data.get('mode')
    survey_revision = data.get('survey_revision')
    if bool(direction)==bool(mode) or survey_revision is not None and (direction is not None or mode != 'hold'):
        raise HTTPException(400)
    if camera_id == SELECTED['id']:
        if direction:
            if not camera_planner:raise HTTPException(409, detail='camera_not_owned')
            return await manual_motor(request)
        return await camera_control(request)
    try:
        options = {'survey_revision': survey_revision} if survey_revision is not None else {}
        return await previews.control(camera_id, direction=direction, mode=mode, **options)
    except ValueError:raise HTTPException(400) from None
    except (RuntimeError,OSError,TimeoutError):
        raise HTTPException(409,detail='motor_not_ready') from None


@app.get("/")
async def index():
    return HTMLResponse(static_page(HERE / 'static/index.html'),headers={'Cache-Control':'no-cache'})


@app.get("/games")
async def game_page():
    return HTMLResponse(static_page(HERE / 'static/games.html'),headers={'Cache-Control':'no-cache'})


@app.post('/api/game/presentation')
async def game_presentation(request: Request):
    origin = request.headers.get('origin')
    if origin and origin != 'http://' + request.headers.get('host', ''):
        raise HTTPException(403)
    try:
        return games.observe_presentation(await request.json())
    except (TypeError, ValueError):
        raise HTTPException(409, detail='game_view_changed') from None


@app.post("/api/game")
async def game_control(request: Request):
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(400, detail='invalid_game_request')
    action = data.get('action')
    if action is not None and (not isinstance(action, str) or action not in {'select','prepare','start','pause','resume'}):
        raise HTTPException(400, detail='invalid_game_action')
    if set(data)-{'mode','action','difficulty','ski_trail','ski_warmup','tennis_variant','quest_route',
                  'expected_context','expected_revision'}:
        raise HTTPException(400, detail='invalid_game_request')
    if action == 'prepare':
        mode = data.get('mode')
        option = 'quest_route' if mode == 'quest' else 'tennis_variant'
        if mode not in ('quest', 'tennis') or option not in data:
            raise HTTPException(400, detail='invalid_' + option)
    if 'difficulty' in data and (type(data['difficulty']) is not str
            or action not in {'select','prepare','start'} or data.get('mode') not in {'quest','ski','tennis','hiit'}):
        raise HTTPException(400, detail='invalid_game_difficulty')
    if 'ski_trail' in data and (type(data['ski_trail']) is not str or action != 'select' or data.get('mode') != 'ski'):
        raise HTTPException(400, detail='invalid_ski_trail')
    if 'ski_warmup' in data and (data['ski_warmup'] is not True or action != 'start' or data.get('mode') != 'ski'):
        raise HTTPException(400, detail='invalid_ski_warmup')
    if 'tennis_variant' in data and (type(data['tennis_variant']) is not str or action not in {'select', 'prepare'}
                                     or data.get('mode') != 'tennis'):
        raise HTTPException(400, detail='invalid_tennis_variant')
    if 'quest_route' in data and (type(data['quest_route']) is not str or action not in {'select', 'prepare'}
                                  or data.get('mode') != 'quest'):
        raise HTTPException(400, detail='invalid_quest_route')
    if not games.control_current(data.get('expected_context'),data.get('expected_revision')):
        raise HTTPException(409, detail='game_state_changed')
    if practice.active() and action != 'pause' and data.get("mode", "quest") not in {"off", "home"}:
        raise HTTPException(409, detail="practice_active")
    try:
        if action in {'pause', 'resume'}:
            if data.get('mode') != games.mode:
                raise ValueError('game_changed')
            games.set_paused(action == 'pause')
        elif action in {'select', 'prepare'}:
            options = {key: data[key] for key in ('difficulty', 'ski_trail', 'tennis_variant', 'quest_route') if key in data}
            if action == 'prepare':
                options['replace_round'] = True
            games.select(data.get("mode", "quest"), **options)
        else:
            games.require_game_view(data.get('mode', 'off'))
            if data.get('ski_warmup') and games.mode != 'off' and not games.complete:
                raise ValueError('game_changed')
            options = {key: data[key] for key in ('difficulty', 'ski_warmup') if key in data}
            games.reset(data.get("mode", "off"), **options)
        if data.get("action") == "start" and games.mode != "off":
            await start()
        if action not in {'pause','resume'} and games.selected_mode == "home" and data.get("mode") != "off":
            await home.enable()
            await start()
    except ValueError as error:
        if str(error) in {'game_input_not_ready','game_presentation_not_ready'}:
            raise HTTPException(409, detail=str(error))
        raise HTTPException(400)
    return games.public


@app.post("/api/home/curtain")
async def curtain_control(request: Request):
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    if not interaction_enabled or not home.enabled or not home.armed:
        raise HTTPException(409, detail="home_mode_required")
    data = await request.json()
    action = data.get("action")
    if action not in ("open", "close"):
        raise HTTPException(400)
    home.spawn(home.command(action, "manual:" + secrets.token_hex(10), "explicit_button"))
    return {"status": "accepted", "action": action}


@app.post("/api/record")
async def record_control(request: Request):
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    data = await request.json()
    action = data.get("action")
    async with record_lock:
        try:
            if action == "arm":
                return recorder.arm(data.get("enabled") is True)
            if request.client.host not in {"127.0.0.1", "::1"}:
                raise HTTPException(403)
            if action == "start":
                return recorder.start(data.get("mime"))
            if action == "finish":
                return recorder.finish(data.get("id"))
            if action == "error":
                if recorder.state["status"] not in ("recording", "stopping"):
                    recorder.state.update(
                        status="error", armed=False, reason=str(data.get("reason", ""))[:120]
                    )
                    recorder.persist()
                return recorder.public()
            raise ValueError("invalid_recording_action")
        except ValueError as e:
            raise HTTPException(409, detail=str(e))


@app.post("/api/record/chunk")
async def record_chunk(request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > 8 * 1024 * 1024:
            raise HTTPException(413)
        chunks.append(chunk)
    async with record_lock:
        try:
            return recorder.append(request.query_params.get("id"), b"".join(chunks))
        except ValueError as e:
            raise HTTPException(409, detail=str(e))


@app.get("/api/record/file")
async def recording_file(request: Request):
    if (
        request.query_params.get("id") != recorder.state.get("id")
        or recorder.state["status"] != "saved"
        or recorder.path is None
    ):
        raise HTTPException(404)
    return FileResponse(recorder.path, media_type=recorder.mime, filename=recorder.path.name)


@app.get("/health")
async def health():
    return {"ready": True, "video_live": view(scope="health")["status"] == "live"}


@app.get("/api/coverage")
async def coverage():
    return view(scope='coverage')


@app.get("/api/coverage/sample")
async def coverage_sample():
    return view(scope='coverage', history=True)


@app.get("/api/status")
async def status():
    result = view()
    result.pop("frame", None)
    result['safety_review'] = safety.review_status()
    return result


@app.get("/api/frame")
async def frame():
    return view()


async def live_packet(previous, preview_sent=None):
    """两种传输共用帧边界和时效判定。每个游戏连接单独记住最新预览。"""
    if previous == state["processed_frames"]:
        async with changed:
            if previous == state["processed_frames"]:
                try:
                    await asyncio.wait_for(changed.wait(), 1)
                except asyncio.TimeoutError:
                    pass
    meta = view()
    meta.pop("frame", None)
    meta["sent_at"] = time.time()
    jpeg = b""
    if preview_sent is not None:
        meta["preview_at"] = last_preview_at
        if (meta["status"] == "live" and last_preview and last_preview_at != preview_sent
                and 0 <= meta["sent_at"] - last_preview_at < 1.5):
            jpeg, preview_sent = last_preview, last_preview_at
    elif meta["status"] == "live":
        jpeg = last_jpeg
    encoded = json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode()
    packet = b"".join((struct.pack(">II", len(encoded), len(jpeg)), encoded, jpeg))
    return meta["processed_frames"], preview_sent, packet


@app.get("/api/live")
async def live(request: Request):
    async def stream():
        previous = -1
        while not await request.is_disconnected():
            previous, _, packet = await live_packet(previous)
            yield packet

    return StreamingResponse(
        stream(), media_type="application/octet-stream", headers={"X-Friday-Protocol": "1"}
    )


@app.get("/api/calibration")
async def calibration():
    if state.get('status')!='live':raise HTTPException(409,detail='等待画面稳定后再校准')
    try:return calibration_frames.open(calibration_source())
    except ValueError:raise HTTPException(409,detail='等待画面稳定后再校准')from None


@app.post("/api/calibration")
async def save_calibration(request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    try:
        if int(request.headers.get('content-length', '0')) > 3_000_000:
            raise HTTPException(413)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 3_000_000:
                raise HTTPException(413)
            body.extend(part)
        data = json.loads(body)
        config = dict(data['config'])
        source = config.pop('_source', None)
        reference = base64.b64decode(data["reference_jpeg"], validate=True)
        reference = calibration_frames.resolve(source,reference,calibration_source())
        result = await calibration_saver.save(config, reference, current=lambda: (
            calibration_frames.valid(source,calibration_source()) and state.get('status') == 'live'))
    except HTTPException:
        raise
    except Exception as error:
        reason = str(error)
        code, message = (409, '画面已更新，请重新校准') if reason == 'calibration_source_changed' else (
            (409, '正在保存，请稍候') if reason == 'calibration_busy' else (
            (503, '暂时无法保存，请稍后重试') if reason == 'calibration_unavailable' else
            (400, '请检查标记位置和参考画面')))
        raise HTTPException(code, detail=message) from None
    return result


@app.post("/api/viewer")
async def viewer(request: Request):
    if request.client.host not in configuration().get("tv_viewer_hosts", []):
        raise HTTPException(403)
    data = await request.json()
    state["tv_viewer"] = {
        k: data.get(k)
        for k in (
            "version",
            "cameras",
            "frames",
            "fps",
            "decode_ms",
            "server_frame_age_ms",
            "mode",
            "event",
            "detail",
            "progress",
        )
    }
    state["tv_viewer"]["reported_at"] = time.time()
    return {"ok": True}


@app.post("/api/camera")
async def camera_control(request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    data = await request.json()
    if not isinstance(data, dict):raise HTTPException(400)
    mode = data.get("mode")
    survey_revision = data.get('survey_revision')
    if mode not in ("auto", "pets", "hold", "survey", "cruise") or survey_revision is not None and mode != 'hold':
        raise HTTPException(400)
    if not camera_planner:
        raise HTTPException(409, detail="camera_not_owned")
    if survey_revision is not None and (camera_planner.mode not in {'survey','cruise'}
                                       or camera_planner.intent_revision != survey_revision):
        raise HTTPException(409, detail='camera_intent_changed')
    try:
        set_primary_camera_mode(mode)
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(409, detail='camera_control_unavailable') from None
    if mode == "survey":
        camera_planner.visited.clear()
        camera_planner.last_person = time.monotonic() - 8
        camera_planner.last_move = time.monotonic() - 12
    return {"mode": mode, "intent_revision": camera_planner.intent_revision}


def set_primary_camera_mode(mode):
    if mode not in CAMERA_MODES:
        raise ValueError('invalid_camera_mode')
    if not camera_planner:
        raise RuntimeError('camera_not_owned')
    camera_planner.mode = 'hold'
    camera_planner.intent_revision = secrets.token_hex(16)
    camera_planner.intent_status = 'unavailable'
    intent = camera_intents.save(mode)
    camera_planner.mode = intent.mode
    camera_planner.intent_revision = intent.revision
    camera_planner.intent_status = intent.status


@app.post("/api/motor")
async def manual_motor(request: Request):
    if request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    data = await request.json()
    if not isinstance(data, dict) or data.get('direction') not in ('left', 'right', 'up', 'down'):
        raise HTTPException(400)
    try:
        set_primary_camera_mode('hold')
        return await motor_step(data.get("direction"))
    except ValueError:
        raise HTTPException(400)
    except (OSError, RuntimeError):
        raise HTTPException(409, detail="motor_not_ready")


@app.post("/api/{action}")
async def control(action: str, request: Request):
    origin = request.headers.get("origin")
    if origin and origin != "http://" + request.headers.get("host", ""):
        raise HTTPException(403)
    if action == "start":
        await start()
    elif action == "stop":
        await stop()
    elif action == "seats_reset":
        if room:
            room.reset_seats()
    else:
        raise HTTPException(404)
    return {"status": view(scope="health")["status"]}


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    if not authorized(ws.client, ws.query_params.get("k")):
        await ws.close(code=1008)
        return
    origin = ws.headers.get("origin")
    if origin and origin != "http://" + ws.headers.get("host", ""):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        previous = -1
        preview_sent = 0.0 if ws.query_params.get("view") == "game" else None
        while True:
            previous, preview_sent, packet = await live_packet(previous, preview_sent)
            await asyncio.wait_for(ws.send_bytes(packet), 2)
    except Exception:
        pass


async def serve():
    from homeplane.embodied.camera_guardian import check_guardian, watch_owner
    check_guardian()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=int(configuration()["viewer_port"]),
            log_level="warning",
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=2,
        )
    )
    parent = int(os.environ['FRIDAY_SERVICE_OWNER_PID'])

    watch = asyncio.create_task(watch_owner(parent, lambda: setattr(server, 'should_exit', True)))
    try:
        await server.serve()
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)


if __name__ == "__main__":
    from homeplane.embodied.camera_guardian import exit_with_owner
    exit_with_owner(int(os.environ.get('FRIDAY_SERVICE_OWNER_PID', '0')))
    asyncio.run(serve())
