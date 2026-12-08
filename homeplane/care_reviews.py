"""持久化候选复核作业，分离留证、推理和日报。"""

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .care_incidents import group_id, observation_scope
from .care_review_frames import sample_originals
from .care_review_provider import LocalReviewPriority, codex_review, local_posture_review, openai_review
from .embodied.camera_event_focus import (
    CAMERA_REVIEW_HOLD_SECONDS,
    CARE_MODEL_BASIS,
    CARE_MODEL_ROUTINE,
    CARE_MODEL_URGENT,
    CARE_TIMED_ROUTINE,
    EVENT_FOCUS_TAIL_SECONDS,
    important_kind,
)
from .embodied.camera_provenance import configured_camera_room
from .embodied.care_activity import ActivityInbox
from .embodied.safety_storage import SafetyStorageBusy
from .intelligence.budget import EnhancementUnavailable

LOGGER = logging.getLogger(__name__)
LIVE_CLOUD_HEAD_START_SECONDS = 2.
CLOUD_REVIEW_PENDING = "review_cloud_pending"


class ReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    activity_review: bool = True
    scene_review: bool = True
    recovery_advisor: bool = True
    openai_zdr: bool = False
    openai_model: str = Field(default="gpt-6.2-sol", pattern=r"^[A-Za-z0-9._:-]+$")
    codex_provider: Literal["ollama", "lmstudio", "llama_cpp"] | None = None
    codex_model: str | None = None
    codex_binary: str | None = None
    codex_port: int | None = Field(default=None, gt=0, le=65535)


def evidence_interval(review, finding):
    if len(finding["frames"]) < 2:
        return None
    start, end = (review["offsets"][index - 1] for index in (finding["frames"][0], finding["frames"][-1]))
    return (start, end) if end - start >= 0.5 else None


def activity_findings(review):
    if review["visibility"] == "insufficient":
        return []
    findings = review["findings"]
    sufficient = review["visibility"] == "sufficient"
    intervals = [(evidence_interval(review, item), item) for item in findings] if sufficient else []
    urgent = next((item for bounds, item in intervals if bounds and item["kind"] in CARE_MODEL_URGENT), None)
    routine = next((item for item in findings
                    if item["kind"] in CARE_MODEL_ROUTINE and item["kind"] not in {"rollover", "soothing"}), None)
    result = [urgent or routine] if urgent or routine else []
    # 同一候选可包含连续两次翻身。同一次动作的重复描述只保留一条。
    rolls = sorted(((bounds, item) for bounds, item in intervals if bounds and item["kind"] == "rollover"),
                   key=lambda pair: pair[0][1])
    end = -float("inf")
    for (start, stop), item in rolls:
        if start >= end:
            result.append(item)
            end = stop
    # 保留原来的首条提醒和翻身编号，再保留有独立时间证据的普通照护动作。
    for bounds, item in intervals:
        if not bounds or item["kind"] not in CARE_TIMED_ROUTINE:
            continue
        if any(other["kind"] == item["kind"]
               and max(other["frames"][0], item["frames"][0]) <= min(other["frames"][-1], item["frames"][-1])
               for other in result):
            continue
        result.append(item)
    return result


def urgent_finding(review):
    return any(item["kind"] in CARE_MODEL_URGENT for item in activity_findings(review))


def posture_observations(result):
    findings = []
    start = None
    for item in result["poses"]:
        pose, frame = item["pose"], item["frame"]
        if pose == "unclear":
            start = None
        elif pose in ("supine", "prone"):
            if start is None:
                start = pose, frame
            elif pose != start[0]:
                direction = "从仰卧转为俯卧" if pose == "prone" else "从俯卧转为仰卧"
                findings.append(dict(kind="rollover", frames=[start[1], frame], note="躯干" + direction + "。"))
                start = pose, frame
    visibility = "sufficient" if findings or all(item["pose"] != "unclear" for item in result["poses"]) else "partial"
    return dict(visibility=visibility, request_more_frames=False, findings=findings, **result)


