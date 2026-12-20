"""Privately authorized registered devices, durable send claim, bounded readback.

Read-only ingress stays read-only. No native rules, raw service tools, toggle or
background outbox sender. Every live action requires an unexpired explicit plan.
"""

import asyncio
import fcntl
import os
import time
from collections import defaultdict
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx

from .action_contracts import CoreRuleEffect, DevicePlanRequest, LightExecutionTrace
from .miloco_query import ManualControlSelection
from .contracts import Event
from .miloco_home import MilocoHome
from .miloco_protocol import MilocoError, miloco_digest
from .miloco_household import Writer as MilocoWriter
from .runtime_log import observe
from .event_provenance import entity_source_context

class ActionController:
    def __init__(self, core, authority_path):
        self.core = core
        self.authority_path = Path(authority_path)
        self.boot_id = str(uuid4())
        self._deadlines = {}
        self._lock = asyncio.Lock()
        self._execution_locks = WeakValueDictionary()
        self.authority_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(p.is_symlink() for p in self.authority_path.parents):
            raise ValueError("authority_symlink_rejected")
        fd = os.open(
            self.authority_path.with_suffix(".execution.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        self._owner = os.fdopen(fd, "a")
        self._owner_owned = False
        try:
            fcntl.flock(self._owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._owner_owned = True
        except BlockingIOError:
            pass
        # Sent work from a previous process is never resumed or sent again.
        for trace in self.core.store.unresolved_light_actions() if self._owner_owned else []:
            self._stage(trace, "unknown_outcome", "interrupted_send_requires_readback")

    def close(self):
        self._owner.close()
        self._owner_owned = False

    def pause(self):
        adapter = self.core.adapter
        if isinstance(adapter,MilocoHome):
            if not self._owner_owned or not adapter.scope:
                raise ValueError("source_conflict")
            adapter.service.set_paused(adapter.scope,True)
            self._deadlines.clear()
            return {"status":"paused","action_targets":[],"external_rules_changed":False}
        return {"status": "paused", "action_targets": []}

    def resume(self, expected_revision):
        adapter = self.core.adapter
        if isinstance(adapter,MilocoHome):
            if not self._owner_owned or not adapter.scope:
                raise ValueError("source_conflict")
            policy = adapter.service.household_policy()
            if not policy or not policy["paused"] or expected_revision != policy["revision"]:
                raise ValueError("source_conflict")
            adapter.service.set_paused(adapter.scope,False,expected_epoch=policy["epoch"])
            self._deadlines.clear()
            return
        raise ValueError("source_conflict")

    @staticmethod
    def _native_revision(scope, epoch, grants):
        return miloco_digest([scope,epoch,sorted((did,iid,rev) for (did,iid),rev in grants.items())]) if grants else None

    def authority_revision(self):
        adapter = self.core.adapter
        if not isinstance(adapter, MilocoHome):
            return None
        if not self._owner_owned or not adapter.scope or adapter.url != adapter.service.settings.miloco_origin:
            return None
        if not adapter.catalog_current():
            return None
        epoch, grants = adapter.service.grant_state()
        return self._native_revision(adapter.scope,epoch,grants)

    def policy_report(self):
        if isinstance(self.core.adapter, MilocoHome):
            adapter = self.core.adapter
            granted = adapter.grants() if self._owner_owned else set()
            policy = adapter.service.household_policy() if self._owner_owned and adapter.scope and hasattr(adapter.service,"household_policy") else None
            counts = policy["counts"] if policy else {}
            configured = any(counts.values())
            paused = bool(policy and policy["paused"])
            return {"configured":configured or paused,"enabled":configured and not paused,
                    "can_pause":bool(policy) and not paused,"can_resume":paused,"grant_counts":counts,
                    "revision":policy["revision"] if policy else None,
                    "scope":"miloco_iid","operations":sorted({c.name for t in adapter.household_controls.values()
                    for c in t.capabilities(granted)}),"expires_at":None,"device_write_attempted":False}
        return {"configured": False, "enabled": False, "revision": None, "scope": None,
                "operations": [], "expires_at": None, "device_write_attempted": False}

    def targets(self, snapshot):
        if isinstance(self.core.adapter, MilocoHome):
            grants = self.core.adapter.grants() if self._owner_owned and snapshot.mode == "miloco" else set()
            return [t.id for t in self.core.adapter.household_controls.values() if t.capabilities(grants)]
        return []

    def decorate(self, snapshot, *, controls=None, grants=None, aggregate=True):
        adapter = self.core.adapter
        native = isinstance(adapter, MilocoHome) and snapshot.mode == "miloco"
        if not native or not self._owner_owned:
            grants = set()
        elif grants is None:
            grants = adapter.grants()
        if controls is None:
            controls = adapter.household_controls if native else {}
        targets = []
        entities = []
        for entity in snapshot.entities:
            if native and entity.id in controls:
                writable = controls[entity.id].capabilities(grants)
                if writable:
                    targets.append(entity.id)
                    entity = entity.model_copy(update={"capabilities":[*entity.capabilities,*writable]})
            entities.append(entity)
        if not aggregate:
            # 总览直接读取功能的授权，不消费设备级能力并集。
            return snapshot.model_copy(update={"entities": entities, "action_targets": targets})
        # 同一功能可登记在多台设备上，能力的显示顺序沿用实体顺序。
        devices_by_function = defaultdict(list)
        device_capabilities = []
        for device in snapshot.devices:
            caps = {}
            device_capabilities.append(caps)
            for function_id in set(device.function_ids):
                devices_by_function[function_id].append(caps)
        for entity in entities:
            for caps in devices_by_function.get(entity.id, ()):
                for capability in entity.capabilities:
                    caps[(capability.name, capability.access)] = capability
        devices = [
            device.model_copy(update={"capabilities": list(caps.values())})
            for device, caps in zip(snapshot.devices, device_capabilities)
        ]
        return snapshot.model_copy(
            update={"entities": entities, "devices": devices, "action_targets": targets}
        )

    async def _inputs(self, request, managed_inputs):
        if isinstance(request, CoreRuleEffect) and managed_inputs:
            return await managed_inputs()
        adapter = self.core.adapter
        if type(request) is DevicePlanRequest and isinstance(adapter, MilocoHome):
            result = await adapter.query_snapshot(ManualControlSelection(request.target))
            if self.core.adapter is not adapter:
                raise ValueError("miloco_scope_changed")
            return result
        snapshot = await self.core.snapshot()
        return snapshot, getattr(adapter, "household_controls", {})

    def _policy(self, request, snapshot, revision, controls):
        now = datetime.now(UTC)
        if request.expires_at <= now:
            return "expired_request"
        if (request.expires_at - now).total_seconds() > 60:
            return "unsupported_ttl"
        adapter = self.core.adapter
        if isinstance(adapter, MilocoHome):
            target = controls.get(request.target)
            if not target or not revision or snapshot.mode != "miloco":
                return "unauthorized"
            if not target.online or adapter.health()["transport"] != "online":
                return "offline_dependency"
            if target.entity.state_version != request.expected_state_version:
                return "source_conflict"
            try:
                target.command(getattr(request, "operation", "light.set"), request.desired, adapter.grants())
            except MilocoError as exc:
                return "unsupported_parameters" if str(exc) == "miloco_invalid_value" else str(exc)
            return None
        return "unauthorized"

    @observe('action.transition', upstream='local')
    def _stage(self, trace, status, code, *, reported=None):
        event = Event(
            source="action-gateway",
            source_context=trace.events[0].source_context if trace.events else None,
            kind="action-result",
            correlation_id=trace.correlation_id,
            causation_id=trace.events[0].event_id if trace.events else None,
            wall_time=datetime.now(UTC),
            monotonic_time=time.monotonic(),
            boot_id=self.boot_id,
            payload={
                "action_id": trace.action_id,
                "status": status,
                "code": code,
                "write_attempted": trace.real_write_attempted or status == "sent",
                "physical_verification": "NOT_RUN",
            },
        )
        updated = trace.model_copy(
            update={
                "status": status,
                "code": code,
                "events": [*trace.events, event],
                "real_write_attempted": trace.real_write_attempted or status == "sent",
                "reported": reported if reported is not None else trace.reported,
            }
        )
        self.core.store.save_light_action(updated, expected_status=trace.status)
        return updated

    async def plan(self, request, *, managed_guard=None, managed_inputs=None, interaction_sample=None):
        # 仅互动入口可以在规划时复用刚刚读过的单设备样本。若需排队则重新读取。
        if self._lock.locked():
            interaction_sample = None
        async with self._lock:
            return await self._plan_locked(str(uuid4()), request, managed_guard, managed_inputs, interaction_sample)

    @observe('action.plan', upstream='local', key='request.idempotency_key')
    async def _plan_locked(self, action_id, request, managed_guard=None, managed_inputs=None, sample=None):
        if isinstance(request, CoreRuleEffect) and managed_guard is None:
            raise ValueError("managed_guard_required")
        self._deadlines = {
            key: deadline for key, deadline in self._deadlines.items() if deadline > time.monotonic()
        }
        existing = self.core.store.light_action(key=request.idempotency_key)
        if existing:
            if existing.request != request:
                raise ValueError("source_conflict")
            return existing
        if sample is not None and type(request) is DevicePlanRequest:
            adapter, snapshot, controls = sample
            if adapter is not self.core.adapter or not isinstance(adapter, MilocoHome):
                raise ValueError("miloco_scope_changed")
        else:
            snapshot, controls = await self._inputs(request, managed_inputs)
        revision = self.authority_revision()
        code = self._policy(request, snapshot, revision, controls)
        if isinstance(request, CoreRuleEffect):
            code = managed_guard(snapshot) or code
        trace = LightExecutionTrace(
            action_id=action_id,
            correlation_id=request.run_id if isinstance(request, CoreRuleEffect) else str(uuid4()),
            request=request,
            created_at=datetime.now(UTC),
            boot_id=self.boot_id,
            authority_revision=revision,
            status="expired" if code == "expired_request" else "rejected" if code else "planned",
            code=code or "awaiting_explicit_execution",
            reasons=[
                "Only the local operator's current device and operation authority applies.",
                "Device readback records the reported state; physical confirmation is separate.",
                "Device mechanics/brightness minimum/no-flash and offline paths require separate qualification.",
                "External rules remain outside this action authority.",
            ],
        )
        entity = next((e for e in snapshot.entities if e.id == request.target), None)
        if isinstance(self.core.adapter, MilocoHome):
            trace.route = "miloco-scoped-device"
            if entity is not None:
                trace.target_binding_fingerprint = self.binding_fingerprint(entity)
        else:
            trace.route = "unavailable"
        event = Event(
            source="action-gateway",
            source_context=entity_source_context(self.core.adapter, entity) if entity is not None else None,
            kind="action-result",
            correlation_id=trace.correlation_id,
            causation_id=request.source_event_id if isinstance(request, CoreRuleEffect) else None,
            wall_time=trace.created_at,
            monotonic_time=time.monotonic(),
            boot_id=self.boot_id,
            payload={
                "action_id": trace.action_id,
                "status": trace.status,
                "code": trace.code,
                "write_attempted": False,
            },
        )
        trace.events.append(event)
        self.core.store.save_light_action(trace)
        if trace.status == "planned":
            self._deadlines[trace.action_id] = (
                time.monotonic() + (request.expires_at - trace.created_at).total_seconds()
            )
        return trace

    async def manual(self, request, *, before_readback):
        """首页的单次明确点击在同一派发锁内规划和执行，不接收外部快照或历史计划。"""
        if type(request) is not DevicePlanRequest:
            raise ValueError("device_request_required")
        if not isinstance(self.core.adapter, MilocoHome):
            return await self.plan(request)
        return await self._run(str(uuid4()), immediate=request, before_readback=before_readback)

    async def execute(self, action_id, *, managed_guard=None, dispatch_guard=None, managed_inputs=None,
                      before_readback=None):
        return await self._run(action_id, managed_guard=managed_guard, dispatch_guard=dispatch_guard,
                               managed_inputs=managed_inputs, before_readback=before_readback)

    @observe('action.approve', upstream='miloco', key='action_id')
    async def _run(self, action_id, **options):
        # 同一动作的重复调用等待各自的最终回读，不占用新手势需要的发送锁。
        execution_lock = self._execution_locks.setdefault(action_id, asyncio.Lock())
        async with execution_lock:
            with ExitStack() as observers:
                return await self._execute(action_id, observers, **options)

    def _confirmation_guard(self, adapter, trace):
        return lambda: self.core.adapter is adapter and self.authority_revision() == trace.authority_revision

    async def _execute(self, action_id, observers, *, immediate=None, managed_guard=None, dispatch_guard=None,
                       managed_inputs=None, before_readback=None):
        async with self._lock:
            sample = None
            if immediate is None:
                trace = self.core.store.light_action(action_id)
            else:
                adapter = self.core.adapter
                if not isinstance(adapter, MilocoHome) or self.core.store.light_action(key=immediate.idempotency_key):
                    raise ValueError("interrupted_plan")
                sample = await self._inputs(immediate, None)
                trace = await self._plan_locked(action_id, immediate, sample=(adapter, *sample))
                if trace.action_id != action_id:
                    raise ValueError("interrupted_plan")
            if trace is None:
                raise ValueError("not_found")
            if isinstance(trace.request, CoreRuleEffect) and managed_guard is None:
                raise ValueError("managed_guard_required")
            if trace.status != "planned":
                return trace
            if trace.boot_id != self.boot_id or action_id not in self._deadlines:
                return self._stage(trace, "expired", "restart_requires_new_plan")
            if time.monotonic() >= self._deadlines[action_id]:
                return self._stage(trace, "expired", "expired_request")
            if trace.route != "miloco-scoped-device" or not isinstance(self.core.adapter, MilocoHome):
                return self._stage(trace, "rejected", "source_unavailable")
            # 仅同一次点击持锁期间刚完成的严格采样可用。分步批准和规则仍独立重读。
            snapshot, controls = sample if sample is not None else await self._inputs(trace.request, managed_inputs)
            revision = self.authority_revision()
            code = self._policy(trace.request, snapshot, revision, controls)
            if revision != trace.authority_revision:
                code = "authority_changed"
            if time.monotonic() >= self._deadlines[action_id]:
                code = "expired_request"
            if isinstance(trace.request, CoreRuleEffect):
                code = managed_guard(snapshot) or code
            if code:
                return self._stage(trace, "expired" if code == "expired_request" else "rejected", code)
            if dispatch_guard is not None and dispatch_guard() is not True:
                raise ValueError("dispatch_guard_rejected")
            # 访问网络前先持久化发送占用记录，写库或状态比较失败则不发送。
            # 其他 Core 也不能重复领取同一计划。
            def mark_sent():
                nonlocal trace
                trace = self._stage(trace, "sent", "send_claim_recorded")

            try:
                entity = next(e for e in snapshot.entities if e.id == trace.request.target)
                adapter = self.core.adapter
                epoch, _ = adapter.service.grant_state()
                def still_current():
                    return (writer.ready_to_send() and time.monotonic() < self._deadlines.get(action_id, 0)
                            and self.core.adapter is adapter
                            and self.authority_revision() == trace.authority_revision
                            and (dispatch_guard is None or dispatch_guard() is True)
                            and (managed_guard is None or not managed_guard(snapshot)))
                if trace.target_binding_fingerprint != self.binding_fingerprint(entity):
                    return self._stage(trace, "rejected", "source_conflict")
                writer = MilocoWriter(adapter,controls[entity.id],trace.request,
                                      action_id=action_id,epoch=epoch,guard=still_current,on_dispatch=mark_sent,
                                      confirmation_guard=self._confirmation_guard(adapter, trace))
                observers.enter_context(adapter.watch_confirmation(writer))
                async with asyncio.timeout(max(0, self._deadlines[action_id] - time.monotonic())):
                    if writer.target.kind == "cover":
                        preflight = await writer.cover_preflight()
                        if not still_current():
                            return self._stage(trace, "rejected", "source_conflict")
                        if preflight is not None:
                            code, reported = preflight
                            if code == "already_at_target":
                                return self._stage(trace, "reported_match", code, reported=reported)
                            return self._stage(trace, "rejected", code, reported=reported)
                    outcome = await writer.send(trace.request.desired)
                if outcome != "accepted":
                    return self._stage(
                        trace, "failed" if outcome == "rejected_by_miloco" else "unknown_outcome", outcome
                    )
                trace = self._stage(trace,"accepted","miloco_accepted")
                if not writer.read_iids():
                    return trace
            except asyncio.CancelledError:
                if trace.status == "planned":
                    self._stage(trace,"rejected","cancelled_before_dispatch")
                else:
                    self._stage(trace, "unknown_outcome", "request_cancelled_after_send")
                raise
            except (httpx.HTTPError, ValueError, TimeoutError, OSError) as exc:
                if trace.status == "planned":
                    return self._stage(trace,"rejected",str(exc) if isinstance(exc,MilocoError) else "source_unavailable")
                return self._stage(trace, "unknown_outcome", "readback_or_transport_unavailable")

        # 慢设备的只读到位检查不应占住发送队列，让下一次手势在等待时过期。
        # 上方仍按顺序校验发送占用、权限和时效，再发送请求；回读不会重发。
        try:
            # 确认网关接受且已记账后，首页可交还全屋派发锁。同一动作仍由执行锁保护。
            if before_readback is not None:
                await before_readback()
            reported = await self._settle(writer, trace.request.desired)
            matches = writer.matches(trace.request.desired, reported)
            return self._stage(
                trace,
                "reported_match" if matches else "unknown_outcome",
                "miloco_reported_match" if matches else "reported_state_mismatch",
                reported=reported,
            )
        except asyncio.CancelledError:
            self._stage(trace, "unknown_outcome", "request_cancelled_after_send")
            raise
        except (httpx.HTTPError, ValueError, TimeoutError, OSError):
            return self._stage(trace, "unknown_outcome", "readback_or_transport_unavailable")

    async def _settle(self, writer, desired):
        """在有界时间内等待设备异步回报，设备请求只发送一次。

        延迟重试仅用于读取；发送失败或结果不明时直接标记 unknown_outcome，
        不进入此流程，也不重发设备请求。
        """
        reported = None
        async for _ in writer.verification_times():
            try:
                async with asyncio.timeout(2):
                    reported = await writer.readback()
                if writer.matches(desired, reported):
                    return reported
            except MilocoError as exc:
                if str(exc) in {"miloco_scope_changed", "miloco_authorization_required", "miloco_invalid_credentials"}:
                    raise
            except (httpx.HTTPError, ValueError, TimeoutError, OSError):
                continue
        if reported is None:
            raise ValueError("unavailable_readback")
        return reported

    @observe('action.reconcile', upstream='miloco', key='action_id')
    async def reconcile(self, action_id):
        """Explicit read-only reconciliation. Never sends or re-enqueues an action."""
        async with self._lock:
            trace = self.core.store.light_action(action_id)
            if trace is None:
                raise ValueError("not_found")
            if (trace.status != "unknown_outcome" or not self._owner_owned
                    or trace.route != "miloco-scoped-device" or not isinstance(self.core.adapter, MilocoHome)):
                return trace
            snapshot = await self.core.snapshot()
            adapter = self.core.adapter
            entity = next((e for e in snapshot.entities if e.id == trace.request.target), None)
            if entity:
                if trace.target_binding_fingerprint != self.binding_fingerprint(entity) or trace.authority_revision != self.authority_revision():
                    return trace
                try:
                    writer = MilocoWriter(adapter, adapter.household_controls[entity.id], trace.request,
                                          action_id=action_id, epoch=None, guard=None,
                                          confirmation_guard=self._confirmation_guard(adapter, trace))
                    if not writer.read_iids():
                        return trace
                    with adapter.watch_confirmation(writer):
                        reported = await writer.readback()
                except (MilocoError,httpx.HTTPError,TimeoutError,OSError,KeyError):
                    return trace
                recent = datetime.now(UTC) < trace.request.expires_at + timedelta(seconds=60)
                reported["causality"] = "unknown"
                return self._stage(trace, "reported_match" if reported["matched"] and recent else "unknown_outcome",
                                   "readback_match_causality_unconfirmed" if reported["matched"] and recent else "late_or_mismatched_readback",
                                   reported=reported)
            return trace

    async def read_light(self, entity):
        adapter = self.core.adapter
        if isinstance(adapter, MilocoHome):
            target = adapter.household_controls.get(entity.id)
            if target is None:
                raise ValueError("brightness_state_unavailable")
            report = await target.light_readback(adapter)
            return {**report, "received_at": datetime.now(UTC).isoformat()}
        raise ValueError("brightness_state_unavailable")

    def binding_fingerprint(self, entity):
        adapter = self.core.adapter
        if not isinstance(adapter, MilocoHome):
            return None
        return miloco_digest([adapter.scope, entity.id, sorted((b.source, b.external_id) for b in entity.bindings)])
