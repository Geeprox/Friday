"""生成浏览器和 Telegram 共用的临时 MP4 回放。"""

import asyncio
from pathlib import Path

from .media_tools import ffmpeg_executable


def preview_source(sources, captured):
    # 只选择覆盖事件时刻的原片，保留该连续段内前后各最多 15 秒。
    matches = []
    for start, end, path in sources:
        if start <= captured < end and path.is_file() and path.resolve() == path:
            left = max(start, captured - 15)
            right = min(end, captured + 15)
            matches.append((right - left, left - start, path))
    return max(matches, key=lambda part: part[0], default=None)


async def make_telegram_preview(sources, captured, directory):
    source = preview_source(sources, captured)
    if source is None:
        return None
    duration, seek, media = source
    target = Path(directory) / "friday-care.mp4"
    if await encode_preview(media, target, seek=seek, duration=duration) and target.stat().st_size <= 50_000_000:
        return target


async def encode_preview(media, target, *, seek, duration):
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        return False
    try:
        process = await asyncio.create_subprocess_exec(
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-threads", "2",
            "-ss", f"{seek:.3f}", "-i", str(media), "-t", f"{duration:.3f}",
            "-map", "0:v:0", "-map", "0:a:0?", "-filter_threads", "1",
            "-vf", "scale='trunc(min(1280,iw)/2)*2':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "2",
            "-maxrate", "2M", "-bufsize", "4M", "-c:a", "aac", "-movflags", "+faststart", str(target),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        async with asyncio.timeout(24):
            await process.wait()
        return process.returncode == 0 and target.stat().st_size > 0
    except (OSError, TimeoutError):
        return False
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
