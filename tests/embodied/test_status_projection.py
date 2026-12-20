"""用合成时钟和四路内存状态验证看护、预览和实时帧，不启动工作进程。"""

import asyncio
import json
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from homeplane.embodied import service
from homeplane.embodied.frame_history import FrameHistory
from tests.embodied.test_camera_audio import actual, CAMERA


WORKER = "homeplane/embodied/worker.py"


def fixture(tmp_path):
    cameras = [CAMERA] + [dict(id=f'cam_{i:010d}') for i in (2, 3, 4)]
    homes = {c['id']: SimpleNamespace(public=Mock(return_value=dict(
        voice='ready', last_transcript='private', diagnostics={'events': [{}] * 64}))) for c in cameras}
    scope = dict(SELECTED=CAMERA, PRIVATE=tmp_path, last_frame=10, camera_planner=None,
        state=dict(status='live', frame='private', processed_frames=12, received_at=100.,
                   room={'registration': {'status': 'locked'}}, scene_visible=True, people=[], hands=[]),
        home=homes[CAMERA['id']], secondary_homes=dict(list(homes.items())[1:]),
        recorder=SimpleNamespace(public=Mock(return_value={})),
        games=SimpleNamespace(viewer_state=Mock(return_value=dict(mode='off', source_recovery={'required': False}))),
        safety=SimpleNamespace(recording_status=Mock(return_value={}),
                               activity=SimpleNamespace(regions=lambda _: {'bed': 'visible'})),
        time=SimpleNamespace(time=lambda: 100.1, monotonic=lambda: 10.1),
        fleet=SimpleNamespace(public=lambda _: {}), party_camera=SimpleNamespace(status=lambda **_: {}),
        configuration=lambda: {'cameras': cameras},
        previews=SimpleNamespace(status=lambda cid: dict(camera=cid, state='live', recognition='running',
            recognition_at=100., frames=12, source_context=cid, view_state='usable', people=5, timing='private')),
        wall=SimpleNamespace(history={c["id"]: FrameHistory() for c in cameras},
                             frame=lambda _: (b'private', 100.), capture_gaps={
            CAMERA['id']: [dict(started_at=99., ended_at=100.)]}))
    return scope, actual(WORKER, 'view', scope), homes


def test_reading_coverage_never_builds_diagnostics_or_game_state(tmp_path):
    scope, view, homes = fixture(tmp_path)
    assert view(scope='health')['status'] == 'live'
    assert view(scope='primary')['recognition'] == 'running'
    assert all('frame_history' not in row for row in view(scope='coverage')['camera_sessions'])
    report = view(scope='coverage', history=True)
    assert 'private' not in json.dumps(report)
    assert all(h.public.call_count == 0 for h in homes.values())
    scope['games'].viewer_state.assert_not_called()
    scope['recorder'].public.assert_not_called()
    assert len(report['camera_sessions']) == 4
    full = view()
    assert all(h.public.call_count == 1 for h in homes.values())
    assert [r['camera'] for r in full['voice_sessions']] == list(homes)
    assert all(r['last_transcript'] == 'private' for r in full['voice_sessions'])
    for row, source in zip(report['camera_sessions'], full['camera_sessions'], strict=True):
        assert "frame_history" not in source
        assert row["frame_history"] == dict(at=100.1, preview=[], recognition=[])
        assert {k: v for k, v in row.items() if k != "frame_history"}.items() <= source.items()
        assert row['care_regions'] == {'bed': 'visible'}
        assert row['recognition_at'] == row['preview_at'] == 100.
    assert report['camera_sessions'][0]['capture_gaps'] == [dict(started_at=99., ended_at=100.)]


