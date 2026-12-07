from uuid import uuid4

import pytest
from test_miloco_household_controls import House, prop

from friday.config import Device, Settings
from friday.home import Action, PlannerHome


@pytest.fixture
def lamp(tmp_path):
    fixture = House(
        tmp_path,
        "light",
        [
            (prop("on", "bool"), False),
            (prop("brightness", "uint8", unit="percentage", scale=[1, 100, 1]), 42),
        ],
    )
    yield fixture
    fixture.close()


async def test_planner_requires_exact_miloco_identity_and_grant(lamp):
    home = PlannerHome(lamp.devices)
    await home.discover()
    [target] = home.adapter.household_controls.values()
    assert home.connected and home.entities[target.id].room == "样例房间"
    assert not home.entities[target.id].capabilities
    assert any(e.domain == "sensor" and e.state == "42" for e in home.entities.values())
    old = Device(id="ceiling", name="样例传感器", room="样例房间", entity_id="light.same_name")
    assert home.configured_id(old) is None
    assert (
        home.configured_id(old.model_copy(update={"did": lamp.did, "power_siid": 7, "power_piid": 1}))
        == target.id
    )
    assert (
        home.configured_id(old.model_copy(update={"did": lamp.did, "power_siid": 7, "power_piid": 3})) is None
    )
    await lamp.grant_all()
    await home.discover()
    state = await home.read(target.id)
    assert state["state"] == "off"
    action = Action(entity_id=target.id, service="turn_on", parameters={"brightness_pct": 30})
    await home.execute_current(action, request_id=uuid4(), guard=lambda: True, identity=state["identity"])
    assert lamp.controls == [
        {
            "type": "set_properties",
            "properties": [{"iid": "prop.7.1", "value": True}, {"iid": "prop.7.2", "value": 30}],
        }
    ]
    assert (await home.read(target.id))["state"] == "on"
    for fallback in [
        Action(entity_id=target.id, service="execute_text"),
        Action(entity_id=target.id, service="turn_on", parameters={"percent": 999}),
    ]:
        with pytest.raises(ValueError):
            await home.execute_current(
                fallback, request_id=uuid4(), guard=lambda: True, identity=state["identity"]
            )
    catalog = await lamp.devices.catalog()
    await lamp.grant(catalog, "prop.7.1", False)
    await lamp.grant(catalog, "prop.7.1")
    with pytest.raises(ValueError):
        await home.execute_current(action, request_id=uuid4(), guard=lambda: True, identity=state["identity"])
    assert len(lamp.controls) == 1


def test_config_migrates_private_aliases_without_granting_or_replacing_file():
    config = {
        "mode": "live",
        "backend": "home_assistant",
        "ha_url": "http://fixture.invalid",
        "ha_token_env": "FIXTURE_SECRET",
        "devices": [
            {
                "id": "old",
                "name": "灯",
                "room": "书房",
                "entity_id": "light.fixture",
                "did": "native",
                "aliases": ["阅读灯"],
            }
        ],
    }
    settings = Settings.model_validate(config)
    assert config["backend"] == "home_assistant"
    assert settings.backend == "miloco" and "ha_token_env" not in settings.model_dump()
    assert settings.devices[0].aliases == ["阅读灯"] and settings.devices[0].did == "native"
