"""从已经在识别的本机镜头提取多帧一致的陈设。没有启动、移动或开关镜头的入口。"""

import asyncio
import hashlib
import io
import statistics
import time

from .camera_provenance import camera_source_context
from .paths import MODELS, PROJECT, PYTHON, camera
from .scene_process import SceneProcess


def overlap(a, b):
    dx = min(a['x'] + a['w'], b['x'] + b['w']) - max(a['x'], b['x'])
    dy = min(a['y'] + a['h'], b['y'] + b['h']) - max(a['y'], b['y'])
    area = max(0, dx) * max(0, dy)
    return area / (a['w'] * a['h'] + b['w'] * b['h'] - area)


def observations(jpeg, objects):
    # 人体既不作为物件，也不参与配色。只提取中心区域的量化中位色。
    from PIL import Image, ImageStat

    people = [obj['box'] for obj in objects if obj['class'] == 'person']
    result = []
    with Image.open(io.BytesIO(jpeg), formats=['JPEG']) as photo:
        if photo.width * photo.height > 4096 * 4096:
            raise ValueError('frame_size')
        photo.thumbnail((240, 240))
        for obj in sorted(objects, key=lambda o: -o['confidence']):
            b = obj['box']
            if (obj['class'] not in {'chair', 'sofa', 'table', 'soft_furniture'}
                    or obj['partial'] or obj['confidence'] < .42 or min(b['w'], b['h']) < .05
                    or any(overlap(b, other['box']) > .58 for other in result)):
                continue
            if any(overlap(b, p) > 0 for p in people):
                continue
            left, top = b['x'] + .24*b['w'], b['y'] + .28*b['h']
            sample = photo.crop((left*photo.width, top*photo.height,
                                 (left+.52*b['w'])*photo.width, (top+.44*b['h'])*photo.height))
            color = ImageStat.Stat(sample.convert('RGB')).median
            result.append(dict(kind=obj['class'], box=b, color=color))
    return result[:20]


def consensus(frames):
    tracks = []
    for index, frame in enumerate(frames):
        for obj in frame:
            candidates = [track for track in tracks if track[-1][0] != index and track[0][1]['kind'] == obj['kind']]
            def score(track):
                return overlap(track[0][1]['box'], obj['box'])
            best = max(candidates, key=score, default=None)
            if best is not None and score(best) >= .55:
                best.append((index, obj))
            else:
                tracks.append([(index, obj)])
    found = []
    for track in tracks:
        if len(track) < 2:
            continue
        boxes = [o['box'] for _, o in track]
        x, y, w, h = (statistics.median(b[k] for b in boxes) for k in ('x', 'y', 'w', 'h'))
        rgb = [int(statistics.median(o['color'][i] for _, o in track)) for i in range(3)]
        # 图像横向中心与底沿用于初排，透视下的距离、朝向、宽度仍需核对。
        found.append(dict(kind=track[0][1]['kind'], u=round(x+w/2, 3), v=round(y+h, 3),
                          span=round(w, 3), matches=len(track),
                          color='#'+''.join(f'{min(15, c//16)*17:02x}' for c in rgb)))
    return found[:16]


def detector():
    model = MODELS / 'yolov8n.onnx'
    if not model.is_file() or not PYTHON.is_file():
        raise ValueError('scene_model_unavailable')
    return SceneProcess(model, frame_timeout=2, cwd=PROJECT,
                        command=(str(PYTHON), '-B', '-m', 'homeplane.embodied.scene_worker', str(model)))


async def scan(service, camera_id, *, factory=detector):
    origin = service.coverage_source()
    source = camera_source_context(camera(camera_id))
    if not origin or not source:
        raise ValueError('source_inactive')

    def current():
        return origin == service.coverage_source()

    async def session():
        report = await service.coverage_status()
        rows = [s for s in report.get('camera_sessions', ()) if s.get('camera') == camera_id]
        if not current() or not report.get('owned') or not report.get('capture_enabled') or len(rows) != 1:
            raise ValueError('source_inactive')
        row = rows[0]
        if (row.get('source_context') != source or not row.get('frame_counter_id')
                or row.get('state') != 'live' or row.get('recognition') != 'running'
                or not row.get('preview_fresh') or not 0 <= time.time() - (row.get('recognition_at') or 0) <= 2):
            raise ValueError('source_inactive')
        return row

    async def check_power():
        if (await service.camera_power(camera_id)).get('enabled') is not True:
            raise ValueError('source_inactive')

    first = await session()
    await check_power()
    token = first['frame_counter_id']
    context = dict(generation=0, motion_generation=0, wall_epoch=0, camera_source_context=source,
                   capture_session=hashlib.sha256(token.encode()).hexdigest()[:32])
    last, frames, stamps = -1, [], set()

    async def same_capture():
        row = await session()
        if row['frame_counter_id'] != token or row['frames'] < last:
            raise ValueError('source_changed')
        return row

    worker = factory()
    try:
        for _ in range(8):
            row = await same_capture()
            if row['frames'] > last and row.get('preview_at') not in stamps:
                stamps.add(row.get('preview_at'))
                last = row['frames']
                jpeg = await service.preview(camera_id, frame=True)
                # 取帧和推理均可让出事件循环。遮蔽、断流或会话换代时不再处理上一帧。
                await same_capture()
                result = await worker.analyze(jpeg, context=context, current=current)
                await same_capture()
                if result is None:
                    raise ValueError('scene_model_unavailable')
                frames.append(await asyncio.to_thread(observations, jpeg, result['objects']))
                del jpeg
                if len(frames) == 3:
                    break
            await asyncio.sleep(.32)
        if len(frames) < 2:
            raise ValueError('source_changed')
        await same_capture()
        await check_power()
        await same_capture()
        return {'samples': len(frames), 'objects': consensus(frames)}
    finally:
        await worker.close()
