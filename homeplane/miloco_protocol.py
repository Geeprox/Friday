"""米家组件共用的来源指纹、协议错误和本机授权读取。"""
import hashlib
import json
import math
import os
import re
import stat


class MilocoError(ValueError):
    """上层只接收本地错误码，保留家庭服务的私有响应。"""


def valid_miot_value(fmt, value):
    if fmt == "bool":
        return type(value) is bool
    if fmt == "string":
        return isinstance(value, str)
    if fmt == "float":
        return type(value) is int or type(value) is float and math.isfinite(value)
    if isinstance(fmt, str) and (match := re.fullmatch(r"(u?)int(8|16|32|64)", fmt)):
        bits = int(match[2])
        low, high = (0, 2**bits) if match[1] else (-2**(bits - 1), 2**(bits - 1))
        return type(value) is int and low <= value < high
    if fmt == "int":
        return type(value) is int
    if fmt == "array":
        return isinstance(value, list)
    if fmt == "struct":
        return isinstance(value, dict)
    return False


def miloco_digest(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def device_control_revision(device):
    """同一个设备可能被改名或调到其他房间。发送前也要核对使用者选中的位置。"""
    return miloco_digest([
        device.get("name"), device.get("room_id"), device.get("room"), device.get("online"),
        sorted((iid, prop.get("revision")) for iid, prop in device["spec"].items()),
    ])


def index_rows(rows, key):
    if not isinstance(rows, list):
        raise MilocoError("miloco_invalid_response")
    out = {}
    for row in rows:
        ref = row.get(key) if isinstance(row, dict) else None
        if not isinstance(ref, str) or not ref or ref in out:
            raise MilocoError("miloco_ambiguous_inventory")
        out[ref] = row
    return out


def service_token(path):
    if any(p.is_symlink() for p in path.parents):
        raise MilocoError("miloco_invalid_credentials")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise MilocoError("miloco_invalid_credentials")
            data = f.read(65537)
        if len(data) > 65536:
            raise MilocoError("miloco_invalid_credentials")
        token = json.loads(data)["server"]["token"]
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
            raise MilocoError("miloco_invalid_credentials")
        return token
    except (OSError, TypeError, ValueError, KeyError):
        raise MilocoError("miloco_invalid_credentials") from None
