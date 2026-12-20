"""为家庭回看保留当前目录、短期读取授权和受保护的预览。"""

import asyncio
import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from .archive_playback import SESSION_BUDGET, ArchiveReader, byte_range
from .archive_privacy_previews import PrivacyPreviews
from .media_tools import ffprobe_executable
from .recording_index import FILE, FOLDER, INDEX_MESSAGE_LIMIT, INDEX_TTL, RECHECK_TTL, directory_seal
from .runtime_log import observe, stage_span
from .worker_runtime import module_command
from .shared_reads import SharedReads


@dataclass
class RecordingLease:
    binding: dict
    context: str
    deadline: float
    remaining: int = SESSION_BUDGET
    revoked: bool = False
    privacy_protected: bool = False
    privacy_preview_generated: bool = False


def _references(rows, root, context, previous):
    """严格匹配已核验的文件，准备中的保护预览也依赖对象本身保持不变。"""
    by_path = {(v["folder"], v["name"]): k for k, v in previous.items()}
    files = {}
    for row in rows:
        item = dict(row, root=root, context=context)
        ref = by_path.get((row["folder"], row["name"]))
        if ref and previous[ref] == item:
            files[ref] = previous[ref]
        else:
            ref = secrets.token_hex(16)
            files[ref] = item
        row["id"] = ref
    return files


async def _read_listing(proc, request, publish):
    data = json.dumps(request).encode()
    if not request["preview"]:
        out, _ = await proc.communicate(data)
    else:
        proc.stdin.write(data)
        await proc.stdin.drain()
        proc.stdin.close()
        page = json.loads(await proc.stdout.readline())
        if page.get("provisional"):
            publish(page)
            page = json.loads(await proc.stdout.readline())
        if await proc.wait():
            raise ValueError("recordings_unavailable")
        return page
    if len(out) > INDEX_MESSAGE_LIMIT or proc.returncode:
        raise ValueError("recordings_unavailable")
    return json.loads(out)


