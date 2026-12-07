"""只读检查共享 Miloco 家庭目录和规划服务。"""

import asyncio
import json
import sys

from .config import load_settings
from .home import PlannerHome, device_service
from .providers import runtime_for


async def main():
    settings = load_settings()
    checks = []

    def report(name, ok, detail):
        checks.append(ok)
        print(f"{'OK  ' if ok else 'WAIT'} {name}: {detail}")

    if settings.mode == "demo":
        report("模式", True, "模拟模式；设置 FRIDAY_CONFIG=friday.home.json 检查真实链路")
        return 0
    report("ASR / Vision", False, "共享 ARL 媒体契约待提供")
    arl = await runtime_for(settings).status()
    report("共享 ARL", arl["ready"], json.dumps(arl, ensure_ascii=False))
    try:
        entities = await PlannerHome(device_service(settings)).discover()
        controls = sum(bool(e.capabilities) for e in entities)
        report("米家家庭", True, f"{len(entities)} 个状态或设备服务，{controls} 个服务已授权控制")
    except (ValueError, OSError) as exc:
        report("米家家庭", False, type(exc).__name__ + "，请检查 Miloco 账号与所选家庭")
    report("摄像头配置", bool(settings.camera_did),
           "已指定摄像头，音视频待验收" if settings.camera_did else "未指定米家摄像头")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
