"""室内陈设只使用合成色块和虚构户型。"""
import io
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from homeplane import home_furniture
from homeplane.embodied import furniture

CAM = 'cam_123456789a'
CONFIG = dict(id=CAM, device=dict(did='synthetic'))
BOX = dict(x=.12, y=.15, w=.34, h=.38)
SOFA = {'class': 'sofa', 'box': BOX, 'confidence': .82, 'partial': False}


def picture():
    data = io.BytesIO()
    Image.new('RGB', (120, 90), '#aa8844').save(data, 'JPEG')
    return data.getvalue()


def test_estimates_exclude_people_clipping_and_one_frame_noise():
    other = dict(SOFA, box=dict(BOX, x=.61))
    person = dict(SOFA, **{'class': 'person'})
    frames = [furniture.observations(picture(), objects) for objects in (
        [SOFA, other, person], [SOFA, other], [dict(SOFA, partial=True), dict(other, confidence=.13)])]
    assert [len(frame) for frame in frames] == [1, 2, 0]
    result, = furniture.consensus(frames)
    assert result['kind'] == 'sofa' and result['matches'] == 2 and result['u'] == .78
    assert result['color'].startswith('#') and set(result) == {'kind', 'matches', 'u', 'v', 'span', 'color'}


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['closed', 'disabled', 'stale', 'restarted', 'closed_after', 'shutter_during_preview', 'shutter_during_inference', 'ok'])
async def test_read_only_survey_stays_bound_to_open_capture(monkeypatch, fault):
    monkeypatch.setattr(furniture, 'camera', lambda key: CONFIG)
    worker = SimpleNamespace(analyze=AsyncMock(return_value={'objects': [SOFA]}), close=AsyncMock())
    counter = 0

    async def status():
        nonlocal counter
        counter += 1
        closed = (fault == 'closed' or fault == 'shutter_during_preview' and counter >= 3
                  or fault == 'shutter_during_inference' and counter >= 4)
        session = dict(camera=CAM, preview_fresh=True, state='shutter_closed' if closed else 'live',
                       frame_counter_id='changed' if fault=='restarted' and counter==3 else 'initial',
                       frames=counter, preview_at=time.time(), recognition='running', source_context=furniture.camera_source_context(CONFIG),
                       recognition_at=time.time() - (3 if fault=='stale' else 0))
        return dict(owned=True, capture_enabled=True, camera_sessions=[session])

    async def power(key):
        assert key == CAM
        return dict(enabled=fault!='disabled' and not (fault=='closed_after' and counter>1))

    async def preview(key, *, frame):
        assert key == CAM and frame is True
        return picture()

    service = SimpleNamespace(coverage_source=lambda: 1, coverage_status=status, camera_power=power, preview=preview)
    if fault=='ok':
        reply = await furniture.scan(service, CAM, factory=lambda: worker)
        assert reply['samples']==3 and reply['objects'][0]['matches']==3
    else:
        with pytest.raises(ValueError):
            await furniture.scan(service, CAM, factory=lambda: worker)
    if fault in {'closed', 'disabled', 'stale'}:
        worker.analyze.assert_not_awaited()
    else:
        worker.close.assert_awaited_once()
    if fault in {'shutter_during_preview', 'restarted'}:
        worker.analyze.assert_not_awaited()
    if fault == 'shutter_during_inference':
        worker.analyze.assert_awaited_once()


def test_draft_does_not_write_and_cannot_cross_floor(tmp_path, monkeypatch):
    app = FastAPI()
    layout = SimpleNamespace(rooms=[SimpleNamespace(id='a', model_dump_json=lambda: 'a')], source={})
    scope = ['source1']
    path = tmp_path / 'furniture.json'
    scan = AsyncMock(return_value={'samples': 3, 'objects': []})
    monkeypatch.setattr(home_furniture, 'scan', scan)
    view = dict(layout_scope=scope[0], devices=[dict(kind='camera', id=CAM, room_id='a')])
    owner = SimpleNamespace(overview=AsyncMock(return_value=view))
    app.include_router(home_furniture.create_router(owner, object(), SimpleNamespace(current=lambda: layout),
                                                    lambda: scope[0], path))
    with TestClient(app) as client:
        url = '/layout/furniture'
        profile = client.get(url).json()
        body = dict(key=profile['key'], revision=0, room='a')
        assert client.post(url+'/scan', json=dict(body,camera=CAM)).status_code==200
        assert not path.exists()
        assert client.post(url+'/scan', json=dict(body,camera='cam_1111111111')).status_code==409
        scan.assert_awaited_once()
        item = dict(kind='chair', color='#aaff00', x=.5, z=.32, width=.2, depth=.2, turn=0)
        assert client.post(url, json=dict(body,items=[dict(item, image='private')])).status_code==422
        assert client.post(url, json=dict(body,items=[item])).status_code==200
        assert not path.stat().st_mode & 0o077
        assert client.get(url).json()['rooms']=={'a':[item]}
        assert client.post(url, json=dict(body,items=[])).status_code==409
        scope[0] = 'source2'
        assert client.get(url).json()['rooms']=={}
        assert client.post(url, json=dict(body,revision=1,items=[])).status_code==409
        scope[0] = 'source1'
        assert client.post(url, json=dict(body,revision=1,items=[])).status_code==200
        assert not client.get(url).json()['rooms']
