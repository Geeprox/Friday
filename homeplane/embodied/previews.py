"""Owned camera sessions: bounded previews, identity and whole-home recognition."""

import asyncio
import json
import secrets
import time


from .capture_environment import capture_environment
from .camera_view_recovery import ViewRecall
from .paths import DATA, MODELS, PROJECT, PYTHON, camera, camera_storage
from .camera_director import CameraDirector
from .interaction import recent_preview_gestures
from .camera_follow_picker import CameraFollowPicker
from .camera_intent import (
    CAMERA_MODES, PET_MODES, TARGET_MODES, CameraIntentStore, camera_intent_readback, finish_camera_survey,
)
from .media_packet import media_bytes
from .camera_audio import AudioIngress
from .camera_provenance import camera_source_context
from .frame_sampling import CAPTURE_IDLE_TIMEOUT, CAPTURE_RECEIVE_TIMEOUT, offer_frame
from homeplane.runtime_log import RuntimeLog
from homeplane.people.live import close_identity


async def camera_is_open(selected, *, client_factory=None, parameter_factory=None):
    """Read privacy state without changing it; failed reads remain unavailable."""
    from .miot_spec import camera_property

    siid, piid = camera_property(selected, 'camera_power', 'read')
    if client_factory is None:
        from miot.cloud import MIoTHttpClient
        client_factory = MIoTHttpClient
    if parameter_factory is None:
        from miot.types import MIoTGetPropertyParam
        parameter_factory = MIoTGetPropertyParam
    from .paths import PRIVATE
    from .miot_session import MiSession
    login = await MiSession(PRIVATE).current()
    region = selected.get('region', 'cn')
    if login.get("cloud_server", region) != region:
        raise RuntimeError("camera_authorization_changed")
    api = client_factory(cloud_server=region, access_token=login["access_token"])
    try:
        rows = await asyncio.wait_for(api.get_props_async(
            [parameter_factory(did=selected["device"]["did"], siid=siid, piid=piid)]), 12)
    finally:
        await api.deinit_async()
    rows = [row for row in rows if isinstance(row, dict)
            and str(row.get('did')) == str(selected['device']['did'])
            and (row.get('siid'), row.get('piid')) == (siid, piid)]
    if (len(rows) != 1 or type(rows[0].get("code")) is not int or rows[0]["code"] != 0
            or type(rows[0].get("value")) is not bool):
        raise RuntimeError("camera_state_unavailable")
    return rows[0]["value"]


async def monitor_shutter(selected, check, active, *, interval=5):
    """只读监听每个活跃镜头，关闭和失去读回分别报告。"""
    while active():
        await asyncio.sleep(interval)
        if not active():
            break
        try:
            async with asyncio.timeout(5):
                opened = await check(selected)
        except Exception as error:
            return 'camera_state_unavailable', type(error).__name__
        if opened is not True:
            return ('privacy_shutter_closed', None) if opened is False else ('camera_state_unavailable', None)
    return None, None


