"""只持久化用户在当前户型上采纳的几何与主色，镜头画面和识别框不入库。"""

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .embodied.furniture import scan


class Item(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    kind: Literal['sofa', 'chair', 'table', 'soft_furniture', 'bed']
    color: str = Field(pattern=r'^#[0-9a-fA-F]{6}$')
    x: float = Field(ge=0, le=1)
    z: float = Field(ge=0, le=1)
    width: float = Field(ge=.06, le=.95)
    depth: float = Field(ge=.06, le=.95)
    turn: int = Field(ge=0, le=3)


class Arrangement(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: str = Field(pattern='^[0-9a-f]{64}$')
    revision: int = Field(ge=0)
    rooms: dict[str, list[Item]] = Field(default_factory=dict, max_length=64)


class Location(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    key: str = Field(pattern='^[0-9a-f]{64}$')
    revision: int = Field(ge=0)
    room: str = Field(min_length=1, max_length=256)


class Survey(Location):
    camera: str = Field(pattern=r'^cam_[0-9a-f]{10}$')


class Edit(Location):
    items: list[Item] = Field(max_length=32)


def floor_key(scope, layout):
    data = [scope, *(r.model_dump_json() for r in layout.rooms)]
    return hashlib.sha256(repr(data).encode()).hexdigest()


def load(path: Path, key):
    if path.is_symlink():
        raise ValueError('invalid_path')
    if path.exists():
        info = path.stat()
        if info.st_size > 512*1024 or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError('invalid_file')
        current = Arrangement.model_validate_json(path.read_bytes())
        if current.key == key:
            return current
    return Arrangement(key=key, revision=0)


def replace(path, current, edit):
    if (current.key, current.revision) != (edit.key, edit.revision):
        raise ValueError('stale_arrangement')
    rooms = dict(current.rooms)
    if edit.items:
        rooms[edit.room] = edit.items
    else:
        rooms.pop(edit.room, None)
    updated = Arrangement(rooms=rooms, key=current.key, revision=current.revision + 1)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        try:
            f.write(updated.model_dump_json().encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return updated


def create_router(owner, service, store, selected_scope, path):
    router = APIRouter()
    scanning = asyncio.Lock()
    saving = asyncio.Lock()
    headers = {'Cache-Control': 'no-store'}

    def state(request=None):
        layout, scope = store.current(), selected_scope()
        if not layout or not scope or layout.source.get('miloco_scope') not in (None, scope):
            raise HTTPException(409, 'layout_home_changed')
        current = load(path, floor_key(scope, layout))
        if request and (current.key != request.key or current.revision != request.revision
                        or not any(r.id == request.room for r in layout.rooms)):
            raise HTTPException(409, 'layout_revision_conflict')
        return current

    @router.get('/layout/furniture')
    async def read():
        try:
            return Response(state().model_dump_json(), media_type='application/json', headers=headers)
        except (ValueError, OSError):
            raise HTTPException(409, 'furniture_unavailable') from None

    @router.post('/layout/furniture/scan')
    async def detect(request: Survey):
        if scanning.locked():
            raise HTTPException(409, 'furniture_busy')
        async with scanning:
            try:
                async def verify():
                    state(request)
                    view = await owner.overview(live=True)
                    matches = [d for d in view['devices'] if d['kind'] == 'camera' and d['id'] == request.camera]
                    if (len(matches) != 1 or matches[0].get('room_id') != request.room
                            or view['layout_scope'] != selected_scope()):
                        raise HTTPException(409, 'layout_home_changed')
                    state(request)

                async with asyncio.timeout(30):
                    await verify()
                    result = await scan(service, request.camera)
                    await verify()
                return JSONResponse(result, headers=headers)
            except (ValueError, OSError, TimeoutError, httpx.HTTPError, KeyError, RuntimeError) as error:
                code = 'scene_model_unavailable' if str(error) == 'scene_model_unavailable' else 'camera_frame_unavailable'
                raise HTTPException(409, code) from None

    @router.post('/layout/furniture')
    async def save(request: Edit):
        async with saving:
            try:
                result = replace(path, state(request), request)
                return Response(result.model_dump_json(), media_type='application/json', headers=headers)
            except (ValueError, OSError):
                raise HTTPException(409, 'furniture_unavailable') from None
    return router
