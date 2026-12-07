"""依据同一 MIoT 服务的开关模式判断某一通道能否作为继电器。"""

from typing import Literal

SwitchRole = Literal["relay", "wireless", "unknown"]

WIRELESS = {"无线开关", "wireless", "wireless_switch"}
RELAY = {"有线和无线开关", "有线开关", "wired_and_wireless_switch", "wired_switch", "wired"}


def switch_modes(groups):
    modes = {}
    for sid, properties in groups.items():
        for iid, spec in properties:
            explicit = spec.get("type_name") == "switch-mode"
            if not explicit and (spec.get("type_name") != "mode" or spec.get("service_type_name") not in {"switch", "outlet"}):
                continue
            roles = {}
            wireless = False
            for entry in spec.get("value_list") or []:
                if not isinstance(entry, dict) or type(code := entry.get("value")) is not int:
                    continue
                labels = {text.strip().lower().replace("-", "_").replace(" ", "_")
                          for key in ("name", "description") if isinstance(text := entry.get(key), str)}
                wireless |= bool(labels & WIRELESS)
                relay_label, wireless_label = bool(labels & RELAY), bool(labels & WIRELESS)
                role = "unknown"
                if relay_label != wireless_label:
                    role = "relay" if relay_label else "wireless"
                roles[code] = role if roles.get(code, role) == role else "unknown"
            if wireless or explicit:
                modes.setdefault(sid, []).append((iid, roles))
    return modes


def switch_role(modes, sid, values) -> SwitchRole:
    if not modes:
        return "relay"
    if len(modes.get(sid, ())) != 1:
        return "unknown"
    iid, roles = modes[sid][0]
    value = values.get(iid)
    return roles.get(value, "unknown") if type(value) is int else "unknown"
