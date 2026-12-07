"""在现有 Miloco Python 环境中安装或移除本机授权巡检。"""

import argparse
import ast
import fcntl
import hashlib
import importlib.metadata
import importlib.util
import os
import tempfile
from pathlib import Path

OLD = "        self._token_refresh_task = asyncio.create_task(self._start_token_refresh_task())"
NEW = (
    "        from .friday_auth_recovery import supervise\n"
    "        self._token_refresh_task = asyncio.create_task(supervise(self))"
)


def write(path, body, mode):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install(directory, uninstall=False, check_only=False):
    path = directory / "client.py"
    helper = directory / "friday_auth_recovery.py"
    shipped = Path(__file__).with_name(helper.name).read_bytes()
    with (directory / ".friday-recovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = path.read_bytes()
        newline = "\r\n" if b"\r\n" in data else "\n"
        src = data.decode().replace("\r\n", "\n")
        if uninstall:
            if NEW not in src:
                return
            changed = src.replace(NEW, OLD, 1)
        else:
            if src.count(OLD) + src.count(NEW) != 1 or any(
                k not in src
                for k in (
                    "_token_refresh_lock",
                    "_auth_health",
                    "_oauth_info",
                    "_kv_repo",
                    "MIOT_REFRESH_INFLIGHT_KEY",
                    "async def _start_token_refresh_task(",
                )
            ):
                raise SystemExit("当前 Miloco 的续期接口不兼容，已保留原安装。")
            changed = src.replace(OLD, NEW, 1)
            compile(shipped, str(helper), "exec")
        ast.parse(changed)
        helper_changed = not helper.is_file() or helper.read_bytes() != shipped
        if check_only:
            return changed != src or helper_changed
        if not uninstall and helper_changed:
            write(helper, shipped, 0o644)
        if changed != src:
            write(path, changed.replace("\n", newline).encode(), path.stat().st_mode & 0o777)
        if uninstall and helper.exists() and helper.read_bytes() == shipped:
            helper.unlink()


EVENT_VERSION = "2026.10.16"
ROUTER = 'router = APIRouter(prefix="/miot", tags=["Xiaomi IoT"])'
WITH_EVENTS = ROUTER + "\nfrom .friday_device_changes import mount as _mount_friday_changes\n_mount_friday_changes(router, get_manager, verify_token)"


def install_events(directory, version, *, uninstall=False, check_only=False):
    """只给已核对的正式版本挂载事件路由；注销时仅撤销本组件。"""
    path = directory / "router.py"
    helper = directory / "friday_device_changes.py"
    receipt = directory / ".friday-device-changes.sha256"
    uninstall = uninstall or version != EVENT_VERSION
    if uninstall and not helper.exists() and not receipt.exists() and (
        not path.exists() or WITH_EVENTS not in path.read_text()
    ):
        return False
    supplied = Path(__file__).with_name(helper.name).read_bytes()
    digest = hashlib.sha256(supplied).hexdigest().encode()
    with (directory / ".friday-recovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = path.read_bytes()
        eol = "\r\n" if b"\r\n" in data else "\n"
        src = data.decode().replace("\r\n", "\n")
        if helper.is_symlink() or receipt.is_symlink() or path.is_symlink():
            raise SystemExit("事件组件路径必须是受管环境中的普通文件。")
        installed = helper.read_bytes() if helper.exists() else None
        last_digest = receipt.read_bytes() if receipt.exists() else None
        if installed is not None and installed != supplied and hashlib.sha256(installed).hexdigest().encode() != last_digest:
            raise SystemExit("现有事件组件含其他改动，请先核对该文件。")
        if uninstall:
            changed = src.replace(WITH_EVENTS, ROUTER, 1)
            needs = changed != src or installed is not None or last_digest is not None
        else:
            if (src.count(ROUTER) != 1 or "from miloco.manager import get_manager" not in src
                    or "verify_token," not in src or path.is_symlink()):
                raise SystemExit("当前 Miloco 的事件路由与发行版接口不符。")
            changed = src if WITH_EVENTS in src else src.replace(ROUTER, WITH_EVENTS, 1)
            compile(supplied, str(helper), "exec")
            needs = changed != src or installed != supplied or last_digest != digest
        ast.parse(changed)
        if check_only or not needs:
            return needs
        if not uninstall and installed != supplied:
            write(helper, supplied, 0o644)
        if not uninstall and last_digest != digest:
            write(receipt, digest, 0o600)
        if changed != src:
            write(path, changed.replace("\n", eol).encode(), path.stat().st_mode & 0o777)
        if uninstall:
            helper.unlink(missing_ok=True)
            receipt.unlink(missing_ok=True)
        return needs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--check", action="store_true")
    opts = parser.parse_args()
    spec = importlib.util.find_spec("miloco")
    if not spec or not spec.submodule_search_locations:
        parser.error("请使用 Miloco 后台的 Python 运行此脚本")
    directory = Path(next(iter(spec.submodule_search_locations))) / "miot"
    version = importlib.metadata.version("miloco")
    # 先分别预检，再修改；旧发行版仍只维护其原有授权恢复组件。
    needs_events = install_events(directory, version, uninstall=opts.uninstall, check_only=True)
    needs_install = install(directory, opts.uninstall, check_only=True)
    if not opts.check:
        if needs_events:
            install_events(directory, version, uninstall=opts.uninstall)
        install(directory, opts.uninstall)
    needs_install = needs_install or needs_events
    if opts.check:
        raise SystemExit(10 if needs_install else 0)
    print("处理完成。重启 Miloco 后台后生效。")
