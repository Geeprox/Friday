"""让采集循环继续处理音频和控制，不在写满的输出管道上等待。"""

import asyncio
import json
import os
import time
from collections import deque

from pydantic_core import from_json, to_json

from .media_packet import MediaPacket


def decode_packet(data):
    """主副路共用的采集协议，错误回执保持原分类且不带画面内容。"""
    try:
        packet = from_json(data, cache_strings="keys", allow_inf_nan=False)
    except ValueError:
        raise json.JSONDecodeError("invalid_capture_json", "", 0) from None
    if not isinstance(packet, dict):
        raise ValueError("invalid_capture_packet")
    return MediaPacket(packet) if packet.get('type') == 'frame' else packet


class CaptureOutput:
    def __init__(self, fd, *, on_sent):
        self.fd = fd
        self.on_sent = on_sent
        self.ready = asyncio.Event()
        self.finished = self.sealed = False
        self.priority = deque()
        # 每包 PCM 长 200 毫秒。保留新到的一秒多，丢掉的编号由接收端记录断点。
        self.audio = deque(maxlen=7)
        # 压缩预览维持顺序。接收端遇到缺号会重新等待关键帧。
        self.video = deque(maxlen=4)
        self.diagnostics = deque(maxlen=8)
        self.frame = self.progress = None
        self.pressured = self.dropped_audio = self.dropped_video = self.replaced_frames = 0
        self.longest_wait = 0.0
        os.set_blocking(fd, False)

    def status(self):
        return dict(pressured_packets=self.pressured, longest_wait_ms=round(self.longest_wait * 1000, 1),
                    dropped_audio=self.dropped_audio, dropped_video=self.dropped_video,
                    replaced_frames=self.replaced_frames)

    def offer(self, packet):
        if self.finished or self.sealed:
            return
        kind = packet["type"]
        if kind == "error":
            self.sealed = True
            self.audio.clear()
            self.video.clear()
            self.diagnostics.clear()
            self.frame = self.progress = None
            self.priority.append(packet)
        elif kind == "motor_result":
            if len(self.priority) >= 32:
                raise RuntimeError("capture_control_output_full")
            self.priority.append(packet)
        elif kind == "audio":
            self.dropped_audio += len(self.audio) == self.audio.maxlen
            self.audio.append(packet)
        elif kind == "video":
            self.dropped_video += len(self.video) == self.video.maxlen
            self.video.append(packet)
        elif kind == "frame":
            self.replaced_frames += self.frame is not None
            self.frame = packet
        elif kind == "capture_progress":
            self.progress = packet
        else:
            self.diagnostics.append(packet)
        self.ready.set()

    def finish(self):
        self.finished = True
        self.ready.set()

    def _next(self):
        if self.priority:
            return self.priority.popleft()
        if self.progress is not None:
            packet, self.progress = self.progress, None
            return packet
        if self.audio:
            return self.audio.popleft()
        if self.frame is not None:
            packet, self.frame = self.frame, None
            return packet
        if self.video:
            return self.video.popleft()
        if self.diagnostics:
            return self.diagnostics.popleft()
        return None

    async def _write(self, data):
        loop = asyncio.get_running_loop()
        first_wait = None
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                if first_wait is None:
                    first_wait = time.monotonic()
                    self.pressured += 1
                writable = loop.create_future()

                def wake():
                    if not writable.done():
                        writable.set_result(None)

                loop.add_writer(self.fd, wake)
                try:
                    await writable
                finally:
                    loop.remove_writer(self.fd)
        if first_wait is not None:
            self.longest_wait = max(self.longest_wait, time.monotonic() - first_wait)

    async def run(self):
        while True:
            packet = self._next()
            if packet is None:
                if self.finished:
                    return
                self.ready.clear()
                await self.ready.wait()
                continue
            # 直接生成 UTF-8 字节，避免整帧字符串拼接及重复转码。
            data = to_json(packet, inf_nan_mode="constants") + b"\n"
            await self._write(memoryview(data))
            self.on_sent(packet["type"])
