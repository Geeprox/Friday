"""Console App library and narrow lifecycle/device bridge."""

import secrets
import time

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from homeplane.runtime_log import observe

from .camera_interaction import active_revision, current_window
from .camera_provenance import configured_camera_room
from .catalog import RECOGNIZERS, TennisVariant, catalog, get_app
from .camera_follow_picker import FollowCommand
from .game_difficulty import DifficultyId, difficulty_options
from .household import DeviceCommands, basic_command
from .paths import PRIVATE
from .quest import QuestRouteId, quest_route_options
from .ski_route import SkiTrailId, ski_trail_options


class Start(BaseModel):
    open_privacy: bool = False
    model_config = ConfigDict(extra="forbid")
    camera: str | None = Field(default=None, pattern=r"^cam_[a-f0-9]{10}$")
    app: str | None = Field(default=None, max_length=32)
    difficulty: DifficultyId | None = None
    ski_trail: SkiTrailId | None = None
    tennis_variant: TennisVariant | None = None
    quest_route: QuestRouteId | None = None
    expected_intent: str = Field(pattern=r'^[a-f0-9]{64}$', strict=True)


class GameControl(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_intent: str = Field(pattern=r'^[a-f0-9]{64}$')


class MiHomeConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(status|begin|finish)$")
    return_url: str | None = Field(default=None,max_length=4096)


class CameraControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: str | None = Field(default=None,pattern="^(left|right|up|down)$")
    mode: str | None = Field(default=None,pattern="^(hold|auto|pets|survey|cruise)$")
    survey_revision: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')


class CameraInteractionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    expected_revision: int = Field(ge=0)


class CameraInputScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    camera: str = Field(pattern=r"^cam_[a-f0-9]{10}$")
    revision: int = Field(ge=0)
    source_context: str = Field(pattern=r"^[a-f0-9]{64}$")
    window: str = Field(pattern=r"^[a-f0-9]{32}$")
    observed_mono: float = Field(ge=0)
    voice_revision: int | None = Field(default=None, ge=0)


class CameraPower(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    enabled:bool
    revision:str=Field(pattern=r'^[a-f0-9]{64}$')
    event_id:str=Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')


class StopPreview(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    token:str|None=Field(default=None,pattern=r'^[a-f0-9]{32}$')


class SceneRun(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    scene:str=Field(pattern=r'^[a-f0-9]{64}$')
    revision:str=Field(pattern=r'^[a-f0-9]{64}$')
    event_id:str=Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')


class Quiet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quiet: bool


class VoiceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool


class PracticeStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    gesture: str = Field(min_length=1, max_length=40)
    request_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    issued_at_ms: int | None = Field(default=None,ge=0,strict=True)

    @model_validator(mode='after')
    def paired_request(self):
        if (self.request_id is None) != (self.issued_at_ms is None):
            raise ValueError('practice_request_pair_required')
        return self


class PracticeToken(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    request_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def current_request(self):
        if self.token is None and self.request_id is None:
            raise ValueError('practice_request_required')
        return self


class GestureContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    binding: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=0)
    observed_mono: float = Field(ge=0)


class Command(BaseModel):
    gesture: GestureContext | None = None
    camera_input: CameraInputScope | None = None
    target: str | None = Field(default=None, min_length=1, max_length=256)
    model_config = ConfigDict(extra="forbid")
    text: str | None = Field(default=None, min_length=1, max_length=1000)
    device: str | None = Field(default=None, min_length=1, max_length=80)
    action: str | None = Field(default=None, max_length=48)
    room: str | None = Field(default=None, max_length=64)
    event_id: str = Field(min_length=1, max_length=160)
    preview: bool = False


class Resume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ModelIntent(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[a-z0-9-]{1,128}$')
    input: str = Field(min_length=1, max_length=12000)
    voice_revision:int|None=Field(default=None,ge=0,strict=True)


def create_router(service, core, lock, infrastructure=None, *, arl_runtime=None, archive=None,
                  originals=None, home_flow=None, miloco_read_only=False):
    router = APIRouter()
    from .voice_preferences import install as install_voice_preferences
    voice_preferences=install_voice_preferences(router,private=PRIVATE)
    from .audio_output import install as install_speech_output
    from .panel_speech import source as panel_source
    from .speech import Speaker
    def get_speech_service():
        return panel_source(core)
    install_speech_output(router,get_service=get_speech_service)
    from .safety_api import install as install_safety
    service.safety_output = install_safety(router, service, archive=archive, originals=originals,
                                           infrastructure=infrastructure, speaker=Speaker(get_speech_service))
    devices = DeviceCommands(core, lock, service)
    if home_flow is not None:
        from .voice_questions import install as install_voice_questions
        voice_source=install_voice_questions(router,service,home_flow,infrastructure,voice_preferences,PRIVATE)
        from .voice_tasks import install as install_voice_tasks
        install_voice_tasks(router,voice_source)

    @router.post('/api/embodied/model')
    async def model(request: ModelIntent, incoming: Request):
        try:
            expected = (PRIVATE / 'control-key').read_text().strip()
        except OSError:
            raise HTTPException(403) from None
        supplied = incoming.headers.get('x-friday-worker', '')
        if not 32 <= len(expected) <= 512 or not secrets.compare_digest(expected, supplied):
            raise HTTPException(403)
        if arl_runtime is None:
            raise HTTPException(503, detail='application_model_unavailable')
        try:voice_revision=voice_preferences.read().revision
        except (ValueError,OSError):raise HTTPException(409,detail='voice_preferences_unavailable')from None
        if request.voice_revision is not None and request.voice_revision!=voice_revision:
            raise HTTPException(409,detail='voice_preferences_changed')
        def current():
            try:current_revision=voice_preferences.read().revision
            except (ValueError,OSError):return False
            return bool(current_revision==voice_revision and service.capture_enabled and not (PRIVATE / 'voice-input-paused').exists()
                        and (infrastructure is None or infrastructure.policy.enabled
                             and infrastructure.policy.recognition and infrastructure.policy.interaction))
        if not current():
            raise HTTPException(409, detail='model_input_paused')
        from homeplane.arl import ARLError, model_task
        from homeplane.preview_request import prepare_for_viewer
        deadline = time.monotonic() + 30
        try:
            with model_task('household.voice.intent', 'interactive', deadline=deadline, current=current):
                result=await prepare_for_viewer(incoming, lambda: arl_runtime.complete_scenario(
                    'voice_intent', request.input, request_id=request.request_id, deadline=deadline), timeout=32)
                if not current():raise HTTPException(409,detail='model_input_changed')
                return result
        except (ARLError, ValueError, TimeoutError):
            raise HTTPException(503, detail='application_model_unavailable') from None

    @router.get("/api/games")
    async def games():
        return dict(apps=catalog(), recognition=RECOGNIZERS, difficulties=difficulty_options(),
                    ski_trails=ski_trail_options(preview=True), quest_routes=quest_route_options(teaching=True),
                    service=await service.status())

    from ..simulator import Simulator

    def current_miloco(request, write=False):
        from ..miloco_device_api import local_service
        from ..miloco_home import MilocoHome
        from ..miloco_scenes import MilocoScenes

        adapter = getattr(core, "adapter", None)
        if not isinstance(adapter, MilocoHome):
            return None
        selected = adapter.service if adapter.url == adapter.service.settings.miloco_origin else None
        return MilocoScenes(local_service(request, selected, write=write, read_only=miloco_read_only))

    @router.get('/api/embodied/scenes')
    async def scenes(request: Request):
        if isinstance(getattr(core, "adapter", None), Simulator):
            return {"source": "simulator", "simulated": True, "scenes": [], "can_grant": False}
        if current := current_miloco(request):
            from ..miloco_device_api import call
            report = await call(current.listing())
            return {**report, "can_grant": not miloco_read_only and not report["paused"]}
        raise HTTPException(409, "miloco_source_inactive")

    @router.post('/api/embodied/scenes/run')
    async def run_scene(body: SceneRun, request: Request):
        if current := current_miloco(request, write=True):
            from ..miloco_device_api import call
            return await call(current.legacy_trigger(body.scene, body.revision, body.event_id))
        raise HTTPException(409, "miloco_source_inactive")

    @router.get("/api/embodied/status")
    async def status(coverage: bool = False, home: bool = False):
        if coverage:
            return await service.coverage_status()
        if not home:
            return await service.status()
        from .paths import reading_configuration

        # 首页只消费运行摘要，避免重复请求完整的恢复策略和传递无关的会话详情。
        with reading_configuration():
            report = await service.status()
        fields = ("configured", "capture_enabled", "recovery_pending", "owned", "state",
                  "interaction_enabled", "voice_input", "voice_sessions", "home",
                  "camera_sessions", "safety_recording", "safety_review")
        return {**{key: report[key] for key in fields if key in report},
                "infrastructure_failure": bool(infrastructure and infrastructure.failure)}

    @router.post('/api/embodied/practice/start')
    async def practice_start(request: PracticeStart):
        try:
            return await service.practice('start', request.model_dump(exclude_none=True))
        except (ValueError, OSError) as error:
            code = str(error)
            raise HTTPException(409, detail=code if code in {
                'practice_already_active', 'practice_recognition_not_running',
            } else 'practice_not_ready') from None

    @router.post('/api/embodied/practice/status')
    async def practice_status(request: PracticeToken):
        try:
            return await service.practice('status', request.model_dump(exclude_none=True))
        except (ValueError, OSError):
            raise HTTPException(409, detail='practice_unavailable') from None

    @router.post('/api/embodied/practice/stop')
    async def practice_stop(request: PracticeToken):
        try:
            return await service.practice('stop', request.model_dump(exclude_none=True))
        except (ValueError, OSError):
            raise HTTPException(409, detail='practice_unavailable') from None

    @router.post('/api/embodied/voice-input')
    async def voice_input(request: VoiceInput):
        return await service.voice_input(request.enabled)

    @router.post("/api/embodied/cameras/{camera_id}/control")
    async def camera_control(camera_id: str, request: CameraControl):
        if camera_id not in {c['id'] for c in service.cameras()}:
            raise HTTPException(409,detail="camera_not_running")
        if (bool(request.direction)==bool(request.mode)
                or request.survey_revision is not None and request.mode != 'hold'):
            raise HTTPException(422)
        try:
            options = {'survey_revision': request.survey_revision} if request.survey_revision is not None else {}
            return await service.camera_control(camera_id, direction=request.direction, mode=request.mode, **options)
        except (ValueError, OSError, httpx.HTTPError):
            raise HTTPException(409,detail="camera_control_unavailable") from None

    @router.get('/api/embodied/connection')
    async def mijia_connection_status():
        return await service.connection()

    @router.post('/api/embodied/connection')
    async def mijia_connection(request:MiHomeConnection):
        return await service.connection(request.action,request.return_url)

    @router.get("/api/embodied/cameras")
    async def cameras():
        return dict(cameras=service.cameras())

    @router.get("/api/embodied/cameras/{camera_id}/interaction")
    async def camera_interaction_status(camera_id: str):
        try:
            return service.camera_interaction_settings(camera_id)
        except (OSError, ValueError, RecursionError):
            raise HTTPException(409, detail="camera_interaction_unavailable") from None

    @router.post("/api/embodied/cameras/{camera_id}/interaction")
    async def camera_interaction_set(camera_id: str, request: CameraInteractionSettings):
        try:
            return service.camera_interaction_settings(
                camera_id, enabled=request.enabled, expected_revision=request.expected_revision,
            )
        except (OSError, ValueError, RecursionError):
            raise HTTPException(409, detail="camera_interaction_unavailable") from None

    @router.get('/api/embodied/cameras/{camera_id}/power')
    async def camera_power_status(camera_id:str):
        try:return await service.camera_power(camera_id)
        except (ValueError,OSError,TimeoutError):raise HTTPException(409,detail='camera_power_unavailable')from None

    @router.post('/api/embodied/cameras/{camera_id}/power')
    async def camera_power(camera_id:str,request:CameraPower):
        try:return await service.camera_power(camera_id,enabled=request.enabled,revision=request.revision,event_id=request.event_id)
        except (ValueError,OSError,TimeoutError):raise HTTPException(409,detail='camera_power_unavailable')from None

    @router.post('/api/embodied/cameras/{camera_id}/preview/stop')
    async def stop_preview(camera_id:str,request:StopPreview):
        try:return await service.stop_preview(camera_id,request.token)
        except (ValueError,OSError):raise HTTPException(409,detail='camera_preview_unavailable')from None

    @router.get("/api/embodied/devices")
    async def inventory():
        items = await devices.inventory(display=True)
        authority = core.actions.policy_report()
        if authority.get("scope") == "miloco_iid":
            authority["operations"] = sorted({op for item in items if item["controllable"]
                                              for op in item["capabilities"]})
        return dict(devices=items, authority=authority)

    @router.get("/api/embodied/cameras/{camera_id}/cover-status")
    async def room_cover(camera_id: str, request: Request):
        from ..miloco_device_api import call, local_service
        from ..miloco_home import MilocoHome
        from .paths import camera

        adapter = getattr(core, "adapter", None)
        if not isinstance(adapter, MilocoHome):
            return {"status": "unavailable", "position": None}
        local_service(request, adapter.service if adapter.url == adapter.service.settings.miloco_origin else None)
        try:
            selected = camera(camera_id)
        except (OSError, ValueError, KeyError):
            raise HTTPException(404, "camera_not_registered") from None
        did = selected.get("device", {}).get("did")
        state = await call(adapter.room_cover_status(str(did) if did is not None else None))
        try:
            still_selected = camera(camera_id) == selected
        except (OSError, ValueError, KeyError):
            still_selected = False
        if core.adapter is not adapter or not still_selected:
            return {"status": "unavailable", "position": None}
        return state

    @router.post("/api/embodied/control/pause")
    async def pause_controls():
        return core.actions.pause()

    @router.post("/api/embodied/control/resume")
    async def resume_controls(request: Resume):
        core.actions.resume(request.expected_revision)
        return core.actions.policy_report()

    @router.post("/api/embodied/cameras/{camera_id}/preview")
    async def start_preview(camera_id: str):
        try:
            return await service.preview(camera_id, start=True,explicit=True)
        except ValueError:
            raise HTTPException(409, detail="camera_preview_unavailable") from None

    @router.get("/api/embodied/cameras/{camera_id}/preview")
    async def preview_status(camera_id: str):
        try:
            return await service.preview(camera_id)
        except ValueError:
            raise HTTPException(409, detail="camera_preview_unavailable") from None

    @router.get("/api/embodied/cameras/{camera_id}/frame")
    async def preview_frame(camera_id: str):
        try:
            return Response(await service.preview(camera_id, frame=True), media_type="image/jpeg")
        except ValueError:
            raise HTTPException(409, detail="camera_frame_unavailable") from None

    @router.get('/api/embodied/cameras/{camera_id}/follow-target')
    async def follow_target_view(camera_id: str):
        try:
            report = await service.camera_follow_target(camera_id)
        except (ValueError, OSError, httpx.HTTPError):
            raise HTTPException(409, detail='follow_target_unavailable') from None
        return JSONResponse(report, headers={'Cache-Control': 'no-store'})

    @router.post('/api/embodied/cameras/{camera_id}/follow-target')
    async def follow_target_command(camera_id: str, command: FollowCommand):
        try:
            return await service.camera_follow_target(camera_id, command.model_dump())
        except (ValueError, OSError, httpx.HTTPError):
            raise HTTPException(409, detail='follow_target_unavailable') from None

    @router.post("/api/embodied/start")
    async def start(request: Start):
        if request.app:
            if get_app(request.app).kind == 'party':
                raise HTTPException(409, detail='party_host_required')
        try:
            options = request.model_dump(include={'difficulty', 'ski_trail', 'tennis_variant', 'quest_route'},
                                         exclude_none=True)
            return await service.start(request.camera, request.app, open_privacy=request.open_privacy,
                                       expected_intent=request.expected_intent, **options)
        except (OSError, ValueError, httpx.HTTPError) as error:
            detail = 'game_state_changed' if str(error) == 'game_state_changed' else 'embodied_start_unavailable'
            raise HTTPException(409, detail=detail) from None

    @router.post("/api/embodied/stop")
    async def stop():
        if infrastructure is not None:
            return await infrastructure.configure(infrastructure.policy.model_copy(update={"enabled": False}))
        return await service.stop()

    @router.post("/api/embodied/game/stop")
    async def stop_game(request: GameControl):
        try:
            return await service.game_command({"mode": "off"}, expected_intent=request.expected_intent)
        except (OSError, ValueError, httpx.HTTPError) as error:
            detail = 'game_state_changed' if str(error) == 'game_state_changed' else 'game_stop_unavailable'
            raise HTTPException(409, detail=detail) from None

    @router.post("/api/embodied/quiet")
    async def quiet(request: Quiet):
        return await service.quiet(request.quiet)

    @router.get("/api/games/{app_id}/open")
    async def open_app(app_id: str, request: Request):
        app = get_app(app_id)
        if app.kind == 'party':
            raise HTTPException(409, detail='party_host_required')
        report = await service.status()
        if not report["owned"]:
            raise HTTPException(409, detail="embodied_not_running")
        intent = request.headers.get('x-friday-game-intent')
        if intent is not None:
            game = report.get('game') or {}
            mode = game.get('mode')
            if mode == 'off' and game.get('game_input_enabled') is True:
                mode = game.get('selected_mode')
            if intent != report.get('game_intent') or mode != app.mode:
                raise HTTPException(409, detail='game_state_changed')
        return dict(url=service.viewer(app_id), tv_url=service.viewer(app_id, tv=True))

    @router.get('/api/embodied/recognition/open')
    async def open_recognition():
        if not (await service.status()).get('owned'):
            raise HTTPException(409, detail='embodied_not_running')
        return dict(url=service.recognition_viewer())

    @router.post("/api/embodied/command")
    @observe("embodied.command")
    async def command(request: Command, incoming: Request):
        # Both Console same-origin and process-scoped capability calls pass the
        # main API origin gate. A capability does not create device authority.
        worker_key = incoming.headers.get("x-friday-worker")
        if (request.camera_input is not None) != bool(worker_key) or (request.gesture and not worker_key):
            raise HTTPException(403)
        if worker_key:
            try:
                expected = (PRIVATE / "control-key").read_text().strip()
            except OSError:
                raise HTTPException(403) from None
            if not secrets.compare_digest(expected, worker_key):
                raise HTTPException(403)
        plan = basic_command(request.text, attending=True) if request.text else None
        if plan and plan["route"] == "no_op":
            return dict(status="no_op", write_attempted=False, reply=plan["reply"])
        query = plan.get("device") if plan else request.device
        action = plan.get("action") if plan else request.action
        if (not query and not request.target) or not action:
            return dict(status="clarify", write_attempted=False, reply="请说明房间、设备和动作。")
        camera_input = request.camera_input
        def current_input():
            if camera_input is not None:
                voice = camera_input.voice_revision is not None
                if request.gesture and (voice or request.gesture.observed_mono != camera_input.observed_mono):
                    return False
                if (not 0 <= time.monotonic() - camera_input.observed_mono < (45 if voice else 1.5)
                        or not current_window(camera_input.camera, camera_input.window, PRIVATE)
                        or active_revision(camera_input.camera, directory=PRIVATE) != camera_input.revision
                        or not request.room
                        or configured_camera_room(camera_input.camera, camera_input.source_context) != request.room
                        or infrastructure is not None and not (infrastructure.policy.enabled
                            and infrastructure.policy.recognition and infrastructure.policy.interaction)):
                    return False
                try:
                    if (not secrets.compare_digest((PRIVATE / "control-key").read_text().strip(), worker_key)
                            or voice and ((PRIVATE / "voice-input-paused").exists()
                            or voice_preferences.read().revision != camera_input.voice_revision)):
                        return False
                except (OSError, ValueError, TypeError):
                    return False
            if request.gesture is None:
                return True
            if time.monotonic() < getattr(service, 'practice_deadline', 0):
                return False
            from .interaction import load
            try:
                config = load()
                binding = next((b for b in config.bindings if b.id == request.gesture.binding), None)
                return bool(config.enabled and config.revision == request.gesture.revision and binding
                    and binding.enabled and binding.target == request.target and binding.action == action
                    and 0 <= time.monotonic() - request.gesture.observed_mono <= 1.5
                    and (infrastructure is None or infrastructure.policy.enabled
                         and infrastructure.policy.recognition and infrastructure.policy.interaction))
            except (OSError, ValueError):
                return False
        return await devices.command(
            query, action, request.event_id, room=request.room, preview=request.preview, target=request.target,
            dispatch_guard=current_input if request.gesture is not None or request.camera_input is not None else None,
        )

    return router
