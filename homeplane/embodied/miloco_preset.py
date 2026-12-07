"""经 Miloco 调用已登记摄像头的米家预置位。"""

import asyncio
import json
import os
from urllib.parse import quote

from homeplane.miloco_device_access import control_result
from homeplane.miloco_devices import MilocoDevices, _check_value, _path_addressable
from homeplane.miloco_protocol import index_rows, service_token
from homeplane.miloco_scope import selected_home
from homeplane.settings import SettingsService

from .miot_spec import _CAMERA_CAPABILITIES
from .paths import DATA


def known_preset(raw, preset):
    if isinstance(raw, str):
        raw = json.loads(raw)
    return (isinstance(raw, list) and any(
        isinstance(row, dict) and type(row.get("idx")) is int and row["idx"] == preset
        for row in raw
    ))


async def recall(selected, refs, preset, before_send, *, devices=None):
    """核对新鲜的家庭、规格、镜头和预置位读数，再发送一次回位。"""
    if devices is None:
        state = DATA.parent
        settings = SettingsService(os.environ.get("FRIDAY_SETTINGS", state / "homeplane/settings.json"),
                                   token_path=state / "miloco/config.json")
        devices = MilocoDevices(settings)
    device = selected["device"]
    did = str(device["did"])
    if not _path_addressable(did):
        raise ValueError("miloco_device_path_unsupported")
    endpoint = "devices/" + quote(did, safe="")
    props = {name: "prop.%d.%d" % refs[name] for name in ("camera_power", "presets", "active_preset")}
    origin = devices.settings.miloco_origin
    async with devices._client(expected_origin=origin) as client:
        (_, home), inventory, spec_reply, status = await asyncio.gather(
            selected_home(devices, client, origin),
            devices._request(client, "GET", "device_list"),
            devices._request(client, "GET", endpoint + "/spec"),
            devices._request(client, "GET", endpoint + "/status", params={"iid": ",".join(props.values())}),
        )
        # 旧摄像头登记里的家庭标识可能来自另一个目录。以中枢当前按 DID 返回的家庭为准。
        current_device = index_rows(inventory, "did").get(did, {})
        if current_device.get("home_id") != home or current_device.get("model") != selected["model"]:
            raise ValueError("miloco_scope_changed")
        if (not isinstance(spec_reply, dict) or spec_reply.get("did") != did
                or spec_reply.get("model") != selected["model"] or not isinstance(spec_reply.get("spec"), dict)):
            raise ValueError("miloco_camera_spec_changed")
        spec = spec_reply["spec"]
        for name, iid in props.items():
            entry = spec.get(iid)
            if (not isinstance(entry, dict) or entry.get("readable") is not True
                    or (entry.get("service_type_name"), entry.get("type_name")) != _CAMERA_CAPABILITIES[name]):
                raise ValueError("miloco_camera_spec_changed")
        active = props["active_preset"]
        if spec[active].get("writeable") is not True:
            raise ValueError("miloco_camera_preset_unavailable")
        _check_value(spec[active], preset)
        values = {row["iid"]: row["value"] for row in devices._read_rows(status, props.values())}
        if values[props["camera_power"]] is not True:
            raise RuntimeError("privacy_shutter_closed")
        if not known_preset(values[props["presets"]], preset):
            raise ValueError("unknown_preset")
        if (devices.settings.miloco_origin != origin
                or client.headers["Authorization"] != "Bearer " + service_token(devices.settings.miloco_config_path)):
            raise ValueError("miloco_authorization_changed")
        before_send()
        reply = await devices._request(client, "POST", endpoint + "/control",
                                      json={"type": "set_property", "iid": active, "value": preset})
        if control_result(reply, did=did, action=None, iids=[active])["status"] != "accepted":
            raise RuntimeError("miloco_camera_preset_unconfirmed")
