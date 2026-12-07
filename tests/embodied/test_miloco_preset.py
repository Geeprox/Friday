"""通过合成 Miloco 确认云台回位采用原有的家庭和设备接口。"""

import json

import httpx
import pytest

from homeplane.embodied.miloco_preset import recall
from homeplane.miloco_devices import MilocoDevices
from homeplane.settings import SettingsService


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, "home", "closed", "removed", "spec", "intent"])
async def test_preset_requires_current_home_shutter_preset_and_dispatch(changed, tmp_path, monkeypatch):
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    config = tmp_path / "config.json"
    config.write_text('{"server":{"token":"synthetic-miloco-preset"}}')
    config.chmod(0o600)
    writes = []
    permits = []
    did, home = "simulated-camera", "simulated-home"
    power, list_id, active = "prop.2.1", "prop.7.1", "prop.7.2"
    entries = {
        power: dict(service_type_name="camera-control", type_name="on", format="bool", readable=True),
        list_id: dict(service_type_name="camera-fav-area", type_name="fav-area", format="string", readable=True),
        active: dict(service_type_name="camera-fav-area", type_name="active-fav-area", format="uint8",
                     readable=True, writeable=True),
    }
    if changed == "spec":
        entries[active]["type_name"] = "unrelated"
    values = {power: changed != "closed", list_id: json.dumps([dict(idx=1 if changed == "removed" else 7)]), active: 1}

    def upstream(request):
        path = request.url.path.removeprefix("/api/miot/")
        if path == "scope/homes":
            data = [dict(home_id="another" if changed == "home" else home, in_use=True)]
        elif path == "user_info":
            data = dict(uid="simulated-user")
        elif path == "device_list":
            data = [dict(did=did, home_id=home, model="simulated.model")]
        elif path == f"devices/{did}/spec":
            data = dict(did=did, model="simulated.model", spec=entries)
        elif path == f"devices/{did}/status":
            assert set(request.url.params["iid"].split(",")) == values.keys()
            data = dict(properties=[dict(iid=iid, value=value, code=0) for iid, value in values.items()])
        else:
            assert path == f"devices/{did}/control" and request.method == "POST" and permits
            writes.append(json.loads(request.content))
            data = dict(results=[dict(did=did, siid=7, piid=2, code=0)])
        return httpx.Response(200, json={"code": 0, "data": data})

    settings = SettingsService(tmp_path / "state.json", transport=httpx.MockTransport(upstream))
    selected = dict(model="simulated.model", device=dict(did=did, home_id="old-registration"))
    refs = {"camera_power": (2, 1), "presets": (7, 1), "active_preset": (7, 2)}

    def current():
        if changed == "intent":
            raise RuntimeError("camera_intent_changed")
        permits.append(True)

    if changed:
        with pytest.raises((ValueError, RuntimeError)):
            await recall(selected, refs, 7, current, devices=MilocoDevices(settings))
        assert not writes
    else:
        await recall(selected, refs, 7, current, devices=MilocoDevices(settings))
        assert writes == [dict(type="set_property", iid=active, value=7)]
