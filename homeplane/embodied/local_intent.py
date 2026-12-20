"""窗帘的本地语音计划。具体房间和设备名称必须保留到目录消歧。"""

import re

from homeplane.embodied.household import HOUSEHOLD_NOUN_PATTERN, PREFIX, VERB, basic_command, normalize
from homeplane.embodied.intent import address


def delegated_target_matches(text, plan, wake_word):
    """模型返回的设备必须保留原句中的限定词，不能改房间、增减设备或忽略否定。"""
    if plan["route"] not in {"home", "curtain"}:
        return True
    body = normalize(address(text, True, wake_word=wake_word).get("body", "")).rstrip("。.!！")
    name = "窗帘" if plan["route"] == "curtain" else normalize(plan["device"])
    if not name or re.search(r"别|不要|不用|不必|不是|不想|没有|没说|如果|等到|之后|明天|[?？]", body):
        return False
    match = re.fullmatch(PREFIX + r"(?:把|将|让)?(?:(?:" + VERB + r")|调节|设置|调一下|调整)?"
                         + re.escape(name) + r"(?P<tail>.*)", body)
    if not match or re.search(HOUSEHOLD_NOUN_PATTERN + r"|然后|同时|或者|还是|再把", match["tail"]):
        return False
    if plan["action"] in {"open", "on"} and re.search(r"关闭|关上|合上|拉上|关掉", body):
        return False
    if plan["action"] in {"close", "off"} and re.search(r"打开|拉开|开启|推开", body):
        return False
    return True


def household_plan(text, attending=False, *, wake_word="Friday"):
    if not isinstance(text, str) or "帘" not in text:
        return None
    plan = basic_command(text, attending, wake_word=wake_word)
    if not plan:
        return None
    if plan["route"] == "no_op":
        return dict(is_command=True, route="no_op", device=None, action=None, reply="好的，保持窗帘当前状态。")
    name = plan["device"]
    if "帘" not in name or plan["action"] not in ("on", "off"):
        return None
    # 只有不带限定词的窗帘才能交给当前房间的兼容入口。
    generic = name == "窗帘"
    opening = plan["action"] == "on"
    return dict(is_command=True, route="curtain" if generic else "home",
                device="selected_cover" if generic else name, action="open" if opening else "close",
                reply="正在打开窗帘。" if opening else "正在关闭窗帘。")
