"""使用住户选择的当前家庭屏、本机或独立 AirPlay 输出播报。"""

import asyncio
from uuid import uuid4

from homeplane.embodied import panel_speech
from homeplane.embodied.paths import PRIVATE, configuration
from homeplane.embodied.speech_lifecycle import SpeechExpired, output_lock, run_output

VOICE_PAUSED = PRIVATE / "voice-paused"


class Speaker:
    def __init__(self, get_service=None):
        self.get_service = get_service
        self.state = dict(status="idle", physical_audio_verified=False)

    async def say(self, text, *, current=None, revalidate=None):
        if not isinstance(text, str) or not 1 <= len(text) <= 1200:
            raise ValueError("invalid_reply")
        if VOICE_PAUSED.exists():
            self.state = dict(status="paused", physical_audio_verified=False)
            return dict(self.state)
        try:
            config = configuration()
            keys = ("speech_output", "speaker_miloco", "main_origin")
            selection = {k: config.get(k) for k in keys}
            homepod = None
            if config.get("speech_output") == "homepod":
                from .airplay import _target

                homepod = _target()["identifier"]

            def valid():
                if VOICE_PAUSED.exists() or current is not None and current() is not True:
                    return False
                now = configuration()
                if {k: now.get(k) for k in keys} != selection:
                    return False
                if homepod is not None:
                    from .airplay import _target

                    if _target()["identifier"] != homepod:
                        return False
                return True

            async def perform(guard):
                try:
                    await guard.checkpoint()
                    if config.get("speech_output") == "homepod":
                        from .airplay import play

                        return await play(text, guard=guard)
                    if config.get("speech_output") == "local":
                        from .synthesis import play_local

                        return await play_local(text, guard)
                    if config.get("speech_output", "panel") != "panel":
                        return {"status": "unavailable", "reason": "speech_output_selection_required"}
                    panel = panel_speech.selected(config)
                    if not panel:
                        return {"status": "unavailable", "reason": "miloco_panel_required"}
                    if self.get_service is None:
                        return await panel_speech.worker_announce(config, panel, text, guard)
                    body = panel_speech.Announcement(panel=panel, text=text, request_id=uuid4())
                    return await panel_speech.announce(self.get_service, body, guard)
                except SpeechExpired:
                    return guard.receipt()
                except Exception as error:
                    return dict(
                        status="unconfirmed" if guard.dispatched else "unavailable",
                        error_class=type(error).__name__,
                        physical_audio_verified=False,
                    )

            async def exclusive(guard):
                with output_lock(PRIVATE) as acquired:
                    if not acquired:
                        return dict(status="busy", physical_audio_verified=False)
                    return await perform(guard)

            self.state = {
                **await run_output(exclusive, valid, revalidate=revalidate),
                "physical_audio_verified": False,
            }
            if self.state["status"] == "expired" and VOICE_PAUSED.exists():
                self.state["status"] = "paused"
        except asyncio.CancelledError:
            self.state = dict(status="unconfirmed", physical_audio_verified=False)
            raise
        except SpeechExpired:
            self.state = dict(status="expired", physical_audio_verified=False)
        except Exception as error:
            self.state = dict(
                status="unavailable", error_class=type(error).__name__, physical_audio_verified=False
            )
        return dict(self.state)
