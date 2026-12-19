"""用四条私有管道和合成帧测量事件循环与编解码开销，不启用摄像头或模型。"""

import asyncio
import base64
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time

from pydantic_core import to_json

if not __debug__:
    raise RuntimeError("合成基准需要开启断言")
sys.path.append(str(Path(__file__).resolve().parents[1]))

from homeplane.embodied.camera_audio import AudioIngress, PCMFramer
from homeplane.embodied.camera_provenance import bind_capture_packet
from homeplane.embodied.camera_wall import CameraWall
from homeplane.embodied.capture_output import decode_packet
from homeplane.embodied.vision_pipe import request_vision
from tests.embodied.test_room_process import fake
from tests.embodied.test_scene_source_lifecycle import child, CONTEXT


class SyntheticVision:
    """保留原生请求的序列化和写入逻辑，用内存返回固定结果。"""

    def __init__(self):
        self.stdin = self.stdout = self

    def write(self, data):
        assert data.endswith(b'\n') and len(data) > 1000

    async def drain(self):
        await asyncio.sleep(0)

    async def readline(self):
        return b'{"boxes":[],"poses":[]}\n'


def metrics(values):
    return dict(median_ms=round(statistics.median(values)*1000, 3),
                p95_ms=round(sorted(values)[math.ceil(.95*len(values))-1]*1000, 3))


async def measure(size):
    cameras = [dict(id=f'cam_{i:010d}', name='demo', device=dict(did=str(i)), room='demo') for i in range(4)]
    wall = CameraWall(cameras)
    session = 'a' * 32
    rooms = [fake(Path.cwd()) for _ in cameras]
    gates = [AudioIngress(c, session) for c in cameras]
    framers = [PCMFramer(c, session) for c in cameras]
    scene = child()
    raw = b'\xff\xd8' + os.urandom(size-4) + b'\xff\xd9'
    jpeg = base64.b64encode(raw).decode()
    preview = base64.b64encode(raw[:12000]+b'\xff\xd9').decode()
    async def lane(i, n, at):
        camera, gate, room = cameras[i], gates[i], rooms[i]
        row = dict(type='frame', jpeg=jpeg, received_at=at, preview=preview, preview_at=at,
                   width=1920, height=1080, capture_session=session)
        packet = decode_packet(to_json(bind_capture_packet(row, camera)))
        assert gate.observe_frame(packet, wall=time.time(), mono=time.monotonic())
        wall.offer(camera['id'], 0, packet)
        assert wall.still(camera['id'])[0] == raw
        audio, = framers[i].push(bytes(6400), received=at, decoded=at, wall=time.time(), mono=time.monotonic())
        admission = gate.accept(audio, wall=time.time(), mono=time.monotonic())
        assert admission.packet is not None and (n == 0 or not admission.reset)
        options = dict(jpeg=packet['jpeg'], face_jpeg=None, attention_enabled=True,
                       animals_enabled=True, hand_interval_ms=100)
        if i == 0:
            options['person_rois'] = [dict(x=.11,y=.25,w=.32,h=.45)]
        await request_vision(SyntheticVision(), options)
        picture = packet.media('jpeg') if hasattr(packet, 'media') else base64.b64decode(packet['jpeg'])
        assert picture == raw
        if i == 0 and n % 4 == 0:
            assert await scene.analyze(picture, context=CONTEXT)
        now = time.monotonic()
        assert await room.register(picture, [], now), room.status()
        assert await room.update(picture, [], [], now, 1920, 1080, [])

    async def batch(n):
        at = time.time()
        await asyncio.gather(*(lane(i, n, at) for i in range(4)))

    gaps, durations = [], []
    async def probe():
        while True:
            stamp = time.monotonic()
            await asyncio.sleep(.005)
            gaps.append(time.monotonic() - stamp - .005)

    monitor = None
    try:
        for n in range(4):
            await batch(n)
        monitor = asyncio.create_task(probe())
        await asyncio.sleep(0)
        cpu = time.process_time()
        for n in range(4, 44):
            began = time.monotonic()
            await batch(n)
            durations.append(time.monotonic() - began)
            await asyncio.sleep(max(0, .2-durations[-1]))
        cpu = time.process_time() - cpu
        return dict(bytes_per_frame=size, four_way_batches=len(durations), batch=metrics(durations),
                    loop_max_ms=round(max(gaps)*1000, 3), parent_cpu_ms_per_batch=round(1000*cpu/len(durations), 3),
                    audio_gaps_after_warmup=sum(g.gaps-1 for g in gates))
    finally:
        if monitor:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        assert all(await asyncio.gather(scene.close(), *(s.close() for s in rooms)))


if __name__ == '__main__':
    for size in (130000, 600000):
        print(json.dumps(asyncio.run(measure(size))), flush=True)
