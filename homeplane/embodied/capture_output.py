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


_IMAGES = ("jpeg", "preview", "face_jpeg")
_HEADER_LIMIT = 65536
_PACKET_LIMIT = 6_000_000


def _check_sizes(sizes, header):
    if (type(sizes) is not list or len(sizes) != len(_IMAGES)
            or any(type(n) is not int or n < 0 for n in sizes)
            or not sizes[0] or header > _HEADER_LIMIT or sum(sizes) + header > _PACKET_LIMIT):
        raise ValueError("invalid_capture_lengths")


def packet_parts(packet):
    """帧用短 JSON 头和定长原图，其它消息仍为单行。仅在出队后创建头部。"""
    if packet.get("type") != "frame" or type(packet.get("jpeg")) is not bytes:
        return (to_json(packet, inf_nan_mode="constants") + b"\n",)
    fields = packet.copy()
    images = tuple(fields.pop(key, b"") for key in _IMAGES)
    if any(type(image) is not bytes for image in images):
        raise ValueError("invalid_capture_image")
    sizes = fields["image_bytes"] = list(map(len, images))
    header = to_json(fields, inf_nan_mode="constants") + b"\n"
    _check_sizes(sizes, len(header))
    return (header, *(image for image in images if image))


async def read_packet(reader):
    """校验整包预算后再收图。截断或非法头使该路重连，绝不把图像当作后续控制行。"""
    line = await reader.readline()
    if not line:
        return None
    packet = decode_packet(line)
    if "image_bytes" in packet:
        if not isinstance(packet, MediaPacket) or any(key in packet for key in _IMAGES) or not line.endswith(b"\n"):
            raise ValueError("invalid_capture_header")
        sizes = packet.pop("image_bytes")
        _check_sizes(sizes, len(line))
        for key, size in zip(_IMAGES, sizes):
            if size:
                packet[key] = await reader.readexactly(size)
    return packet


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
            for part in packet_parts(packet):
                await self._write(memoryview(part))
            self.on_sent(packet["type"])
