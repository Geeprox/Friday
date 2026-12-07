"""只按原生设备同一服务内的模式判定墙壁开关通道。"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from homeplane.home_experience import create_router
from tests.test_home_experience import Embodied, Runtime

from tests.miloco_household_fixture import Household
from tests.test_miloco_household_controls import prop
from tests.test_homeplane_actions import close
from tests.test_homeplane_device_controls import plan


@pytest.mark.asyncio
@pytest.mark.parametrize("value,role", [(1, "relay"), (2, "wireless"), (9, "unknown"), (None, "unknown")])
async def test_wall_switch_uses_reported_mode_and_keeps_official_raw_iids(tmp_path, value, role):
    house = Household(tmp_path, ["switch"])
    row = house.row("switch")
    row["spec"]["prop.7.2"] = dict(prop("mode", "uint8", choices={"wired-and-wireless-switch": 1, "wireless-switch": 2}),
                                   service_type_name=row["spec"]["prop.7.1"]["service_type_name"])
    row["values"]["prop.7.2"] = value
    try:
        await house.grants()
        trace = await plan(house.core, "switch.set", {"power":"on"})
        target = house.adapter.household_controls[trace.request.target]
        assert target.switch_role == role
        app = FastAPI()
        settings = SimpleNamespace(path=tmp_path / "settings.json")
        app.include_router(create_router(house.core, asyncio.Lock(), settings, Embodied(), None, Runtime()))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/home/overview")
        assert response.status_code == 200
        card = next(item for item in response.json()["devices"] if item["id"] == target.entity.physical_source_id)
        assert [item["role"] for item in card["triggers"]] == ([] if role == "relay" else [role])
        assert [item["id"] for item in card["controls"]] == ([target.id] if role == "relay" else [])
        assert not house.calls
        assert (trace.status == "planned") == (role == "relay") and not house.calls
        assert "prop.7.1" in (await house.devices.catalog())["devices"][0]["spec"]
        if role == "relay":
            row["values"]["prop.7.2"] = 2
            assert (await house.core.actions.execute(trace.action_id)).status == "rejected" and not house.calls
    finally:
        await close(house.core)


def test_notify_only_miloco_switch_does_not_publish_a_power_writer():
    from homeplane.miloco_household import targets_for_device
    from homeplane.contracts import PhysicalDevice
    product = PhysicalDevice(id="sample", name="合成开关", kind="switch", function_ids=[], bindings=[],
                             identity_basis="xiaomi_identifier")
    spec = {"prop.2.1": {"service_type_name":"switch", "type_name":"on", "format":"bool", "notify":True,
                         "readable":True, "writeable":False, "revision":"sample"}}
    device = {"did":"switch", "home_id":"sample", "online":True, "spec":spec}
    for target in targets_for_device(device, "a"*64, product, []):
        assert target.capabilities({("switch", "prop.2.1")}) == []


def test_ambiguous_or_other_channel_mode_never_qualifies_a_relay():
    from homeplane.switch_channels import switch_modes, switch_role

    mode = dict(prop("switch-mode", "uint8", choices={"wired": 1, "wireless": 2}),
                service_type_name="switch")
    mode["value_list"].append({"value": 1, "name": "wireless"})
    modes = switch_modes({"7": [("prop.7.2", mode)]})
    assert switch_role({}, "8", {}) == "relay"
    assert switch_role(modes, "7", {"prop.7.2": 1}) == "unknown"
    assert switch_role(modes, "7", {"prop.7.2": 2}) == "wireless"
    assert switch_role(modes, "8", {"prop.7.2": 2}) == "unknown"
    foreign = dict(prop("switch-mode", "uint8", choices={"unrecognized": 1}), service_type_name="settings")
    foreign_modes = switch_modes({"9": [("prop.9.1", foreign)]})
    assert switch_role(foreign_modes, "8", {"prop.9.1": 1}) == "unknown"
