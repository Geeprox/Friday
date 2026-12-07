"""家庭屏播报只调用当前米家家庭中已经授权的播放文本动作。"""

import asyncio
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from homeplane.miloco_home import MilocoHome
from homeplane.settings import SettingsConfig

from .paths import PRIVATE
from .speech_lifecycle import SpeechExpired, finish_cancelled


class Panel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    did: str = Field(min_length=1)
    iid: str = Field(pattern=r"^action\.[1-9][0-9]*\.[1-9][0-9]*$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class Announcement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    panel: Panel
    request_id: UUID
    text: str = Field(min_length=1, max_length=1200)


def source(core):
    owner = core.adapter
    if isinstance(owner, MilocoHome) and owner.url == owner.service.settings.miloco_origin:
        return owner.service
    return None


def selected(config):
    try:
        return Panel.model_validate(config.get("speaker_miloco"))
    except ValueError:
        return None


async def panels(service):
    if service is None:
        raise ValueError("miloco_source_inactive")
    catalog = await service.catalog()
    choices = []
    for device in catalog["devices"]:
        for iid, spec in device["spec"].items():
            fields = spec.get("in_params")
            if (
                iid.startswith("action.")
                and spec.get("type_name") == "play-text"
                and spec.get("writeable") is True
                and isinstance(fields, list)
                and len(fields) == 1
                and isinstance(fields[0], dict)
                and fields[0].get("format") == "string"
            ):
                panel = Panel(scope=catalog["scope"], did=device["did"], iid=iid, revision=spec["revision"])
                choices.append(
                    {
                        "target": panel.model_dump(),
                        "name": device["name"],
                        "room": device["room"],
                        "description": spec.get("description"),
                        "online": device["online"],
                        "addressable": device["addressable"],
                        "authorized": spec["authorized"],
                    }
                )
    return choices


async def require_panel(service, panel):
    if not panel:
        raise ValueError("miloco_panel_required")
    for choice in await panels(service):
        if choice["target"] == panel.model_dump() and choice["addressable"] and choice["authorized"]:
            return choice
    raise ValueError("miloco_panel_grant_required")


async def announce(get_service, request, guard):
    service = get_service()
    choice = await require_panel(service, request.panel)
    if choice["online"] is False:
        return {"status": "unavailable"}
    await guard.checkpoint()
    epoch, _ = service.grant_state()

    def current():
        guard.check()
        if get_service() is not service:
            raise SpeechExpired()
        return True

    panel = request.panel
    outcome = await service.control(
        panel.did,
        scope=panel.scope,
        action=panel.iid,
        params=[request.text],
        request_id=request.request_id,
        expected_revisions={panel.iid: panel.revision},
        expected_epoch=epoch,
        before_dispatch=guard.checkpoint,
        dispatch_guard=current,
        on_dispatch=guard.dispatch,
    )
    return {
        "status": {"accepted": "accepted", "rejected": "unavailable"}.get(outcome["status"], "unconfirmed"),
        "physical_audio_verified": False,
    }


async def worker_announce(config, panel, text, guard):
    """子进程沿既有 Loopback Worker 通道向当前家庭发起一次播报。"""
    if not panel:
        raise ValueError("miloco_panel_required")
    origin = SettingsConfig(miloco_url=config["main_origin"]).miloco_url
    if not origin:
        raise ValueError("speech_owner_unavailable")
    key = (PRIVATE / "control-key").read_text().strip()
    if not 32 <= len(key) <= 512:
        raise ValueError("speech_owner_unavailable")
    body = Announcement(panel=panel, text=text, request_id=uuid4())
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=22) as client:
        await guard.checkpoint()
        guard.dispatch()
        send = asyncio.create_task(
            client.post(
                origin + "/api/embodied/speech-output/announce",
                headers={"Origin": origin, "X-Friday-Worker": key},
                json=body.model_dump(mode="json"),
            )
        )
        try:
            while guard.revalidate is not None and not send.done():
                await asyncio.wait({send}, timeout=0.1)
                if not send.done():
                    await guard.checkpoint()
            response = await send
        finally:
            await finish_cancelled(send)
        if response.status_code in (403, 409, 422):
            return {"status": "unavailable"}
        response.raise_for_status()
        result = response.json()
        if result.get("status") not in {
            "accepted",
            "expired",
            "unavailable",
            "unconfirmed",
            "paused",
            "busy",
        }:
            raise ValueError("speech_owner_unavailable")
    return {"status": result["status"], "physical_audio_verified": False}
