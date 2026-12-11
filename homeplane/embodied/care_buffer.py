"""同一相机会话的原码流滚动录像，写盘与解码队列分开。"""

import fcntl
import io
import json
import logging
import os
import sqlite3
import struct
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from queue import Empty, Full, Queue
from statistics import median
from threading import Event, Lock, Thread
from uuid import uuid4

from homeplane.archive_worker import signature

from .video_relay import units

LOGGER = logging.getLogger(__name__)
RETAIN_SECONDS = 120
CHUNK_MS = 6000
VIDEO_GAP_MS = 1500
AUDIO_DELAY_MS = 300
MAX_CHUNK_BYTES = 24 * 1024 * 1024
MAX_QUEUE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_PACKET_BYTES = 2 * 1024 * 1024
CODECS = {4: "h264", 5: "hevc", 1026: "pcm_mulaw", 1027: "pcm_alaw", 1032: "opus"}
VIDEO_HEADERS = {"h264": {7, 8}, "hevc": {32, 33, 34}}
VIDEO_KEYS = {"h264": {5}, "hevc": {16, 17, 18, 19, 20, 21}}
TIME_BASE = Fraction(1, 1000)
JOURNAL_RECORD = struct.Struct("<HqqI")
JOURNAL_CODECS = {codec: number for number, codec in CODECS.items()}
MAX_JOURNAL_BYTES = 2 * MAX_CHUNK_BYTES


def buffer_path(database):
    return Path(database).parent / "care-live"


def recording_enabled(database):
    from .care_activity import activity_enabled

    if activity_enabled(Path(database).parent / "care-review.json"):
        return True
    try:
        with ExitStack() as stack:
            db = sqlite3.connect(Path(database).as_uri() + "?mode=ro", uri=True, timeout=0.15)
            stack.callback(db.close)
            return db.execute("SELECT 1 FROM care_destination WHERE key=1").fetchone() is not None
    except (ValueError, OSError, sqlite3.Error):
        return False


@dataclass(frozen=True, slots=True)
class EncodedPacket:
    codec: str
    pts: int
    received_ms: int
    data: bytes

    @classmethod
    def from_sdk(cls, frame):
        codec = CODECS.get(frame.codec_id)
        if codec is None or frame.channel != 0 or frame.recv_unix_ms <= 0:
            return None
        # 单个视频关键帧可占用现有队列容量，丢掉它会让整段录像及其音轨无法开始。
        packet_limit = MAX_QUEUE_BYTES if codec in VIDEO_HEADERS else MAX_AUDIO_PACKET_BYTES
        if 0 < len(frame.data) <= packet_limit:
            return cls(codec, frame.timestamp, frame.recv_unix_ms, frame.data)


class PacketJournal:
    """为正在写的窗口保留码流，发布后移除，由文件锁区分仍在写和异常退出。"""

    def __init__(self, directory, stem, identity, first):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f".{stem}.journal"
        opening = self.path.with_suffix(".opening")
        self.file = opening.open("xb", buffering=0)
        self.size = 0
        self.full = False
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX)
            self.write(json.dumps(identity, separators=(",", ":")).encode() + b"\n")
            self.append(first)
            opening.replace(self.path)
        except BaseException:
            self.file.close()
            opening.unlink(missing_ok=True)
            raise

    def write(self, content):
        if self.file.write(content) != len(content):
            raise OSError("care_live_journal_short_write")
        self.size += len(content)

    def append(self, packet):
        if self.full:
            return
        if self.size + JOURNAL_RECORD.size + len(packet.data) + JOURNAL_RECORD.size > MAX_JOURNAL_BYTES:
            self.full = True
            return
        self.write(JOURNAL_RECORD.pack(JOURNAL_CODECS[packet.codec], packet.pts, packet.received_ms,
                                       len(packet.data)) + packet.data)

    def mark_end(self, end_ms, end_pts):
        if not self.full:
            self.write(JOURNAL_RECORD.pack(0, end_pts, end_ms, 0))

    def close(self, *, published=False):
        try:
            if published:
                self.path.unlink(missing_ok=True)
        finally:
            self.file.close()


@dataclass(slots=True)
class VideoChunk:
    packets: list[EncodedPacket]
    size: int
    stem: str
    journal: PacketJournal | None = None

    @property
    def first(self):
        return self.packets[0]

    @property
    def observed_end_ms(self):
        # 单个完整视频帧也保留其接收时刻所占的一毫秒。
        return max(self.first.received_ms + 1, self.packets[-1].received_ms)


