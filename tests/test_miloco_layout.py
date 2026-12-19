"""以两个同名家庭的合成目录验证户型归属、导入和手动摆放。"""
import httpx
import pytest

from homeplane.embodied import paths
from homeplane.home_layout import Device, LayoutStore
from homeplane.home_spatial import from_mijia, project
from test_home_spatial import layout
from test_miloco_household_controls import House, prop


def test_old_room_membership_identifies_native_did_with_exact_home_and_keeps_saved_geometry():
    floor = layout()
    floor.devices = [Device(id="cn_bridge/2", room_id="r2", position=[.7, .2])]
    homes = [{"home_id": "first", "rooms": [
        {"id": "r1", "devices": ["bridge/2"]}, {"id": "r2", "devices": []}]}]
    member = from_mijia(homes, floor, "cn")

    def device(home, scope):
        return {"id": "miloco:" + scope, "name": "同名的灯", "room": "房间一", "bindings": [
            {"source": "miloco-device", "external_id": "bridge/2"},
            {"source": "miloco-home", "external_id": home}, {"source": "miloco-room", "external_id": "r1"}]}

    [first] = project([device("first", "one")], floor, member, scope="1"*64)
    assert first["room_id"] == "r2" and set(first["layout_ids"]) == {"miloco:one", "bridge/2", "cn_bridge/2"}
    [second] = project([device("second", "two")], floor, member, scope="2"*64)
    assert second["room_id"] is None and second["layout_ids"] == []
    assert floor.devices[0].id == "cn_bridge/2" and floor.devices[0].position == [.7, .2]


@pytest.mark.asyncio
async def test_native_import_raw_did_relocation_and_household_switch(tmp_path, monkeypatch):
    private = tmp_path / "private"
    monkeypatch.setattr(paths, "PRIVATE", private)
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    origin = "http://127.0.0.1:8740"
    floor = layout()
    floor.devices = [Device(id=house.did, room_id="r2", position=[.7, .2])]
    request = {"layout": floor.model_dump(mode="json")}
    try:
        async with httpx.AsyncClient(base_url=origin, transport=httpx.ASGITransport(house.app),
                                     headers={"Origin": origin}) as client:
            prefix = "/api/home/layout"
            realm = (await client.post(prefix + "/preview", json=request)).json()["expected_scope"]
            assert realm
            accepted = await client.post(prefix + "/import", json={**request, "expected_scope": realm, "expected_revision": 0})
            assert accepted.status_code == 200 and accepted.json()["source"]["miloco_scope"] == realm
            first = (await client.get("/api/home/overview")).json()
            [device] = first["devices"]
            assert first["layout_scope"] == realm and device["room_id"] == "r2" and house.did in device["layout_ids"]
            position = {"device_id": house.did, "room_id": "r1", "position": [.2, .2], "expected_revision": 1,
                        "expected_scope": realm}
            moved = await client.post(prefix + "/device-position", json=position)
            assert moved.status_code == 200 and moved.json()["devices"] == [
                {"id": device["id"], "room_id": "r1", "position": [.2, .2]}]
            assert moved.json()["unplaced_devices"] == []
            house.home = "another-home"
            second = (await client.get("/api/home/overview")).json()
            [other] = second["devices"]
            assert other["name"] == device["name"] and other["id"] != device["id"] and second["layout_scope"] != realm
            assert other["layout_ids"] == [] and other["room_id"] is None
            assert (await client.post(prefix + "/device-position", json={**position, "expected_revision": 2})).status_code == 409
            assert (await client.post(prefix + "/import", json={
                **request, "expected_revision": 2, "expected_scope": realm})).status_code == 409
            clean = layout().model_dump(mode="json")
            restored = await client.post(prefix + "/import", json={
                "layout": clean, "expected_scope": second["layout_scope"], "expected_revision": 2})
            assert restored.status_code == 200 and restored.json()["devices"] == []
            assert (await client.post(prefix + "/device-position", json={**position, "device_id": device["id"],
                "expected_scope": second["layout_scope"], "expected_revision": 3})).status_code == 422
    finally:
        house.close()


def test_unbound_offline_import_does_not_inherit_other_household_positions(tmp_path):
    store = LayoutStore(tmp_path / "floor.json")
    raw = layout()
    raw.devices = [Device(id="bridge/" + "child_segment."*12, room_id="r1", position=[.2, .2])]
    store.apply(raw, 0)
    target = layout()
    target.source["miloco_scope"] = "a" * 64
    assert store.preview(target)["preserved_device_ids"] == []
    assert store.apply(target, 1).devices == []
    assert store.restore(2).devices == raw.devices
    shared = from_mijia([{"home_id": "fixture", "rooms": [{"id": "r1", "devices": [raw.devices[0].id]},
                          {"id": "r2", "devices": []}]}], raw, "cn")
    assert store.preview(target, legacy_floor=shared.floor_id)["preserved_device_ids"] == [raw.devices[0].id]
    assert store.apply(target, 3, legacy_floor=shared.floor_id).devices == raw.devices



