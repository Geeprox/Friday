"""通过合成文件验证依赖准备与固定版本来源。"""
import hashlib
import importlib.util
import io
import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def setup(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / 'scripts/setup-dependencies.py'
    spec = importlib.util.spec_from_file_location('miloco_setup_test', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    data = b'official installer fixture'
    monkeypatch.setattr(module, 'INSTALLER_SIZE', len(data))
    monkeypatch.setattr(module, 'INSTALLER_SHA256', hashlib.sha256(data).hexdigest())
    return module, data


def test_prepare_reuses_verified_bytes_without_network_or_service(setup, tmp_path, monkeypatch):
    module, data = setup
    attached = tmp_path / 'download.sh'
    attached.write_bytes(data)
    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *_a, **_k: pytest.fail('unexpected download'))
    directory = tmp_path / 'data/deployment'
    first = module.prepare(directory, attached)
    assert first['version'] == module.MILOCO_VERSION
    target = Path(first['installer'])
    assert target.read_bytes() == data and target.stat().st_mode & 0o777 == 0o600
    assert first['installed'] is False and first['services_started'] is False
    assert first == module.prepare(directory)
    assert not (directory / 'compose.yaml').exists()


def test_default_download_uses_fixed_release_and_damaged_cache_is_preserved(setup, tmp_path, monkeypatch):
    module, data = setup
    calls = []
    def get(url, timeout):
        calls.append(url)
        return io.BytesIO(data)
    monkeypatch.setattr(module.urllib.request, 'urlopen', get)
    directory = tmp_path / 'data/deployment'
    target = Path(module.prepare(directory)['installer'])
    assert calls == [f'{module.UPSTREAM}/releases/download/{module.MILOCO_VERSION}/install.sh']
    target.write_bytes(b'existing modified file')
    with pytest.raises(ValueError, match='校验失败'):
        module.prepare(directory)
    assert target.read_bytes() == b'existing modified file' and len(calls) == 1


@pytest.mark.parametrize('body', [b'wrong digest same length!', b'', b'longer than the approved file'])
def test_invalid_download_never_publishes_installer(setup, tmp_path, monkeypatch, body):
    module, _ = setup
    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *_a, **_k: io.BytesIO(body))
    directory = tmp_path / 'data/deployment'
    with pytest.raises(ValueError, match='校验失败'):
        module.prepare(directory)
    assert not directory.exists()


def test_miloco_source_clones_once_and_refuses_a_modified_checkout(setup, tmp_path, monkeypatch):
    module, _ = setup
    upstream = tmp_path / 'fixture.git'
    (upstream / 'scripts').mkdir(parents=True)
    (upstream / 'scripts/install-guide.md').write_text('synthetic source')
    def git(*args):
        return module.subprocess.check_output(['git', '-C', str(upstream), *args], text=True)
    git('init', '-q')
    git('add', '.')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-qm', 'fixture')
    git('tag', module.MILOCO_VERSION)
    monkeypatch.setattr(module, 'UPSTREAM', (tmp_path / 'fixture').as_uri())
    monkeypatch.setattr(module, 'MILOCO_COMMIT', git('rev-parse', 'HEAD').strip())
    fresh = module.miloco_source()
    assert fresh['downloaded'] is True and fresh['installed'] is False
    assert module.miloco_source()['downloaded'] is False
    checkout = Path(fresh['source'])
    (checkout / 'scripts/install-guide.md').write_text('local edit')
    with pytest.raises(ValueError, match='本地改动'):
        module.miloco_source()
    assert (checkout / 'scripts/install-guide.md').read_text() == 'local edit'


def test_checked_in_release_matches_embodied_runtime():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('checked_in_miloco', root / 'scripts/setup-dependencies.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = json.loads((root / 'homeplane/embodied/runtime-manifest.json').read_text())
    assert module.MILOCO_VERSION == 'v' + runtime['miloco'] == 'v' + runtime['miloco_miot']

    lock = json.loads((root / 'docker/camera-sdk-lock.json').read_text())
    assert lock['version'] == runtime['miloco_miot']
    assert module.MILOCO_VERSION in lock['archive_url'] and module.MILOCO_VERSION in lock['license_url']
    license_file = root / 'docker/licenses/Xiaomi-Miloco-LICENSE.md'
    assert hashlib.sha256(license_file.read_bytes()).hexdigest() == lock['license_sha256']

def test_wrapper_rejects_changed_bytes_before_help_and_removes_private_copy(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/install-miloco.sh'
    payload = tmp_path / 'changed-install.sh'
    payload.write_text('echo unexpected > ran-installer\n')
    result = subprocess.run([str(script), str(payload), '--help'], cwd=tmp_path,
                            env=dict(os.environ, TMPDIR=str(tmp_path)), capture_output=True, text=True)
    assert result.returncode != 0 and '校验失败' in result.stderr
    assert list(tmp_path.iterdir()) == [payload]
