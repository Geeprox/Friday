"""独立记录摄像头采集链路进度，供超时恢复和实机验收使用。"""

from collections import deque
from threading import Lock
import time

from .frame_sampling import CAPTURE_IDLE_TIMEOUT


class CaptureHealth:
    # 冷启动保留 SDK 重试时间。已在工作的会话若停止产出，应尽早重新连接。
    STREAM_GAP = 5
    DECODE_GAP = 8
    # SDK 明确断线后约 6 秒首次重连，另留 4 秒给握手、解码和发布。
    RECONNECT_GRACE = 10

    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.lock = Lock()
        self.stages = {}
        self.disconnected_at = None
        self.raw_video = deque(maxlen=80)
        self.largest_video_packet_bytes = 0

    def note(self, stage, *, packet_bytes=0):
        now = self.clock()
        with self.lock:
            count, _ = self.stages.get(stage, (0, now))
            self.stages[stage] = count + 1, now
            if stage == 'sdk_disconnected' and 'published_video' in self.stages:
                if self.disconnected_at is None:
                    self.disconnected_at = now
            elif stage == 'published_video':
                self.disconnected_at = None
            elif stage == 'sdk_video':
                self.raw_video.append(now)
                self.largest_video_packet_bytes = max(self.largest_video_packet_bytes, packet_bytes)
        return count == 0

    def raw_fps(self):
        with self.lock:
            if len(self.raw_video) < 2 or self.raw_video[0] == self.raw_video[-1]:
                return 0
            return round((len(self.raw_video) - 1) / (self.raw_video[-1] - self.raw_video[0]), 1)

    def snapshot(self):
        with self.lock:
            observed_at = self.clock()
            stages = self.stages.copy()
            largest_video_packet_bytes = self.largest_video_packet_bytes
        return dict(type='capture_progress', observed_mono=observed_at,
                    largest_sdk_video_packet_bytes=largest_video_packet_bytes, stages={
                        stage: dict(count=count, last_mono=last) for stage, (count, last) in stages.items()
                    })

    def failure(self):
        with self.lock:
            now = self.clock()
            native = self.stages.get('sdk_video')
            decoded = self.stages.get('decoded_video')
            published = self.stages.get('published_video')
            disconnected = self.disconnected_at
        if published is None and now - self.started < CAPTURE_IDLE_TIMEOUT:
            return None
        age = now - published[1] if published is not None else float('inf')
        # 重复回调和只收到原始包都不延长期限。消费者的帧过期判定独立生效。
        if (disconnected is not None and now - disconnected < self.RECONNECT_GRACE
                and age < self.STREAM_GAP + self.RECONNECT_GRACE):
            return None
        if age >= self.STREAM_GAP and (native is None or now - native[1] >= self.STREAM_GAP):
            return 'sdk_video_stalled'
        if age < self.DECODE_GAP:
            return None
        if decoded is None or now - decoded[1] >= self.DECODE_GAP:
            return 'video_decode_stalled'
        return 'video_publish_stalled'
