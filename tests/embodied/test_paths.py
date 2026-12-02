import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from homeplane.embodied import paths


def registry(name):
    return json.dumps({"version": 1, "cameras": [{"id": name, "device": {"names": [name]}}]})


def test_current_configuration_tracks_content_permissions_and_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "PRIVATE", tmp_path)
    path = tmp_path / "config.json"
    path.write_text(registry("A"))
    path.chmod(0o600)
    previous = path.stat()
    paths.configuration()["cameras"][0]["device"]["names"].clear()
    assert paths.configuration()["cameras"][0]["device"]["names"] == ["A"]

    path.write_text(registry("B"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert paths.configuration()["cameras"][0]["id"] == "B"
    path.chmod(0o644)
    with pytest.raises(ValueError):
        paths.configuration()

    target = tmp_path / "replaced"
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises((OSError, ValueError)):
        paths.configuration()
    path.unlink()
    with pytest.raises(FileNotFoundError):
        paths.configuration()
    target.write_text("{")
    target.chmod(0o600)
    target.replace(path)
    with pytest.raises(ValueError):
        paths.configuration()
    path.write_text(registry("C"))
    assert paths.configuration()["cameras"][0]["id"] == "C"


def test_concurrent_configuration_reads_return_independent_complete_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "PRIVATE", tmp_path)
    path = tmp_path / "config.json"
    path.write_text(registry("A"))
    path.chmod(0o600)
    ready = Barrier(4)

    def read():
        ready.wait()
        for _ in range(80):
            camera = paths.configuration()["cameras"][0]
            assert camera["device"]["names"].pop() == camera["id"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        readers = [pool.submit(read) for _ in range(3)]
        ready.wait()
        for revision in range(30):
            replacement = tmp_path / "replacement"
            replacement.write_text(registry(str(revision)))
            replacement.chmod(0o600)
            replacement.replace(path)
        for reader in readers:
            reader.result()
    assert paths.configuration()["cameras"][0]["id"] == "29"
