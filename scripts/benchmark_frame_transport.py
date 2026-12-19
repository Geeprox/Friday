"""比较合成相机帧在采集、识别进程间编解码的 CPU 开销，不访问设备。"""

import base64
import json
import os
import statistics
import time

from pydantic_core import from_json, to_json


def encode(value):
    return (json.dumps(value, allow_nan=False, separators=(',', ':')) + '\n').encode()


def exchange(packet, fast):
    data = to_json(packet, inf_nan_mode="constants") + b'\n' if fast else encode(packet)
    row = from_json(data, cache_strings="keys", allow_inf_nan=False) if fast else json.loads(data)
    request = dict(jpeg=row['jpeg'], face_jpeg=None, hand_interval_ms=100,
                   attention_enabled=True, animals_enabled=True)
    raw = to_json(request) + b'\n' if fast else encode(request)
    picture = base64.b64decode(row['jpeg'])
    return raw, picture, picture if fast else base64.b64decode(row['jpeg'])


def measure(size):
    jpeg = base64.b64encode(os.urandom(size)).decode()
    row = dict(type='frame', jpeg=jpeg, received_at=1234.1, width=1920, height=1080,
               preview=jpeg[:15000], sampling=dict(sent=5, replaced=3))
    if exchange(row, False) != exchange(row, True):
        raise ValueError('frame_mismatch')
    results = {'baseline': [], 'candidate': []}
    for index in range(80):
        for name in (results if index % 2 else reversed(results)):
            start = time.perf_counter_ns()
            exchange(row, name == 'candidate')
            results[name].append((time.perf_counter_ns() - start) / 1e6)
    return {name: dict(median_ms=round(statistics.median(times), 4), p95_ms=round(sorted(times)[75], 4))
            for name, times in results.items()}


if __name__ == '__main__':
    print(json.dumps({size: measure(size) for size in (130000, 600000)}, indent=2))