@pytest.mark.parametrize('received,processed', [(100.5, 10), (98.5999, 10), (100., 8), (None, 10)])
def test_future_missing_or_expired_photos_cannot_be_reported_live(tmp_path, received, processed):
    scope, view, _ = fixture(tmp_path)
    scope['last_frame'] = processed
    scope['state']['received_at'] = received
    assert all(view(scope=kind)['status'] == 'unavailable' for kind in ('health', 'primary', 'coverage', 'full'))
    assert view(scope='coverage')['camera_sessions'][0]['recognition'] == 'waiting'
    assert scope['state']['status'] == 'live'


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [False, True])
async def test_coverage_rejects_an_owner_change_during_read(tmp_path, monkeypatch, history):
    owner = service.EmbodiedService()
    owner.process = SimpleNamespace(returncode=None)
    monkeypatch.setattr(service, 'PRIVATE', tmp_path)
    monkeypatch.setattr(service, 'configuration', lambda: dict(cameras=[CAMERA]))
    monkeypatch.setattr(owner, 'configured', lambda: True)
    async def read(path):
        assert path == ('/api/coverage/sample' if history else '/api/coverage')
        owner.capture_enabled = False
        return dict(status='live', camera_sessions=[{'camera': CAMERA['id']}])
    owner.request = read
    try:
        report = await (owner.coverage_sample() if history else owner.coverage_status())
        assert report == dict(owned=False, state='unavailable', capture_enabled=False, camera_sessions=[])
    finally:
        await owner.client.aclose()


@pytest.mark.asyncio
async def test_live_payload_keeps_frame_boundaries_and_per_viewer_preview(tmp_path):
    scope, view, _ = fixture(tmp_path)
    scope.update(struct=struct, asyncio=asyncio, changed=asyncio.Condition(), json=json,
                 last_jpeg=b'full', last_preview=b'small', last_preview_at=100.)
    packet = actual(WORKER, 'live_packet', scope)
    for cursor, expected in [(None,b'full'), (0.,b'small'), (100.,b''), (0.,b'small')]:
        count, sent, data = await packet(-1, cursor)
        size, length = struct.unpack('>II', data[:8])
        meta = json.loads(data[8:8+size])
        assert count == meta['processed_frames'] == 12 and 'frame' not in meta
        assert length == len(expected) and data[8+size:] == expected
        assert sent == (None if cursor is None else 100.)
    scope['state']['received_at'] = 80.
    for cursor in (None, 0.):
        _, _, data = await packet(-1, cursor)
        assert struct.unpack('>II', data[:8])[1] == 0


@pytest.mark.asyncio
async def test_closed_shutter_stays_closed_during_probe_and_exposes_failure(monkeypatch):
    from homeplane.embodied import previews

    pool = previews.PreviewPool()
    item = dict(state='shutter_closed', frames=0, control_epoch=1, process=None)
    entered, done = asyncio.Event(), asyncio.Event()

    async def probe(selected):
        entered.set()
        await done.wait()
        return False

    monkeypatch.setattr(previews, 'camera_is_open', probe)
    task = asyncio.create_task(pool._run(CAMERA, item))
    await asyncio.wait_for(entered.wait(), 1)
    assert item['state'] == 'shutter_closed' and item['source_active'] is False
    done.set()
    await task
    assert item['state'] == 'shutter_closed'

    async def offline(selected):
        raise OSError('synthetic')

    monkeypatch.setattr(previews, 'camera_is_open', offline)
    await pool._run(CAMERA, item)
    assert item['state'] == 'unavailable' and item['error_stage'] == 'shutter_readback'


@pytest.mark.asyncio
async def test_coverage_source_follows_worker_mapping_and_privacy(monkeypatch):
    owner = service.EmbodiedService()
    camera = dict(id='cam_0000000001', device=dict(did='one'))
    config = dict(cameras=[camera], viewer_port=1234)
    monkeypatch.setattr(service, 'configuration', lambda: config)
    monkeypatch.setattr(owner, 'configured', lambda: True)
    try:
        first = owner.coverage_source()
        assert first and first == owner.coverage_source()
        owner.process = SimpleNamespace(returncode=None)
        second = owner.coverage_source()
        assert second and second != first
        camera['device']['did'] = 'two'
        assert owner.coverage_source() != second
        owner.capture_enabled = False
        assert owner.coverage_source() is None
        owner.capture_enabled, owner.recovery_pending = True, True
        assert owner.coverage_source() is None
        owner.recovery_pending = False
        camera.clear()
        assert owner.coverage_source() is None
    finally:
        await owner.client.aclose()