@pytest.mark.asyncio
async def test_registered_camera_merges_exact_did_and_retains_scoped_floor_identity(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from homeplane.home_experience import HomeExperience

    private = tmp_path / "private"
    monkeypatch.setattr(paths, "PRIVATE", private)
    house = House(tmp_path, "light", [(prop("on", "bool"), False)])
    camera = {"id": "local-camera", "name": "合成镜头", "room": "房间一"}
    monkeypatch.setattr(paths, "configuration", lambda: {"cameras": [{"id": camera["id"], "device": {"did": house.did}}]})
    source = SimpleNamespace(cameras=lambda: [camera], configured=lambda: False)
    try:
        await house.core.snapshot()
        floor = layout()
        floor.source["miloco_scope"] = house.home_adapter.scope
        floor.devices = [Device(id=house.did, room_id="r1", position=[.2, .2])]
        LayoutStore(private / "home-layout.json").apply(floor, 0)
        result = await HomeExperience(house.core, SimpleNamespace(path=tmp_path/"settings.json"), source, None, None).overview()
        [item] = result["devices"]
        assert item["id"] == camera["id"] and item["kind"] == "camera"
        assert item["room_id"] == "r1" and item["layout_device_id"].startswith("miloco:")
        assert house.did in item["layout_ids"]
    finally:
        house.close()


@pytest.mark.asyncio
async def test_miloco_overview_never_consults_legacy_aliases(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from homeplane.home_experience import HomeExperience

    monkeypatch.setattr(paths, 'PRIVATE', tmp_path)
    monkeypatch.setattr(paths, 'configuration', lambda: {'cameras': []})
    house = House(tmp_path, 'light', [(prop('on', 'bool'), False)])
    source = SimpleNamespace(cameras=lambda: [], configured=lambda: False)
    original = Path.read_text

    def read(path, *args, **kwargs):
        assert path.name != 'device-aliases.json'
        return original(path, *args, **kwargs)

    try:
        monkeypatch.setattr(Path, 'read_text', read)
        service = HomeExperience(house.core, SimpleNamespace(path=tmp_path/'settings.json'), source, None, None)
        report = await service.overview()
        assert report['devices']
        assert any(item['id'].startswith('miloco:') for item in report['devices'])
    finally:
        house.close()


@pytest.mark.asyncio
async def test_passive_home_layout_is_atomic_and_not_sent_to_other_subscribers(tmp_path, monkeypatch):
    import asyncio

    private = tmp_path / 'private'
    private.mkdir()
    monkeypatch.setattr(paths, 'PRIVATE', private)
    house = House(tmp_path, 'light', [(prop('on', 'bool'), False)])
    owner = house.app.state.home_experience
    monkeypatch.setattr(house.home_adapter.display, "refresh", lambda *args, **kwargs: None)
    try:
        floor = layout()
        path = private / 'home-layout.json'
        floor.source['miloco_scope'] = (await house.devices.catalog())['scope']
        path.write_text(floor.model_dump_json())
        origin = 'http://127.0.0.1:8740'
        async with httpx.AsyncClient(base_url=origin, transport=httpx.ASGITransport(house.app)) as client:
            async def fetch(view='home', base=None):
                headers = {'X-Friday-View': view, 'X-Friday-Refresh': 'passive'}
                if base:
                    headers['X-Friday-Base'] = base
                resp = await client.get('/api/home/overview', headers=headers)
                assert resp.status_code == 200 and resp.headers['Cache-Control'] == 'no-store'
                return resp.json()

            home, devices = await asyncio.gather(fetch(), fetch('devices'))
            assert home['layout'] == floor.model_dump(mode='json')
            assert 'layout' not in devices and '_view_layout' not in devices
            latest = await fetch()
            delta = await fetch(base=latest['display_token'])
            assert 'layout' not in delta and not delta['changed']
            # 同一修订号的文件被外部替换，不能靠修订号复用上次空间图。
            floor.rooms[0].name = '合成新房间'
            path.write_text(floor.model_dump_json())
            moved = await fetch(base=delta['display_token'])
            assert 'display_base' not in moved and moved['layout']['rooms'][0]['name'] == '合成新房间'
            house.home = 'unrelated'
            switched = await fetch(base=moved['display_token'])
            assert switched['layout'] is None and '合成新房间' not in switched['rooms']
            assert 'display_base' not in switched
            path.write_text('invalid')
            assert (await fetch())['layout'] is None
    finally:
        await owner.close()
        await house.home_adapter.close()
        house.close()
