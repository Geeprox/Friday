"""用合成设备检查当前 ARL 规划器的房间排除、条件和参数，不提交设备动作。"""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from friday.config import load_settings
from friday.home import Entity, validate_action
from friday.orchestrator import Plan
from friday.providers import ARLPlanner


def sample_devices():
    power = {service: {"parameters": {}, "confirm": False} for service in ("turn_on", "turn_off")}
    dimmer = {
        **power,
        "turn_on": {"parameters": {"brightness_pct": {"type": "number", "min": 1, "max": 100}}, "confirm": False},
    }
    climate = {
        **power,
        "set_hvac_mode": {"parameters": {"hvac_mode": {"enum": ["cool"], "required": True}}, "confirm": False},
        "set_temperature": {
            "parameters": {"temperature": {"type": "number", "min": 16, "max": 30, "required": True}},
            "confirm": False,
        },
    }
    return [
        Entity(id="light.living", name="客厅主灯", room="客厅", domain="light", state="on",
               attributes={"brightness": 255}, capabilities=dimmer),
        Entity(id="light.bedroom", name="卧室灯", room="卧室", domain="light", state="on", capabilities=power),
        Entity(id="light.camera_indicator", name="摄像头指示灯", room="客厅", category="config",
               domain="light", state="on", capabilities=power),
        Entity(id="climate.living", name="客厅空调", room="客厅", domain="climate", state="off",
               attributes={"current_temperature": 29}, capabilities=climate),
    ]


async def main():
    devices = sample_devices()
    entities = {device.id: device for device in devices}
    provider = ARLPlanner(load_settings())
    results = []
    try:
        for text in [
            "关闭除卧室以外所有房间的照明灯，其他设备不要动",
            "如果客厅温度高于28度，把客厅空调设为制冷26度，同时把客厅主灯调至30%",
        ]:
            start = time.monotonic()
            plan = Plan.model_validate(await provider.plan(
                {"model_request_id": str(uuid4()), "request": text, "camera_room": "客厅",
                 "devices": [device.model_dump() for device in devices]},
                Plan.model_json_schema(),
            ))
            for step in plan.steps:
                validate_action(step, entities)
            if text.startswith("关闭"):
                assert [(step.entity_id, step.service) for step in plan.steps] == [("light.living", "turn_off")]
            else:
                assert any(step.entity_id == "climate.living" and step.parameters.get("temperature") == 26
                           and step.conditions for step in plan.steps)
                assert any(step.entity_id == "light.living" and step.parameters.get("brightness_pct") == 30
                           for step in plan.steps)
            result = {"case": text, "seconds": round(time.monotonic() - start, 2), "plan": plan.model_dump()}
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
    finally:
        await provider.runtime.close()
    output = Path("data/planner-verification.json")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
