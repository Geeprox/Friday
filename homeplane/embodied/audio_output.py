"""播报设置。打开页面只读取本机选项，查找接收器由住户发起。"""

import ipaddress
import secrets
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import airplay, panel_speech
from .paths import PRIVATE, configuration
from .speech import Speaker
from .speech_lifecycle import SpeechExpired, SpeechGuard


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output: Literal["panel", "local", "homepod"]
    identifier: str | None = Field(default=None, min_length=1, max_length=128)
    host: ipaddress.IPv4Address | None = None
    panel: panel_speech.Panel | None = None


def report():
    try:
        config = configuration()
    except (OSError, ValueError, KeyError, TypeError):
        config = {}
    current = config.get("speech_output", "panel")
    homepod = airplay.status()
    if homepod["configured"]:
        name = airplay._target().get("name")
        homepod["name"] = name[:128] if isinstance(name, str) else "HomePod"
    panel = panel_speech.selected(config)
    configured = (
        current == "local"
        or current == "homepod"
        and homepod["configured"]
        or current == "panel"
        and bool(panel)
    )
    return {
        "output": current if current in {"local", "panel", "homepod", "media_player", "jbl"} else "panel",
        "configured": bool(configured),
        "panel": panel.model_dump() if panel else None,
        "quiet": homepod["quiet"],
        "homepod": homepod,
    }


def install(router, *, get_service=lambda: None):
    @router.get("/api/embodied/speech-output")
    async def status():
        return report()

    @router.get("/api/embodied/speech-output/devices")
    async def devices(host: ipaddress.IPv4Address | None = None):
        try:
            found = await airplay.discover(8, host=str(host) if host else None)
            return {"devices": [d for d in found if d["homepod"]], "status": "complete"}
        except (OSError, ValueError, ImportError, TimeoutError):
            return {"devices": [], "status": "unavailable", "reason": "homepod_discovery_unavailable"}

    @router.get("/api/embodied/speech-output/panels")
    async def panels():
        try:
            return {"panels": await panel_speech.panels(get_service())}
        except (OSError, ValueError):
            raise HTTPException(409, detail="miloco_panel_source_unavailable") from None

    @router.post("/api/embodied/speech-output")
    async def select(request: Selection):
        try:
            if request.output == "homepod":
                if not request.identifier or request.panel:
                    raise HTTPException(422, detail="homepod_identifier_required")
                await airplay.select(request.identifier, host=str(request.host) if request.host else None)
            else:
                if request.identifier or request.host or request.output != "panel" and request.panel:
                    raise HTTPException(422, detail="unexpected_speaker_target")
                changes = {"speech_output": request.output}
                if request.output == "panel":
                    panel = request.panel or panel_speech.selected(configuration())
                    if not panel:
                        raise HTTPException(422, detail="miloco_panel_required")
                    service = get_service()
                    await panel_speech.require_panel(service, panel)
                    if get_service() is not service:
                        raise ValueError("miloco_source_inactive")
                    changes["speaker_miloco"] = panel.model_dump()
                from friday.home import private_json

                private_json(PRIVATE / "config.json", {**configuration(), **changes})
            return report()
        except (OSError, ValueError, KeyError, TypeError, ImportError, TimeoutError):
            raise HTTPException(409, detail="speech_output_not_saved") from None

    @router.post("/api/embodied/speech-output/probe")
    async def probe():
        return await airplay.probe()

    @router.post("/api/embodied/speech-output/test")
    async def test():
        config = configuration()
        if (PRIVATE / "voice-paused").exists():
            return {"status": "paused"}
        if (
            config.get("speech_output", "panel") == "panel"
            and not panel_speech.selected(config)
            or config.get("speech_output") in {"jbl", "media_player"}
        ):
            raise HTTPException(409, detail="speech_output_selection_required")
        return await Speaker(get_service).say("我是 Friday，这是语音播报测试。")

    @router.post("/api/embodied/speech-output/announce")
    async def worker_announce(body: panel_speech.Announcement, incoming: Request):
        key_file = PRIVATE / "control-key"
        try:
            key = key_file.read_text().strip()
        except OSError:
            raise HTTPException(403) from None
        if not 32 <= len(key) <= 512 or not secrets.compare_digest(
            key, incoming.headers.get("x-friday-worker", "")
        ):
            raise HTTPException(403)

        def current():
            config = configuration()
            return (
                config.get("speech_output", "panel") == "panel"
                and panel_speech.selected(config) == body.panel
                and not (PRIVATE / "voice-paused").exists()
                and key_file.read_text().strip() == key
            )

        async def connected():
            return not await incoming.is_disconnected()

        guard = SpeechGuard(current, revalidate=connected)
        try:
            await guard.checkpoint()
            return await panel_speech.announce(get_service, body, guard)
        except SpeechExpired:
            return guard.receipt()
        except (OSError, ValueError):
            return {
                "status": "unconfirmed" if guard.dispatched else "unavailable",
                "physical_audio_verified": False,
            }
