"""在桌面端与命令行中寻找已安装的 ffprobe 和 ffmpeg。"""
import os
from pathlib import Path
import shutil
import stat

FALLBACKS = ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe", "/usr/bin/ffprobe")


def ffprobe_executable():
    return _media_executable("ffprobe", FALLBACKS)


def ffmpeg_executable():
    fallbacks = tuple(str(Path(path).with_name("ffmpeg")) for path in FALLBACKS)
    return _media_executable("ffmpeg", fallbacks)


def _media_executable(name, fallbacks):
    found = shutil.which(name)
    for candidate in ([found] if found else []) + list(fallbacks):
        try:
            path = Path(candidate).resolve(strict=True)
            info = path.stat()
            if (stat.S_ISREG(info.st_mode) and info.st_uid in {0, os.getuid()}
                    and not info.st_mode & 0o022 and os.access(path, os.X_OK)):
                return str(path)
        except OSError:
            continue
    return None
