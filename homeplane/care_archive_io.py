"""独立进程复制看护原片，网络磁盘 I/O 不占用取流或控制线程。"""

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from errno import EEXIST, EINVAL, ENOENT, ENOTEMPTY, ENOTSUP
from pathlib import Path

from .archive_worker import open_beneath, root_handle, signature


CHUNK_BYTES = 1024 * 1024


@contextmanager
def owned_fd(fd):
    try:
        yield fd
    finally:
        os.close(fd)


def digest(fd, output=None):
    sha = hashlib.sha256()
    while chunk := os.read(fd, CHUNK_BYTES):
        sha.update(chunk)
        if output is not None:
            view = memoryview(chunk)
            while view:
                view = view[os.write(output, view):]
    return sha.hexdigest()


def check_permanent_root(target, rolling):
    root = Path(target)
    if any(root.is_relative_to(Path(path)) for path in rolling):
        raise ValueError("care_target_inside_rolling_archive")
    if sys.platform == "darwin" and root.is_relative_to("/Volumes"):
        mounts = subprocess.run(
            ["/sbin/mount"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, check=True, timeout=3,
        ).stdout
        paths = [Path(match.group(1)) for line in mounts.splitlines()
                 if (match := re.fullmatch(r".+ on (/.+) \(.+\)", line))]
        if not any(path.is_relative_to("/Volumes") and root.is_relative_to(path) for path in paths):
            raise ValueError("care_target_unavailable")
    with owned_fd(root_handle(target)) as fd:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("care_target_unavailable")
    return {"status": "ready"}


@contextmanager
def event_folder(root, relative, *, create_root=False):
    parts = Path(relative).parts
    if (len(parts) != 3 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0])
            or not re.fullmatch(r"[0-9a-f]{32}", parts[1])
            or not re.fullmatch(r"[A-Za-z0-9_]+-[0-9a-f]{64}\.(?:mp4|mov|mkv)", parts[2])):
        raise ValueError("care_original_invalid_destination")
    with ExitStack() as stack:
        if create_root:
            parent = stack.enter_context(owned_fd(root_handle(str(Path(root).parent))))
            root_name = Path(root).name
            try:
                os.mkdir(root_name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            fd = stack.enter_context(owned_fd(open_beneath(parent, root_name, directory=True)))
        else:
            fd = stack.enter_context(owned_fd(root_handle(root)))
        for part in parts[:2]:
            try:
                os.mkdir(part, dir_fd=fd)
            except FileExistsError:
                pass
            fd = stack.enter_context(owned_fd(open_beneath(fd, part, directory=True)))
        yield fd, parts[2]


def sync_directory(fd):
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in {EINVAL, ENOTSUP}:  # 部分 SMB 服务不支持目录 fsync。
            raise


def file_digest(directory, filename):
    with owned_fd(open_beneath(directory, filename)) as fd:
        return digest(fd)


def assert_digest(actual, expected, reason):
    if actual != expected:
        raise ValueError(reason)


def copy_to_folder(source, directory, filename, source_signature, expected_hash):
    temp = f".{filename}.care-part"
    # 同一目标的重试复用临时文件，锁随进程终止自动释放。
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with owned_fd(os.open(temp, flags, 0o666, dir_fd=directory)) as partial:
        if not stat.S_ISREG(os.fstat(partial).st_mode):
            raise ValueError("care_original_invalid_destination")
        fcntl.flock(partial, fcntl.LOCK_EX | fcntl.LOCK_NB)
        renamed = False
        try:
            # 上次可能在最终发布后、记回执前退出。
            try:
                previous_hash = file_digest(directory, filename)
            except FileNotFoundError:
                previous_hash = None
            if previous_hash is not None:
                source_hash = expected_hash or digest(source)
                assert_digest(previous_hash, source_hash, "care_original_destination_conflict")
            else:
                os.ftruncate(partial, 0)
                source_hash = digest(source, partial)
                if expected_hash:
                    assert_digest(source_hash, expected_hash, "care_original_source_changed")
                os.fsync(partial)
                os.lseek(partial, 0, os.SEEK_SET)
                assert_digest(digest(partial), source_hash, "care_original_readback_failed")
            if source_signature:
                assert_digest(signature(os.fstat(source)), source_signature, "care_original_source_changed")
            if previous_hash is None:
                os.rename(temp, filename, src_dir_fd=directory, dst_dir_fd=directory)
                renamed = True
            sync_directory(directory)
            assert_digest(file_digest(directory, filename), source_hash, "care_original_readback_failed")
            return source_hash
        finally:
            if not renamed:
                os.unlink(temp, dir_fd=directory)


def copy_original(source_root, source_path, target_root, target_path, *,
                  source_signature=None, expected_hash=None, rolling=None):
    if bool(source_signature) == bool(expected_hash):
        raise ValueError("care_original_invalid_job")
    if rolling is not None:
        check_permanent_root(target_root, rolling)
    with ExitStack() as stack:
        root = stack.enter_context(owned_fd(root_handle(source_root)))
        source = stack.enter_context(owned_fd(open_beneath(root, source_path)))
        before = os.fstat(source)
        if not before.st_size or (source_signature and signature(before) != source_signature):
            raise ValueError("care_original_source_changed")
        folder, filename = stack.enter_context(event_folder(target_root, target_path, create_root=rolling is None))
        sha = copy_to_folder(source, folder, filename, source_signature, expected_hash)
        return {"sha256": sha, "size_bytes": before.st_size}


def staged_receipt(root, relative, size_bytes):
    """只恢复已原子落盘的本机文件，未完成的临时文件不会进入目录。"""
    try:
        with owned_fd(root_handle(root)) as folder, owned_fd(open_beneath(folder, relative)) as fd:
            before = os.fstat(fd)
            if before.st_size != size_bytes:
                raise ValueError("care_original_readback_failed")
            sha = digest(fd)
            assert_digest(signature(os.fstat(fd)), signature(before), "care_original_source_changed")
            return {"sha256": sha, "size_bytes": size_bytes}
    except FileNotFoundError:
        return {}


def discard_candidate(root, relative, expected_hash, size_bytes):
    """清理归档器自己的未入选候选副本。"""
    try:
        with event_folder(root, relative, create_root=False) as (directory, filename):
            current = staged_receipt(root, relative, size_bytes)
            if current:
                if expected_hash and current["sha256"] != expected_hash:
                    raise ValueError("care_original_source_changed")
                os.unlink(filename, dir_fd=directory)
            temp = f".{filename}.care-part"
            try:
                with owned_fd(os.open(temp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)) as partial:
                    if not stat.S_ISREG(os.fstat(partial).st_mode):
                        raise ValueError("care_original_invalid_destination")
                    fcntl.flock(partial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        return {}
    day, event, _ = Path(relative).parts
    try:
        with owned_fd(root_handle(root)) as home:
            with owned_fd(open_beneath(home, day, directory=True)) as day_folder:
                os.rmdir(event, dir_fd=day_folder)
            os.rmdir(day, dir_fd=home)
    except OSError as exc:
        if exc.errno not in (ENOENT, ENOTEMPTY, EEXIST):
            raise
    return {}


def main():
    try:
        request = json.loads(sys.stdin.buffer.read(16385))
        operation = request.pop("operation")
        if operation == "validate":
            result = check_permanent_root(**request)
        elif operation == "copy":
            result = copy_original(**request)
        elif operation == "recover":
            result = staged_receipt(**request)
        elif operation == "discard":
            result = discard_candidate(**request)
        else:
            raise ValueError("care_original_invalid_job")
    except (OSError, subprocess.SubprocessError):
        result = {"error": "care_original_io_unavailable"}
    except (TypeError, ValueError) as exc:
        code = str(exc)
        result = {"error": code if re.fullmatch(r"care_[a-z_]+", code) else "care_original_invalid_job"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