class Recordings:
    def __init__(self, archive, *, directory=None, privacy=None, range_launcher=None):
        self.archive = archive
        self.files, self.leases = {}, {}
        self._index_scope, self._directory_index = None, {}
        self._index_expiry = None
        self.lock = asyncio.Lock()
        self._listings = SharedReads()
        self._reaping = None
        self._subscribers = {}
        self._early = {}
        self._recent = None
        directory = (
            Path(directory) if directory is not None else archive.settings.path.parent / "recording-previews"
        )
        self.privacy = privacy or PrivacyPreviews(directory, config=directory.parent / "archive-privacy.json")
        self.range_launcher = range_launcher or asyncio.create_subprocess_exec
        self.readers = set()
        self.closed = False
        self.maintenance = None

    def _capture_folder(self, camera, context):
        matches = [
            row for row in context["cameras"]
            if row.get("capture_camera_id") == camera
            and row.get("source_binding_current") is True
            and row.get("capture_binding_current") is True
        ]
        capture = next((row for row in context["capture_cameras"] if row["id"] == camera), None)
        if len(matches) != 1 or capture is None:
            raise ValueError("recording_camera_mapping_required")
        profile = next((row for row in self.archive.profiles() if row["id"] == matches[0]["id"]), {})
        folder = profile.get("relative_directory")
        if not isinstance(folder, str) or not FOLDER.fullmatch(folder):
            raise ValueError("recording_camera_mapping_required")
        return folder, capture

    def _forget_index(self):
        if self._index_expiry is not None:
            self._index_expiry.cancel()
            self._index_expiry = None
        self._index_scope, self._directory_index = None, {}

    @observe("archive.listing")
    async def browse(self, folder=None, date=None, *, camera=None, refresh=False, preview=None):
        if self.closed:
            raise ValueError("archive_playback_expired")
        if folder is not None and not FOLDER.fullmatch(folder):
            raise ValueError("invalid_recording_folder")
        if date is not None and not re.fullmatch(r"[0-9]{8}", date):
            raise ValueError("invalid_recording_date")
        state = self.archive.context()
        context = state["fingerprint"]
        capture = None
        if camera is not None:
            folder, capture = self._capture_folder(camera, state)
        root = await self.archive._root()
        self.archive._check(context)
        if self.closed:
            raise ValueError("archive_playback_expired")
        key = (context, root, folder, date, camera, refresh)
        listeners = self._subscribers.setdefault(key, set())
        if preview is not None and not folder and not camera:
            listeners.add(preview)
        try:
            result = await self._listings.run(
                lambda: self._browse(root, context, folder, date, capture, refresh, listeners), key=key)
            self.archive._check(context)
            if self.closed:
                raise ValueError("archive_playback_expired")
            return result
        finally:
            listeners.discard(preview)
            if not listeners and self._subscribers.get(key) is listeners:
                del self._subscribers[key]

    def _lookup(self, ref):
        return self.files.get(ref) or self._early.get(ref)

    async def _browse(self, root, context, folder, date, capture, refresh, listeners):
        queued = self.lock.locked()
        async with self.lock:
            if self._reaping and not self._reaping.done():
                raise ValueError("recordings_unavailable")
            if queued and await self.archive._root() != root:
                raise ValueError("archive_source_changed_or_unavailable")
            self.archive._check(context)
            scope = (context, root)
            # 切换筛选可能被取消。上次通过校验的同源索引保留原到期时间，直到新结果交付。
            if refresh or scope != self._index_scope:
                self._forget_index()
            index = self._directory_index
            recent = None
            if self._recent:
                source, at, seal = self._recent
                if refresh or source != scope or not 0 <= time.time() - at < RECHECK_TTL:
                    self._recent = None
                elif not index and not folder and not date:
                    recent = dict(at=at, seal=seal, rows=[(r["folder"], r["name"], r["revision"])
                                                         for r in self.files.values()])
            self._early.clear()
            prior = {} if refresh else self.files

            def page(result):
                return dict(connected=True, **result, clock_basis="recorder_filename",
                            read_only=True, context_fingerprint=context)

            def publish(result):
                if not listeners or self.closed:
                    return
                self.archive._check(context)
                self._early = _references(result["files"], root, context, prior)
                for listener in listeners:
                    if not listener.done():
                        listener.set_result(page(result))

            proc = await asyncio.create_subprocess_exec(
                *module_command("homeplane.recording_index"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=INDEX_MESSAGE_LIMIT,
            )
            try:
                request = dict(root=root, folder=folder, date=date, only_selected=capture is not None,
                               index=index, recent=recent, preview=bool(listeners))
                result = await asyncio.wait_for(_read_listing(proc, request, publish), 25)
                self.archive._check(context)
                if self.closed:
                    raise ValueError("archive_playback_expired")
                if capture is not None:
                    if folder not in result["folders"]:
                        raise ValueError("recording_camera_folder_unavailable")
                    result["folders"] = [folder]
                    result["camera"] = capture
                self._forget_index()
                self._directory_index = result.pop("index")
                self._index_scope = scope
                if self._directory_index:
                    self._index_expiry = asyncio.get_running_loop().call_later(INDEX_TTL, self._forget_index)
                if not result.pop("rechecked", False):
                    self._recent = None
                    if (not folder and not date and not result.get("partial") and len(result["files"]) == 80
                            and self._directory_index and set(result["folders"]) == self._directory_index.keys()):
                        at = min(v["at"] for v in self._directory_index.values())
                        seal = directory_seal({k: v["stamp"] for k, v in self._directory_index.items()})
                        self._recent = scope, at, seal
                self.files = _references(result["files"], root, context, prior | self._early)
                # 首批中排在全局前 80 以外的片段仍可继续播放，不参与下一轮整页复核。
                final = {(v["folder"], v["name"]) for v in self.files.values()}
                self._early = {k: v for k, v in self._early.items() if (v["folder"], v["name"]) not in final}
                return page(result)
            except BaseException:
                self._early.clear()
                raise
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    # SMB 卡在系统调用时，等待回收不能无限占住请求，也不能继续堆积扫描进程。
                    self._reaping = asyncio.create_task(proc.wait())
                    await asyncio.wait((self._reaping,), timeout=.5)

    def valid(self, lease):
        if self.closed or lease.revoked or time.monotonic() >= lease.deadline:
            raise ValueError("archive_playback_expired")
        self.archive._check(lease.context)

    def protected_preview(self, token):
        """Only a completed protected lease can cross the desktop media guard."""
        lease = self.leases.get(token)
        if lease is None or not self.privacy.owns(lease.binding):
            return False
        try:
            self.valid(lease)
        except (ValueError, OSError, RuntimeError):
            return False
        return lease.privacy_protected is True and lease.privacy_preview_generated is True

    def prune(self):
        for token, lease in list(self.leases.items()):
            try:
                self.valid(lease)
            except ValueError:
                self.revoke(token)

    async def _maintain(self):
        while not self.closed:
            await asyncio.sleep(15)
            self.prune()

    async def prepare(self, ref, offset_seconds=0):
        with stage_span("archive.playback"):
            if type(offset_seconds) not in (int, float) or not math.isfinite(offset_seconds) or not 0 <= offset_seconds < 600:
                raise ValueError("recording_invalid_offset")
            if self.closed:
                raise ValueError("archive_playback_expired")
            self.prune()
            item = self._lookup(ref)
            if item is None or not FOLDER.fullmatch(item["folder"]) or not FILE.fullmatch(item["name"]):
                raise ValueError("recording_refresh_required")
            context = self.archive.context()["fingerprint"]
            if item.get("context") != context:
                raise ValueError("archive_context_changed")
            source_root = await self.archive._root()
            self.archive._check(context)
            if source_root != item["root"]:
                raise ValueError("archive_source_changed_or_unavailable")
            path = item["folder"] + "/" + item["name"]
            info = await self.archive.runner(
                source_root,
                "playback-info",
                dict(path=path, ffprobe=ffprobe_executable(), offset_seconds=0),
            )
            self.archive._check(context)
            if (
                info.get("status") != "readable"
                or not info.get("media_metadata_valid")
                or info.get("signature") != item["revision"]
                or info.get("media_start_seconds") != 0
            ):
                raise ValueError("archive_source_changed_or_unavailable")
            duration = info["duration_seconds"]
            if not 0 <= offset_seconds < duration:
                raise ValueError("recording_invalid_offset")
            window_duration = min(30, duration - offset_seconds)
            protected = await self.privacy.prepare(
                dict(
                    root=source_root,
                    path=path,
                    signature=item["revision"],
                    size_bytes=info["size_bytes"],
                    info=info,
                    preview_window=dict(start_seconds=offset_seconds, duration_seconds=window_duration),
                )
            )
            try:
                self.archive._check(context)
                if self.closed or self._lookup(ref) is not item:
                    raise ValueError("archive_context_changed")
                preview = await self.archive.runner(
                    protected["root"],
                    "playback-info",
                    dict(
                        path=protected["path"],
                        ffprobe=ffprobe_executable(),
                        offset_seconds=0,
                    ),
                )
                self.archive._check(context)
                if (
                    self.closed
                    or self._lookup(ref) is not item
                    or preview.get("status") != "readable"
                    or not preview.get("media_metadata_valid")
                    or preview.get("signature") != protected["signature"]
                    or preview.get("media_start_seconds") != 0
                    or abs(preview["duration_seconds"] - window_duration) > 0.15
                ):
                    raise ValueError("archive_privacy_unavailable")
                token = secrets.token_hex(24)
                self.leases[token] = RecordingLease(
                    protected,
                    context,
                    time.monotonic() + 300,
                    privacy_protected=True,
                    privacy_preview_generated=True,
                )
                if self.maintenance is None:
                    self.maintenance = asyncio.create_task(self._maintain())
                return dict(
                    url="/api/home/recordings/media/" + token,
                    token=token,
                    expires_in=300,
                    name=item["name"],
                    size=protected["size_bytes"],
                    duration_seconds=preview["duration_seconds"],
                    source_duration_seconds=duration,
                    media_start_seconds=offset_seconds,
                    privacy_protected=True,
                    privacy_mode=protected["privacy"],
                    privacy_preview_generated=True,
                    privacy_degraded_reason=protected["privacy_degraded_reason"],
                    original_modified=False,
                    original_copied=False,
                )
            except BaseException:
                self.privacy.release(protected["path"])
                raise

    async def media(self, token, header):
        with stage_span("archive.read"):
            lease = self.leases.get(token)
            if lease is None:
                raise ValueError("archive_playback_not_found")
            self.valid(lease)
            start, length, partial = byte_range(header or "bytes=0-", lease.binding["size_bytes"])
            if lease.remaining < length:
                raise ValueError("archive_playback_byte_budget")
            if len(self.readers) >= 2:
                raise ValueError("archive_playback_busy")
            lease.remaining -= length
            reader = ArchiveReader(self, lease, start, length, partial)
            self.readers.add(reader)
            try:
                await reader.open()
                return reader
            except BaseException:
                await reader.close()
                raise

    def revoke(self, token):
        with stage_span("archive.cancel"):
            lease = self.leases.pop(token, None)
            if lease:
                lease.revoked = True
                self.privacy.release(lease.binding["path"])
                for reader in list(self.readers):
                    if reader.lease is lease:
                        asyncio.create_task(reader.close())
            return dict(status="revoked", original_modified=False)

    async def close(self):
        with stage_span("archive.close"):
            self.closed = True
            await self._listings.close()
            if self.maintenance is not None:
                self.maintenance.cancel()
                await asyncio.gather(self.maintenance, return_exceptions=True)
            for token in list(self.leases):
                self.revoke(token)
            for reader in list(self.readers):
                await reader.close()
            self.files.clear()
            self._early.clear()
            self._recent = None
            self._forget_index()
            await self.privacy.close()
