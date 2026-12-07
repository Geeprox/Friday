"""在本机离线生成语音，按选择播放这一次回复。"""

import asyncio
import secrets
import shutil
import sys
import threading
import wave
from array import array

from .local_child import LocalChild, owned
from .paths import DATA, PRIVATE
from .speech_lifecycle import SpeechGuard, finish_cancelled

_SLOTS = threading.BoundedSemaphore(1)
SPEECH_PLATFORM = sys.platform


def _validate_wav(path):
    """An audio container being decodable does not mean it contains speech."""
    try:
        with wave.open(str(path), "rb") as source:
            rate, frames = source.getframerate(), source.getnframes()
            channels, width = source.getnchannels(), source.getsampwidth()
            if (
                rate != 44100
                or channels not in {1, 2}
                or width != 2
                or not rate * 0.05 <= frames <= rate * 120
            ):
                raise ValueError("speech_synthesis_unavailable")
            pcm = source.readframes(frames)
        if len(pcm) != frames * channels * width:
            raise ValueError("speech_synthesis_unavailable")
        samples = array("h", pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        if not samples or max(abs(value) for value in samples) < 16:
            raise ValueError("speech_synthesis_unavailable")
    except (wave.Error, EOFError):
        raise ValueError("speech_synthesis_unavailable") from None


async def synthesize(text, *, voice="Meijia", file_format="m4a", guard=None):
    work = owned(asyncio.create_task(_synthesize(text, voice=voice, file_format=file_format, guard=guard)))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:

        async def clean_abandoned():
            await finish_cancelled(work)
            if not work.cancelled() and work.exception() is None:
                # A producer may finish just before the awaiting owner is
                # cancelled; its completed audio has not been handed over.
                work.result()[0].unlink(missing_ok=True)

        cleanup = owned(asyncio.create_task(clean_abandoned()))
        await asyncio.shield(cleanup)
        raise


async def _synthesize(text, *, voice, file_format, guard):
    if (
        not isinstance(text, str)
        or not 1 <= len(text) <= 1200
        or voice not in {"Meijia", "Tingting"}
        or file_format not in {"m4a", "wav"}
    ):
        raise ValueError("invalid_reply")
    folder = DATA / "speech"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise ValueError("speech_private_directory_required")
    token = secrets.token_hex(16)
    raw = folder / ("reply-" + token + ".aiff")
    pcm = folder / ("reply-" + token + ".wav")
    audio = folder / ("reply-" + token + "." + file_format)
    if any(p.exists() or p.is_symlink() for p in {raw, pcm, audio}):
        raise ValueError("speech_temporary_collision")
    complete = False
    guard = guard or SpeechGuard(lambda: not (PRIVATE / "voice-paused").exists())

    async def run(*command):
        guard.check()
        child = LocalChild(command, _SLOTS)
        try:
            async with asyncio.timeout(25):
                process = await child.start()
                code = await process.wait()
                guard.check()
            if code:
                raise ValueError("speech_synthesis_unavailable")
        finally:
            await child.close()
            if child.reaper is not None:
                await asyncio.shield(child.reaper)

    try:
        if SPEECH_PLATFORM.startswith('linux'):
            engine, converter = shutil.which('espeak-ng'), shutil.which('ffmpeg')
            if not engine or not converter:
                raise ValueError('speech_synthesis_unavailable')
            # 保留既有声音选项兼容性；Linux 使用本地普通话语音，不能声称复刻 Apple 音色。
            await run(engine, '-v', 'cmn', '-s', '160', '-w', str(raw), '--', text)
            await run(converter, '-nostdin', '-loglevel', 'error', '-i', str(raw),
                      '-ar', '44100', '-ac', '1', '-c:a', 'pcm_s16le', '-f', 'wav', str(pcm))
        elif SPEECH_PLATFORM == 'darwin':
            await run("/usr/bin/say", "-v", voice, "-o", str(raw), "--", text)
            await run("/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@44100", str(raw), str(pcm))
        else:
            raise ValueError('speech_synthesis_unavailable')
        if not pcm.is_file() or pcm.stat().st_size > 8_000_000:
            raise ValueError("speech_synthesis_unavailable")
        _validate_wav(pcm)
        # Validate one common PCM payload before encoding either destination.
        # A valid-but-empty AIFF must never become an accepted M4A container.
        if file_format == "m4a":
            if SPEECH_PLATFORM.startswith('linux'):
                await run(converter, '-nostdin', '-loglevel', 'error', '-i', str(pcm),
                          '-c:a', 'aac', '-f', 'ipod', str(audio))
            else:
                await run("/usr/bin/afconvert", "-f", "m4af", "-d", "aac", str(pcm), str(audio))
        if not audio.is_file() or audio.stat().st_size > 8_000_000:
            raise ValueError("speech_synthesis_unavailable")
        guard.check()
        audio.chmod(0o600)
        complete = True
        return audio, token
    finally:
        raw.unlink(missing_ok=True)
        if pcm != audio:
            pcm.unlink(missing_ok=True)
        if not complete:
            audio.unlink(missing_ok=True)


async def play_local(text, guard):
    command = "/usr/bin/afplay" if SPEECH_PLATFORM == "darwin" else shutil.which("aplay")
    if not command:
        return {"status": "unavailable", "reason": "speech_local_player_unavailable"}
    audio, _ = await synthesize(text, file_format="wav", guard=guard)
    child = LocalChild((command, str(audio)), _SLOTS)
    try:
        await guard.checkpoint()
        guard.dispatch()
        process = await child.start()
        completed = await process.wait() == 0
        return {"status": "accepted" if completed else "unconfirmed", "backend_completed": completed,
                "transport": "local", "physical_audio_verified": False}
    finally:
        try:
            await child.close()
            if child.reaper is not None:
                await asyncio.shield(child.reaper)
        finally:
            audio.unlink(missing_ok=True)
