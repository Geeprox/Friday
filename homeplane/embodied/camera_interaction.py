"""保存每台镜头是否接收语音和手势，默认参与。"""

import fcntl
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .paths import camera_storage
from .camera_state import atomic, read_lease


@dataclass(frozen=True)
class CameraInteraction:
    enabled: bool = True
    revision: int = 0


def read(camera_id, *, directory=None):
    if not re.fullmatch(r'cam_[a-f0-9]{10}', camera_id):
        raise ValueError('invalid_camera_interaction')
    root = camera_storage(camera_id) if directory is None else Path(directory) / 'cameras' / camera_id
    path = root / 'interaction.json'
    try:
        value = read_lease(path)
    except FileNotFoundError:
        return CameraInteraction()
    if (set(value) != {'enabled', 'revision'} or type(value['enabled']) is not bool
            or type(value['revision']) is not int or value['revision'] < 0):
        raise ValueError('invalid_camera_interaction')
    return CameraInteraction(**value)


def save(camera_id, enabled, expected_revision):
    path = camera_storage(camera_id) / 'interaction.json'
    fd = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = read(camera_id)
        if current.revision != expected_revision:
            raise ValueError('camera_interaction_changed')
        if current.enabled != enabled:
            current = CameraInteraction(enabled, current.revision + 1)
            atomic(path, vars(current))
        return current
    finally:
        os.close(fd)


def active_revision(camera_id, *, directory=None):
    """返回允许互动的配置修订，供排队操作在派发前核对。"""
    try:
        setting = read(camera_id, directory=directory)
    except (OSError, ValueError, RecursionError):
        return None
    return setting.revision if setting.enabled else None


class InputWindows:
    """在第一次实际请求时持锁，遮蔽、断流或工作进程退出均撤销本次输入。"""

    def __init__(self):
        self._started = {}
        self._handles = {}

    def begin(self, camera_id, source, room):
        self.retire(camera_id)
        self._started[camera_id] = (time.monotonic(), source, room)

    def retire(self, camera_id):
        self._started.pop(camera_id, None)
        owned = self._handles.pop(camera_id, None)
        if owned:
            os.close(owned[0])

    def claim(self, camera_id, observed, source, room):
        started = self._started.get(camera_id)
        if (not source or not room or started is None or started[1:] != (source, room)
                or not started[0] <= observed <= time.monotonic()):
            return None
        if camera_id not in self._handles:
            # 每个镜头至多一份短标记，不写入任何声音、人物或设备内容。
            path = camera_storage(camera_id) / "input-window"
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                    raise ValueError("invalid_input_window")
                token = secrets.token_hex(16)
                os.ftruncate(fd, 0)
                if os.write(fd, token.encode("ascii")) != len(token):
                    raise OSError("input_window_unavailable")
                self._handles[camera_id] = (fd, token)
            except (OSError, ValueError):
                os.close(fd)
                raise
        return self._handles[camera_id][1]


input_windows = InputWindows()


def current_window(camera_id, token, directory):
    if not re.fullmatch(r"cam_[a-f0-9]{10}", camera_id):
        return False
    try:
        path = directory / "cameras" / camera_id / "input-window"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            if os.read(fd, 33) != token.encode("ascii"):
                return False
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return os.pread(fd, 33, 0) == token.encode("ascii")
            return False
        finally:
            os.close(fd)
    except (ValueError, OSError):
        return False
