"""模拟器按实体投影物理设备，保留每项读数的独立来源。"""
from .contracts import PhysicalDevice


def project_simulated(entities):
    return [PhysicalDevice(id="device:" + e.id, name=e.name, kind=e.kind, room=e.room,
                           function_ids=[e.id], bindings=e.bindings, capabilities=e.capabilities,
                           identity_basis="simulated", simulated=True) for e in entities]
