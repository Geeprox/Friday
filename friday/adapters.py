"""单设备控制器共用当前家庭的读回与授权。"""

from uuid import NAMESPACE_URL, uuid5

from .home import Action


class DemoAdapter:
    def __init__(self, devices):
        self.states = {d.id: {"on": False, "brightness": 70} for d in devices}

    async def read(self, device):
        return dict(self.states[device.id])

    async def write(self, device, prop, value):
        self.states[device.id][prop] = value


class MilocoAdapter:
    def __init__(self, home):
        self.home = home

    async def read(self, device):
        if not self.home.connected:
            await self.home.discover()
        observed = await self.home.read(self.home.configured_id(device))
        if observed["state"] not in {"on", "off"}:
            raise ValueError("device_state_unavailable")
        level = observed["attributes"].get("brightness")
        return {
            "on": observed["state"] == "on",
            "brightness": round(level * 100 / 255) if type(level) in (int, float) else None,
            "identity": observed["identity"],
        }

    async def write_current(self, device, prop, value, *, request_id, guard, state):
        if prop not in {"on", "brightness"} or not (entity_id := self.home.configured_id(device)):
            raise ValueError("device_mapping_required")
        action = Action(
            entity_id=entity_id,
            service="turn_off" if prop == "on" and value is False else "turn_on",
            parameters={"brightness_pct": value} if prop == "brightness" else {},
        )
        await self.home.execute_current(
            action,
            request_id=uuid5(NAMESPACE_URL, str(request_id)),
            guard=guard,
            identity=state.get("identity"),
        )