class PreviewPool:
    def __init__(self, identity_store=None, continuous=False, *, recognize=False, control_camera=False,
                 on_observation=None, on_audio=None, on_clear=None, on_motion=None, on_capture_frame=None,
                 focus=None, event_focus=None, occupied_elsewhere=None,
                 review_pending=None, fall_pending=None, sound_cue=None, sound_view=None, wall=None, intent_factory=None):
        self.wall = wall
        self.sessions = {}
        self.focus = focus or (lambda camera: None)
        self.event_focus = event_focus or (lambda camera, session: None)
        self.occupied_elsewhere = occupied_elsewhere or (lambda camera: False)
        self.review_pending = review_pending or (lambda camera, session: False)
        self.fall_pending = fall_pending or (lambda camera, session: False)
        self.sound_cue = sound_cue or (lambda camera, sample, active: None)
        self.sound_view = sound_view
        self.runtime_log = RuntimeLog(DATA / "logs" / "camera-motion")
        self.lock = asyncio.Lock()
        self.identity_store = identity_store
        self.continuous = continuous
        self.recognize = recognize
        self.control_camera=control_camera
        self.on_observation, self.on_audio, self.on_clear = on_observation, on_audio, on_clear
        self.on_motion = on_motion or on_clear
        self.on_capture_frame = on_capture_frame
        self.intent_factory = intent_factory or (lambda selected: CameraIntentStore(
            camera_storage(selected['id']), selected))

    async def start(self, camera_id):
        selected = camera(camera_id)
        async with self.lock:
            old = self.sessions.get(camera_id)
            if old and not old["task"].done():
                old["expires"] = time.monotonic() + 60
                return self.status(camera_id)
            intent = self.intent_factory(selected).load(default='auto' if self.recognize else 'hold')
            entry = dict(
                state="connecting",
                frame=None,
                frames=0,
                frame_counter_id=secrets.token_hex(12),
                received_at=0,
                source_context=camera_source_context(selected),
                # The native transport may need its bounded 65s reconnect on a
                # cold camera. Keep the first preview alive through that window.
                expires=time.monotonic() + 90,
                process=None,
                recognizer=None,
                shutter_changed=False,
                mode=intent.mode if self.recognize else 'hold',
                mode_revision=intent.revision,
                intent_status=intent.status,
            )
            self.sessions[camera_id] = entry
            entry["task"] = asyncio.create_task(self._monitor(selected, entry))
            return self.status(camera_id)

    def status(self, camera_id):
        item = self.sessions.get(camera_id)
        if not item:
            return dict(state="stopped", camera=camera_id, frames=0)
        age = time.time() - item["received_at"]
        fresh = 0 <= age < 2 and item['state']=='live' and not item.get('privacy_closed')
        recognizing = self.recognize and 0 <= age <= 1.5 and item['state'] == 'live'
        recovering = item.get('recognition_recovering') and item['state'] == 'connecting'
        control = item.get('camera_control')
        if control:
            control = camera_intent_readback(control, mode=item.get('mode', control.get('mode')),
                                             revision=item.get('mode_revision'),
                                             status=item.get('intent_status', 'default'))
        if control and (not fresh or item['state']!='live'):
            control = dict(control,view_usable=False,target_locked=False,event_focus=None)
        return dict(
            state=item["state"] if fresh or item["state"] != "live" else "stale",
            camera=camera_id,
            frames=item["frames"],
            frame_counter_id=item.get("frame_counter_id"),
            received_at=item["received_at"],
            shutter_changed=item['shutter_changed'],
            follow_target_available=bool(item.get('follow_picker') and fresh and item['state'] == 'live'),
            audio_enabled=bool(fresh and self.recognize and self.on_audio),
            recognition='running' if recognizing else 'recovering' if recovering else 'waiting',
            recognition_at=item["received_at"] if recognizing else None,
            source_context=item.get('source_context'),
            view_state=item.get('view_state', 'unknown') if recognizing else 'unknown',
            frame_available=bool(self._recovery_frame(camera_id, item)),
            hand_gestures=[name for name,stamp in item.get('recent_gestures', {}).items()
                           if 0 <= time.time() - stamp < 2] if recognizing else [],
            latency_ms=item.get('latency_ms') if recognizing else None,
            people=item.get('people',0) if fresh else 0,
            hands=item.get('hands',0) if fresh else 0,
            animals=item.get('animals',0) if fresh else 0,
            pet_tracking=dict(item['pet_tracking'],current=False) if item.get('pet_tracking') and not fresh
                         else item.get('pet_tracking'),
            error_class=item.get('error_class'),error_stage=item.get('error_stage'),
            timing=item.get('timing',{}),dropped_frames=item.get('dropped_frames',0),
            room_service=item.get('room_service'),
            capture=item.get('capture',{}),
            capture_progress=item.get('capture_progress'),
            capture_audio=item.get('capture_audio'),
            camera_control=control,
            manual_control=bool(item.get('control')),
        )

    def _recovery_frame(self, camera_id, item):
        if (item.get('recognition_recovering') and self.wall
                and self.source_current(camera_id, item.get('process'))):
            return self.wall.frame(camera_id)
        return None

    def frame(self, camera_id):
        item = self.sessions.get(camera_id)
        if not item:
            return None
        recovery_frame = self._recovery_frame(camera_id, item)
        if not recovery_frame and self.status(camera_id)["state"] != "live":
            return None
        item["expires"] = time.monotonic() + 60
        return recovery_frame[0] if recovery_frame else item["frame"]

    def source_current(self, camera_id, process):
        item = self.sessions.get(camera_id)
        return bool(item and item.get('source_active') and item.get('process') is process
                    and process is not None and process.returncode is None
                    and not item.get('privacy_closed') and item['state'] in {'connecting', 'live'})

    def follow_picker(self, camera_id):
        item = self.sessions.get(camera_id)
        if not item or not item.get('follow_picker') or not self.source_current(camera_id, item.get('process')):
            raise ValueError('follow_target_unavailable')
        return item['follow_picker']

    async def control(self, camera_id, *, direction=None, mode=None, survey_revision=None):
        item = self.sessions.get(camera_id)
        if not item:
            raise RuntimeError('camera_not_owned')
        if survey_revision is not None:
            if direction is not None or mode != 'hold':
                raise ValueError('invalid_camera_control')
            if item.get('mode') not in {'survey','cruise'} or item.get('mode_revision') != survey_revision:
                raise RuntimeError('camera_intent_changed')
        elif not item.get('control'):
            raise RuntimeError('camera_not_owned')
        if bool(direction) == bool(mode):
            raise ValueError('invalid_camera_control')
        if mode is not None and mode not in {'auto','pets','hold','survey','cruise'}:
            raise ValueError('invalid_camera_mode')
        if mode in {'pets','cruise'} and not self.recognize:
            raise ValueError('recognition_required')
        if direction is not None and direction not in {'left','right','up','down'}:
            raise ValueError('invalid_motor_direction')
        self._set_mode(camera_id, item, mode or 'hold')
        if direction:
            task = asyncio.current_task()
            item['manual_tasks'].add(task)
            try:return await item['control'](direction,expected_epoch=item['control_epoch'])
            finally:item['manual_tasks'].discard(task)
        return {'mode':item['mode'], 'intent_revision':item['mode_revision']}

    def _set_mode(self, camera_id, item, mode):
        # Manual aiming suspends the automatic director before any network wait.
        # A pending automatic decision must not fight this newer user intent.
        item['control_epoch'] += 1
        item['mode'] = 'hold'
        item['mode_revision'] = secrets.token_hex(16)
        item['survey_attempts'] = 0
        item['survey_confirmed_moves'] = 0
        try:
            intent = self.intent_factory(camera(camera_id)).save(mode)
        except (OSError, ValueError, RuntimeError):
            item['intent_status'] = 'unavailable'
            raise RuntimeError('camera_intent_unavailable') from None
        item.update(mode=intent.mode, mode_revision=intent.revision, intent_status=intent.status)
        item['animals'] = 0
        if item.get('pet_tracking'):item['pet_tracking'] = dict(item['pet_tracking'],current=False)

    async def _monitor(self, selected, item):
        while self.sessions.get(selected['id']) is item:
            process = item.get('process')
            if process is not None and process.returncode is None:
                # 旧采集进程尚未确认退出，继续等待这一进程的退出状态。
                await asyncio.sleep(5)
                continue
            try:
                await self._run(selected, item)
            except Exception as error:
                # 清理异常可能覆盖取消信号。主动停止优先于后台重试。
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from None
                if not self.continuous:
                    raise
                if item['state'] != 'shutter_closed':
                    item['state'] = 'unavailable'
                item.update(error_class=type(error).__name__, error_stage='cleanup')
            if not self.continuous:
                return
            await asyncio.sleep(15 if item["state"] == "shutter_closed" else 5)

    async def _run(self, selected, item):
        process = None
        pipeline = None
        recognizer = None
        lease = None
        storage = None
        io = None
        receiver = None
        privacy_task = None
        motion_task = None
        waiters = {}
        retired = False
        item.update(capture_progress=None, capture_audio=None)
        item["privacy_closed"] = False
        mode = item.get('mode')
        item.update(mode=mode if mode in CAMERA_MODES else 'auto' if self.recognize else 'hold',
                    control_epoch=item.get('control_epoch', 0)+1, control=None, manual_tasks=set(),
                    source_active=False, recognition_recovering=False)
        if item.get('state') != 'shutter_closed':
            item['state'] = 'connecting'
        latest = None
        stage='initializing'
        wall_epoch = self.wall.begin(selected['id']) if self.wall else None

        def retire_source(reason, error_class=None):
            nonlocal latest, retired
            if retired:
                return
            retired = True
            latest = None
            item.pop('follow_picker', None)
            if item.get('mode') in TARGET_MODES:
                item.update(mode='hold', mode_revision=secrets.token_hex(16))
            if item.get('mode') == 'survey':
                readback = camera_intent_readback(item.get('camera_control') or {}, mode='survey',
                                                 revision=item.get('mode_revision'),
                                                 status=item.get('intent_status', 'default'))
                item['camera_control'] = finish_camera_survey(dict(readback, owner='none'))
            previous_state = item['state']
            item.update(source_active=False, recognition_recovering=False, frame=None, received_at=0,
                        latency_ms=None, people=0, hands=0, animals=0,
                        control=None, control_epoch=item['control_epoch']+1)
            if item.get('pet_tracking'):
                item['pet_tracking'] = dict(item['pet_tracking'], current=False)
            if previous_state not in {'shutter_closed', 'stopped'}:
                item['state'] = 'unavailable'
                if error_class or previous_state in {'connecting', 'live'}:
                    item.update(error_class=error_class, error_stage='capture')
            for future in tuple(waiters.values()):
                if not future.done():
                    future.set_exception(RuntimeError(reason))
                    future.exception()
            if self.wall:
                interrupted = {'live': True, 'shutter_closed': False, 'stopped': False}.get(previous_state)
                self.wall.clear(selected['id'], wall_epoch, interrupted=interrupted,
                                shutter_closed=previous_state == 'shutter_closed')
            # A cancelled owner may finish after start() installed a replacement.
            owner = self.sessions.get(selected['id'])
            if self.on_clear and (owner is None or owner is item):
                self.on_clear(selected['id'])

        def recognition_failed(error_class):
            nonlocal latest
            if not item['recognition_recovering']:
                latest = None
                item.update(frame=None, received_at=0, latency_ms=None, people=0, hands=0, animals=0,
                            pet_tracking=None, control_epoch=item['control_epoch']+1)
                if self.wall:
                    self.wall.clear_observation(selected['id'])
                if self.on_clear:
                    self.on_clear(selected['id'])
            item.update(state='connecting', recognition_recovering=True, error_class=error_class,
                        error_stage='recognition')

        try:
            stage='shutter_readback'
            is_open = await camera_is_open(selected)
            if self.wall:
                self.wall.shutter_readback(selected['id'], wall_epoch, closed=not is_open)
            if not is_open:
                item['state'] = 'shutter_closed'
                return
            item['state'] = 'connecting'
            if self.recognize or (self.control_camera and selected.get('takeover') is True):
                stage='camera_lease'
                from .ptz_control import CameraLease, Transport
                try:
                    io = Transport(selected['id'])
                except ValueError as error:
                    # 已读回隐私开关。缺少云台能力时仍可观察，保持原有设备控制方。
                    if str(error) != 'miot_capability_unavailable':
                        raise
                if io is not None:
                    storage = camera_storage(selected['id'])
                    lease = CameraLease(io, storage/'ptz-lease.json', open_privacy=False,
                                        restore_native=True, restore_view=not self.recognize)
                    await lease.acquire()
                    item['shutter_changed'] = False
            if self.recognize:
                from .camera_recognition import CameraRecognition
                recognizer = CameraRecognition(selected['id'], self.identity_store)
                item['recognizer'] = recognizer
            elif self.identity_store is not None:
                from homeplane.people.identity_session import IdentitySession
                pipeline = IdentitySession(self.identity_store, selected["id"], secrets.token_hex(12), MODELS)
            capture_session = secrets.token_hex(16)
            audio_ingress = AudioIngress(selected, capture_session) if (
                self.recognize and (self.on_audio or self.on_capture_frame)) else None
            process = await asyncio.create_subprocess_exec(
                str(PYTHON),
                "-B",
                "-m",
                "homeplane.embodied.capture_worker",
                cwd=str(PROJECT),
                env=capture_environment(selected['id']),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=6_000_000,
            )
            stage='capture'
            item["process"] = process
            process.stdin.write(
                (
                    json.dumps(dict(source="miloco", camera=selected["id"], motor=lease is not None,
                        audio=bool(audio_ingress and self.on_audio), identity=False,capture_session=capture_session)) + "\n"
                ).encode()
            )
            await process.stdin.drain()
            item['source_active'] = True
            queue = asyncio.Queue(maxsize=1)
            last_video_lease=0.0
            async def receive():
                from homeplane.embodied.capture_output import read_packet
                nonlocal last_video_lease
                reason, error_class = 'source_closed', None
                try:
                    while (packet := await read_packet(process.stdout)) is not None:
                        if packet.get('type') == 'motor_result':
                            future = waiters.get(packet.get('request_id'))
                            if future is not None and not future.done():future.set_result(packet)
                            continue
                        if packet.get('type') == 'audio':
                            if self.on_audio and audio_ingress:
                                admission = (audio_ingress.reject('camera_paused') if item['privacy_closed']
                                    else audio_ingress.accept(packet,wall=time.time(),mono=time.monotonic()))
                                await self.on_audio(selected['id'], admission)
                            continue
                        if packet.get('type')=='video':
                            if self.wall and not item['privacy_closed']:
                                self.wall.offer(selected['id'],wall_epoch,packet)
                            continue
                        if packet.get('type') == 'capture_progress':
                            item['capture_progress'] = packet
                            if audio_ingress is not None:
                                item['capture_audio'] = audio_ingress.status()
                            continue
                        if packet.get('type') not in {'frame','error'}:
                            continue
                        if packet['type'] == 'error':
                            if packet.get('reason') == 'privacy_shutter_closed':
                                item.update(state='shutter_closed', privacy_closed=True)
                                reason = 'privacy_shutter_closed'
                            else:
                                reason = 'capture_stream_unavailable'
                            return
                        if packet.get('type')=='frame':
                            if audio_ingress:
                                audio_ingress.observe_frame(packet,wall=time.time(),mono=time.monotonic())
                                if self.on_capture_frame and self.source_current(selected['id'], process):
                                    requested = self.on_capture_frame(
                                        selected['id'], audio_ingress.session, audio_ingress.context,
                                        audio_ingress.frame_at) is True
                                    audio_ingress.renew_care_audio(
                                        process.stdin, now=time.monotonic(), requested=requested)
                            if self.wall and time.monotonic()-last_video_lease>.7:
                                last_video_lease=time.monotonic()
                                process.stdin.write((json.dumps(dict(action='video_window',enabled=self.wall.video[selected['id']].subscribers>0))+'\n').encode())
                            item['capture']={k:packet.get(k) for k in ('raw_fps','decoded_fps','hardware_decoding','host_decode_ms','capture_encode_ms')}
                        if self.wall and not item['privacy_closed']:
                            self.wall.offer(selected['id'], wall_epoch, packet)
                        offer_frame(queue, packet)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    reason, error_class = 'capture_stream_unavailable', type(error).__name__
                finally:
                    try:
                        retire_source(reason, error_class)
                    finally:
                        if queue.full():queue.get_nowait()
                        queue.put_nowait({'type':'error', 'reason':reason})
            receiver = asyncio.create_task(receive())
            director = CameraDirector(presets=lease.presets if lease is not None else (),
                                      selected=selected if lease is not None else None, patrol_directory=storage)
            director.apply_mode(item['mode'], item.get('mode_revision', 0))
            previous_control = item.get('camera_control') or {}
            interruption = (previous_control.get('survey_interruption')
                            if previous_control.get('intent_revision') == item.get('mode_revision') else None)
            director.restore_survey_progress(item.get('survey_attempts', 0), item.get('survey_confirmed_moves', 0),
                                             interruption)
            motion_lock = asyncio.Lock()
            def privacy_closed():
                item.update(state='shutter_closed',privacy_closed=True)
                retire_source('privacy_shutter_closed')
                if queue.full():queue.get_nowait()
                queue.put_nowait({'type':'error','reason':'privacy_shutter_closed'})

            async def watch_privacy():
                active = lambda: item['source_active'] and not item['privacy_closed']
                reason, error = await monitor_shutter(selected, camera_is_open, active)
                if not reason or not active():
                    return
                if reason == 'privacy_shutter_closed':
                    privacy_closed()
                    return
                retire_source(reason, error)
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait({'type': 'error', 'reason': reason})

            privacy_task = asyncio.create_task(watch_privacy(), name='friday-camera-privacy')

            def current_sample():
                observation = latest if item.get('source_active') else None
                return dict(status='live' if observation else 'connecting',
                    _local_received=observation.get('captured_mono', observation['now']) if observation else -100,
                    session_id=observation['session'] if observation else None,
                    tracking_current=observation.get('tracking_current',False) if observation else False,
                    animals=observation.get('animals',[]) if observation else [],
                    animals_current=observation.get('animals_current',False) if observation else False,
                    animals_intent=observation.get('animals_intent') if observation else None,
                    people=observation['people'] if observation else [],
                    scene_visible=observation.get('scene_visible',False) if observation else False,
                    _wake_source=(observation.get('capture_session'), observation.get('camera_source_context'))
                        if observation else None,
                    _follow_jpeg=observation.get('safety_jpeg') if observation else None,
                    _patrol_view=observation.get('_patrol_view') if observation else None,
                    room_coverage=observation.get('room_coverage') if observation else None,
                    room_view_source=observation.get('room_view_source') if observation else None)
            def follow_sample():
                sample = current_sample()
                last_motor_sent = item.get('last_motor_sent', -100)
                return dict(sample, _follow_motion=last_motor_sent,
                            _follow_stable=not motion_lock.locked() and sample['_local_received'] > last_motor_sent)
            if lease is not None and self.recognize:
                item['follow_picker'] = CameraFollowPicker(director, follow_sample,
                    lambda: (item['mode'], item['mode_revision']), lambda mode: self._set_mode(selected['id'], item, mode))
            async def send_motion(direction, observed=None, expected_epoch=None):
                reference = direction if not isinstance(direction, str) and isinstance(direction, ViewRecall) else None
                if reference is None and direction not in {'left','right','up','down'}:
                    raise ValueError('invalid_motor_direction')
                if reference is not None and (lease is None or observed is None or expected_epoch is None):
                    raise ValueError('invalid_room_view_recall')
                if item['privacy_closed']:raise RuntimeError('privacy_shutter_closed')
                if not item.get('source_active'):raise RuntimeError('capture_source_changed')
                if motion_lock.locked():raise RuntimeError('motor_busy')
                began = time.monotonic()
                expires = min(began+1.5, observed+1.5) if observed is not None else began+1.5
                async with motion_lock:
                    request_id = secrets.token_hex(12)
                    correlation = secrets.token_hex(16)
                    future = asyncio.get_running_loop().create_future()
                    waiters[request_id] = future
                    sent = False
                    self.runtime_log.record('embodied.command','start',correlation=correlation)
                    def reserve_motion():
                        if item['privacy_closed']:raise RuntimeError('privacy_shutter_closed')
                        if not item.get('source_active'):raise RuntimeError('capture_source_changed')
                        if process.returncode is not None:raise RuntimeError('camera_not_owned')
                        if expected_epoch is not None and expected_epoch != item['control_epoch']:
                            raise RuntimeError('camera_intent_changed')
                        now = time.monotonic()
                        current = current_sample()
                        if observed is not None and (not 0 <= now-observed <= 1.5
                                or current['tracking_current'] is not True
                                or current['_local_received'] <= item.get('last_motor_sent', -100)
                                or not director.decision_current(current, now, direction,
                                    focus=self.focus(selected['id']),
                                    event_focus=self.event_focus(selected['id'], current.get('session_id')),
                                    occupied_elsewhere=self.occupied_elsewhere(selected['id']),
                                    review_pending=self.review_pending(selected['id'], current.get('session_id')),
                                    fall_pending=self.fall_pending(selected['id'], current.get('session_id')),
                                    sound_cue=self.sound_cue(selected['id'], current,
                                                           director.sound_search_cue))):
                            raise RuntimeError('stale_input')
                        if now >= expires:raise RuntimeError('motor_request_expired')
                        if director.patrol is not None:
                            if reference is not None:
                                raise RuntimeError('camera_view_limit')
                            director.patrol.dispatched(current, now, direction, automatic=observed is not None)
                        item['last_motor_sent'] = now
                        item['view_state'] = 'adjusting'
                        if recognizer is not None:recognizer.mark_motion(now)
                        if self.on_motion:self.on_motion(selected['id'])

                    try:
                        if process.returncode is not None:
                            raise RuntimeError('camera_not_owned')
                        try:
                            if observed is not None:
                                await asyncio.wait_for(lease.require_cruise_control(),
                                                       max(0.0, expires - time.monotonic()))
                            elif not await camera_is_open(selected):
                                raise RuntimeError('privacy_shutter_closed')
                        except RuntimeError as error:
                            if str(error) == 'privacy_shutter_closed':
                                privacy_closed()
                            raise
                        if reference is not None:
                            def dispatch_recall():
                                nonlocal sent
                                reserve_motion()
                                director.reference_dispatched(time.monotonic())
                                sent = True

                            await lease.recall(reference.preset, dispatch_recall)
                            self.runtime_log.record('embodied.command', 'result', correlation=correlation,
                                elapsed_ms=round((time.monotonic() - began) * 1000))
                            return {'status': 'acknowledged'}
                        reserve_motion()
                        process.stdin.write((json.dumps(dict(action='motor_step',direction=direction,
                            request_id=request_id,expires_mono=expires))+'\n').encode())
                        sent = True
                        await process.stdin.drain()
                        result = await asyncio.wait_for(future,3)
                        if result.get('error_code') == 'motor_request_expired':
                            raise RuntimeError('motor_request_expired')
                        if result.get('error_class') or result.get('native_code')!=0:
                            raise RuntimeError('local_motor_rejected')
                        director.sent(time.monotonic(), direction, automatic=observed is not None)
                        self.runtime_log.record('embodied.command','result',correlation=correlation,
                            elapsed_ms=round((time.monotonic()-began)*1000))
                        return result
                    except asyncio.CancelledError:
                        self.runtime_log.record('embodied.command','result',correlation=correlation,
                            result='cancelled',code='control_cancelled_after_send' if sent else 'control_cancelled_before_dispatch',
                            elapsed_ms=round((time.monotonic()-began)*1000))
                        raise
                    except Exception as error:
                        if reference is not None:
                            director.view_recovery.refused(time.monotonic(), error)
                        elif str(error) == 'native_camera_control_active':
                            director.yield_to_native(time.monotonic())
                        elif str(error) not in {'stale_input', 'camera_intent_changed', 'motor_request_expired',
                                                'privacy_shutter_closed', 'capture_source_changed', 'source_closed',
                                                'capture_stream_unavailable', 'camera_view_limit'}:
                            director.failed(time.monotonic())
                        self.runtime_log.record('embodied.command','result',correlation=correlation,
                            result='unavailable',code='runtime_error',elapsed_ms=round((time.monotonic()-began)*1000))
                        raise
                    finally:
                        waiters.pop(request_id,None)
                        if not future.done():future.cancel()
            if lease is not None:item['control'] = send_motion
            async def direct():
                while item['source_active'] and not item['privacy_closed']:
                    now = time.monotonic()
                    sample = current_sample()
                    epoch = item['control_epoch']
                    if director.patrol is not None:
                        director.patrol.observe(sample, now)
                    director.apply_mode(item['mode'], item.get('mode_revision', 0))
                    direction = director.choose(sample, now, focus=self.focus(selected['id']),
                        event_focus=self.event_focus(selected['id'], sample.get('session_id')),
                        occupied_elsewhere=self.occupied_elsewhere(selected['id']),
                        review_pending=self.review_pending(selected['id'], sample.get('session_id')),
                        fall_pending=self.fall_pending(selected['id'], sample.get('session_id')),
                        sound_cue=self.sound_cue(selected['id'], sample,
                                                director.sound_search_cue)) if item['mode']!='hold' else None
                    item['survey_attempts'] = director.survey_attempts
                    item['survey_confirmed_moves'] = director.survey_confirmed_moves
                    if item['mode']=='hold':director.hold()
                    if (proof := director.take_sound_view()) and self.sound_view is not None:
                        def source_current(session=sample['session_id'], expected_epoch=epoch):
                            return (self.source_current(selected['id'], process)
                                    and recognizer.session == session and item['mode'] in {'auto', 'survey'}
                                    and item['control_epoch'] == expected_epoch)

                        self.sound_view(selected['id'], proof, sample['_follow_jpeg'], source_current=source_current)
                    item['camera_control'] = dict(director.public(),mode=item['mode'],
                                                 intent_status=item.get('intent_status', 'default'))
                    if direction:
                        try:
                            await send_motion(direction,sample['_local_received'],epoch)
                        except (RuntimeError, ValueError, OSError, TimeoutError):
                            if item['privacy_closed']:return
                    await asyncio.sleep(.3)
            if lease is not None and self.recognize:motion_task=asyncio.create_task(direct())
            while self.continuous or time.monotonic() < item["expires"]:
                if item['privacy_closed'] or not item['source_active']:break
                if motion_task and motion_task.done():
                    await motion_task
                wait_timeout = CAPTURE_RECEIVE_TIMEOUT
                if not self.continuous:
                    wait_timeout = CAPTURE_IDLE_TIMEOUT if not item['frames'] else 40
                packet = await asyncio.wait_for(queue.get(), wait_timeout)
                if not item['source_active']:break
                if item['privacy_closed'] or not item['source_active']:break
                if packet.get("type") == "frame":
                    if recognizer is not None:
                        stage='recognition'
                        motor_sent = item.get('last_motor_sent')
                        recognizer.animals_enabled = item['mode'] in PET_MODES
                        recognizer.animals_intent = item.get('mode_revision')
                        observation = await recognizer.observe(packet,
                            source_current=lambda: self.source_current(selected['id'], process),
                            on_vision_failure=recognition_failed)
                        if item['privacy_closed'] or not item['source_active']:break
                        # Inference finishing after a stale input cannot trigger.
                        item['timing'] = recognizer.timing
                        if observation is None or not 0 <= time.time()-packet['received_at'] <= 1.5:
                            item['dropped_frames'] = item.get('dropped_frames',0)+1
                            if (self.on_clear and not item['recognition_recovering']
                                    and motor_sent == item.get('last_motor_sent')):
                                self.on_clear(selected['id'])
                            continue
                        latest = observation
                        if self.on_observation:
                            await self.on_observation(observation, process)
                        if not self.source_current(selected['id'], process):break
                        registration = (observation.get('registration') or {}).get('status')
                        scene = observation.get('scene_visible')
                        adjusting = (registration in ('moving', 'settling') or motion_lock.locked()
                                     or motor_sent != item.get('last_motor_sent'))
                        item['view_state'] = ('adjusting' if adjusting else 'unknown' if scene is None
                                              else 'usable' if scene else 'limited')
                        item.update(people=len(observation['people']),hands=len(observation['hands']),
                            recent_gestures=recent_preview_gestures(
                                item.get('recent_gestures', {}) if item['state'] == 'live' else {},
                                observation['hands'], packet['received_at']),
                            animals=len(observation.get('animals',[])),pet_tracking=observation.get('pet_tracking'),
                            room_service=observation.get('room_service'))
                        stage='capture'
                    if pipeline is not None:
                        from homeplane.people.live import analyze
                        await analyze(pipeline, media_bytes(packet, "face_jpeg" if packet.get("face_jpeg") else "jpeg"))
                    if not self.source_current(selected['id'], process):break
                    if not item["frames"]:
                        item["expires"] = max(item["expires"], time.monotonic() + 60)
                    frame = media_bytes(packet, "preview" if packet.get("preview") else "jpeg")
                    # 只记录这张已处理画面的耗时，丢弃的识别结果不能覆盖上次读数。
                    age = time.time() - packet["received_at"]
                    item.update(
                        state="live",
                        recognition_recovering=False,
                        error_class=None,error_stage=None,
                        frame=frame,
                        frames=item["frames"] + 1,
                        received_at=packet["received_at"],
                        latency_ms=round(age * 1000, 1) if recognizer is not None and 0 <= age <= 1.5 else None,
                    )
                    if self.wall and recognizer is not None:
                        self.wall.recognition_published(selected['id'], wall_epoch, received_at=packet['received_at'],
                                                        view=item.get('view_state'))
                elif packet.get("type") == "error":
                    break
            if not item["privacy_closed"]:
                item["state"] = "stopped" if time.monotonic() >= item["expires"] else "unavailable"
        except asyncio.CancelledError:
            item["state"] = "stopped"
            raise
        except Exception as error:
            item.update(state='unavailable',error_class=type(error).__name__,error_stage=stage)
        finally:
            try:
                try:
                    try:
                        retire_source('source_closed')
                    finally:
                        cleanup_tasks = list(item['manual_tasks'])
                        if motion_task:cleanup_tasks.append(motion_task)
                        if privacy_task:cleanup_tasks.append(privacy_task)
                        if receiver:cleanup_tasks.append(receiver)
                        for task in cleanup_tasks:task.cancel()
                        try:
                            await asyncio.gather(*cleanup_tasks, return_exceptions=True)
                        finally:
                            try:
                                if recognizer is not None:await recognizer.close()
                            finally:
                                item['recognizer'] = None
                                try:
                                    if pipeline is not None:await close_identity(pipeline)
                                finally:
                                    item['frame'] = None
                finally:
                    if process and process.returncode is None:

                        try:process.terminate()
                        except ProcessLookupError:pass
                        try:
                            await asyncio.wait_for(process.wait(), 5)
                        except asyncio.TimeoutError:
                            try:process.kill()
                            except ProcessLookupError:pass
                            await process.wait()
            finally:
                try:
                    if lease is not None:
                        if item.get('privacy_closed') or item.get('state') == 'shutter_closed':
                            item['restored'] = await lease.release(shutter_closed=True)
                        else:
                            item['restored'] = await lease.release()
                        released = dict(owner='none', phase='restored' if item['restored'] else 'restore_pending',
                                        reason='镜头已释放' if item['restored'] else '镜头待释放',
                                        view_usable=False, target_locked=False)
                        if item.get('mode') == 'survey':
                            released = dict(item['camera_control'], **released)
                        item['camera_control'] = released
                finally:
                    if io is not None:
                        await io.close()

    async def stop(self,camera_id):
        item=self.sessions.pop(camera_id,None)
        if item:
            if self.wall:
                self.wall.cancel_capture_interruption(camera_id)
            item['task'].cancel();await asyncio.gather(item['task'],return_exceptions=True)

    async def close(self):
        tasks = []
        for camera_id, session in self.sessions.items():
            if self.wall:
                self.wall.cancel_capture_interruption(camera_id)
            task = session["task"]
            task.cancel()
            tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)