def read_packets(file):
    while len(header := file.read(JOURNAL_RECORD.size)) == JOURNAL_RECORD.size:
        number, pts, received_ms, size = JOURNAL_RECORD.unpack(header)
        if number == size == 0:
            yield pts, received_ms
            continue
        if number not in CODECS or not 0 < size <= MAX_CHUNK_BYTES or not 0 < received_ms < 253402300785000:
            break
        data = file.read(size)
        if len(data) != size:
            break
        yield EncodedPacket(CODECS[number], pts, received_ms, data)


def selected_audio(packets, first_pts, end_pts):
    eligible = {packet.pts: packet for packet in packets if first_pts <= packet.pts < end_pts}
    if not eligible:
        return []
    first_codec = eligible[min(eligible)].codec
    return [packet for _, packet in sorted(eligible.items()) if packet.codec == first_codec]


def recover_journal(path):
    from homeplane.care_live import CONTEXT, read_segment

    if path.is_symlink():
        return
    stem = path.stem.removeprefix(".")
    with path.open("rb") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if not os.path.samestat(os.fstat(file.fileno()), path.stat(follow_symlinks=False)):
            return
        identity = json.loads(file.readline(1024))
        if (not isinstance(identity, dict) or identity.get("camera") != path.parent.name
                or identity.get("session") != stem.split("_", 1)[0]
                or not CONTEXT.fullmatch(str(identity.get("context", "")))):
            raise ValueError("care_live_journal_binding_invalid")
        marker = path.with_name(f"{stem}.json")
        event = dict(camera=identity["camera"], camera_source_context=identity["context"],
                     capture_session=identity["session"])
        try:
            published = read_segment(marker, event)
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            published = None
        if not published:
            video, audio_packets = [], deque(maxlen=1500)
            boundary = None
            for packet in read_packets(file):
                if isinstance(packet, tuple):
                    boundary = packet
                elif packet.codec in VIDEO_HEADERS:
                    video.append(packet)
                else:
                    audio_packets.append(packet)
            if video:
                window = VideoChunk(video, sum(len(packet.data) for packet in video), stem)
                end_pts, end_ms = boundary or (max(packet.pts for packet in video) + 1, window.observed_end_ms)
                if end_ms > window.first.received_ms:
                    audio = selected_audio(audio_packets, window.first.pts, end_pts)
                    publish_chunk(path.parent, identity, window, end_ms, audio)
        path.unlink()


def recover_live(root):
    from homeplane.care_live import CHUNK_NAME, live_directories

    for directory in live_directories(root):
        for path in directory.glob(".*.journal"):
            if not CHUNK_NAME.fullmatch(path.stem.removeprefix(".")):
                continue
            try:
                recover_journal(path)
            except FileNotFoundError:
                continue
            except Exception as exc:
                # 保留原始记录供重试，同一摄像头的新录像和其他摄像头仍继续封存。
                LOGGER.debug("看护待封存录像恢复延后：%s", type(exc).__name__)


def video_timeline(packets, anchor):
    pts = [packet.pts - anchor for packet in packets]
    positive = [b - a for a, b in zip(pts, pts[1:]) if b > a]
    step = max(1, min(500, int(median(positive)))) if positive else 1
    if len(positive) == len(pts) - 1:
        dts = pts
    else:
        # 设备提供显示时间。遇到 B 帧时保持码流顺序，给容器生成单调解码时间。
        offset = min(value - index * step for index, value in enumerate(pts))
        dts = [offset + index * step for index in range(len(pts))]
    return [(decode, display, step, packet.data) for packet, decode, display in zip(packets, dts, pts)]


