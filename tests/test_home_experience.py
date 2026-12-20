"""Product behavior at the real action boundary, using synthetic upstream IO."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from homeplane.home_experience import HomeExperience,Preferences,create_router,room_name
from homeplane.recording_index import listing
from homeplane.recordings import Recordings
from homeplane.embodied.interaction import Configuration,Binding,InteractionEngine,save
from fastapi import FastAPI
from test_homeplane_device_controls import rig

class Embodied:
    def configured(self):return False
    def cameras(self):return []

class Runtime:
    mode_deadline=0
    async def set_mode(self,*a):return {}
    async def set_execution(self,*a,**kw):return {}
    async def hold_for_manual(self,*a,**kw):return {}
    def status(self):return {}


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled',[False,True])
async def test_preference_write_failure_never_resumes_execution(tmp_path,monkeypatch,enabled):
    calls=[]
    async def execution(value):calls.append(value)
    runtime=SimpleNamespace(set_execution=execution)
    owner=HomeExperience(None,SimpleNamespace(path=tmp_path/'settings.json'),None,None,runtime)
    original=owner.save
    def save(edit,*,commit=True):
        if commit:raise OSError('SIMULATED disk write failure')
        return original(edit,commit=False)
    monkeypatch.setattr(owner,'save',save)
    with pytest.raises(OSError,match='SIMULATED'):
        await owner.update_preferences(Preferences(expected_revision=0,automatic_running=enabled))
    assert calls==([] if enabled else [False])
    assert owner.preferences['revision']==0 and not owner.path.exists()

@pytest.mark.asyncio
async def test_product_controls_execute_once_without_second_approval(tmp_path):
    core,rows,calls,fault,path,authority=await rig(tmp_path)
    settings=SimpleNamespace(path=tmp_path/'settings.json',config=SimpleNamespace(nas_url=None,nas_path=None))
    app=FastAPI();app.include_router(create_router(core,asyncio.Lock(),settings,Embodied(),None,Runtime()))
    try:
        snapshot=await core.snapshot();target=next(e for e in snapshot.entities if e.kind=='light')
        payload=dict(target=target.id,operation='light.set',desired={'power':'on'},expected_state_version=target.state_version,event_id='synthetic-product-toggle')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test')as client:
            first=await client.post('/api/home/control',json=payload)
            second=await client.post('/api/home/control',json=payload)
            assert first.status_code==second.status_code==200
            assert first.json()['status']=='reported_match'
            assert first.json()['action_id']==second.json()['action_id']
            assert len(calls)==1
            bad=await client.post('/api/home/control',json={**payload,'target':'unregistered','event_id':'synthetic-bad-target'})
            assert bad.json()['status']=='rejected'and len(calls)==1
    finally:core.actions.close();await core.adapter.close();core.store.close()

@pytest.mark.asyncio
async def test_overview_reports_latched_values_and_normalized_rooms(tmp_path):
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    core,*_=await rig(tmp_path);settings=SimpleNamespace(path=tmp_path/'settings.json')
    router = create_router(core, asyncio.Lock(), settings, Embodied(), None, Runtime())
    owner = router.home_owner
    try:
        result=await owner.overview()
        assert result['devices']and result['control_count']>0
        assert all(isinstance(d['room'], str) for d in result['devices'])
        assert room_name('Imported area name')=='Imported area name'
        assert any(c['available']for d in result['devices']for c in d['controls'])
        result['preferences'] = {**result['preferences'], '_sa_example': True}
        expected = JSONResponse(jsonable_encoder(result))
        owner.overview = AsyncMock(return_value=result)
        app = FastAPI()
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            reply = await client.get('/api/home/overview')
        assert reply.content == expected.body and reply.headers['content-type'] == expected.media_type
    finally:core.actions.close();await core.adapter.close();core.store.close()


@pytest.mark.asyncio
async def test_camera_overview_distinguishes_recognition_recovery_from_disconnection(tmp_path,monkeypatch):
    from homeplane.embodied import paths

    core,*_=await rig(tmp_path)
    camera=dict(id='cam_1111111111',name='示例镜头',room='示例房间',model='synthetic')
    monkeypatch.setattr(paths,'configuration',
                        lambda:{'cameras':[dict(camera,device={'did':'synthetic'})]})
    status=dict(capture_enabled=True,camera_sessions=[
        dict(camera=camera['id'],state='connecting',recognition='recovering',frame_available=True)])
    embodied=SimpleNamespace(configured=lambda:False,cameras=lambda:[camera],status=AsyncMock(return_value=status))
    owner=HomeExperience(core,SimpleNamespace(path=tmp_path/'settings.json'),embodied,None,Runtime())
    try:
        overview=await owner.overview()
        assert next(d for d in overview['devices'] if d['id']==camera['id'])['camera_state']=='recovering'
        status['capture_enabled']=False
        overview=await owner.overview()
        assert next(d for d in overview['devices'] if d['id']==camera['id'])['camera_state']=='paused'
    finally:core.actions.close();await core.adapter.close();core.store.close()

@pytest.mark.asyncio
async def test_invalid_recording_cannot_be_published_as_protected_preview(tmp_path):
    root=tmp_path/'nas';folder=root/'XiaomiCamera_00_123456ABCDEF';folder.mkdir(parents=True)
    original=folder/'00_20260101000000_20260101001000.mp4';original.write_bytes(b'original-synthetic-video')
    outside=tmp_path/'outside.mp4';outside.write_bytes(b'secret-not-a-recording')
    (folder/'00_20260101001000_20260101002000.mp4').symlink_to(outside)
    report=listing(str(root));assert len(report['files'])==1
    archive=SimpleNamespace(_root=AsyncMock(return_value=str(root)),
        context=lambda:{'fingerprint':'a'*64},_check=lambda context:None,
        runner=AsyncMock(return_value={'status':'unavailable'}))
    owner=Recordings(archive,directory=tmp_path/'private-previews')
    owner.files['a'*32]={**report['files'][0],'root':str(root),'context':'a'*64}
    try:
        with pytest.raises(ValueError,match='source_changed'):
            await owner.prepare('a'*32)
        assert not owner.leases and not owner.privacy.files
        assert original.read_bytes()==b'original-synthetic-video'
    finally:
        await owner.close()


def test_binding_scope_rejects_unknown_targets_and_requires_point_calibration(tmp_path,monkeypatch):
    import homeplane.embodied.interaction as module
    monkeypatch.setattr(module,'PRIVATE',tmp_path)
    b=dict(id='a'*32,camera='cam_1234567890',gesture='hand.point',target='lamp',action='on',enabled=True)
    with pytest.raises(ValueError,match='calibration'):save(Configuration(revision=0,bindings=[Binding(**b)]),{'lamp':{'kind':'light','capabilities':['light.set']}},{'cam_1234567890'})
    b['anchor']=[.8,.5]
    with pytest.raises(ValueError,match='invalid_interaction'):save(Configuration(revision=0,bindings=[Binding(**b)]),{}, {'cam_1234567890'})
    saved=save(Configuration(revision=0,enabled=True,bindings=[Binding(**b)]),{'lamp':{'kind':'light','capabilities':['light.set']}},{'cam_1234567890'})
    engine=InteractionEngine('cam_1234567890','test-session')
    people=[{'id':7,'joints':{}}];point={'person_id':7,'gesture':'pointing','ray':{'origin':[.1,.5],'direction':[1,0]}}
    assert not engine.update(people,[point],7,{'status':'locked'},True,10)
    assert not engine.update(people,[point],7,{'status':'locked'},True,10.9)
    assert engine.public['selection']=='lamp'
    event=engine.update(people,[{'person_id':7,'gesture':'ok'}],7,{'status':'locked'},True,11)
    assert len(event)==1 and event[0]['target']=='lamp'
    assert not engine.update(people,[{'person_id':7,'gesture':'ok'}],7,{'status':'locked'},True,11.1)
    assert not engine.update([{'id':8,'joints':{}}],[{'person_id':8,'gesture':'ok'}],8,{'status':'locked'},True,11.2)


def test_product_selects_physical_channels_instead_of_configuration_switches():
    from homeplane.home_presentation import household_function
    def e(kind,name):return SimpleNamespace(kind=kind,name=name)
    lamp=e('light','餐吊灯 灯光')
    for name in ('餐吊灯 灯光 凌动开关','餐吊灯 * 通用开关设置 上电默认开灯状态',
                 '门锁 * WiFi自定义服务 包裹检测','面板 * 中控屏服务 显示按键名称；true为显示'):
        assert not household_function(e('switch',name),{},[lamp])
    assert household_function(lamp,{},[lamp])
    assert household_function(e('switch','客厅面板  电视背景墙射灯开关 开关'),{'kind':'light'},[])
    assert household_function(e('switch','厨房开关  开关 开关'),{},[])
    indicator=e('light','总控开关  指示灯')
    assert household_function(e('switch','总控开关  开关 开关'),{},[indicator])
    assert household_function(e('switch','智能面板  主灯 开关'),{},[])


@pytest.mark.asyncio
async def test_unavailable_devices_and_door_state_are_not_filtered_out(tmp_path):
    core, _, calls, _, _, home = await rig(tmp_path)
    settings=SimpleNamespace(path=tmp_path/'settings.json')
    owner=HomeExperience(core,settings,Embodied(),None,Runtime())
    sensor = home.row('sensor')
    sensor['online'] = False
    try:
        result=await owner.overview()
        d = next(d for d in result['devices'] if d['name'] == sensor['name'])
        assert d['available'] is False and d['readings'][0]['available'] is False
        door = home.row('contact')
        door['values']['prop.7.1'] = '已上锁'
        result=await owner.overview()
        d = next(d for d in result['devices'] if d['name'] == door['name'])
        assert any(r['value'] == '已上锁' and r['available'] for r in d['readings']) and not calls
    finally:
        core.actions.close();await core.adapter.close();core.store.close()


def test_nas_worker_imports_from_owned_source_outside_repository(tmp_path):
    import subprocess,os
    from homeplane.worker_runtime import module_command
    root=tmp_path/'nas';root.mkdir()
    command=module_command('homeplane.settings','--scan-nas',str(root))
    result=subprocess.run(command,cwd=tmp_path,env={'PATH':os.defpath},capture_output=True,text=True,timeout=10)
    assert result.returncode==0 and json.loads(result.stdout)['readable']is True
    listing_command = module_command('homeplane.recording_index')
    assert '-S' in listing_command
    result=subprocess.run(listing_command,input=json.dumps({'root':str(root)}),cwd=tmp_path,env={'PATH':os.defpath},capture_output=True,text=True,timeout=10)
    assert result.returncode==0 and json.loads(result.stdout)['files']==[]


def test_household_presentation_maps_central_air_without_changing_device_contract(tmp_path,monkeypatch):
    from homeplane import home_presentation as p
    monkeypatch.setattr(p,'PRIVATE',tmp_path)
    raw={'id':'ac-owner','kind':'climate','name':'米家壁挂机模型','room':'客厅',
         'bindings':[{'source':'xiaomi-identity','external_id':'cn_123'}],
         'controls':[{'id':'ac-control','kind':'climate','name':'空调','capabilities':[{'name':'climate.mode'}],'value':'cool'}]}
    profile=p.save(p.Profile(climate_style='ceiling_vent'),0)
    result=p.project(raw,profile)
    assert result['presentation']['fixture']=='ceiling_vent'
    assert result['controls'][0]['presentation']['label']=='中央空调 · 吊顶出风口'
    assert result['id']==raw['id']and result['bindings']==raw['bindings']
    assert raw.get('presentation')is None
    assert result['controls'][0]['capabilities']==raw['controls'][0]['capabilities']
    with pytest.raises(ValueError,match='changed'):p.save(profile,0)
    profile.overrides['ac-control']=p.Style(fixture='wall_unit')
    saved=p.save(profile,1)
    assert saved.revision==2 and p.project(raw,p.load())['presentation']['fixture']=='wall_unit'
    assert (tmp_path/'home-presentation.json').stat().st_mode&0o777==0o600


def test_presentation_separates_power_supply_from_emitting_light_and_panel_circuits():
    from homeplane import home_presentation as p
    profile=p.Profile()
    assert not p.appearance('light','主灯电源',profile)['emits_light']
    assert p.appearance('light','吊顶灯带',profile)['lighting_role']=='strip'
    assert p.appearance('light','餐吊灯',profile)['lighting_role']=='main'
    assert p.appearance('light','走廊筒灯',profile)['lighting_role']=='downlight'
    assert p.appearance('light','背景墙射灯',profile)['lighting_role']=='spotlight'
    profile.overrides['strip']=p.Style(fixture='led_strip')
    d={'id':'panel','name':'多路面板','kind':'light','controls':[
       {'id':'strip','name':'一路','kind':'light'},{'id':'down','name':'筒灯','kind':'light'}]}
    projected=p.project(d,profile)
    assert projected['presentation']['fixture']=='switch_panel'
    assert [c['presentation']['lighting_role']for c in projected['controls']]==['strip','downlight']


@pytest.mark.asyncio
async def test_saved_cloud_cover_never_appears_or_dispatches_in_simulator(tmp_path, monkeypatch):
    from homeplane.api import create_app
    from homeplane.embodied import miot_spec
    from homeplane.embodied.service import EmbodiedService
    from homeplane.simulator import Simulator
    from tests.test_publication import config, spec_for
    import httpx

    binding = miot_spec.cover_binding(config(spec_for(7)))
    binding.update(position_semantics="slat_angle", feedback_quality="unreliable")
    monkeypatch.setattr(miot_spec, "optional_cover", lambda: binding)
    monkeypatch.setattr(EmbodiedService, "configured", lambda self: True)
    monkeypatch.setattr(EmbodiedService, "cameras", lambda self: [])
    child = AsyncMock(side_effect=AssertionError("模拟家庭启动了真实子进程"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", child)
    app = create_app(Simulator(), db_path=tmp_path / "sim.sqlite", settings_path=tmp_path / "settings.json")
    origin = "http://127.0.0.1:8740"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                     headers={"Origin": origin}) as client:
            for path in ["/api/home/overview", "/api/embodied/devices"]:
                items = (await client.get(path)).json()["devices"]
                assert "friday:configured-cover" not in {d["id"] for d in items}
            result = await client.post("/api/home/control", json={"target": "friday:configured-cover",
                "expected_state_version": "a" * 64, "event_id": "expired-cover", "operation": "cover.position",
                "desired": {"position": 50}})
            assert result.status_code in {404, 409} or result.json()["status"] == "rejected"
            child.assert_not_awaited()
    finally:
        app.state.core.actions.close()
        app.state.core.store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('state,label,available',[
    ('idle','待机',True),('playing','正在播放',True),('paused','已暂停',True),
    ('unavailable',None,False),('unknown',None,False),
])
async def test_media_state_remains_visible_without_control_authority(tmp_path,state,label,available):
    """只读设备状态不得依赖控制授权，也不能把离线读数显示为正常。"""
    from homeplane.contracts import Capability, Entity
    from homeplane.core import HomeCore
    from homeplane.simulator import Simulator
    from homeplane.store import TraceStore

    source = Simulator()
    media = Entity(id="simulated-media", name="示例播放器", kind="media_player", simulated=True,
                   physical_source_id="simulated-media", capabilities=[
                       Capability(name="media_player.state", access="read", support="supported")])
    source.entities.append(media)
    source.managed_values[(media.id, "media_player.state")] = state
    core = HomeCore(source, TraceStore(tmp_path / "sim.sqlite"))
    owner=HomeExperience(core,SimpleNamespace(path=tmp_path/'settings.json'),Embodied(),None,Runtime())
    try:
        result=await owner.overview()
        device=next(d for d in result['devices'] if d['kind']=='media_player')
        reading=next(r for r in device['readings'] if r['name']=='播放状态')
        assert reading['value']==label and reading['available'] is available
        assert device['available'] is available
        assert device['controls']==[] and result['control_count']==0
        assert source.managed_actions == []
    finally:
        await source.close()
        core.store.close()


@pytest.mark.asyncio
async def test_demo_device_states_are_read_only_and_follow_transport(tmp_path):
    from homeplane.core import HomeCore
    from homeplane.simulator import Simulator
    from homeplane.store import TraceStore

    source = Simulator()
    core = HomeCore(source, TraceStore(tmp_path / 'sim.sqlite'))
    owner = HomeExperience(core, SimpleNamespace(path=tmp_path / 'settings.json'), Embodied(), None, Runtime())
    try:
        for scenario in ('baseline', 'transport-gap'):
            source.set_scenario(scenario)
            result = await owner.overview()
            devices = {d['id']: d for d in result['devices']}
            assert result['simulated'] and result['control_count'] == 0
            assert devices['device:climate.living']['kind'] == 'climate'
            for entity, kind in [('binary_sensor.door', 'binary_sensor'), ('light.hall', 'light')]:
                item = devices['device:' + entity]
                assert item['kind'] == kind and not item['controls']
                assert item['available'] == (scenario == 'baseline')
                assert item['readings'][0]['value'] == ('已关闭' if scenario == 'baseline' else None)
            assert source.managed_actions == []
    finally:
        await source.close()
        core.store.close()


@pytest.mark.asyncio
async def test_display_refresh_joins_only_live_passive_reads(tmp_path):
    owner = HomeExperience(None, SimpleNamespace(path=tmp_path/'settings.json'), None, None, Runtime())
    started, finish = asyncio.Event(), asyncio.Event()

    async def view():
        n = owner.overview.await_count
        if n == 1:
            started.set()
            await finish.wait()
        return dict(preferences={}, presentation={}, generation=n)

    owner.overview = AsyncMock(side_effect=view)
    async def read(passive=True):
        return json.loads(await owner.display_bytes(passive=passive))['generation']

    first = asyncio.create_task(read())
    await started.wait()
    second = asyncio.create_task(read())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await read(False) == 2
    finish.set()
    assert await second == 1
    assert await read() == 3
    assert not owner._display_reads._readers and not owner._display_reads._open
    owner.overview.reset_mock()
    finish.clear()
    started.clear()
    waiting = asyncio.create_task(read())
    await started.wait()
    await owner.close()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert not owner._display_reads._readers and not owner._display_reads._open


@pytest.mark.asyncio
async def test_passive_overview_rechecks_config_and_never_shares_with_children(tmp_path, monkeypatch):
    import os
    from homeplane.embodied import paths

    monkeypatch.setattr(paths, "PRIVATE", tmp_path)
    config = tmp_path / "config.json"

    def write(name):
        config.write_text(json.dumps({"version": 1, "cameras": [{"id": name}]}))
        config.chmod(0o600)

    write("simulated-1")
    before = config.stat()
    with paths.reading_configuration():
        old = paths.configuration()
        assert paths.configuration() is old

        async def child():
            return paths.configuration()

        assert await asyncio.create_task(child()) is not old
        assert await asyncio.to_thread(paths.configuration) is not old
        write("simulated-2")
        os.utime(config, ns=(before.st_atime_ns, before.st_mtime_ns))
        current = paths.configuration()
        assert current["cameras"][0]["id"] == "simulated-2"
        config.chmod(0o644)
        with pytest.raises(ValueError, match="invalid_config"):
            paths.configuration()
        config.chmod(0o600)
        copy = config.rename(tmp_path / "copy")
        config.symlink_to(copy)
        with pytest.raises(ValueError, match="invalid_config"):
            paths.configuration()
        config.unlink()
        copy.rename(config)
    assert paths.configuration() is not current

    ready = asyncio.Event()
    contexts = []

    async def interrupted():
        with paths.reading_configuration():
            paths.configuration()
            contexts.append(paths._read_context.get())
            ready.set()
            await asyncio.Future()

    pending = asyncio.create_task(interrupted())
    await asyncio.wait_for(ready.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert contexts == [{}] and paths._read_context.get() is None


@pytest.mark.asyncio
async def test_passive_overview_parses_unchanged_configuration_once_per_request(tmp_path, monkeypatch):
    from homeplane.embodied import paths
    from tests.miloco_household_fixture import Household

    house = Household(tmp_path, ["light"])
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(paths, "PRIVATE", private)
    body = json.dumps({"version": 1, "cameras": [{"id": "synthetic", "device": {"did": "synthetic"}}]})
    config = private / "config.json"
    config.write_text(body)
    config.chmod(0o600)
    loads = json.loads
    parses = []

    def decode(text, *args, **kwargs):
        if text == body:
            parses.append(True)
        return loads(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    monkeypatch.setattr(house.adapter.display, "refresh", lambda *args, **kwargs: None)
    owner = HomeExperience(house.core, house.settings, SimpleNamespace(cameras=lambda: []), None, Runtime())
    try:
        for count in (1, 2):
            assert loads(await owner.display_bytes(passive=True))["connected"]
            assert len(parses) == count
        paths.configuration()
        assert len(parses) == 3
    finally:
        await owner.close()
        await house.adapter.close()
        house.core.actions.close()
        house.core.store.close()
