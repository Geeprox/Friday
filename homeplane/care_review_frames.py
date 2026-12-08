"""从已保存的同一事件原片回溯少量静帧。"""

import asyncio
import os
import signal

from .media_tools import ffmpeg_executable


async def sample_originals(sources, captured, offsets):
    ffmpeg = ffmpeg_executable()
    if ffmpeg is None:
        return []
    frames = []
    for offset in offsets:
        requested = captured + offset
        for start, end, path in sources:
            if start <= requested < end and path.is_file() and path.resolve() == path:
                picture = await _still(ffmpeg, path, requested - start)
                if picture:
                    frames.append((offset, picture))
                    break
    return frames


async def _still(ffmpeg, path, at):
    try:
        process = await asyncio.create_subprocess_exec(
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-ss", f"{at:.3f}", "-i", str(path),
            "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg",
            "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        return None
    try:
        async with asyncio.timeout(2):
            picture, _ = await process.communicate()
        if (process.returncode == 0 and 4 < len(picture) <= 512 * 1024
                and picture.startswith(b"\xff\xd8") and picture.endswith(b"\xff\xd9")):
            return picture
    except TimeoutError:
        return None
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