def audio_timeline(packets, anchor):
    records = []
    for i, packet in enumerate(packets):
        pts = packet.pts - anchor
        if packet.codec == "opus":
            next_time = packets[i + 1].pts if i + 1 < len(packets) else packet.pts + 20
            duration = max(1, min(next_time - packet.pts, 120))
        else:
            duration = max(1, len(packet.data) // 8)
        records.append((pts, pts, duration, packet.data))
    return records


def publish_chunk(directory, inherited, window, end_ms, audio):
    import av

    first = window.first
    audio_codec = audio[0].codec if audio else None
    if audio_codec == "opus":
        format_name, ext = "matroska", "mkv"
    elif audio_codec:
        format_name, ext = "mov", "mov"
    else:
        format_name, ext = "mp4", "mp4"
    directory.mkdir(parents=True, exist_ok=True)
    stem = window.stem
    media = directory / f"{stem}.{ext}"
    pending = directory / f".{stem}.pending"
    marker = directory / f"{stem}.json"
    marker_tmp = directory / f".{stem}.receipt"
    try:
        with ExitStack() as stack:
            video_source = stack.enter_context(av.open(io.BytesIO(first.data), format=first.codec))
            output = stack.enter_context(av.open(str(pending), "w", format=format_name))
            video = output.add_stream_from_template(video_source.streams.video[0])
            records = [(decode, display, duration, data, video)
                       for decode, display, duration, data in video_timeline(window.packets, first.pts)]
            if audio:
                if audio_codec == "opus":
                    channels = 2 if any(packet.data[0] & 4 for packet in audio) else 1
                    head = b"OpusHead" + struct.pack("<BBHIhB", 1, channels, 0, 48000, 0, 0)
                    sound = output.add_mux_stream("opus", rate=48000, sample_rate=48000,
                                                  channels=channels, extradata=head)
                else:
                    raw = "alaw" if audio_codec == "pcm_alaw" else "mulaw"
                    audio_source = stack.enter_context(av.open(io.BytesIO(audio[0].data), format=raw,
                        options={"sample_rate": "8000", "ch_layout": "mono"}))
                    sound = output.add_stream_from_template(audio_source.streams.audio[0])
                records.extend((decode, display, duration, data, sound)
                               for decode, display, duration, data in audio_timeline(audio, first.pts))
            for decode, display, duration, data, stream in sorted(records, key=lambda packet: packet[0]):
                packet = av.Packet(data)
                packet.stream = stream
                packet.time_base = TIME_BASE
                packet.dts, packet.pts, packet.duration = decode, display, duration
                output.mux(packet)
        with pending.open("rb") as file:
            os.fsync(file.fileno())
            info = os.fstat(file.fileno())
        meta = dict(inherited, start_ms=first.received_ms, end_ms=end_ms, video=first.codec, audio=audio_codec,
                    name=media.name, size=info.st_size, signature=signature(info))
        pending.replace(media)
        with marker_tmp.open("w", encoding="utf-8") as file:
            json.dump(meta, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        marker_tmp.replace(marker)
    finally:
        pending.unlink(missing_ok=True)
        marker_tmp.unlink(missing_ok=True)


class Segmenter:
    def __init__(self, directory, identity):
        self.directory, self.identity = directory, identity
        self.audio = deque(maxlen=1500)
        self.window = self.finished = self.previous = None
        self.headers = {}

    def accept(self, packet):
        if packet.codec in VIDEO_HEADERS:
            self._video(packet)
        else:
            if self.previous and packet.received_ms - self.previous.received_ms > VIDEO_GAP_MS:
                self.finish()
            self.audio.append(packet)
            if self.window and self.window.first.pts <= packet.pts:
                self.window.journal.append(packet)
            if self.finished:
                window, _, end_pts = self.finished
                if window.first.pts <= packet.pts < end_pts:
                    window.journal.append(packet)
        if self.finished and packet.received_ms >= self.finished[1] + AUDIO_DELAY_MS:
            self._publish_finished()

    def _video(self, packet):
        if self.previous is not None:
            host_delta = packet.received_ms - self.previous.received_ms
            device_delta = packet.pts - self.previous.pts
            if (packet.codec != self.previous.codec or not 0 <= host_delta <= VIDEO_GAP_MS
                    or not -500 <= device_delta <= VIDEO_GAP_MS):
                self.finish()
        kinds = set()
        for kind, data in units(packet.data, packet.codec):
            kinds.add(kind)
            if kind in VIDEO_HEADERS[packet.codec] and len(data) <= 65536:
                self.headers[kind] = data
        if not any(1 <= kind <= 5 if packet.codec == "h264" else kind <= 31 for kind in kinds):
            return
        self.previous = packet
        is_key = bool(kinds & VIDEO_KEYS[packet.codec])
        if self.window is not None:
            elapsed = packet.received_ms - self.window.first.received_ms
            if is_key and elapsed >= CHUNK_MS:
                self._publish_finished()
                self.window.journal.mark_end(packet.received_ms, packet.pts)
                self.finished = self.window, packet.received_ms, packet.pts
                self.window = None
            elif elapsed >= RETAIN_SECONDS * 1000 or self.window.size + len(packet.data) > MAX_CHUNK_BYTES:
                self.finish()
                return
        if self.window is None:
            required = VIDEO_HEADERS[packet.codec]
            if not is_key or not required.issubset(self.headers):
                return
            if not required.issubset(kinds):
                packet = replace(packet, data=b"".join(self.headers[k] for k in sorted(required)) + packet.data)
            stem = f"{self.identity['session']}_{packet.received_ms}_{uuid4().hex[:8]}"
            journal = PacketJournal(self.directory, stem, self.identity, packet)
            self.window = VideoChunk([packet], len(packet.data), stem, journal)
            for sound in self.audio:
                if sound.pts >= packet.pts:
                    journal.append(sound)
        else:
            self.window.journal.append(packet)
            self.window.packets.append(packet)
            self.window.size += len(packet.data)

    def _publish_finished(self):
        if self.finished is None:
            return
        window, end_ms, end_pts = self.finished
        self.finished = None
        published = False
        try:
            audio = selected_audio(self.audio, window.first.pts, end_pts)
            publish_chunk(self.directory, self.identity, window, end_ms, audio)
            published = True
        finally:
            window.journal.close(published=published)

    def abandon(self):
        if self.window:
            self.window.journal.close()
        if self.finished:
            self.finished[0].journal.close()

    def finish(self):
        self._publish_finished()
        if self.window is not None:
            end_pts = max(packet.pts for packet in self.window.packets) + 1
            self.finished = self.window, self.window.observed_end_ms, end_pts
            self.window = None
            self._publish_finished()
        self.previous = None
        self.headers.clear()
        self.audio.clear()


class CaptureBuffer:
    """SDK 回调提交字节引用。线程落后时截断该段，等下一个关键帧恢复。"""

    def __init__(self, database, camera, context, session):
        self.database = Path(database)
        self.enabled = recording_enabled(self.database)
        directory = buffer_path(database) / camera
        self.segmenter = Segmenter(directory, dict(camera=camera, context=context, session=session))
        self.queue = Queue(maxsize=256)
        self.stop = Event()
        self.lock = Lock()
        self.byte_count = self.epoch = 0
        self.thread = Thread(target=self._run, name="friday-care-ring", daemon=True)
        self.thread.start()

    def offer(self, frame):
        if not self.enabled or self.stop.is_set():
            return
        packet = EncodedPacket.from_sdk(frame)
        if packet is None:
            if frame.channel == 0 and CODECS.get(frame.codec_id) in VIDEO_HEADERS:
                self.discontinuity()
            return
        with self.lock:
            try:
                if self.byte_count + len(packet.data) > MAX_QUEUE_BYTES:
                    raise Full
                self.queue.put_nowait((self.epoch, packet))
            except Full:
                self.epoch += 1
            else:
                self.byte_count += len(packet.data)

    def discontinuity(self):
        with self.lock:
            self.epoch += 1

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1.5)

    def _run(self):
        generation = None
        last_packet = next_check = 0.0
        while not self.stop.is_set() or not self.queue.empty():
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 1.0
                self.enabled = recording_enabled(self.database)
            try:
                epoch, packet = self.queue.get(timeout=0.2)
            except Empty:
                if generation is not None and (not self.enabled or now - last_packet >= VIDEO_GAP_MS / 1000):
                    self._finish()
                    generation = None
                continue
            with self.lock:
                self.byte_count -= len(packet.data)
            if epoch != generation or not self.enabled:
                self._finish()
                generation = epoch if self.enabled else None
            if not self.enabled:
                continue
            last_packet = time.monotonic()
            try:
                self.segmenter.accept(packet)
            except Exception:
                # 本机写盘或编码库异常时，重启当前分段状态，保持采集与识别。
                self._reset_segmenter()
        self._finish()

    def _finish(self):
        try:
            self.segmenter.finish()
        except Exception:
            self._reset_segmenter()

    def _reset_segmenter(self):
        self.segmenter.abandon()
        self.segmenter = Segmenter(self.segmenter.directory, self.segmenter.identity)
