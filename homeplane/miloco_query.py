"""以本次已授权的房间、实体和测量依赖选择上游设备属性。"""

from dataclasses import dataclass, replace

from .miloco_household import SERVICE, control_input


@dataclass(frozen=True)
class MilocoQuestionSource:
    identity: tuple[str, str | None, int]
    rooms: frozenset[tuple[str, str]] = frozenset()

    def bind_rooms(self, identifiers, entities, rooms):
        selected = {e.id: e for e in entities if e.id in identifiers and e.room in rooms}
        if selected.keys() != set(identifiers):
            raise ValueError("miloco_scope_changed")
        return replace(self, rooms=frozenset((e.physical_source_id, e.room) for e in selected.values()))


class MilocoQuerySelection:
    def __init__(self, scope=None, *, rooms=(), entities=(), capabilities=(), measurements=None, question_source=None):
        self.rooms = frozenset(rooms)
        self.entities = frozenset(entities)
        self.capabilities = frozenset(capabilities)
        self.state_services = {service for service, kind in SERVICE.items() if kind + ".state" in self.capabilities}
        self.scope = scope
        self.measurements = measurements
        self.sources = {}
        self.revision = None
        self.question_source = question_source

    def allowed_ids(self, room):
        """None 表示本房间所有实体，空集合表示此处不在查询范围。"""
        if self.scope is None or self.rooms and room not in self.rooms:
            return frozenset()
        if self.scope.all_home or room in self.scope.rooms:
            return self.entities or None
        return self.scope.entities & self.entities if self.entities else self.scope.entities

    def includes(self, entity_id, room):
        allowed = self.allowed_ids(room)
        return allowed is None or entity_id in allowed

    def prepare(self, realm, locations):
        self.locations = locations
        if self.question_source and any(key not in locations or locations[key] != room
                                        for key, room in self.question_source.rooms):
            raise ValueError("miloco_scope_changed")
        if self.measurements and realm:
            self.revision, self.sources = self.measurements.query_inputs(realm, self.includes, locations)

    def properties(self, device, physical_id):
        room = device.get("room") or None
        allowed = self.allowed_ids(room)
        prefix = physical_id + ":"
        saved = self.sources.get(physical_id) if self.sources else None
        source_iid = saved.entity.removeprefix(prefix) if saved and saved.location == (room or "unassigned") else None
        refs = None if allowed is None else {value[len(prefix):] for value in allowed if value.startswith(prefix)}
        if refs is not None:
            if source_iid:
                refs.add(source_iid)
            if not refs:
                return None
        services = {ref.split(".", 1)[1] for ref in refs or () if ref.startswith("service.")}
        selected = []
        for iid, spec in device["spec"].items():
            if spec.get("readable") is not True or (refs is not None and iid not in refs and iid.split(".")[1] not in services):
                continue
            if self.capabilities and iid != source_iid and iid.startswith("prop."):
                name = spec.get("type_name") or iid
                service = spec.get("service_type_name")
                # 服务状态使用同服务的读数。开关模式还决定游标核验所用的可控能力。
                if name not in self.capabilities and service not in self.state_services and not (
                    service in {"switch", "outlet"} and name in {"mode", "switch-mode"}
                ):
                    continue
            selected.append(iid)
        return selected

    def needs_temperature_registry(self, device):
        # 已登记温度测量需要全部候选的规格来判定身份。其他候选无需采样。
        return bool(self.sources) and any(
            p.get("type_name") == "temperature" and p.get("unit") in ("celsius", "°C") and p.get("readable") is True
            for p in device["spec"].values()
        )


class ManualControlSelection(MilocoQuerySelection):
    """只为本次手动操作采样，保留同设备各路开关的模式依赖。"""

    def __init__(self, target):
        super().__init__()
        self.target = target

    def properties(self, device, physical_id):
        prefix = physical_id + ":service."
        if not self.target.startswith(prefix) or not self.target[len(prefix):].isdigit():
            return None
        return [iid for iid, spec in device["spec"].items()
                if iid.startswith("prop.") and spec.get("readable") is True and control_input(iid, spec)]


class RuleSelection(MilocoQuerySelection):
    """触发来源、数值条件和所有动作必须在同一个家庭和测量版本下核验。"""

    def allowed_ids(self, room):
        return self.entities
