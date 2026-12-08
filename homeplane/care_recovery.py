"""用可选的文字模型辅助现有家庭监督器安排下一次重试。"""

import json
import sqlite3
import time

from .intelligence.budget import EnhancementUnavailable


async def suggest_retry(settings, intelligence, snapshot, request_id):
    config = settings()
    if config is None or not config.recovery_advisor:
        return None
    # 只发服务故障分类与本轮重试状态。动作由监督器执行并按当前所有权复查。
    prompt = (
        "Friday 的摄像头监督器已持续遇到故障，仍会自动退避重试。"
        "根据以下状态，选择是否让同一监督器提前进行一次原有的重试。"
        "若仍在恢复设备设置、已有工作进程、出现新的权限问题，继续等待。"
        '只返回 {"action":"retry_now"} 或 {"action":"keep_backoff"}。状态为 '
        + json.dumps(snapshot, ensure_ascii=False)
    )
    try:
        result = await intelligence.client.complete(prompt, deadline=time.monotonic() + 6,
                                                     request_id=request_id, scenario="care_recovery")
        answer = json.loads(result["text"])
    except (EnhancementUnavailable, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return None
    if answer in ({"action": "retry_now"}, {"action": "keep_backoff"}):
        return answer["action"]
    return None