def needs_cloud_review(job, result):
    return (job["priority"] >= 2 and job["activity"] is not None and result["provider"] == "codex_local"
            and not urgent_finding(result)
            and (result["visibility"] != "sufficient" or result["request_more_frames"]
                 or any(item["kind"] in CARE_MODEL_URGENT for item in result["findings"])))


def select_frames(frames, count):
    if len(frames) <= count:
        return frames
    return [frames[round(index * (len(frames) - 1) / (count - 1))] for index in range(count)]


class CareReviews:
    def __init__(self, directory, originals, intelligence, *, clock=time.time,
                 openai=openai_review, codex=codex_review, posture=local_posture_review,
                 camera_room=configured_camera_room):
        self.path = directory / "care-review.json"
        self.originals, self.intelligence, self.clock = originals, intelligence, clock
        self.activity = ActivityInbox(directory)
        self.openai, self.codex, self.posture = openai, codex, posture
        self.local_priority = LocalReviewPriority()
        self.camera_room = camera_room
        path = directory / "care-reviews.sqlite"
        self.db = sqlite3.connect(path, timeout=.5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS care_review_settings (key INTEGER PRIMARY KEY, activated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS care_review_jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, captured REAL NOT NULL, priority INTEGER NOT NULL,
                due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, dense INTEGER NOT NULL DEFAULT 0,
                claim TEXT, lease REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                problem TEXT, result TEXT, activity TEXT, published INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS care_review_due ON care_review_jobs(status,due,lease);
            CREATE TABLE IF NOT EXISTS care_review_frames (
                event TEXT NOT NULL, offset REAL NOT NULL, jpeg BLOB NOT NULL, PRIMARY KEY(event,offset)
            );
            CREATE TABLE IF NOT EXISTS care_review_proof (
                event TEXT NOT NULL, offset REAL NOT NULL, jpeg BLOB NOT NULL, PRIMARY KEY(event,offset)
            );
        """)
        columns = {column[1] for column in self.db.execute("PRAGMA table_info(care_review_jobs)")}
        with self.db:
            if "activity" not in columns:
                self.db.execute("ALTER TABLE care_review_jobs ADD COLUMN activity TEXT")
            if "published" not in columns:
                self.db.execute("ALTER TABLE care_review_jobs ADD COLUMN published INTEGER NOT NULL DEFAULT 0")
        self.tasks = []
        self.settings_unavailable = False

    def settings(self):
        try:
            config = ReviewSettings.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            self.settings_unavailable = False
            return None
        except (OSError, ValueError):
            if not self.settings_unavailable:
                LOGGER.warning("看护复核设置无法读取。")
            self.settings_unavailable = True
            return None
        self.settings_unavailable = False
        return config if config.enabled else None

    def start(self, admitted):
        if not self.tasks:
            self.tasks = [asyncio.create_task(self._loop(action, admitted), name="friday-care-" + action.__name__)
                          for action in (self.collect, self.process, self.process_live, self.process_scene)]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.db.close()

    async def _loop(self, action, admitted):
        while True:
            try:
                config = self.settings() if admitted() else None
                if config is not None and await action(config):
                    await asyncio.sleep(0)
                    continue
            except (OSError, ValueError, sqlite3.Error, SafetyStorageBusy):
                LOGGER.warning("看护复核任务暂时不可用，稍后继续。")
            await asyncio.sleep(1)

    async def collect(self, settings):
        if self.originals.recordings is None:
            return
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO care_review_settings VALUES(1,?)", (self.clock(),))
        activated = self.db.execute("SELECT activated FROM care_review_settings WHERE key=1").fetchone()[0]
        store = self.originals.recordings.store
        io = self.originals.storage_io
        if settings.activity_review:
            for listed in await asyncio.to_thread(self.activity.pending, now=self.clock()):
                identifier = listed["id"]
                if self.db.execute("SELECT 1 FROM care_review_jobs WHERE id=?", (identifier,)).fetchone():
                    await asyncio.to_thread(self.activity.accept, identifier)
                    continue
                ready = await asyncio.to_thread(self.activity.read_ready, identifier, self.clock())
                if ready is None:
                    continue
                source, frames = ready
                if frames:
                    event = dict(id=identifier, kind="visual_review", captured_at=source["captured"], simulated=False,
                                 camera=source["camera"], camera_name=source["camera_name"],
                                 camera_source_context=source["camera_source_context"], capture_session=source["capture_session"],
                                 basis=CARE_MODEL_BASIS, view_token=source.get("view_token"),
                                 previous_candidate_id=source.get("previous_candidate_id"),
                                 anchor_mono=source.get("anchor_mono"), critical=source.get("critical") is True,
                                 capture_interrupted=source.get("capture_interrupted") is True,
                                 affected_regions=source.get("affected_regions", {}))
                    if source.get("cry_followup") is True:
                        event["cry_followup"] = True
                    self.originals.hold_review(event)
                    candidate = dict(id=identifier, captured=source["captured"], kind="activity",
                                     urgent=source.get("critical") is True)
                    self.record(candidate, [(at - source["captured"], jpeg) for at, jpeg in frames], activity=event)
                await asyncio.to_thread(self.activity.accept, identifier)
        await self._publish_activities()
        for candidate in await io.call(store.care_review_candidates, activated):
            identifier = candidate["id"]
            if self.db.execute("SELECT 1 FROM care_review_jobs WHERE id=?", (identifier,)).fetchone():
                continue
            captured = candidate["captured"]
            frames = await io.call(store.care_review_input, identifier)
            frames = [(at - captured, jpeg) for at, jpeg in frames
                      if jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")]
            if frames:
                self.record(candidate, select_frames(frames, 8))

    def record(self, candidate, frames, *, activity=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._insert(candidate, frames, activity)

    def _insert(self, candidate, frames, activity):
        inserted = self.db.execute("""
            INSERT OR IGNORE INTO care_review_jobs (id,kind,captured,priority,due,activity) VALUES (?,?,?,?,?,?)
        """, (candidate["id"], candidate["kind"], candidate["captured"],
              2 if candidate["urgent"] else 1, self.clock(),
              json.dumps(activity, ensure_ascii=False) if activity is not None else None)).rowcount
        if inserted:
            self.db.executemany("INSERT OR IGNORE INTO care_review_frames VALUES (?,?,?)",
                                ((candidate["id"], when, jpeg) for when, jpeg in frames))

    def _claim(self, now, *, live_only=False):
        recent = now - EVENT_FOCUS_TAIL_SECONDS
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""
                SELECT * FROM care_review_jobs WHERE status='pending' AND due<=? AND lease<=?
                  AND (?=0 OR (priority>=2 AND activity IS NOT NULL AND captured>=?))
                ORDER BY CASE WHEN priority>=2 AND captured>=? THEN 0 ELSE 1 END, priority DESC,due,captured
                LIMIT 1
            """, (now, now, live_only, recent, recent)).fetchone()
            if row is None:
                return None
            claim = uuid.uuid4().hex
            self.db.execute("UPDATE care_review_jobs SET lease=?,claim=?,attempts=attempts+1 WHERE id=?",
                            (now + 120, claim, row["id"]))
            return row, claim

    async def _cloud_review(self, settings, job, frames):
        request = f"care/{job['id']}/{job['dense']}/{job['attempts']}"
        result = await self.openai(self.intelligence.client, model=settings.openai_model,
                                   kind=job["kind"], frames=frames, request_id=request)
        return result, "openai", settings.openai_model

    async def _local_review(self, settings, job, frames, *, live=False):
        async def infer():
            if job["kind"] == "posture" and settings.codex_provider == "llama_cpp":
                result = await self.posture(port=settings.codex_port, model=settings.codex_model, frames=frames)
                return result, "local_posture", settings.codex_model
            result = await self.codex(executable=settings.codex_binary, provider=settings.codex_provider,
                                      model=settings.codex_model, kind=job["kind"], frames=frames,
                                      port=settings.codex_port)
            return result, "codex_local", settings.codex_model

        return await self.local_priority.run(infer, live=live)

    async def _live_review(self, settings, job, frames):
        cloud = asyncio.create_task(self._cloud_review(settings, job, frames))
        local = None
        try:
            await asyncio.wait({cloud}, timeout=LIVE_CLOUD_HEAD_START_SECONDS)
            if cloud.done() and cloud.exception() is None:
                return cloud.result()
            local = asyncio.create_task(self._local_review(settings, job, frames, live=True))
            if not cloud.done():
                await asyncio.wait({cloud, local}, return_when=asyncio.FIRST_COMPLETED)
                if local.done() and not cloud.done() and local.exception() is None:
                    result, _, _ = local.result()
                    if urgent_finding(dict(result, offsets=[at for at, _ in frames])):
                        return local.result()
            try:
                return await cloud
            except EnhancementUnavailable:
                return await local
        finally:
            attempts = [cloud, local] if local is not None else [cloud]
            for pending in attempts:
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(*attempts, return_exceptions=True)

    async def _route(self, settings, job, frames, *, live=False, cloud_only=False):
        if cloud_only:
            return await self._cloud_review(settings, job, frames)
        local = bool(settings.codex_provider and settings.codex_model)
        if settings.openai_zdr:
            if live and local:
                return await self._live_review(settings, job, frames)
            try:
                return await self._cloud_review(settings, job, frames)
            except EnhancementUnavailable:
                if not local:
                    raise
        if local:
            return await self._local_review(settings, job, frames, live=live)
        raise EnhancementUnavailable("review_provider_waiting")

    async def process_scene(self, settings):
        if not settings.scene_review:
            return
        probe = await asyncio.to_thread(self.activity.ready_probe, self.clock())
        if probe is None:
            return
        try:
            result, _, _ = await self._route(settings, dict(kind="scene", id=probe["token"], dense=0, attempts=0),
                                             probe["frames"])
        except EnhancementUnavailable:
            await asyncio.to_thread(self.activity.resolve_probe, probe, retry_at=self.clock() + 15)
            return
        await asyncio.to_thread(self.activity.resolve_probe, probe, regions=result["regions"])
        return True

    async def process_live(self, settings):
        return await self.process(settings, live_only=True)

    async def _write_view_review(self, action, *args):
        try:
            await asyncio.to_thread(action, *args)
        except (OSError, sqlite3.Error):
            LOGGER.warning("看护视角的复核回执未能写入。")

    async def process(self, settings, *, live_only=False):
        now = self.clock()
        claim = self._claim(now, live_only=live_only)
        if claim is None:
            return False
        job, token = claim
        activity = json.loads(job["activity"]) if job["activity"] else {}
        view, anchor = activity.get("view_token"), activity.get("anchor_mono")
        hold = None
        try:
            if (view and anchor is not None and job["priority"] >= 2 and not job["attempts"]
                    and activity.get("capture_interrupted") is not True
                    and 0 <= now - job["captured"] < EVENT_FOCUS_TAIL_SECONDS):
                hold = view, anchor
                await self._write_view_review(self.activity.hold_review, *hold,
                                              job["captured"] + CAMERA_REVIEW_HOLD_SECONDS, now)
            worked = await self._process_claim(settings, job, token, activity)
            if hold and self.db.execute("""
                SELECT 1 FROM care_review_jobs WHERE id=? AND status='reviewed' AND published=0
            """, (job["id"],)).fetchone():
                # 已形成结果，视角留到发布完成后再释放。
                hold = None
            return worked
        except asyncio.CancelledError:
            try:
                with self.db:
                    self.db.execute("UPDATE care_review_jobs SET claim=NULL,lease=0 WHERE id=? AND claim=?",
                                    (job["id"], token))
            except sqlite3.Error:
                LOGGER.warning("看护复核占用暂未释放，租约到期后会重新读取。")
            raise
        finally:
            if hold is not None:
                await self._write_view_review(self.activity.release_review, *hold)

    def _finish_current_review(self, identifier, token, problem):
        with self.db:
            self.db.execute("""
                UPDATE care_review_jobs SET status='reviewed',problem=?,claim=NULL,lease=0
                WHERE id=? AND claim=?
            """, (problem, identifier, token))

    async def _process_claim(self, settings, job, token, activity):
        identifier = job["id"]
        cloud_only = job["problem"] == CLOUD_REVIEW_PENDING
        if cloud_only and not settings.openai_zdr:
            self._finish_current_review(identifier, token, None)
            return True
        available = [tuple(row) for row in self.db.execute(
            "SELECT offset,jpeg FROM care_review_frames WHERE event=? ORDER BY offset", (identifier,))]
        initial_frames = 5 if job["kind"] == "posture" or activity.get("cry_followup") is True else 3
        frames = select_frames(available, 8 if job["dense"] else initial_frames)
        source = "captured_keyframes"
        interrupted = activity.get("capture_interrupted") is True
        if job["dense"]:
            offsets = (-4, -3, -2, -1, 0, 1, 2, 3)
            if activity and available:
                first, last = available[0][0], available[-1][0]
                # 镜头中断后，原片仍可供回看。模型补帧只取旧视角已观察的时间段。
                if not interrupted:
                    last += 1
                offsets = tuple(min(last, max(first, round(first + (last - first) * index / 7, 3)))
                                for index in range(8)) if last > first else ()
            try:
                from_original = await sample_originals(
                    self.originals.review_sources(identifier), job["captured"], offsets,
                )
            except (OSError, ValueError):
                from_original = []
            if from_original and len(from_original) >= len(frames):
                frames, source = from_original, "archived_original"
        if job["dense"] and job["result"] and not cloud_only:
            previous = json.loads(job["result"])
            if previous["source"] == source and previous["offsets"] == [at for at, _ in frames]:
                cloud_only = settings.openai_zdr and needs_cloud_review(job, previous)
                if not cloud_only:
                    self._finish_current_review(identifier, token, "review_extra_frames_unavailable")
                    return True
        live = (job["priority"] >= 2 and job["activity"] is not None
                and 0 <= self.clock() - job["captured"] <= EVENT_FOCUS_TAIL_SECONDS)
        retry_delay = min(900, 15 * 2 ** min(job["attempts"], 6))
        try:
            outcome, provider, model = await self._route(settings, job, frames, live=live, cloud_only=cloud_only)
        except EnhancementUnavailable as exc:
            problem = CLOUD_REVIEW_PENDING if cloud_only else exc.code
            with self.db:
                self.db.execute("""
                    UPDATE care_review_jobs SET problem=?,due=?,claim=NULL,lease=0 WHERE id=? AND claim=?
                """, (problem, self.clock() + retry_delay, identifier, token))
            return True
        if job["kind"] == "posture":
            outcome = posture_observations(outcome)
        outcome = dict(outcome, provider=provider, model=model, offsets=[at for at, _ in frames], source=source)
        if interrupted:
            outcome["capture_interrupted"] = True
        ready_urgent = job["activity"] and urgent_finding(outcome)
        dense = not job["dense"] and outcome["request_more_frames"] and not ready_urgent
        waiting_cloud = settings.openai_zdr and not dense and needs_cloud_review(job, outcome)
        problem = CLOUD_REVIEW_PENDING if waiting_cloud else None
        delay = retry_delay if waiting_cloud else 15 if dense and len(available) <= len(frames) else 0
        check_posture = (job["kind"] == "activity" and activity and provider == "codex_local"
                         and settings.codex_provider == "llama_cpp" and not dense and not waiting_cloud
                         and any(item["kind"] == "rollover" for item in activity_findings(outcome)))
        if check_posture:
            outcome["findings"] = [item for item in outcome["findings"] if item["kind"] != "rollover"]
        with self.db:
            updated = self.db.execute("""
                UPDATE care_review_jobs SET status=?,dense=?,result=?,problem=?,due=?,claim=NULL,lease=0,
                  priority=CASE WHEN ? THEN 3 ELSE priority END
                WHERE id=? AND claim=?
            """, ("pending" if dense or waiting_cloud else "reviewed", int(job["dense"] or dense),
                  json.dumps(outcome, ensure_ascii=False), problem, self.clock() + delay,
                  bool(ready_urgent), identifier, token)).rowcount
            if updated and check_posture:
                # 重点动作先发布。翻身用同视角帧进入单独的普通复核，重启可接续。
                verification = hashlib.sha256(f"{identifier}/posture".encode()).hexdigest()[:32]
                posture_frames = select_frames(sorted(dict([*available, *frames]).items()), 5)
                self._insert(dict(id=verification, kind="posture", captured=job["captured"], urgent=False),
                             posture_frames, dict(activity, id=verification, critical=False))
            if updated and job["activity"]:
                self.db.execute("DELETE FROM care_review_proof WHERE event=?", (identifier,))
                self.db.executemany("INSERT INTO care_review_proof VALUES(?,?,?)",
                                    ((identifier, offset, jpeg) for offset, jpeg in frames))
        return True

    async def _publish_activities(self):
        rows = self.db.execute("""
            SELECT id,captured,result,activity FROM care_review_jobs
            WHERE activity IS NOT NULL AND status='reviewed' AND published=0
            ORDER BY priority DESC, CASE WHEN captured>=? THEN 0 ELSE 1 END, captured LIMIT 12
        """, (self.clock() - CAMERA_REVIEW_HOLD_SECONDS,)).fetchall()
        for row in rows:
            review = json.loads(row["result"])
            identifier = row["id"]
            kept = None
            findings = activity_findings(review)
            metadata = json.loads(row["activity"])
            metadata.pop("id")
            view = metadata.pop("view_token", None)
            previous = metadata.pop("previous_candidate_id", None)
            anchor_mono = metadata.pop("anchor_mono", None)
            critical = metadata.pop("critical", False)
            metadata.pop("capture_interrupted", None)
            metadata.pop("cry_followup", None)
            regions = metadata.pop("affected_regions", {})
            if findings:
                proof = self.db.execute(
                    "SELECT offset,jpeg FROM care_review_proof WHERE event=? ORDER BY offset", (identifier,)
                ).fetchall()
                if not proof:
                    proof = self.db.execute(
                        "SELECT offset,jpeg FROM care_review_frames WHERE event=? ORDER BY offset", (identifier,)
                    ).fetchall()
                frames = [(row["captured"] + offset, jpeg) for offset, jpeg in proof]
                for index, finding in enumerate(findings):
                    event_id = identifier if index == 0 else hashlib.sha256(f"{identifier}/{index}".encode()).hexdigest()[:32]
                    event = dict(metadata, visual_kind=finding["kind"], message=finding["note"])
                    event_frames = frames
                    if finding["kind"] == "rollover":
                        start, end = evidence_interval(review, finding)
                        event["observation"] = dict(start=row["captured"] + start, end=row["captured"] + end,
                                                    review_id=identifier)
                        event["captured_at"] = row["captured"] + end
                    elif (finding["kind"] in CARE_TIMED_ROUTINE and review["visibility"] == "sufficient"
                          and (bounds := evidence_interval(review, finding))):
                        start, end = bounds
                        scope = (metadata.get("camera_source_context"), metadata.get("capture_session"), view)
                        event["care_interval"] = dict(start=row["captured"] + start, end=row["captured"] + end,
                            review_id=identifier, previous=previous, leading=finding["frames"][0] == 1,
                            trailing=finding["frames"][-1] == len(review["offsets"]))
                        if all(isinstance(value, str) and value for value in scope):
                            event["care_interval"]["view"] = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
                        event_frames = [frame for n, frame in enumerate(frames, 1) if n in finding["frames"]] or frames
                    rank, matched = 0, ()
                    if finding["kind"] in CARE_MODEL_URGENT:
                        rank, matched = await self._compare_views(event, frames, row, review, finding, regions)
                    stored = await self.originals.storage_io.call(
                        self.originals.recordings.store.create, event, event_frames, event_id=event_id,
                        matched_care_views=matched)
                    if important_kind(stored):
                        kept = stored
                        await self._confirm_live_focus(view, anchor_mono, row, review, finding, stored, rank)
            self.originals.finish_review(identifier, kept)
            if critical and view and anchor_mono is not None:
                await self._write_view_review(self.activity.complete_activity, view, anchor_mono, self.clock())
            with self.db:
                self.db.execute("UPDATE care_review_jobs SET published=1 WHERE id=?", (identifier,))
                # 被选中的图片由事件存储维护，通用候选不继续保留额外副本。
                self.db.execute("DELETE FROM care_review_frames WHERE event=?", (identifier,))
                self.db.execute("DELETE FROM care_review_proof WHERE event=?", (identifier,))

    async def _compare_views(self, event, frames, row, review, finding, regions):
        supported = ("feeding_prep",) if finding["kind"] == "unidentified_item_added" else ("sleep", "play")
        areas = [area for area in supported if area in regions]
        if len(areas) != 1:
            return 0, ()
        area, = areas
        left, right = evidence_interval(review, finding)
        start, end = row["captured"] + left, row["captured"] + right
        jpeg = next((picture for at, picture in frames if abs(at - start) < .05), None)
        if jpeg is None:
            return 0, ()
        region = regions[area]
        if not isinstance(region, dict):
            return 0, ()
        motion = [(stamp, track, joint, point) for stamp, track, joint, point in region["motion"]
                  if left - .35 <= stamp <= right + .35]
        if len({track for _, track, _, _ in motion}) != 1:
            return 0, ()
        _, _, _, point = min(motion, key=lambda row: (row[2] == "center", abs(row[0] - left)))
        room = await asyncio.to_thread(self.camera_room, event["camera"], event["camera_source_context"])
        event["care_scope"] = dict(start=start, end=end, room=room, area=area, box=region["box"], point=point)
        if observation_scope(event) is None:
            event.pop("care_scope")
            return 0, ()
        try:
            from .care_view_matching import compare_care_views

            candidates = await self.originals.storage_io.call(
                self.originals.recordings.store.care_candidate_views, event)
            return await asyncio.to_thread(compare_care_views, jpeg, event["care_scope"], candidates)
        except (ImportError, OSError, ValueError, sqlite3.Error, SafetyStorageBusy):
            LOGGER.warning("看护视角暂时无法关联，事件独立留证。")
            return 0, ()

    async def _confirm_live_focus(self, view, anchor_mono, row, review, finding, event, rank):
        if not view or anchor_mono is None:
            return
        _, last_offset = evidence_interval(review, finding)
        now = self.clock()
        remaining = row["captured"] + last_offset + EVENT_FOCUS_TAIL_SECONDS - now
        if remaining > EVENT_FOCUS_TAIL_SECONDS:
            return
        review_anchor = None
        if remaining <= 0:
            if not 0 <= now - row["captured"] < CAMERA_REVIEW_HOLD_SECONDS:
                return
            review_anchor = anchor_mono
            remaining = EVENT_FOCUS_TAIL_SECONDS
        try:
            await asyncio.to_thread(self.activity.confirm_focus, view, group_id(event), finding["kind"],
                                    anchor_mono + last_offset, now + remaining, now=now, rank=rank,
                                    review_anchor=review_anchor)
        except (OSError, sqlite3.Error):
            # 云台反馈可以过期，告警和留档继续推进。
            LOGGER.warning("看护重点观察回执未写入当前视角。")

    def pending_priority(self, start, end):
        return self.db.execute("""
            SELECT COUNT(*) FROM care_review_jobs WHERE captured>=? AND captured<?
              AND status='pending' AND priority>=2 AND activity IS NOT NULL
        """, (start, end)).fetchone()[0]

    def for_day(self, start, end):
        return {row["id"]: dict(state=row["status"], problem=row["problem"],
                                result=json.loads(row["result"]) if row["result"] else None)
                for row in self.db.execute("""
                    SELECT id,status,problem,result FROM care_review_jobs WHERE captured>=? AND captured<?
                """, (start, end))}
