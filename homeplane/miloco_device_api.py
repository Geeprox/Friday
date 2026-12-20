"""将当前家庭的 Miloco 设备规格、实读和住户授权接入 Friday 本机接口。"""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool

from .miloco_automations import NativeAutomations
from .miloco_devices import MilocoDevices
from .miloco_native_commands import NativeCommands
from .miloco_protocol import MilocoError
from .miloco_scenes import MilocoScenes


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str
    revision: str
    enabled: StrictBool


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str
    request_id: UUID
    values: dict[str, JsonValue] | None = None
    action: str | None = None
    params: list[JsonValue] | None = None


class NativeCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str
    revision: str
    pause_generation: int = Field(ge=0, strict=True)
    request_id: UUID
    operation: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class SceneTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str
    revision: str
    request_id: UUID


def local_service(request, active, *, write=False, read_only=False):
    if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "miloco_local_only")
    origin = request.headers.get("origin")
    if ((write or origin is not None) and origin != str(request.base_url).rstrip("/")
            or request.headers.get("sec-fetch-site") == "cross-site"):
        raise HTTPException(403, "unauthorized")
    if write and read_only:
        raise HTTPException(403, "miloco_read_only")
    if active is None:
        raise HTTPException(409, "miloco_source_inactive")
    return active


async def call(work):
    try:
        return await work
    except MilocoError as exc:
        code = str(exc)
        status = 403 if code in {"miloco_authority_required", "miloco_authorization_required"} else 409
        status = {"miloco_automation_not_found": 404, "miloco_automation_rejected": 422, "miloco_automation_unavailable": 503}.get(code, status)
        raise HTTPException(status, code) from None


def create_router(service: MilocoDevices | None = None, *, get_service=None, get_home=None, read_only=False):
    router = APIRouter(prefix="/api/home/miloco")

    def local(request, *, write=False):
        active = get_service() if get_service is not None else service
        return local_service(request, active, write=write, read_only=read_only)

    @router.get("/devices")
    async def devices(request: Request):
        active = local(request)
        return await call(active.catalog())

    @router.get("/device/properties")
    @router.get("/devices/{did}/properties")
    async def properties(request: Request, did: str, home_id: str, iid: list[str] = Query()):
        active = local(request)
        await call(active.catalog())
        return {"properties": await call(active.read(did, iid, home_id=home_id))}

    @router.get("/device/reports")
    @router.get("/devices/{did}/reports")
    async def reports(request: Request, did: str, home_id: str, scope: str):
        active = local(request)
        home = get_home() if get_home else None
        if home is None or home.service is not active:
            raise HTTPException(409, "miloco_source_inactive")
        result = await call(home.property_reports(did, home_id=home_id, scope=scope))
        if local(request) is not active or get_home() is not home:
            raise HTTPException(409, "miloco_scope_changed")
        return result

    @router.get("/device/routes")
    async def routes(request: Request, did: str, home_id: str, scope: str):
        active = local(request)
        result = await call(active.routes(did, home_id=home_id, scope=scope))
        if local(request) is not active:
            raise HTTPException(409, "miloco_scope_changed")
        return result

    @router.get("/device/events")
    @router.get("/devices/{did}/events")
    async def events(request: Request, did: str, home_id: str):
        active = local(request)
        result = await call(active.event_specs(did, home_id=home_id))
        if local(request) is not active:
            raise HTTPException(409, "miloco_scope_changed")
        return result

    @router.put("/device/grants/{iid}")
    @router.put("/devices/{did}/grants/{iid}")
    async def grant(request: Request, did: str, iid: str, body: Grant):
        active = local(request, write=True)
        return await call(active.authorize(did, iid, **body.model_dump()))

    @router.post("/device/control")
    @router.post("/devices/{did}/control")
    async def control(request: Request, did: str, body: Command):
        active = local(request, write=True)
        return await call(active.control(did, **body.model_dump()))

    @router.get("/scenes")
    async def scenes(request: Request):
        report = await call(MilocoScenes(local(request)).listing(display=True))
        return {**report, "can_grant": not read_only and not report["paused"]}

    @router.put("/scenes/{scene_id}/grant")
    async def grant_scene(request: Request, scene_id: str, body: Grant):
        return await call(MilocoScenes(local(request, write=True)).grant(scene_id, **body.model_dump()))

    @router.post("/scenes/{scene_id}/trigger")
    async def trigger_scene(request: Request, scene_id: str, body: SceneTrigger):
        return await call(MilocoScenes(local(request, write=True)).trigger(scene_id, **body.model_dump()))

    @router.post("/scenes")
    async def create_scene(request: Request):
        local(request, write=True)
        raise HTTPException(501, "miloco_scene_creation_unsupported")

    @router.get("/automations")
    async def automation_catalog(request: Request):
        report = await call(NativeAutomations(local(request)).catalog())
        return {**report, "can_manage": not read_only and not report["paused"]}

    @router.get("/automations/tasks/summary")
    async def native_task_summary(request: Request, window: Literal["day", "all"] = "day"):
        return await call(NativeAutomations(local(request)).summary(window))

    @router.get("/automations/rules/iot/diagnostics")
    async def native_diagnostics(request: Request):
        return await call(NativeAutomations(local(request)).diagnostics())

    @router.get("/automations/rules/logs")
    async def native_logs(request: Request, limit: int = Query(10, ge=1, le=500), after: str | None = None,
                          before: str | None = None, since: str | None = None, log_kind: str | None = None):
        return await call(NativeAutomations(local(request)).rule_logs(log_params(limit, after, before, since, log_kind)))

    def log_params(limit, after, before, since, kind):
        return {key: value for key, value in {"limit": limit, "after": after, "before": before,
                                              "since": since, "kind": kind}.items() if value is not None}

    @router.get("/automations/tasks/{item}/record/compute")
    async def native_record_stats(request: Request, item: str, window: Literal["all", "day", "week", "month"]="all",
                                  date: str | None = None, start: str | None = Query(None, alias="from"),
                                  end: str | None = Query(None, alias="to")):
        params = {key:value for key,value in {"window":window, "date":date, "from":start,"to":end}.items() if value is not None}
        return await call(NativeAutomations(local(request)).record_stats(item, params))

    @router.get("/automations/{kind}/{item}")
    async def native_definition(request: Request, kind: Literal["rules", "tasks"], item: str):
        return await call(NativeAutomations(local(request)).detail(kind, item))

    @router.get("/automations/{kind}/{item}/history")
    async def native_history(request: Request, kind: Literal["rules", "tasks"], item: str,
                             limit: int = Query(10, ge=1, le=500), after: str | None = None,
                             before: str | None = None, since: str | None = None, log_kind: str | None = None):
        return await call(NativeAutomations(local(request)).history(
            kind, item, params=log_params(limit, after, before, since, log_kind)))

    @router.put("/automations/{kind}/{item}/grant")
    async def native_grant(request: Request, kind: Literal["rules", "tasks"], item: str, body: NativeCommand):
        return await call(NativeCommands(local(request, write=True)).apply(kind, item, body, grant=True))

    @router.post("/automations/{kind}/{item}/execute")
    async def native_execute(request: Request, kind: Literal["rules", "tasks"], item: str, body: NativeCommand):
        return await call(NativeCommands(local(request, write=True)).apply(kind, item, body))

    return router
