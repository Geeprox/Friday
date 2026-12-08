"""自动归档重点事件原片。源端扫描和永久目录复制独立重试。"""

import asyncio
import json
import logging
import os
import re
import signal
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from .archive_contracts import ArchiveResolveRequest, ArchiveSegmentRef, ArchiveTimeRange
from .archive_index import interval_gaps
from .care_live import earlier_live_window, live_bindings, overlaps, prune_live
from .embodied.care_activity import ActivityInbox
from .embodied.care_buffer import RETAIN_SECONDS, buffer_path, recover_live
from .embodied.safety_storage import SafetyStorageBusy
from .worker_runtime import module_command

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 5
COVERAGE_LEAD_SECONDS = 15
COVERAGE_TAIL_SECONDS = 15


async def run_io(operation, **payload):
    process = await asyncio.create_subprocess_exec(
        *module_command("homeplane.care_archive_io"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    try:
        try:
            async with asyncio.timeout(90 if operation == "copy" else 6):
                output, _ = await process.communicate(json.dumps(dict(operation=operation, **payload)).encode())
        except TimeoutError:
            raise ValueError("care_original_io_timeout") from None
        if process.returncode:
            raise ValueError("care_original_io_unavailable")
        result = json.loads(output)
        if "error" in result:
            raise ValueError(result["error"])
        return result
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def problem(exc, fallback="care_original_io_unavailable"):
    value = str(exc)
    return value if re.fullmatch(r"(?:care|archive)_[a-z_]+", value) else fallback


def time_range(captured):
    return ArchiveTimeRange(
        start=datetime.fromtimestamp(captured - COVERAGE_LEAD_SECONDS, UTC),
        end=datetime.fromtimestamp(captured + COVERAGE_TAIL_SECONDS, UTC),
    )


def readable_local_original(path):
    try:
        return path.resolve(strict=True) == path and path.is_file()
    except (OSError, RuntimeError):
        return False


class CareOriginalArchive:
    def __init__(self, archive, directory, *, clock=time.time, worker=run_io):
        self.archive, self.clock, self.worker = archive, clock, worker
        self.local_root = directory / "care-originals"
        self.database = directory / "care-archive.sqlite"
        self.live_root = buffer_path(self.database)
        self.activity = ActivityInbox(directory)
        self.next_prune = 0
        self.earlier_window = None
        # ASGI 可在与构造应用不同的线程启动，读写仍由同一个事件循环调度。
        self.db = sqlite3.connect(self.database, check_same_thread=False)
        os.chmod(self.database, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS care_destination (key INTEGER PRIMARY KEY, path TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS care_events (
            id TEXT PRIMARY KEY, captured REAL NOT NULL, event TEXT NOT NULL,
            scan_after REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
            source_state TEXT, complete INTEGER NOT NULL DEFAULT 0, disposition TEXT NOT NULL DEFAULT 'retained'
          );
          CREATE INDEX IF NOT EXISTS care_captured ON care_events (captured);
          CREATE INDEX IF NOT EXISTS care_scan_due ON care_events (complete, scan_after);
          CREATE TABLE IF NOT EXISTS care_parts (
            event_id TEXT NOT NULL, ref TEXT NOT NULL, path TEXT NOT NULL,
            content_hash TEXT, evidence TEXT NOT NULL, rolling TEXT NOT NULL,
            publish_after REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
            destination TEXT, publish_error TEXT, PRIMARY KEY(event_id, ref)
          );
          CREATE INDEX IF NOT EXISTS care_publish_due ON care_parts (destination, publish_after);
        """)
        if "disposition" not in {column[1] for column in self.db.execute("PRAGMA table_info(care_events)")}:
            with self.db:
                self.db.execute("ALTER TABLE care_events ADD COLUMN disposition TEXT NOT NULL DEFAULT 'retained'")
        self.recordings = self.storage_io = None
        self.tasks = []
        self.restore_tasks = {}
        self.last_error = {}

    def attach(self, recordings, storage_io):
        self.recordings, self.storage_io = recordings, storage_io

    def start(self):
        if not self.tasks and self.recordings is not None:
            operations = (self.collect, self.collect_rolling, self.publish)
            self.tasks = [asyncio.create_task(self._loop(operation)) for operation in operations]

    async def close(self):
        tasks = [*self.tasks, *self.restore_tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.db.close()

    def destination(self):
        row = self.db.execute("SELECT path FROM care_destination WHERE key=1").fetchone()
        return row["path"] if row else None

    def rolling_paths(self, root):
        # 根目录本身不能用作永久路径。允许同一共享中独立的兄弟目录。
        return [str(Path(root) / profile["relative_directory"]) for profile in self.archive.profiles()]

    async def _current_rolling(self):
        try:
            root = await self.archive._root()
        except (ValueError, OSError):
            return None, []
        return root, self.rolling_paths(root)

    async def configure(self, path):
        if path:
            target = Path(path)
            if not target.is_absolute() or str(target) != path or ".." in target.parts:
                raise ValueError("care_target_absolute_path_required")
            root, folders = await self._current_rolling()
            if root and target == Path(root):
                raise ValueError("care_target_inside_rolling_archive")
            await self.worker("validate", target=path, rolling=[str(self.live_root), str(self.local_root), *folders])
        with self.db:
            if not path:
                self.db.execute("DELETE FROM care_destination WHERE key=1")
            else:
                self.db.execute("INSERT OR REPLACE INTO care_destination VALUES (1,?)", (path,))
                self.db.execute("UPDATE care_events SET scan_after=0 WHERE complete=0")
                self.db.execute("UPDATE care_parts SET publish_after=0 WHERE destination IS NULL")

    async def _loop(self, operation):
        while True:
            try:
                await operation()
                self.last_error.pop(operation.__name__, None)
            except (OSError, ValueError, sqlite3.Error, SafetyStorageBusy) as exc:
                code = problem(exc)
                if self.last_error.get(operation.__name__) != code:
                    LOGGER.warning("看护原片任务 %s 暂停后重试，%s", operation.__name__, code)
                self.last_error[operation.__name__] = code
            await asyncio.sleep(POLL_SECONDS)

    def hold_review(self, event):
        # 在推理以前固定原码流来源。保留状态由复核作业推进。
        with self.db:
            self.db.execute("""
                INSERT OR IGNORE INTO care_events (id,captured,event,disposition) VALUES (?,?,?,'held')
            """, (event["id"], event["captured_at"], json.dumps(event, ensure_ascii=False)))

    def finish_review(self, identifier, event=None):
        with self.db:
            if event is None:
                self.db.execute("UPDATE care_events SET disposition='discarded' WHERE id=? AND disposition='held'",
                                (identifier,))
            else:
                self.db.execute("""
                    UPDATE care_events SET event=?, disposition='retained', scan_after=0 WHERE id=?
                """, (json.dumps(event, ensure_ascii=False), identifier))

    async def _retire_candidates(self):
        rows = self.db.execute("""
            SELECT id,attempts FROM care_events WHERE disposition='discarded' AND scan_after<=? LIMIT 12
        """, (self.clock(),)).fetchall()
        for row in rows:
            event_id = row["id"]
            try:
                for part in self._parts(event_id):
                    original = ArchiveSegmentRef.model_validate_json(part["evidence"])
                    await self.worker("discard", root=str(self.local_root), relative=part["path"],
                                      expected_hash=part["content_hash"], size_bytes=original.size_bytes)
                    with self.db:
                        self.db.execute("DELETE FROM care_parts WHERE event_id=? AND ref=?", (event_id, part["ref"]))
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.last_error["retire_candidate"] = problem(exc)
                with self.db:
                    self.db.execute("UPDATE care_events SET scan_after=?, attempts=attempts+1 WHERE id=?",
                                    (self._retry_at(row["attempts"]), event_id))
            else:
                with self.db:
                    self.db.execute("DELETE FROM care_events WHERE id=? AND disposition='discarded'", (event_id,))
        if not self.db.execute("SELECT 1 FROM care_events WHERE disposition='discarded' LIMIT 1").fetchone():
            self.last_error.pop("retire_candidate", None)

    async def collect(self):
        if self.archive.simulated() or self.recordings is None:
            return
        now = self.clock()
        sweep = now >= self.next_prune
        cutoff = now - RETAIN_SECONDS
        protected = set()
        if sweep:
            await asyncio.to_thread(recover_live, self.live_root)
            self.earlier_window = await asyncio.to_thread(earlier_live_window, self.live_root, cutoff)
            if self.earlier_window is not None:
                # 复核先记录本机原片请求，再移除候选。按相同顺序读取两个库可覆盖转交时的清理。
                protected = await asyncio.to_thread(self._unclaimed_activity_sources, self.earlier_window)
        await self._retire_candidates()
        if self.destination():
            await self._accept_recording_requests()
        rows = self.db.execute(
            """SELECT * FROM care_events e WHERE e.complete=0 AND e.disposition<>'discarded' AND
               (e.captured>=? OR EXISTS (
                 SELECT 1 FROM care_parts p WHERE p.event_id=e.id AND p.content_hash IS NULL
                 AND json_extract(p.evidence,'$.time_basis')='friday_capture_reception'))
               ORDER BY e.captured DESC""",
            (cutoff - COVERAGE_TAIL_SECONDS,),
        ).fetchall()
        candidates = {row["id"]: row for row in rows}
        if self.earlier_window is not None:
            start, end = self.earlier_window
            for row in self.db.execute(
                """SELECT * FROM care_events WHERE complete=0 AND disposition<>'discarded'
                   AND captured>? AND captured<? ORDER BY captured DESC""",
                (start - COVERAGE_TAIL_SECONDS, end + COVERAGE_LEAD_SECONDS),
            ):
                candidates.setdefault(row["id"], row)
        for row in candidates.values():
            scanned = await self._collect_event(row, live=True)
            if sweep and not scanned:
                matches = await asyncio.to_thread(
                    live_bindings, self.live_root, json.loads(row["event"]), self._gaps(row, self._parts(row["id"])))
                protected.update(path for _, path in matches)
        if sweep:
            # 先将尚可读取的重点片段写入本机原片目录，再回收滚动文件。
            await asyncio.to_thread(prune_live, self.live_root, cutoff, protected)
            self.next_prune = self.clock() + 15

    def _unclaimed_activity_sources(self, period):
        start, end = period
        windows = {}
        for camera, context, session, captured in self.activity.recording_windows(
            start - COVERAGE_TAIL_SECONDS, end + COVERAGE_LEAD_SECONDS,
        ):
            windows.setdefault((camera, context, session), []).append(time_range(captured))
        protected = set()
        for (camera, context, session), ranges in windows.items():
            event = dict(camera=camera, camera_source_context=context, capture_session=session)
            protected.update(path for _, path in live_bindings(self.live_root, event, ranges))
        return protected

    async def _accept_recording_requests(self):
        store = self.recordings.store
        events, pending = await self.storage_io.call(store.pending_care_recordings)
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO care_events (id,captured,event) VALUES (?,?,?)",
                ((event["id"], event["captured_at"], json.dumps(event, ensure_ascii=False)) for event in events),
            )
        if pending:
            await self.storage_io.call(store.finish_care_recording_requests, pending)

    async def collect_rolling(self):
        if not self.destination() or self.archive.simulated() or self.recordings is None:
            return
        rows = self.db.execute(
            """SELECT * FROM care_events WHERE disposition='retained' AND complete=0 AND scan_after<=?
               ORDER BY scan_after,captured DESC LIMIT 4""",
            (self.clock(),),
        ).fetchall()
        for row in rows:
            await self._collect_event(row, live=False)

    def _parts(self, event_id):
        return self.db.execute("SELECT * FROM care_parts WHERE event_id=? ORDER BY path", (event_id,)).fetchall()

    def _retry_at(self, attempts):
        return self.clock() + min(3600, POLL_SECONDS * 2 ** min(attempts, 10))

    async def _collect_event(self, row, *, live):
        event_id = row["id"]
        event = json.loads(row["event"])
        state = row["source_state"]
        scanned = True
        try:
            for part in self._parts(event_id):
                if part["content_hash"]:
                    continue
                stage_is_live = json.loads(part["evidence"])["time_basis"] == "friday_capture_reception"
                if live == stage_is_live:
                    await self._recover_stage(part)
            gaps = self._gaps(row, self._parts(event_id))
            root, bindings = None, []
            if live and gaps:
                root = str(self.live_root)
                bindings = await asyncio.to_thread(live_bindings, self.live_root, event, gaps)
                if bindings:
                    state = "care_live_segment_sealed"
            elif gaps:
                lookup = self.recordings.references_for_event(event)
                state = lookup["code"]
                if len(lookup["recordings"]) == 1:
                    request = ArchiveResolveRequest.model_validate(lookup["recordings"][0]["request"])
                    report, root, bindings = await self.archive.original_bindings(request)
                    state = report.reason
                elif len(lookup["recordings"]) > 1:
                    state = "care_original_camera_mapping_ambiguous"
            # 另一来源可以在扫描期间补齐事件。只复制当前仍覆盖缺口的段。
            for segment, source in bindings:
                if overlaps(segment.time_range, self._gaps(row, self._parts(event_id))):
                    await self._stage(event_id, row["captured"], root, source, segment, live=live)
        except (ValueError, OSError) as exc:
            scanned = False
            state = problem(exc)
        complete = not self._gaps(row, self._parts(event_id))
        with self.db:
            self.db.execute("UPDATE care_events SET source_state=?, complete=? WHERE id=?",
                            (state, complete, event_id))
            if not live:
                self.db.execute("UPDATE care_events SET scan_after=?, attempts=attempts+1 WHERE id=?",
                                (self._retry_at(row["attempts"]), event_id))
        return scanned

    async def _stage(self, event_id, captured, root, source, segment, *, live=False):
        candidate = Path(source)
        day = datetime.fromtimestamp(captured, UTC).date().isoformat()
        relative = f"{day}/{event_id}/{candidate.stem}_{segment.file_signature}-{segment.media_ref}{candidate.suffix.lower()}"
        rolling = [root] if live else [root, *self.rolling_paths(root)]
        with self.db:
            # 先记录意图。原片发布后进程若退出，能直接从本机文件补回执。
            self.db.execute(
                """INSERT INTO care_parts (event_id,ref,path,evidence,rolling) VALUES (?,?,?,?,?)
                   ON CONFLICT(event_id,ref) DO UPDATE SET path=excluded.path, evidence=excluded.evidence,
                   rolling=excluded.rolling WHERE care_parts.content_hash IS NULL""",
                (event_id, segment.media_ref, relative, segment.model_dump_json(), json.dumps(rolling)),
            )
        receipt = await self.worker(
            "copy", source_root=root, source_path=source, source_signature=segment.file_signature,
            target_root=str(self.local_root), target_path=relative,
        )
        if receipt["size_bytes"] != segment.size_bytes:
            raise ValueError("care_original_source_changed")
        self._record_stage(event_id, segment.media_ref, receipt["sha256"])

    async def _recover_stage(self, part):
        evidence = ArchiveSegmentRef.model_validate_json(part["evidence"])
        receipt = await self.worker("recover", root=str(self.local_root), relative=part["path"],
                                    size_bytes=evidence.size_bytes)
        if receipt:
            self._record_stage(part["event_id"], part["ref"], receipt["sha256"])

    def _record_stage(self, event_id, media_ref, sha256):
        with self.db:
            self.db.execute("UPDATE care_parts SET content_hash=? WHERE event_id=? AND ref=?",
                            (sha256, event_id, media_ref))

    async def publish(self):
        destination = self.destination()
        if not destination or self.archive.simulated():
            return
        pending = self.db.execute(
            """SELECT p.* FROM care_parts p JOIN care_events e ON p.event_id=e.id
               WHERE e.disposition='retained' AND p.content_hash IS NOT NULL AND p.destination IS NULL
               AND p.publish_after<=? ORDER BY p.publish_after LIMIT 4""",
            (self.clock(),),
        ).fetchall()
        current_root, current_folders = await self._current_rolling() if pending else (None, [])
        for part in pending:
            if self.destination() != destination or self.archive.simulated():
                break
            try:
                # 使用当前映射，并保留源 NAS 不可达时仍可读到的旧目录约束。
                root, *rolling = json.loads(part["rolling"])
                if destination in (root, current_root):
                    raise ValueError("care_target_inside_rolling_archive")
                rolling.extend([str(self.live_root), str(self.local_root), *current_folders])
                await self.worker(
                    "copy", source_root=str(self.local_root), source_path=part["path"], expected_hash=part["content_hash"],
                    target_root=destination, target_path=part["path"], rolling=rolling,
                )
            except (ValueError, OSError) as exc:
                values = (None, problem(exc), self._retry_at(part["attempts"]))
            else:
                values = (destination, None, 0)
            with self.db:
                self.db.execute(
                    """UPDATE care_parts SET destination=?, publish_error=?, publish_after=?, attempts=attempts+1
                       WHERE event_id=? AND ref=?""", (*values, part["event_id"], part["ref"]),
                )

    def _gaps(self, row, parts):
        return interval_gaps(time_range(row["captured"]),
                             [ArchiveSegmentRef.model_validate_json(part["evidence"])
                              for part in parts if part["content_hash"]])

    def entries(self, start=None, end=None):
        if start is None:
            rows = self.db.execute("SELECT * FROM care_events WHERE disposition='retained' ORDER BY captured DESC LIMIT 100")
        else:
            rows = self.db.execute("""
                SELECT * FROM care_events WHERE disposition='retained' AND captured>=? AND captured<?
                ORDER BY captured DESC
            """, (start, end))
        result = []
        for row in rows:
            event = json.loads(row["event"])
            parts = self._parts(row["id"])
            item = {
                "event_id": row["id"], "captured_at": datetime.fromtimestamp(row["captured"], UTC).isoformat(),
                "camera_name": event.get("camera_name"), "kind": event.get("visual_kind", event["kind"]),
                "message": event.get("message"), "source_state": row["source_state"],
                "gaps": [gap.model_dump(mode="json") for gap in self._gaps(row, parts)],
                "segments": [self._media_links(row["id"], part) for part in parts if part["content_hash"]],
            }
            if isinstance(event.get("care_group"), dict):
                item["care_group"] = event["care_group"]
            result.append(item)
        return result

    @staticmethod
    def _media_links(event_id, part):
        url = f"/api/archive/care/{event_id}/{part['ref']}"
        codecs = set(json.loads(part["evidence"]).get("codecs", ()))
        native = part["path"].endswith(".mp4") and codecs in ({"h264"}, {"h264", "aac"})
        return {"ref": part["ref"], "saved_to_nas": bool(part["destination"]),
                "publish_error": part["publish_error"], "media_url": url,
                "preview_url": None if native else url + "/preview"}

    def report(self):
        return {"destination": self.destination(), "worker_running": bool(self.tasks) and not self.archive.simulated(),
                "worker_errors": list(self.last_error.values()), "events": self.entries()}

    def _timed_parts(self, event_id):
        for part in self._parts(event_id):
            if part["content_hash"]:
                segment = ArchiveSegmentRef.model_validate_json(part["evidence"])
                yield segment.time_range.start.timestamp(), segment.time_range.end.timestamp(), part

    def review_sources(self, event_id):
        return [(start, end, self.local_root / part["path"]) for start, end, part in self._timed_parts(event_id)]

    async def restore_preview_source(self, event_id, captured):
        clips = []
        for start, end, part in self._timed_parts(event_id):
            if part["destination"] and start <= captured < end:
                duration = min(end, captured + COVERAGE_TAIL_SECONDS) - max(start, captured - COVERAGE_LEAD_SECONDS)
                clips.append((duration, part))
        for _, part in sorted(clips, key=lambda item: item[0], reverse=True):
            try:
                await self._playable_part(part)
                return
            except ValueError:
                continue

    def _saved_part(self, event_id, media_ref):
        row = self.db.execute("""
            SELECT p.path,p.evidence,p.content_hash,p.destination,e.captured
            FROM care_parts p JOIN care_events e ON p.event_id=e.id
            WHERE e.disposition='retained' AND p.event_id=? AND p.ref=? AND p.content_hash IS NOT NULL
        """, (event_id, media_ref)).fetchone()
        if row is None:
            raise ValueError("care_original_unavailable")
        return row

    def local_media(self, event_id, media_ref):
        return self.local_root / self._saved_part(event_id, media_ref)["path"]

    async def playback_file(self, event_id, media_ref):
        return await self._playable_part(self._saved_part(event_id, media_ref))

    async def _playable_part(self, part):
        relative = part["path"]
        path = self.local_root / relative
        if await asyncio.to_thread(readable_local_original, path):
            return path
        if not part["destination"]:
            raise ValueError("care_original_unavailable")
        # 原片下载、预览和发送任务共用同一次取回。单个请求取消时，其他请求仍可等待该副本。
        task = self.restore_tasks.get(relative)
        if task is None:
            task = asyncio.create_task(self._restore_part(part, path), name="friday-care-restore")
            self.restore_tasks[relative] = task
        if await asyncio.shield(task):
            return path
        raise ValueError("care_original_unavailable")

    async def _restore_part(self, part, path):
        try:
            if not await asyncio.to_thread(readable_local_original, path):
                await self.worker(
                    "copy", source_root=part["destination"], source_path=part["path"],
                    target_root=str(self.local_root), target_path=part["path"], expected_hash=part["content_hash"],
                )
            return await asyncio.to_thread(readable_local_original, path)
        except (OSError, ValueError):
            return False
        finally:
            self.restore_tasks.pop(part["path"], None)

    async def playback_window(self, event_id, media_ref):
        part = self._saved_part(event_id, media_ref)
        segment = ArchiveSegmentRef.model_validate_json(part["evidence"]).time_range
        window = time_range(part["captured"])
        start, end = max(segment.start, window.start), min(segment.end, window.end)
        if start >= end:
            raise ValueError("care_original_unavailable")
        path = await self._playable_part(part)
        return path, (start - segment.start).total_seconds(), (end - start).total_seconds()
