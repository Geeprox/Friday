"""Anchored household grammar and execution through Friday's ActionController.

No raw service names, entity IDs or model-supplied HTTP requests cross this port.
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from homeplane.home_presentation import household_function

from .intent import address

PREFIX = r"(?:(?:请你|请|麻烦你|麻烦|能不能|可以|你帮我|帮我|给我)\s*)*"
SUFFIX = r"(?:(?:一下|吧|谢谢)\s*)*"
HOUSEHOLD_NOUNS = ("灯","窗帘","梦幻帘","空调","风扇","插座","开关","加湿器","除湿机","热水器")
OBJECT = r"[\u3400-\u9fffA-Za-z0-9]{1,32}?"
HOUSEHOLD_NOUN_PATTERN = "(?:" + "|".join(HOUSEHOLD_NOUNS) + ")"
VERB = r"打开|拉开|开启|推开|关闭|关上|合上|拉上|关掉|开|关"


def basic_command(text, attending=False, *, wake_word='Friday'):
    admission = address(text, attending, wake_word=wake_word)
    if not admission["admitted"]:
        return None
    body = admission["body"].strip().rstrip("。.!！").replace(" ", "")
    if not body or len(body) > 80:
        return None
    # These clauses belong to the full intent path. The free-form device label
    # must not swallow a second action, condition, schedule or question.
    if (re.search(r'然后|接着|并且|同时|如果|一旦|等到|直到|明天|后天|今晚|定时|分钟|小时|以后|之前|之后|或者|还是|再(?:开|关|把|将|调|设)',body)
            or re.search(r'(?:吗|么|怎么样|是否|有没有)[?？]?$',body)
            or re.search(HOUSEHOLD_NOUN_PATTERN + '.*(?:和|与|及|还有).*' + HOUSEHOLD_NOUN_PATTERN, body)):
        return None
    if re.fullmatch(
        PREFIX + r"(?:先|暂时)?(?:别|不要|不用|不必)(?:帮我)?(?:" + VERB + r")" + OBJECT + SUFFIX, body
    ):
        return {"route": "no_op", "reply": "好的，保持当前状态。"}
    patterns = [
        PREFIX + r"(?P<verb>" + VERB + r")(?P<object>" + OBJECT + r")" + SUFFIX,
        PREFIX + r"(?:把)?(?P<object>" + OBJECT + r")(?:给我)?(?P<verb>" + VERB + r")" + SUFFIX,
    ]
    match = next((m for p in patterns if (m := re.fullmatch(p, body))), None)
    if match:
        target = match["object"].removesuffix("一下").removesuffix("吧").removesuffix("谢谢")
        if not any(t in target for t in HOUSEHOLD_NOUNS):
            return None
        return {
            "route": "home",
            "device": target,
            "action": "on" if match["verb"] in ("打开", "拉开", "开启", "推开", "开") else "off",
        }
    match = re.fullmatch(
        PREFIX
        + r"(?:把)?(?P<object>[\u3400-\u9fffA-Za-z0-9]{0,30}(?:空调|灯光|灯))(?:的)?(?:温度|亮度)?(?:调到|设为|设置为|调成)(?P<value>\d{1,3})(?P<unit>度|%|百分之)?"
        + SUFFIX,
        body,
    )
    if match:
        target = match["object"]
        return {
            "route": "home",
            "device": target,
            "action": ("temperature:" if "空调" in target else "brightness:") + match["value"],
        }
    match = re.fullmatch(
        PREFIX
        + r"(?:把)?(?P<object>[\u3400-\u9fffA-Za-z0-9]{0,30}空调)(?:设为|调成|切换到)?(?P<mode>制冷|制热|送风|除湿|自动)"
        + SUFFIX,
        body,
    )
    if match:
        modes = {"制冷": "cool", "制热": "heat", "送风": "fan_only", "除湿": "dry", "自动": "auto"}
        return {"route": "home", "device": match["object"], "action": "mode:" + modes[match["mode"]]}
    return None


def normalize(value):
    return re.sub(r"[的\s·_\-（）()]", "", value).replace("监控", "").replace("灯光", "灯")


def resolve_targets(query, items, *, room=None):
    """A unique registered match, or an explicit all-room group; never fuzzy pick."""
    if not isinstance(query, str) or not 1 <= len(query) <= 80:
        return []
    value = normalize(query)
    group = value.startswith(("所有", "全部", "全屋"))
    value = re.sub(r"^(?:所有|全部|全屋)", "", value)
    kind = (
        "cover"
        if any(k in value for k in ("帘", "窗帘"))
        else "climate"
        if "空调" in value
        else "light" if "灯" in value
        else "fan" if "风扇" in value
        else "switch" if any(word in value for word in ("插座","开关"))
        else "water_heater" if "热水器" in value
        else "humidifier" if any(word in value for word in ("加湿器","除湿机"))
        else None
    )
    if kind is None:
        exact = [x for x in items if x["controllable"] and value in {normalize(x["name"]),normalize(x["room"]+x["name"])}]
        return exact if len(exact)==1 else []
    candidates = [item for item in items if item["kind"] == kind and
                  (item["controllable"] or item.get("id","").startswith("miloco:"))]
    exact = [
        item
        for item in candidates
        if value in {normalize(item["name"]), normalize(item["room"] + item["name"])}
    ]
    if len(exact) == 1:
        return exact if exact[0]["controllable"] else []
    room_names = {normalize(item["room"]) for item in candidates if item["room"]}
    explicit_rooms = [r for r in room_names if r in value]
    # 两个独立房间不能以名字长度决定归属。较长名称中包含的简称不算第二个房间。
    if len([r for r in explicit_rooms if not any(r != other and r in other for other in explicit_rooms)]) > 1:
        return []
    selected_room = (
        max(explicit_rooms, key=len) if explicit_rooms else normalize(room or "") if not group else None
    )
    if selected_room:
        candidates = [i for i in candidates if normalize(i["room"]) == selected_room]
        value = value.replace(selected_room, "", 1)
    generic = {"light":{"灯"}, "cover":{"窗帘","帘"}, "climate":{"空调"}, "switch":{"开关","插座"},
               "fan":{"风扇"}, "humidifier":{"加湿器","除湿机"}, "water_heater":{"热水器"}}[kind]
    if value not in generic:
        candidates = [i for i in candidates if value in normalize(i["name"])]
    return [i for i in candidates if i["controllable"]] if group or len(candidates) == 1 else []


class DeviceCommands:
    def __init__(self, core, lock, service=None):
        self.core, self.lock, self.service = core, lock, service

    async def inventory(self, *, display=False):
        from homeplane.miloco_home import MilocoHome

        adapter = self.core.adapter
        # 互动设置只列出当前授权下的能力。配置保存、语音、手势执行仍须独立读回。
        if display and isinstance(adapter, MilocoHome) and hasattr(adapter.service, "display_reader"):
            snapshot, controls = await self.core.display_snapshot()
            targets = set(snapshot.action_targets)
        else:
            snapshot = await self.core.snapshot()
            targets = set(self.core.actions.targets(snapshot))
            controls = self.core.adapter.household_controls if snapshot.mode == "miloco" else {}
        if snapshot.mode == "miloco":
            out = []
            for entity in snapshot.entities:
                native = controls.get(entity.id)
                if native is None:
                    continue
                caps = {c.name:c.model_dump() for c in entity.capabilities if c.access == "write"}
                item = dict(id=entity.id,name=entity.name,room=entity.room or "",kind=entity.kind,source_kind=entity.kind,
                            controllable=entity.id in targets,capabilities=list(caps),capability_specs=caps,current=native.current())
                item["actions"] = supported_actions(item)
                out.append(item)
            return out
        from .paths import PRIVATE

        try:
            aliases = json.loads((PRIVATE / "device-aliases.json").read_text())
        except (OSError, ValueError):
            aliases = {}
        result = []
        for entity in snapshot.entities:
            external = next((b.external_id for b in entity.bindings if b.source == "ha"), "")
            alias = aliases.get(external)
            if entity.kind not in {"light", "cover", "climate", "fan", "switch"} and not alias:
                continue
            siblings = next((d.function_ids for d in snapshot.devices if entity.id in d.function_ids), [])
            if not household_function(entity, alias, [e for e in snapshot.entities if e.id in siblings]):
                continue
            if entity.kind == "light" and (
                "指示灯" in entity.name or "照明" not in entity.name and "路由" in entity.name
            ):
                continue
            room = (entity.room or "").rsplit(" ", 1)[-1]
            display_name = entity.name.split("  ", 1)[0]
            result.append(
                dict(
                    id=entity.id,
                    name=alias["name"] if alias else display_name,
                    room=alias.get("room", room) if alias else room,
                    kind=alias["kind"] if alias else entity.kind,
                    source_kind=entity.kind,
                    controllable=entity.id in targets,
                    capabilities=[c.name for c in entity.capabilities if c.access == 'write' and c.support == 'supported'],
                    capability_specs={c.name:c.model_dump() for c in entity.capabilities if c.access == 'write' and c.support == 'supported'},
                    current=next((o.value for o in snapshot.observations if o.entity_id == entity.id), None),
                )
            )
        for item in result:
            item["actions"] = supported_actions(item)
        return result

    @staticmethod
    def parameters(item, action):
        kind = item["kind"]
        if kind in {"water_heater","humidifier"} and action in {"on","off"}:
            return kind+".power", {"power":action}
        if kind in {'switch', 'fan'} and action in {'on','off','open','close'}:
            return kind + '.set', {'power': 'on' if action in {'on','open'} else 'off'}
        if kind == "light":
            if action in {"on", "off", "open", "close"}:
                return ("switch.set" if item.get("source_kind") == "switch" else "light.set"), {
                    "power": "on" if action in {"on", "open"} else "off"
                }
            if action.startswith("brightness:") and item.get("source_kind") != "switch":
                percent = int(action.split(":")[1])
                if not 1 <= percent <= 100:
                    raise ValueError("invalid_percentage")
                return "light.set", {"power": "on", "brightness": max(1, round(percent * 255 / 100))}
        if kind == "cover":
            if action=="stop" and ("cover.stop" in item.get("capabilities",[]) or "stopped" in item.get("capability_specs",{}).get("cover.state",{}).get("choices",[])):return "cover.state", {"state":"stopped"}
            if action in {"on", "off", "open", "close"}:
                if 'cover.state' in item.get('capabilities', []):
                    return 'cover.state', {'state': 'open' if action in {'on','open'} else 'closed'}
                return "cover.position", {"position": 100 if action in {"on", "open"} else 0}
            if action.startswith("position:"):
                return "cover.position", {"position": int(action.split(":")[1])}
        if kind == "climate":
            if action in {"on","open","off","close"} and "climate.power" in item.get("capabilities",[]):
                return "climate.power", {"power":"on" if action in {"on","open"} else "off"}
            if action in {"off", "close"}:
                return "climate.mode", {"hvac_mode": "off"}
            if action in {"on", "open"}:
                choices = item.get('capability_specs', {}).get('climate.mode', {}).get('choices', [])
                modes = [m for m in choices if m != 'off']
                current = item.get('current')
                mode = current if current in modes else 'auto' if 'auto' in modes else modes[0] if len(modes) == 1 else None
                if mode is None:
                    raise ValueError('climate_mode_required')
                return "climate.mode", {"hvac_mode": mode}
            if action.startswith("mode:"):
                return "climate.mode", {"hvac_mode": action.split(":")[1]}
            if action.startswith("temperature:"):
                return "climate.temperature", {"temperature": float(action.split(":")[1])}
        raise ValueError("unsupported_parameters")

    async def command(self, query, action, event_id, *, room=None, preview=False, target=None, dispatch_guard=None):
        from homeplane.action_contracts import DevicePlanRequest

        from homeplane.miloco_home import MilocoHome
        from homeplane.miloco_query import ManualControlSelection

        adapter = getattr(self.core, "adapter", None)
        # 目录用于消歧。动作参数和版本来自目标设备的新鲜读数。
        scoped = isinstance(adapter, MilocoHome) and hasattr(adapter.service, "display_reader")
        items = await self.inventory(display=True) if scoped and not preview else await self.inventory()
        targets = [i for i in items if i["id"] == target and i["controllable"]] if target else resolve_targets(query, items, room=room)
        if not targets or len(targets) > 128:
            return dict(
                status="clarify",
                code="device_selection_required",
                write_attempted=False,
                reply="请说明房间和具体设备。",
                candidates=[i for i in items if i["controllable"]],
            )
        if preview:
            parameters = [
                dict(
                    target=i["id"],
                    operation=self.parameters(i, action)[0],
                    desired=self.parameters(i, action)[1],
                )
                for i in targets
            ]
            return dict(status="preview", write_attempted=False, targets=parameters)
        outcomes = []
        # 来源明确的单目标 HA 手势已在 ActionController 发送边界按顺序执行，
        # 等待回读时不再占用共用命令锁；缺少来源的请求仍保留原排队检查。
        scoped_gesture = (dispatch_guard is not None and target is not None
                      and target.startswith(('ha:','miloco:')) and len(targets) == 1
                      and targets[0].get('source_kind') in {'light', 'switch', 'fan', 'climate', 'cover'})
        async with nullcontext() if scoped_gesture else self.lock:
            for item in targets:
                if dispatch_guard is not None and dispatch_guard() is not True:
                    outcomes.append(dict(target=item['id'],status='rejected',code='stale_interaction',
                                         write_attempted=False,acknowledged=False))
                    continue
                if scoped:
                    snapshot, controls = await adapter.query_snapshot(ManualControlSelection(item["id"]))
                    native = controls.get(item["id"])
                    if (adapter is not self.core.adapter or not native or native.entity.name != item["name"]
                            or (native.entity.room or "") != item["room"] or native.entity.kind != item["source_kind"]):
                        outcomes.append(dict(target=item["id"], status="rejected", code="source_conflict",
                                             write_attempted=False, acknowledged=False))
                        continue
                    item = dict(item, current=native.current())
                else:
                    snapshot = await self.core.snapshot()
                try:
                    operation, desired = self.parameters(item, action)
                except (ValueError, TypeError, KeyError):
                    outcomes.append(dict(target=item['id'], status='rejected', code='unsupported_parameters',
                                         write_attempted=False, acknowledged=False))
                    continue
                key = hashlib.sha256((event_id + ":" + item["id"]).encode()).hexdigest()
                previous = self.core.store.light_action(key=key)
                if previous is not None:
                    if (previous.request.target != item['id'] or
                            getattr(previous.request, 'operation', 'light.set') != operation or
                            previous.request.desired != desired):
                        outcomes.append(dict(target=item['id'], status='rejected', code='source_conflict',
                                             write_attempted=False, acknowledged=False))
                        continue
                    trace = previous
                else:
                    entity = next((e for e in snapshot.entities if e.id == item["id"]), None)
                    if entity is None:
                        outcomes.append(dict(target=item['id'], status='rejected', code='target_not_found',
                                             write_attempted=False, acknowledged=False))
                        continue
                    request = DevicePlanRequest(
                        target=item["id"],
                        operation=operation,
                        desired=desired,
                        expected_state_version=entity.state_version,
                        expires_at=datetime.now(UTC) + timedelta(seconds=15),
                        idempotency_key=key,
                    )
                    trace = await self.core.actions.plan(request)
                try:
                    trace = await self.core.actions.execute(trace.action_id, dispatch_guard=dispatch_guard)
                except ValueError:
                    outcomes.append(dict(target=item['id'],status='rejected',code='stale_interaction',
                                         write_attempted=False,acknowledged=False))
                    continue
                outcomes.append(
                    dict(
                        target=item["id"],
                        status=trace.status,
                        code=trace.code,
                        action_id=trace.action_id,
                        write_attempted=trace.real_write_attempted,
                        acknowledged=any(e.payload.get('status') == 'accepted' for e in trace.events),
                        physical_confirmation=trace.physically_confirmed,
                    )
                )
        return summarize_outcomes(outcomes)


def summarize_outcomes(outcomes):
    confirmed = sum(o['status'] == 'reported_match' for o in outcomes)
    accepted = sum(o.get('acknowledged', False) for o in outcomes)
    unknown = any(o['status'] == 'unknown_outcome' for o in outcomes)
    return dict(
        status='reported_match' if outcomes and confirmed == len(outcomes) else
               'unknown_outcome' if unknown and not confirmed else
               'accepted' if outcomes and accepted == len(outcomes) else
               'partial' if accepted or confirmed else 'unavailable',
        acknowledged=bool(outcomes) and all(o.get('acknowledged', False) for o in outcomes),
        reached_target=bool(outcomes) and all(o["status"] == "reported_match" for o in outcomes),
        write_attempted=any(o["write_attempted"] for o in outcomes),
        physical_confirmation=False,
        outcomes=outcomes,
    )


def supported_actions(item):
    """Only advertise actions represented by the current writable capabilities."""
    caps = set(item.get('capabilities', []))
    kind = item['kind']
    if kind in {'light','switch','fan'}:
        return ['on','off'] if caps & {'light.set','switch.set','fan.set'} else []
    if kind == 'cover':
        actions = ['open','close'] if caps & {'cover.state','cover.position','cover.open'} else []
        stop = 'cover.stop' in caps or 'stopped' in item.get('capability_specs',{}).get('cover.state',{}).get('choices',[])
        return actions + (['stop'] if stop else []) + (['position:'+str(p) for p in (0,25,50,75,100)] if 'cover.position' in caps else [])
    if kind in {'water_heater','humidifier'} and kind+'.power' in caps:
        return ['on','off']
    if kind == 'climate' and 'climate.power' in caps and 'climate.mode' not in caps:
        return ['on','off']
    if kind == 'climate' and 'climate.mode' in caps:
        choices = item.get('capability_specs', {}).get('climate.mode', {}).get('choices', [])
        return (['on','off'] if 'climate.power' in caps else []) + ['off' if c == 'off' else 'mode:'+c for c in choices if c!='off' or 'climate.power' not in caps]
    return []
