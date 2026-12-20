"""Production sampler bounds work and retains the camera's arrival evidence."""
import asyncio
import base64
import threading
import time

import cv2
import numpy as np

from homeplane.embodied.capture_health import CaptureHealth
from homeplane.embodied.frame_sampling import CAPTURE_IDLE_TIMEOUT, LatestFrameEncoder, encode_frame


def test_sdk_stall_restarts_a_warm_session_without_shortening_the_cold_start():
    now = [100.]
    health = CaptureHealth(clock=lambda: now[0])
    now[0] += CAPTURE_IDLE_TIMEOUT - 1
    assert health.failure() is None
    now[0] += 1
    assert health.failure() == 'sdk_video_stalled'
    for stage in ('sdk_video', 'decoded_video', 'published_video'):
        health.note(stage)
    now[0] += 5
    health.note('sdk_audio', packet_bytes=10_000_000)
    assert health.failure() == 'sdk_video_stalled'
    now[0] += 3
    health.note('sdk_video', packet_bytes=4_000_000)
    health.note('sdk_video', packet_bytes=500_000)
    assert health.failure() == 'video_decode_stalled'
    health.note('decoded_video')
    assert health.failure() == 'video_publish_stalled'
    health.note('published_video')
    assert health.failure() is None
    snapshot = health.snapshot()
    assert snapshot['stages']['sdk_audio'] == dict(count=1, last_mono=180.)
    assert snapshot['largest_sdk_video_packet_bytes'] == 4_000_000


def test_burst_replaces_pending_frame_without_blocking_control_loop():
    async def run():
        entered, release = threading.Event(), threading.Event()
        encoded, output = [], []
        def encode(packet, **kwargs):
            encoded.append(packet[0])
            if len(encoded) == 1:
                entered.set()
                release.wait(1)
            return {"received_at": packet[1]}
        sampler = LatestFrameEncoder(output.append, encode=encode)
        task = asyncio.create_task(sampler.run())
        sampler.offer(0, time.time(), time.time()*1000)
        try:
            for _ in range(100):
                if entered.is_set():break
                await asyncio.sleep(.002)
            assert entered.is_set()
            for n in range(1, 101):sampler.offer(n, time.time(), time.time()*1000)
            assert sampler.latest[0] == 100 and sampler.replaced == 99
            release.set()
            await asyncio.sleep(.25)
            assert encoded == [0, 100]
            assert len(output) == 2
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert sampler.latest is None
    asyncio.run(run())


def test_stale_and_future_inputs_never_encode():
    async def run():
        encoded = []
        sampler = LatestFrameEncoder(lambda _:None, encode=lambda packet, **_:encoded.append(packet))
        task = asyncio.create_task(sampler.run())
        try:
            for stamp in (time.time()-2, time.time()+2):
                sampler.offer(None, stamp, stamp*1000)
                await asyncio.sleep(.02)
            assert not encoded
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_cancellation_discards_inflight_encoding_result():
    async def run():
        entered, release = threading.Event(), threading.Event()
        output = []
        def encode(*args, **kwargs):
            entered.set()
            release.wait(1)
            return {"jpeg":"discarded"}
        sampler = LatestFrameEncoder(output.append, encode=encode)
        task = asyncio.create_task(sampler.run())
        sampler.offer(None, time.time(), time.time()*1000)
        try:
            for _ in range(100):
                if entered.is_set():break
                await asyncio.sleep(.002)
            assert entered.is_set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:release.set()
        await asyncio.sleep(.02)
        assert output == [] and sampler.latest is None
    asyncio.run(run())


def test_encoder_preserves_native_face_size_and_original_arrival():
    frame = np.full((2160,3840,3), 96, dtype=np.uint8)
    received = time.time()-.1
    result = encode_frame((frame, received, received*1000+8), face=True, quality=3)
    def shape(key):return cv2.imdecode(np.frombuffer(base64.b64decode(result[key]),np.uint8),1).shape[:2]
    assert shape('jpeg') == (1080,1920)
    assert shape('face_jpeg') == (2160,3840)
    assert shape('preview') == (270,480)
    assert result['received_at'] == result['preview_at'] == received
    assert result['host_decode_ms'] == 8
    assert 'face_jpeg' not in encode_frame((frame, received, received*1000),face=False,quality=3)


def test_explicit_disconnect_allows_first_sdk_retry_but_only_published_video_resets_deadline():
    now = [0.]
    health = CaptureHealth(clock=lambda: now[0])
    health.note("published_video")
    now[0] = 4.9
    health.note("sdk_disconnected")
    now[0] += 6
    health.note("sdk_video")
    assert health.failure() is None
    now[0] += 1
    health.note("decoded_video")
    health.note("published_video")
    now[0] += 1
    health.note("sdk_disconnected")
    now[0] += 9.9
    health.note("sdk_disconnected")
    assert health.failure() is None
    now[0] += .2
    assert health.failure() == "sdk_video_stalled"
    assert health.snapshot()["stages"]["sdk_disconnected"]["count"] == 3


def test_disconnect_does_not_reset_cold_start_or_extend_a_late_silent_stall():
    now = [0.]
    health = CaptureHealth(clock=lambda: now[0])
    now[0] = CAPTURE_IDLE_TIMEOUT
    health.note("sdk_disconnected")
    assert health.failure() == "sdk_video_stalled"
    health.note("published_video")
    now[0] += 14
    health.note("sdk_disconnected")
    now[0] += 1
    assert health.failure() == "sdk_video_stalled"
