"""蓝牙设备标识经米家目录读入后保持准确稳定。"""
import pytest

from homeplane.miloco_home import MilocoHome
from tests.test_miloco_home import Household


@pytest.mark.asyncio
async def test_ble_identifier_is_preserved_and_scoped_to_the_current_household():
    service = Household()
    did = "blt.3.example"
    service.devices[0].update(did=did, room_id="same-room")
    home = MilocoHome(service)
    try:
        first = next(d for d in (await home.snapshot()).devices
                     if any(b.source == "miloco-device" and b.external_id == did for b in d.bindings))
        service.devices[0]["room"] = "房间的新名称"
        assert first.id in [d.id for d in (await home.snapshot()).devices]
        service.scope = "b" * 64
        assert first.id not in [d.id for d in (await home.snapshot()).devices]
    finally:
        await home.close()
