import asyncio
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from friday import launch, stack


def executable(path, script="#!/bin/sh\nexit 1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    path.chmod(0o700)
    return path


@pytest.mark.parametrize(
    ("official", "bundled", "use_bundle"),
    [("path", True, False), ("local", True, False), (None, False, False), (None, True, True)],
)
def test_start_uses_independent_service_or_its_existing_bundle(tmp_path, monkeypatch, official, bundled, use_bundle):
    binary = tmp_path / "data/miloco-venv/bin/miloco-backend"
    monkeypatch.setattr(stack, "ROOT", tmp_path)
    monkeypatch.setattr(stack, "BUNDLED_BACKEND", binary)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.delenv("FRIDAY_CONFIG", raising=False)
    if official:
        executable(tmp_path / ("bin" if official == "path" else ".local/bin") / "miloco-cli")
        monkeypatch.setenv("FRIDAY_CONFIG", "chosen.json")
    if bundled:
        executable(binary)
    if not use_bundle:
        (tmp_path / "data/miloco").mkdir(parents=True)
        (tmp_path / "data/miloco/config.json").write_text("not a legacy config")

    supervisor = AsyncMock(return_value=17)
    planner = Mock(return_value=0)
    monkeypatch.setattr(stack, "main", supervisor)
    monkeypatch.setattr(launch, "main", planner)
    assert stack.start() == (17 if use_bundle else 0)
    assert supervisor.await_count == int(use_bundle)
    assert planner.call_count == int(not use_bundle)
    assert os.environ["FRIDAY_CONFIG"] == ("chosen.json" if official else str(tmp_path / "friday.home.json"))


async def test_bundle_propagates_child_failure_and_reaps_its_sibling(tmp_path, monkeypatch):
    monkeypatch.setattr(stack, "ROOT", tmp_path)
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=httpx.ConnectError("synthetic")))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
    spawn = asyncio.create_subprocess_exec
    children = []

    async def spawn_fixture(*args, **kwargs):
        code = "import time; time.sleep(10)" if children else "raise SystemExit(17)"
        child = await spawn(sys.executable, "-I", "-B", "-c", code, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_fixture)
    assert await stack.main() == 17
    assert [child.returncode for child in children] == [17, -signal.SIGTERM]


@pytest.mark.parametrize("has_venv", [True, False])
def test_start_stack_shell_forwards_the_private_config(tmp_path, has_venv):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("start-stack.sh", "start-legacy.sh"):
        shutil.copy2(stack.ROOT / "scripts" / name, scripts / name)
    capture = '#!/bin/sh\nprintf "%s\\n" "$FRIDAY_CONFIG" "$@"\n'
    binary = ".venv/bin/python" if has_venv else "bin/uv"
    executable(tmp_path / binary, capture)
    config = tmp_path / "chosen.json"
    config.touch()
    env = {**os.environ, "FRIDAY_CONFIG": str(config), "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    result = subprocess.run([scripts / "start-stack.sh"], env=env, capture_output=True, text=True, check=True)
    expected = ["-m", "friday.stack"] if has_venv else ["run", "--locked", "python", "-m", "friday.launch"]
    assert result.stdout.splitlines() == [str(config), *expected]
