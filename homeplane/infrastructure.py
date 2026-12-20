"""Persistent household intent and supervision, independent of any UI consumer.

No import or GET opens a camera. The owning application's lifespan explicitly
starts this coordinator on a configured real household. Mi Home owns shutter intent.
"""

import asyncio
import json
import math
import os
import time
import uuid

import httpx
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .embodied.paths import reading_configuration
from .runtime_log import observe, slow_stage


class ServicePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(default=0, ge=0)
    enabled: bool = False
    recognition: bool = True
    interaction: bool = True
    auto_open_cameras: bool = False

    @field_validator("auto_open_cameras")
    @classmethod
    def preserve_manual_shutters(cls, value):
        # Accept old saved policies without retaining permission to reopen a
        # camera after a newer manual close or Mi Home scene.
        return False


class HouseholdInfrastructure:
    def __init__(self, service, path, *, admitted, people=None, prepare=None, interval=5, advisor=None):
        self.service, self.path = service, Path(path)
        self.admitted, self.people, self.interval = admitted, people, interval
        self.prepare = prepare
        self.advisor = advisor
        self.advising = None
        self.advice_state = None
        self.advice_incident = None
        self.policy = ServicePolicy()
        self.failure = None
        try:
            if self.path.exists():
                if self.path.is_symlink() or self.path.stat().st_size > 4096:
                    raise ValueError("invalid_config")
                self.policy = ServicePolicy.model_validate_json(self.path.read_bytes())
        except (ValueError, OSError):
            # A corrupt saved pause must never become implicit permission.
            self.policy = ServicePolicy(enabled=False)
            self.failure = "invalid_config"
        self.task = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.retry_at = 0
        self.failures = 0
        self.wakeup = asyncio.Event()
        self.reconciling = False
        self.last_manual_retry = None
        self.service.capture_enabled = self.policy.enabled and self.policy.recognition
        self.service.recovery_enabled = bool(self.admitted())

    async def start(self):
        if self.task is None and not self.closed:
            self.task = asyncio.create_task(self._run(), name="friday-household-supervisor")

    async def _run(self):
        while not self.closed:
            self.wakeup.clear()
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 当工作进程退出时，原监督器继续按既定退避恢复。
                self.failure = "service_unavailable"
                self.failures += 1
                self.retry_at = time.monotonic() + min(60, 2 ** min(self.failures, 6))
                self._schedule_advice(exc)
            delay = self.interval
            if self.failure and self.retry_at > time.monotonic():
                delay = min(delay, self.retry_at-time.monotonic())
            try:
                await asyncio.wait_for(self.wakeup.wait(), max(0, delay))
            except asyncio.TimeoutError:
                pass

    def _schedule_advice(self, error):
        if (self.advisor is None or self.advising is not None or self.advice_incident is not None
                or self.failures < 3 or not self.policy.enabled or not self.policy.recognition
                or not self.admitted() or not self.service.capture_enabled):
            return
        # 仅已知服务故障可以建议提前重试。设置恢复、主动暂停或外部进程保持原有处置。
        protected = {"embodied_port_owned", "embodied_restore_pending", "camera_capture_paused",
                     "camera_open_in_mijia_required", "embodied_not_configured"}
        if isinstance(error, ValueError) and str(error) in protected:
            return
        worker = getattr(self.service, "process", None)
        restore_pending = getattr(self.service, "recovery_pending", False)
        if worker is not None and worker.returncode is None or restore_pending:
            return
        self.advice_incident = uuid.uuid4().hex
        self.advice_state = "checking"
        snapshot = dict(fault="service_unavailable", failed_attempts=self.failures,
                        owned_worker_running=False, camera_restore_pending=False,
                        retry_after_seconds=self.report()["recovery"]["retry_after_seconds"])
        self.advising = asyncio.create_task(
            self._advise(self.policy.revision, self.advice_incident, worker, snapshot), name="friday-recovery-advice"
        )

    async def _advise(self, revision, incident, worker, snapshot):
        try:
            try:
                async with asyncio.timeout(7):
                    decision = await self.advisor(snapshot, "care-recovery/" + incident)
            except (OSError, TimeoutError, ValueError, httpx.HTTPError):
                decision = None
            async with self.lock:
                if (self.closed or not self.admitted() or self.policy.revision != revision
                        or self.advice_incident != incident or not self.service.capture_enabled
                        or self.failure != "service_unavailable" or getattr(self.service, "process", None) is not worker
                        or getattr(self.service, "recovery_pending", False)):
                    return
                recovery = self.report()["recovery"]
                if (decision == "retry_now" and recovery["automatic"] and not self.reconciling
                        and self.retry_at > time.monotonic()
                        and (worker is None or worker.returncode is not None)):
                    self.retry_at = 0
                    self.advice_state = "retry_queued"
                    self.wakeup.set()
                else:
                    self.advice_state = "backoff" if decision else "unavailable"
        finally:
            self.advising = None

    @observe("infrastructure.reconcile")
    async def reconcile(self):
        async with self.lock:
            self.reconciling = True
            try:
                if self.closed or not self.admitted():
                    return
                if not self.policy.enabled or not self.policy.recognition:
                    await self.service.stop()
                    return
                with reading_configuration(), slow_stage("infrastructure.worker"):
                    if time.monotonic() < self.retry_at or not self.service.configured():
                        return
                    if self.prepare is not None:
                        await self.prepare()
                    await self.service.ensure_background(interaction=self.policy.interaction,
                        open_privacy=False)
                if self.people is not None:
                    with slow_stage("infrastructure.people"):
                        people = await asyncio.to_thread(self.people.identity_people)
                        await self.service.sync_people(people)
                self.failure, self.failures, self.retry_at = None, 0, 0
                self.advice_incident = None
                self.advice_state = None
            finally:
                self.reconciling = False

    async def retry(self, *, expected_revision):
        # Nudge only the existing admitted owner; this endpoint never starts one
        # or changes persistent capture, shutter or interaction intent.
        async with asyncio.timeout(2):
            async with self.lock:
                if expected_revision != self.policy.revision:
                    raise ValueError('source_conflict')
                recovery = self.report()['recovery']
                if not recovery['automatic']:
                    raise ValueError('recovery_not_available')
                if recovery['can_retry']:
                    self.last_manual_retry = time.monotonic()
                    self.retry_at = 0
                    self.wakeup.set()
                return self.report()

    @observe("infrastructure.configure")
    async def configure(self, requested):
        async with self.lock:
            requested = ServicePolicy.model_validate(requested.model_dump())
            if requested.revision != self.policy.revision:
                raise ValueError("source_conflict")
            updated = requested.model_copy(update={"revision": requested.revision + 1})
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            import tempfile
            fd, name = tempfile.mkstemp(prefix=".infrastructure-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump(updated.model_dump(), stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            self.policy = updated
            # Fence direct game/preview starts before waiting for worker cleanup.
            self.service.capture_enabled = updated.enabled and updated.recognition
            self.failure, self.failures, self.retry_at = None, 0, 0
            self.advice_incident = None
            self.advice_state = None
            if self.advising is not None:
                self.advising.cancel()
            try:
                if not updated.enabled or not updated.recognition:
                    preview=getattr(self.service,'manual_previews',None)
                    if preview is not None:await preview.close()
                    await self.service.stop()
                else:
                    await self.service.set_interaction(updated.interaction)
            except (OSError, ValueError, TimeoutError, httpx.HTTPError):
                self.failure = "service_unavailable"
        # Reconciliation owns recovery even if the immediate attempt fails.
        self.wakeup.set()
        return self.report()

    def report(self):
        live = bool(not self.closed and self.task and not self.task.done() and self.admitted())
        automatic = live and self.policy.enabled and self.policy.recognition and self.service.capture_enabled
        now = time.monotonic()
        manual_ready = self.last_manual_retry is None or now-self.last_manual_retry >= 30
        recovery = dict(automatic=bool(automatic),in_progress=bool(automatic and self.reconciling),
                        retry_after_seconds=max(0,math.ceil(self.retry_at-now)) if automatic and self.failure else 0,
                        can_retry=bool(automatic and self.failure=='service_unavailable' and manual_ready and not self.reconciling))
        if self.advice_state is not None:
            recovery["advisor"] = self.advice_state
        return dict(policy=self.policy.model_dump(), state="unavailable" if self.failure else
                    "paused" if not self.policy.enabled or not self.policy.recognition else
                    "supervising" if live else "waiting",
                    failure=self.failure, owner="household_service", requires_open_window=False,recovery=recovery)

    async def close(self):
        self.closed = True
        tasks = [task for task in (self.task, self.advising) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.task = None
