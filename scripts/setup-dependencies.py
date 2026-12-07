#!/usr/bin/env python3
"""核对 Friday 依赖并准备小米官方 Miloco 安装文件。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = 'https://github.com/XiaoMi/xiaomi-miloco'
MILOCO_VERSION = 'v2026.10.16'
MILOCO_COMMIT = 'a48c1812562e786806647ca06abf02c0a3226485'
INSTALLER_URL = f'{UPSTREAM}/releases/download/{MILOCO_VERSION}/install.sh'
INSTALLER_SIZE = 162491
INSTALLER_SHA256 = 'a7b4caa9a25d67fcec62c416afb9ac2d613649708cc9985e91ed68fd9651cc66'


def plan():
    cli = shutil.which('miloco-cli') or (Path.home() / '.local/bin/miloco-cli')
    tools = {name: bool(shutil.which(name)) for name in ('uv', 'node', 'git', 'docker')}
    return {'python': platform.python_version(), 'os': platform.system(), 'tools': tools,
            'simulator': {'requires': ['python', 'uv']},
            'miloco': {'version': MILOCO_VERSION, 'commit': MILOCO_COMMIT,
                       'upstream': UPSTREAM, 'agent_platforms': ['openclaw', 'hermes'],
                       'cli_available': Path(cli).is_file() and os.access(cli, os.X_OK),
                       'installer_sha256': INSTALLER_SHA256,
                       'guide': f'{UPSTREAM}/blob/{MILOCO_COMMIT}/scripts/install-guide.md'},
            'device_discovery': '已授权米家家庭目录和 MIoT 规格',
            'service_connectivity': 'not_probed', 'services_started': False,
            'credentials_collected': False}


def private_path(path):
    data = ROOT / 'data'
    if (not path.is_absolute() or not path.is_relative_to(data) or '..' in path.parts
            or any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(data))):
        raise ValueError('准备目录须在本项目的私有 data 下')
    return path


def installer_bytes(stream):
    data = stream.read(INSTALLER_SIZE + 1)
    if len(data) != INSTALLER_SIZE or hashlib.sha256(data).hexdigest() != INSTALLER_SHA256:
        raise ValueError(f'Miloco {MILOCO_VERSION} 安装器校验失败')
    return data


def prepare(directory, installer=None):
    target = private_path(directory / 'miloco' / MILOCO_VERSION / 'install.sh')
    supplied = None
    if installer is not None:
        with installer.open('rb') as stream:
            supplied = installer_bytes(stream)
    if target.exists():
        with target.open('rb') as stream:
            installer_bytes(stream)
    else:
        if supplied is None:
            with urllib.request.urlopen(INSTALLER_URL, timeout=30) as stream:
                supplied = installer_bytes(stream)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent) as temp:
            temp.write(supplied)
            temp.flush()
            try:
                os.link(temp.name, target)
            except FileExistsError:
                with target.open('rb') as stream:
                    installer_bytes(stream)
    return {'prepared': True, 'installer': str(target), 'version': MILOCO_VERSION,
            'sha256': INSTALLER_SHA256, 'installed': False, 'services_started': False}


def miloco_source():
    target = private_path(ROOT / 'data/upstream' / f'miloco-{MILOCO_VERSION}')

    def check(checkout):
        head = subprocess.check_output(['git', '-C', checkout, 'rev-parse', 'HEAD'], text=True).strip()
        dirty = subprocess.check_output(['git', '-C', checkout, 'status', '--porcelain'], text=True)
        if head != MILOCO_COMMIT or dirty or not (checkout / 'scripts/install-guide.md').is_file():
            raise ValueError('米家源码目录版本不符或已有本地改动')

    downloaded = False
    if not target.exists():
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            checkout = Path(tmp) / 'source'
            subprocess.run(['git', 'clone', '--depth', '1', '--branch', MILOCO_VERSION,
                            UPSTREAM + '.git', str(checkout)], check=True)
            check(checkout)
            try:
                checkout.rename(target)
                downloaded = True
            except OSError:
                if not target.is_dir():
                    raise
    check(target)
    return {'source': str(target), 'version': MILOCO_VERSION, 'commit': MILOCO_COMMIT,
            'downloaded': downloaded, 'installed': False, 'services_started': False}


def main():
    global ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['plan', 'prepare', 'miloco-source', 'verify-installer'],
                        nargs='?', default='plan')
    parser.add_argument('--project', type=Path, default=ROOT, help='已下载的 Friday 项目目录')
    parser.add_argument('--directory', type=Path, help='项目 data 内的安装文件目录')
    parser.add_argument('--installer', type=Path, help='已经下载的官方 install.sh')
    args = parser.parse_args()
    ROOT = args.project.resolve()
    if not (ROOT / 'homeplane').is_dir():
        parser.error('请用 --project 指定 Friday 项目目录')
    try:
        if args.operation == 'plan':
            result = plan()
        elif args.operation == 'miloco-source':
            result = miloco_source()
        elif args.operation == 'verify-installer':
            if args.installer is None:
                parser.error('请用 --installer 指定官方 install.sh')
            with args.installer.open('rb') as stream:
                installer_bytes(stream)
            result = {'verified': True, 'version': MILOCO_VERSION}
        else:
            directory = (args.directory or ROOT / 'data/deployment').absolute()
            result = prepare(directory, args.installer)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
