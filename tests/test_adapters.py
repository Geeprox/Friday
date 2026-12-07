from uuid import uuid4

import pytest
from test_miloco_household_controls import House, prop

from friday.adapters import MilocoAdapter
from friday.config import Device
from friday.home import PlannerHome


async def test_configured_lamp_reads_native_scale_and_checks_last_dispatch_guard(tmp_path):
    house = House(
        tmp_path,
        "light",
        [(prop("on", "bool"), True), (prop("brightness", "uint8", unit="percentage", scale=[10, 90, 1]), 50)],
    )
    try:
        await house.grant_all()
        adapter = MilocoAdapter(PlannerHome(house.devices))
        lamp = Device(id="lamp", name="灯", room="书房", did=house.did, power_siid=7, power_piid=1)
        state = await adapter.read(lamp)
        assert state["on"] is True and state["brightness"] == 50
        answers = iter([True, False])
        with pytest.raises(ValueError):
            await adapter.write_current(
                lamp, "on", False, request_id=uuid4(), guard=lambda: next(answers), state=state
            )
        assert not house.controls
        request = uuid4()
        for _ in range(2):
            await adapter.write_current(
                lamp, "on", False, request_id=request, guard=lambda: True, state=state
            )
        assert len(house.controls) == 1 and (await adapter.read(lamp))["on"] is False
        house.readings[0].update(code=-1, value=True)
        with pytest.raises(ValueError):
            await adapter.read(lamp)
    finally:
        house.close()
