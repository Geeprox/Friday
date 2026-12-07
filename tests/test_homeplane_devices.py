"""检查米家精确设备标识、共享属性的独立性与历史设备记录的可读性。"""
import pytest

from homeplane.contracts import PhysicalDevice
from homeplane.miloco_home import MilocoHome
from tests.test_miloco_home import Household


@pytest.mark.asyncio
async def test_native_roster_never_merges_by_name_or_room():
    service = Household()
    home = MilocoHome(service)
    try:
        snap = await home.snapshot()
        a, b = snap.devices
        assert a.name == b.name and a.room == b.room and a.id != b.id
        assert set(a.function_ids).isdisjoint(b.function_ids)
        assert {e.physical_source_id for e in snap.entities} == {a.id, b.id}
        service.devices[0]["spec"] = {}
        empty = next(d for d in (await home.snapshot()).devices if d.id == a.id)
        assert not empty.function_ids and not empty.capabilities
    finally:
        await home.close()


def test_persisted_registry_identity_can_still_be_read_without_an_adapter():
    old = {"id":"device:ha:example", "name":"旧设备", "kind":"sensor", "function_ids":["saved-property"],
           "identity_basis":"ha_device_registry", "bindings":[{"source":"ha-device-registry","external_id":"old"}]}
    device = PhysicalDevice.model_validate(old)
    assert device.id == old["id"] and device.bindings[0].external_id == "old"
