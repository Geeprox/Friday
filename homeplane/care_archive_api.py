"""看护工作台的归档目录和按事件回看片段。"""

import asyncio
import sqlite3
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .care_archive import problem
from .care_delivery import DeliverySettings
from .care_video import encode_preview
from .wechat_sensing import WeChatSensingSettings


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str | None = Field(max_length=4096)


def require_same_origin(request):
    origin = request.headers.get("origin")
    if origin != str(request.base_url).rstrip("/") and (
        origin is not None or request.headers.get("sec-fetch-site") != "same-origin"
    ):
        raise HTTPException(403, detail="unauthorized")


def create_router(originals, *, daily=None, timezone=None, delivery=None, sensing=None, read_only=False):
    router = APIRouter(prefix="/api/archive/care")
    rendering = asyncio.Lock()

    @router.get("")
    async def report():
        return originals.report()

    if daily is not None:
        @router.get("/daily")
        async def daily_report(day: date | None = None):
            try:
                return await daily.report(day, await timezone())
            except ValueError as exc:
                if str(exc) == 'care_report_future_day':
                    raise HTTPException(422, detail=str(exc)) from None
                raise
            except sqlite3.Error:
                raise HTTPException(503, detail='care_report_storage_unavailable') from None

    if delivery is not None:
        @router.get("/delivery")
        async def delivery_status():
            try:
                return delivery.status()
            except sqlite3.Error:
                raise HTTPException(503, detail='care_notification_queue_unavailable') from None

        @router.get("/delivery/settings")
        async def delivery_configuration():
            if read_only:
                raise HTTPException(403, detail="care_archive_read_only")
            try:
                return delivery.configuration()
            except ValueError as exc:
                raise HTTPException(409, detail=str(exc)) from None

        @router.put("/delivery/settings")
        async def configure_delivery(selection: DeliverySettings, request: Request):
            if read_only:
                raise HTTPException(403, detail="care_archive_read_only")
            require_same_origin(request)
            try:
                return delivery.configure(selection)
            except (OSError, ValueError):
                raise HTTPException(503, detail="care_notification_settings_unavailable") from None

    if sensing is not None:
        @router.get("/sensing/wechat")
        async def wechat_sources():
            return sensing.settings()

        @router.put("/sensing/wechat")
        async def configure_wechat(selection: WeChatSensingSettings):
            if read_only:
                raise HTTPException(403, detail="care_archive_read_only")
            try:
                return sensing.configure(selection)
            except (OSError, sqlite3.Error):
                raise HTTPException(503, detail="wechat_sensing_storage_unavailable") from None

    @router.put("/target")
    async def target(selection: Destination):
        if read_only:
            raise HTTPException(403, detail="care_archive_read_only")
        try:
            await originals.configure(selection.path)
        except ValueError as exc:
            raise HTTPException(409, detail=problem(exc)) from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, detail="care_original_io_unavailable") from None
        return originals.report()

    @router.get("/{event_id}/{media_ref}")
    @router.head("/{event_id}/{media_ref}")
    async def media(event_id: str, media_ref: str, request: Request):
        require_same_origin(request)
        try:
            path = await originals.playback_file(event_id, media_ref)
        except (ValueError, OSError):
            raise HTTPException(404, detail="care_original_unavailable") from None
        media_types = {".mov": "video/quicktime", ".mkv": "video/x-matroska"}
        return FileResponse(path, filename=path.name, content_disposition_type="inline",
                            media_type=media_types.get(path.suffix, "video/mp4"))

    @router.get("/{event_id}/{media_ref}/preview")
    async def preview(event_id: str, media_ref: str, request: Request):
        require_same_origin(request)
        try:
            path, seek, duration = await originals.playback_window(event_id, media_ref)
        except (ValueError, OSError):
            raise HTTPException(404, detail="care_original_unavailable") from None

        # 看护进程继续取流时，每次只在本机转码一个需要回看的片段。
        async with rendering:
            if await request.is_disconnected():
                return Response(status_code=204)
            try:
                with TemporaryDirectory(prefix="friday-care-playback-") as folder:
                    output = Path(folder) / "playback.mp4"
                    if await encode_preview(path, output, seek=seek, duration=duration):
                        content = await asyncio.to_thread(output.read_bytes)
                        return Response(content, media_type="video/mp4", headers={"Cache-Control": "no-store"})
            except OSError:
                pass
        raise HTTPException(503, detail="care_preview_unavailable")

    return router
