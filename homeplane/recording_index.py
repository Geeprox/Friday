"""只读录像文件名和元数据，隔离进程只加载标准库和归档文件校验逻辑。"""
import heapq
import json
import os
import re
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import chain, count

from .archive_worker import open_beneath, root_handle, signature

FOLDER = re.compile(r"XiaomiCamera_[0-9]{2}_[A-Fa-f0-9]{12}")
FILE = re.compile(r"[0-9]{2}_([0-9]{14})_([0-9]{14})\.(?:mp4|mov)", re.I)


INDEX_TTL = 60
INDEX_MESSAGE_LIMIT = 1_048_576


def _directory_stamp(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def listing(root, selected=None, date=None, limit=80, *, only_selected=False, directory_index=None):
    with ExitStack() as stack:
        fd = root_handle(root)
        stack.callback(os.close, fd)
        if only_selected:
            if not isinstance(selected, str) or not FOLDER.fullmatch(selected):
                raise ValueError("invalid_recording_folder")
            names = [selected]
        else:
            with os.scandir(fd) as entries:
                names = [e.name for e in entries if FOLDER.fullmatch(e.name) and e.is_dir(follow_symlinks=False)][:8]
        folders, handles = [], {}
        for folder in sorted(names):
            if not selected or selected == folder:
                try:
                    sub = open_beneath(fd, folder, directory=True)
                except FileNotFoundError:
                    if only_selected:
                        continue
                    raise
                handles[folder] = sub
                stack.callback(os.close, sub)
            folders.append(folder)

        # 每个目录独立枚举，所有线程共用本次浏览的条目上限。
        counter = count(1)

        def candidates(folder):
            sub = handles[folder]
            stamp = _directory_stamp(sub)
            previous = directory_index.get(folder) if directory_index is not None else None
            reuse = previous and previous["stamp"] == stamp and 0 <= time.time() - previous["at"] < INDEX_TTL
            with ExitStack() as scope:
                if reuse:
                    names = previous["names"]
                else:
                    entries = scope.enter_context(os.scandir(sub))
                    names = (entry.name for entry in entries)
                    snapshot = dict(at=time.time(), stamp=stamp, names=[])
                for name in names:
                    if next(counter) > 20000:
                        return
                    match = FILE.fullmatch(name) if name else None
                    # 不记录无关文件名，空占位保留原有遍历预算。命中后仍校验格式和日期。
                    if not reuse and directory_index is not None:
                        snapshot["names"].append(name if match else None)
                    if match and (not date or match[1][:8] == date):
                        yield match[1], folder, name, match[2]
            if not reuse and directory_index is not None:
                if stamp == _directory_stamp(sub):
                    directory_index[folder] = snapshot
                else:
                    directory_index.pop(folder, None)

        def latest(folder):
            return heapq.nlargest(limit, candidates(folder))

        def metadata(item):
            start, folder, name, end = item
            # 只查已固定目录下的单个文件名，不跟随链接。播放前仍独立打开并复核签名。
            try:
                info = os.stat(name, dir_fd=handles[folder], follow_symlinks=False)
            except OSError:
                return None
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                return dict(folder=folder, name=name, recorded_start=start, recorded_end=end,
                            size=info.st_size, revision=signature(info))
            return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            newest = heapq.nlargest(limit, chain.from_iterable(pool.map(latest, handles)))
            files = [row for row in pool.map(metadata, newest) if row]
        visited = min(20001, next(counter) - 1)
        if directory_index is not None:
            for name in list(directory_index):
                if visited > 20000 or name not in folders:
                    del directory_index[name]
            if sum(len(item["names"]) for item in directory_index.values()) > 20000:
                directory_index.clear()
        return dict(folders=folders, files=files, visited=visited, partial=visited > 20000)


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.read(INDEX_MESSAGE_LIMIT))
        index = request.get("index", {})
        result = listing(request["root"], request.get("folder"), request.get("date"),
                         only_selected=request.get("only_selected") is True, directory_index=index)
        print(json.dumps(dict(result, index=index), separators=(",", ":")))
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit(1)
