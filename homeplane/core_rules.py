"""Friday 家庭规则通过当前家庭来源的实时订阅、授权和动作记录执行。"""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from .action_contracts import CoreRuleEffect
from .automation_attention import AutomationAttention
from .contracts import Event
from .core_rule_contracts import CoreRulePlan, CoreRuleRecord, CoreRuleRun, core_record
from .core_schedule import CoreSchedule
from .miloco_home import MilocoHome
from .miloco_query import RuleSelection
from .miloco_protocol import MilocoError
from .rule_compiler import compile_rule, evaluate_rule
from .rule_contracts import (
    CLOCK_TRIGGERS,
    CancelInstruction,
    DecisionCondition,
    DelayInstruction,
    DeviceInstruction,
    FeedbackInstruction,
    ModeLease,
    NumericCondition,
    RuleTrial,
    digest,
)


class CoreRules:
    def __init__(self, core, owner, *, catalog=None):
        self.core, self.store, self.owner = core, core.store, owner
        self.catalog = catalog
        self.boot_id, self.lock = str(uuid4()), asyncio.Lock()
        self.deadlines = {}
        self.generation = 0
        self.on_change = None
        with self.store.connection:
            self.store.connection.execute(
                "CREATE TABLE IF NOT EXISTS core_owned_rules (id TEXT PRIMARY KEY, body TEXT)"
            )
            self.store.connection.execute(
                "CREATE TABLE IF NOT EXISTS core_rule_plans (id TEXT PRIMARY KEY, key TEXT UNIQUE, digest TEXT, created TEXT, body TEXT)"
            )
        if self.owner.owned:
            self.prune()

    def changed(self):
        self.generation += 1
        if self.on_change is not None:
            self.on_change()

    def prune(self):
        """Expire diagnostic drafts; retained rule versions and rollback receipts are configuration."""
        cutoff = datetime.now(UTC) - timedelta(days=7)
        with self.store.connection:
            for identifier, body in self.store.connection.execute(
                "SELECT id,body FROM core_rule_plans"
            ).fetchall():
                plan = CoreRulePlan.model_validate_json(body)
                if plan.created_at < cutoff and plan.status != "verified":
                    self.store.connection.execute("DELETE FROM core_rule_plans WHERE id=?", (identifier,))
                    self.deadlines.pop(identifier, None)

    def available(self):
        adapter = self.core.adapter
        if not self.owner.owned or self.core.actions is None:
            return False
        if not isinstance(adapter, MilocoHome) or not self.core.actions.authority_revision():
            return False
        health = adapter.health()
        return bool(health.get("continuous_subscription") and health.get("registry_available")
                    and health.get("transport") == "online" and health.get("diagnostic_journal_available")
                    and not health.get("observation_gap"))

    def context(self):
        a = self.core.adapter
        revision = self.core.actions.authority_revision() if self.core.actions else None
        return {
            "available": self.available(),
            "owner_available": self.owner.owned,
            "boot_id": self.boot_id,
            "fingerprint": digest(
                [
                    self.boot_id,
                    type(a).__name__,
                    getattr(a, "_boot", None),
                    getattr(a, "url", None),
                    getattr(a, "instance_id", None),
                    revision,
                    [(r.id, r.fingerprint) for r in self.records()],
                ]
            ),
            "simulated": False,
            "backend": "home_core",
            "core_independent": False,
            "wan_independent": "unverified",
            "external_rules_intercepted": False,
            "real_write_attempted": False,
        }

    def records(self):
        return [
            CoreRuleRecord.model_validate_json(r[0])
            for r in self.store.connection.execute("SELECT body FROM core_owned_rules ORDER BY rowid")
        ]

    def read(self, identifier):
        row = self.store.connection.execute(
            "SELECT body FROM core_owned_rules WHERE id=?", (identifier,)
        ).fetchone()
        return CoreRuleRecord.model_validate_json(row[0]) if row else None

    @staticmethod
    def dependencies(rule):
        inputs = (
            (set() if isinstance(rule.trigger, CLOCK_TRIGGERS) else {rule.trigger.entity})
            | {c.entity for c in rule.conditions if isinstance(c, NumericCondition)}
        )
        return inputs, {x.target for x in rule.actions if hasattr(x, "target")}

    async def live_inputs(self, rules):
        adapter = self.core.adapter
        if (isinstance(adapter, MilocoHome) and adapter.scope and
                getattr(adapter.service, 'property_channel', None) == (adapter.url, adapter.scope)):
            ids = set()
            for rule in rules:
                inputs, targets = self.dependencies(rule)
                ids.update(inputs, targets)
            selection = RuleSelection(entities=ids, measurements=self.core.measurements)
            return await self.core.selected_inputs(adapter, selection)
        snapshot = await self.core.snapshot()
        return snapshot, getattr(adapter, 'household_controls', {})

    def scope(self, rule, snapshot):
        a = self.core.adapter
        inputs, targets = self.dependencies(rule)
        entities = {e.id: e for e in snapshot.entities + snapshot.derived_entities}
        # 离线的灯可能暂时缺少亮度和事件能力描述，身份仍由当前注册表绑定确定。
        # 独立灯组仍在每次派发前核对实际能力，其余规则继续校对完整作用域。
        partial_targets = targets - inputs if rule.execution.allow_partial_lighting else set()
        return digest(
            [
                getattr(a, "url", None),
                getattr(a, "instance_id", None),
                [
                    (
                        i,
                        [(b.source, b.external_id) for b in entities[i].bindings],
                        entities[i].kind,
                        [] if i in partial_targets else [c.model_dump(mode="json") for c in entities[i].capabilities],
                    )
                    for i in sorted(inputs | targets)
                    if i in entities
                ],
            ]
        )

    def _allowed(self):
        if not self.available():
            raise ValueError("core_rule_source_or_authority_unavailable")

    def _catalog_origin(self, selection):
        if self.catalog is None:
            raise ValueError("catalog_source_changed")
        return self.catalog.origin(selection)

    def _compilation(self, rule, snapshot):
        compilation = compile_rule(rule, snapshot)
        if (
            compilation.status != "requires_core"
            or compilation.simulated
            or any(isinstance(c, DecisionCondition) for c in rule.conditions)
            or any(isinstance(a, FeedbackInstruction) for a in rule.actions)
        ):
            raise ValueError("unsupported_core_compilation")
        if rule.execution.allow_partial_lighting:
            targets = {action.target for action in rule.actions}
            controls = self.core.adapter.household_controls if isinstance(self.core.adapter, MilocoHome) else {}
            devices = {controls[target].did for target in targets if target in controls}
            if len(devices) != len(targets):
                raise ValueError("partial_lighting_requires_distinct_registered_devices")
        return compilation

    def _acyclic(self, rule, old):
        rules = [r.rule for r in self.records() if r.enabled and (old is None or r.id != old.id)] + [rule]
        edges = {}
        for item in rules:
            if isinstance(item.trigger, CLOCK_TRIGGERS):
                continue
            affected = edges.setdefault(item.trigger.entity, set())
            for action in item.actions:
                if not hasattr(action, "target"):
                    continue
                affected.add(action.target)
                controls = getattr(self.core.adapter, "household_controls", {})
                target = controls.get(action.target)
                if target is None:
                    continue
                keys = action.desired if isinstance(action, DeviceInstruction) else ["power"]
                if getattr(action, "brightness", None) is not None:
                    keys = [*keys, "brightness"]
                for key in keys:
                    if field := target.fields.get(key):
                        # 服务动作实际改变这个原始属性，属性推送可能再次触发规则。
                        affected.add(target.entity.physical_source_id + ":" + field.iid)
        done, visiting = set(), set()

        def visit(node):
            if node in visiting:
                raise ValueError("owned_rule_cycle_unsupported")
            if node in done:
                return
            visiting.add(node)
            for other in edges.get(node, ()):
                visit(other)
            visiting.remove(node)
            done.add(node)

        for node in edges:
            visit(node)

    def plan_get(self, identifier):
        row = self.store.connection.execute(
            "SELECT body FROM core_rule_plans WHERE id=?", (identifier,)
        ).fetchone()
        if not row:
            raise ValueError("not_found")
        return CoreRulePlan.model_validate_json(row[0])

    def _save_plan(self, plan, *, key=None, request_digest=None):
        body = plan.model_dump_json()
        if len(body.encode()) > 65536:
            raise ValueError("core_plan_budget")
        if key is None:
            self.store.connection.execute("UPDATE core_rule_plans SET body=? WHERE id=?", (body, plan.id))
        else:
            self.store.connection.execute(
                "INSERT INTO core_rule_plans VALUES (?,?,?,?,?)",
                (plan.id, key, request_digest, plan.created_at.isoformat(), body),
            )

    def _stage(self, plan, status, code, **changes):
        updated = plan.model_copy(update={**changes, "status": status, "code": code})
        with self.store.connection:
            self._save_plan(updated)
        return updated

    def _live(self, plan):
        self._allowed()
        if (
            plan.boot_id != self.boot_id
            or time.monotonic() >= self.deadlines.get(plan.id, 0)
            or datetime.now(UTC) >= plan.expires_at
        ):
            raise ValueError("expired_core_preview")

    async def plan(self, request):
        async with self.lock:
            self._allowed()
            self.prune()
            if request.expected_context != self.context()["fingerprint"]:
                raise ValueError("source_conflict")
            now = datetime.now(UTC)
            from .rule_schedule import require_future_once
            require_future_once(request.rule.trigger, now)
            ttl = (request.expires_at - now).total_seconds()
            if not 0 < ttl <= 60:
                raise ValueError("expired_or_unsupported_ttl")
            deadline = time.monotonic() + ttl
            row = self.store.connection.execute(
                "SELECT digest,body FROM core_rule_plans WHERE key=?", (request.idempotency_key,)
            ).fetchone()
            if row:
                if row[0] != digest(request):
                    raise ValueError("source_conflict")
                previous = CoreRulePlan.model_validate_json(row[1])
                self._live(previous)
                return previous
            if self.store.connection.execute("SELECT count(*) FROM core_rule_plans").fetchone()[0] >= 256:
                raise ValueError("core_plan_capacity")
            old = self.read(request.record_id) if request.record_id else None
            if request.record_id and (not old or old.fingerprint != request.expected_fingerprint):
                raise ValueError("source_conflict")
            if old and (request.rule.id != old.rule.id or request.rule.revision != old.rule.revision + 1):
                raise ValueError("immutable_rule_identity_or_revision")
            if not old and any(r.rule.id == request.rule.id for r in self.records()):
                raise ValueError("rule_identity_exists")
            adapter = self.core.adapter
            snapshot = await self.core.snapshot()
            if adapter is not self.core.adapter or request.expected_context != self.context()["fingerprint"]:
                raise ValueError("source_conflict")
            if time.monotonic() >= deadline or datetime.now(UTC) >= request.expires_at:
                raise ValueError("expired_core_request")
            self._allowed()
            compilation = self._compilation(request.rule, snapshot)
            self._acyclic(request.rule, old)
            origin = old.catalog_origin if old else None
            if request.catalog_selection:
                origin = self._catalog_origin(request.catalog_selection)
            start_paused = request.start_paused or request.catalog_selection is not None
            authority = self.core.actions.authority_revision()
            identifier = str(uuid4())
            new = core_record(
                "core:version:" + identifier,
                request.rule,
                False,
                self.scope(request.rule, snapshot),
                authority,
                catalog_origin=origin,
            )
            plan = CoreRulePlan(
                id=identifier,
                boot_id=self.boot_id,
                context_fingerprint=request.expected_context,
                created_at=now,
                expires_at=now + timedelta(minutes=5),
                old=old,
                new=new,
                compilation=compilation,
                approval_digest=digest(
                    [
                        old.model_dump(mode="json") if old else None,
                        new.model_dump(mode="json"),
                        compilation.model_dump(mode="json"),
                        request.expected_context,
                        start_paused,
                    ]
                ),
                status="validated",
                start_paused=start_paused,
                code="awaiting_non_actuating_trial",
            )
            with self.store.connection:
                self._save_plan(plan, key=request.idempotency_key, request_digest=digest(request))
            self.deadlines[identifier] = time.monotonic() + 300
            return plan

    async def _check(self, plan):
        self._live(plan)
        from .rule_schedule import require_future_once
        require_future_once(plan.new.rule.trigger, datetime.now(UTC))
        if plan.context_fingerprint != self.context()["fingerprint"]:
            raise ValueError("source_conflict")
        adapter = self.core.adapter
        snapshot = await self.core.snapshot()
        self._live(plan)
        require_future_once(plan.new.rule.trigger, datetime.now(UTC))
        revision = self.core.actions.authority_revision()
        if (
            adapter is not self.core.adapter
            or plan.context_fingerprint != self.context()["fingerprint"]
            or revision != plan.new.authority_revision
            or self.scope(plan.new.rule, snapshot) != plan.new.source_scope
            or digest(self._compilation(plan.new.rule, snapshot)) != digest(plan.compilation)
            or (plan.old and self.read(plan.old.id) != plan.old)
        ):
            raise ValueError("source_conflict")
        if any(
            r.rule.id == plan.new.rule.id and (plan.old is None or r.enabled and r.id != plan.old.id)
            for r in self.records()
        ):
            raise ValueError("conflicting_owned_version")
        self._acyclic(plan.new.rule, plan.old)
        if plan.old is None and plan.new.catalog_origin:
            if self._catalog_origin(plan.new.catalog_origin) != plan.new.catalog_origin:
                raise ValueError("catalog_source_changed")
        return snapshot

    async def trial(self, identifier):
        async with self.lock:
            plan = self.plan_get(identifier)
            if plan.status not in {"validated", "awaiting_approval"}:
                return plan
            snapshot = await self._check(plan)
            now = datetime.now(UTC)
            trigger = plan.new.rule.trigger
            if isinstance(trigger, CLOCK_TRIGGERS):
                from .rule_schedule import clock_payload, next_occurrence
                occurrence = next_occurrence(trigger, now)
                if occurrence is None:
                    raise ValueError('schedule_time_unavailable')
                payload = clock_payload(trigger, occurrence)
            else:
                payload = {"entity_id": trigger.entity, "capability": trigger.capability}
            if trigger.type == "state_transition":
                payload.update({"from": trigger.from_value, "to": trigger.to_value})
            elif trigger.type == 'event':
                payload["value"] = trigger.value
            event = Event(
                source="SIMULATED-core-rule-trial",
                correlation_id=plan.id,
                kind="state-transition" if trigger.type == "state_transition" else "source-report",
                wall_time=now,
                monotonic_time=time.monotonic(),
                boot_id=self.core.adapter._boot,
                payload=payload,
                simulated=True,
            )
            modes = {
                k: ModeLease(value=False, issued_at=now, valid_until=now + timedelta(seconds=30))
                for k in ("home.sleep", "home.manual")
            }
            result = evaluate_rule(
                plan.new.rule,
                snapshot,
                RuleTrial(event=event, modes=modes),
                now=now,
                allow_core=True,
                preview=True,
            )
            known_false=bool(result.reasons) and all(reason.startswith('condition_false:') or reason=='outside_time_window' for reason in result.reasons)
            return self._stage(
                plan,
                "awaiting_approval" if result.outcome == "matched" or result.outcome=='suppressed' and known_false else "validated",
                "conditions_currently_false_no_device_write" if known_false else "assumed_awake_trial_no_device_write",
                trial=result,
            )

    async def apply(self, request, *, commit_guard=None):
        async with self.lock:
            plan = self.plan_get(request.plan_id)
            if plan.status != "awaiting_approval":
                return plan
            if request.approval_digest != plan.approval_digest:
                raise ValueError("approval_conflict")
            await self._check(plan)
            if commit_guard is not None and commit_guard() is not True:
                raise ValueError('core_rule_commit_cancelled')
            if self.store.connection.execute("SELECT count(*) FROM core_owned_rules").fetchone()[0] >= 64:
                raise ValueError("core_rule_capacity")
            saved = plan.new.with_enabled(not plan.start_paused)
            with self.store.connection:
                if plan.old:
                    if self.read(plan.old.id) != plan.old:
                        raise ValueError("source_conflict")
                    paused = plan.old.with_enabled(False)
                    self.store.connection.execute(
                        "UPDATE core_owned_rules SET body=? WHERE id=?", (paused.model_dump_json(), paused.id)
                    )
                self.store.connection.execute(
                    "INSERT INTO core_owned_rules VALUES (?,?)", (saved.id, saved.model_dump_json())
                )
                plan = plan.model_copy(
                    update={
                        "new": saved,
                        "status": "verified",
                        "code": "atomic_core_configuration_verified_not_physical",
                    }
                )
                self._save_plan(plan)
            self.changed()
            return plan

    async def rollback(self, identifier, *, commit_guard=None):
        async with self.lock:
            if not self.owner.owned:
                raise ValueError("core_rule_owner_unavailable")
            plan = self.plan_get(identifier)
            if plan.status != "verified":
                return plan
            if self.read(plan.new.id) != plan.new:
                raise ValueError("source_edited_no_automatic_overwrite")
            if plan.old:
                old = self.read(plan.old.id)
                expected = plan.old.with_enabled(False)
                if old != expected:
                    raise ValueError("source_edited_no_automatic_overwrite")
            if commit_guard is not None and commit_guard() is not True:
                raise ValueError('core_rule_commit_cancelled')
            with self.store.connection:
                disabled = plan.new.with_enabled(False)
                self.store.connection.execute(
                    "UPDATE core_owned_rules SET body=? WHERE id=?", (disabled.model_dump_json(), disabled.id)
                )
                if plan.old:
                    self.store.connection.execute(
                        "UPDATE core_owned_rules SET body=? WHERE id=?",
                        (plan.old.model_dump_json(), plan.old.id),
                    )
                plan = plan.model_copy(
                    update={
                        "status": "rolled_back",
                        "code": "core_configuration_restored_no_device_compensation",
                    }
                )
                self._save_plan(plan)
            self.changed()
            return plan

    def listing(self):
        return {
            **self.context(),
            "records": [r.model_dump(mode="json") for r in self.records()],
            "plans": [
                json.loads(r[0])
                for r in self.store.connection.execute(
                    "SELECT body FROM core_rule_plans ORDER BY rowid DESC LIMIT 10"
                )
            ],
            "native_deployment": "unsupported",
            "limitation": "Only reviewed project-owned Core rules; no foreign rule/YAML/Graph writes.",
        }


class CoreRuleRuntime:
    RUN_CAPACITY = 1000

    def __init__(self, manager):
        self.manager, self.core, self.store = manager, manager.core, manager.store
        self.boot_id = str(uuid4())
        self.pending = {}
        self.queue = []
        self.modes = {}
        self.mode_deadline = 0
        self.mode_generation = -1
        self._trigger_generation = -1
        self._trigger_entities = frozenset()
        self.execution_enabled = True
        self.manual_until = 0.0
        self.mode_source_guard = None
        self.on_manual_hold = None
        self.worker = None
        self.wake = asyncio.Event()
        manager.on_change = self.wake.set
        self.closed = False
        self.failure = None
        self.seen_ingress = 0
        self.last_prune = 0
        with self.store.connection:
            self.store.connection.execute(
                "CREATE TABLE IF NOT EXISTS core_rule_runs (id TEXT PRIMARY KEY, event_id TEXT, rule_id TEXT, created TEXT, body TEXT, UNIQUE(event_id,rule_id))"
            )
        self.clock = CoreSchedule(self)
        self.attention = AutomationAttention(self)
        if manager.owner.owned:
            for row in self.store.connection.execute("SELECT body FROM core_rule_runs").fetchall():
                run = CoreRuleRun.model_validate_json(row[0])
                if run.status in {"running", "waiting"}:
                    attempted = any(
                        (trace := self.store.light_action(e.get("action_id"))) and trace.real_write_attempted
                        for e in run.effects
                        if e.get("action_id")
                    )
                    self._stage(
                        run,
                        "unknown_outcome" if attempted else "cancelled",
                        "restart_discards_pending_never_replays",
                        real_write_attempted=run.real_write_attempted or attempted,
                    )
            self.prune()

    def prune(self):
        if time.monotonic() - self.last_prune < 3600:
            return
        cutoff = datetime.now(UTC) - timedelta(days=7)
        with self.store.connection:
            for identifier, body in self.store.connection.execute(
                "SELECT id,body FROM core_rule_runs"
            ).fetchall():
                run = CoreRuleRun.model_validate_json(body)
                if run.created_at < cutoff and run.status not in {"running", "waiting"}:
                    self.store.connection.execute("DELETE FROM core_rule_runs WHERE id=?", (identifier,))
            self.attention.prune()
        self.last_prune = time.monotonic()

    def start(self):
        if self.worker is None and not self.closed and not self.failure and self.manager.owner.owned:
            self.worker = asyncio.create_task(self._worker(), name="home-core-rule-runtime")

    def enqueue(self, adapter, events):
        if adapter is not self.core.adapter or self.closed or self.failure:
            return
        self.seen_ingress += len(events)
        if any(e.kind == "observation-gap" for e in events):
            self._discard_live_work("observation_gap_no_replay")
        # 普通遥测仍入账，但无需逐帧读取规则或重新计算日历。待执行动作仍及时复核。
        for event in events:
            if not self._live_trigger(event) or event.payload.get("trigger_eligible") is not True:
                continue
            # 只复用候选实体集合。每次规则变更都会递增版本，执行前仍核对规则和授权。
            if self._trigger_generation != self.manager.generation:
                self._trigger_entities = frozenset(
                    r.rule.trigger.entity for r in self.manager.records()
                    if r.enabled and not isinstance(r.rule.trigger, CLOCK_TRIGGERS)
                )
                self._trigger_generation = self.manager.generation
            entity = event.payload.get("entity_id")
            if isinstance(entity, str) and entity in self._trigger_entities:
                if len(self.queue) >= 32:
                    self._recover_live_gap("live_event_queue_overflow_no_replay")
                    break
                self.queue.append((adapter, event))
        self.start()
        if self.queue or self.pending:
            self.wake.set()

    def _reserve_run_receipt(self, now):
        db = self.store.connection
        if db.execute("SELECT count(*) FROM core_rule_runs").fetchone()[0] < self.RUN_CAPACITY:
            return True
        # 旧的终态记录可让出空间。当期注册事件、日历回执及未确认动作继续保留。
        current = ["", *(event.event_id for event in getattr(self.core.adapter, "_events", ()))]
        parameters = ",".join("?" for _ in current)
        removed = db.execute(
            "DELETE FROM core_rule_runs WHERE id IN ("
            "SELECT id FROM core_rule_runs WHERE created<? AND id NOT LIKE 'clock-run:%' "
            f"AND event_id NOT IN ({parameters}) AND json_extract(body,'$.status') "
            "IN ('completed','partial','cancelled','suppressed') ORDER BY created,rowid LIMIT 1"
            ") RETURNING id",
            ((now - timedelta(seconds=30)).isoformat(), *current),
        ).fetchone()
        if removed:
            self.store.connection.execute("DELETE FROM home_task_run_titles WHERE run_id=?", removed)
            self.store.connection.execute("DELETE FROM home_task_attention_seen WHERE run_id=?", removed)
        return removed is not None

    def _save(self, run, *, new=False):
        if len(run.model_dump_json().encode()) > 16384:
            raise ValueError("core_run_budget")
        now = datetime.now(UTC)
        event = Event(
            source="core-rule-runtime",
            kind="action-result",
            causation_id=run.event_id,
            correlation_id=run.id,
            wall_time=now,
            monotonic_time=time.monotonic(),
            boot_id=self.boot_id,
            payload={
                "rule_run_id": run.id,
                "status": run.status,
                "code": run.code,
                "real_write_attempted": run.real_write_attempted,
                "physical_confirmation": False,
            },
        )
        with self.store.connection:
            if new:
                if not self._reserve_run_receipt(now):
                    self.store.append_events([event.model_copy(update={"payload": {
                        "status": "suppressed", "code": "run_receipt_storage_unavailable",
                        "real_write_attempted": False,
                    }})])
                    return False
                result = self.store.connection.execute(
                    "INSERT OR IGNORE INTO core_rule_runs VALUES (?,?,?,?,?)",
                    (run.id, run.event_id, run.rule_id, run.created_at.isoformat(), run.model_dump_json()),
                )
                if result.rowcount != 1:
                    return False
                self.attention.remember(run)
            else:
                self.store.connection.execute(
                    "UPDATE core_rule_runs SET body=? WHERE id=?", (run.model_dump_json(), run.id)
                )
            self.store.append_events([event])
        return True

    def _stage(self, run, status, code, **changes):
        updated = run.model_copy(update={**changes, "status": status, "code": code})
        self._save(updated)
        return updated

    def _cancel(self, key, code):
        item = self.pending.pop(key, None)
        if item:
            item["cancelled"] = True
            traces = [
                t
                for e in item["run"].effects
                if e.get("action_id") and (t := self.store.light_action(e["action_id"]))
            ]
            unknown = any(t.real_write_attempted and t.status != "reported_match" for t in traces)
            self._stage(
                item["run"],
                "unknown_outcome" if unknown else "cancelled",
                code,
                real_write_attempted=item["run"].real_write_attempted
                or any(t.real_write_attempted for t in traces),
            )

    def _fail(self, code):
        self.failure = code
        self.queue.clear()
        for key in list(self.pending):
            try:
                self._cancel(key, code + "_no_retry")
            except Exception:
                self.pending.pop(key, None)

    def _discard_live_work(self, code):
        self.queue.clear()
        self.modes = {}
        self.mode_deadline = 0
        for key in list(self.pending):
            self._cancel(key, code)

    def _recover_live_gap(self, code):
        self._discard_live_work(code)
        now = datetime.now(UTC)
        self.store.append_events([Event(
            source="core-rule-runtime", kind="observation-gap", correlation_id=self.boot_id,
            wall_time=now, received_at=now, monotonic_time=time.monotonic(), boot_id=self.boot_id,
            payload={"reason": code},
        )])

    async def _live_snapshot(self, rules):
        try:
            async with asyncio.timeout(2):
                snapshot, _ = await self.manager.live_inputs(rules)
                return snapshot
        except (TimeoutError, ConnectionError, httpx.TransportError, MilocoError):
            # 只自动恢复读快照中断。清除旧事件和模式租约，等待重新核对后的新事件。
            self._recover_live_gap("snapshot_interrupted_no_replay")
            return None

    async def invalidate(self, code):
        self.queue.clear()
        self.modes = {}
        self.mode_deadline = 0
        async with self.manager.lock:
            for key in list(self.pending):
                self._cancel(key, code)

    async def set_execution(self, enabled, *, manual_seconds=0):
        """Automatic intent and temporary manual hold never rewrite household mode."""
        if type(enabled) is not bool or type(manual_seconds) is not int or not 0 <= manual_seconds <= 300:
            raise ValueError("invalid_mode_window")
        async with self.manager.lock:
            self.execution_enabled = enabled
            if manual_seconds:
                self.manual_until = time.monotonic() + manual_seconds
            self.queue.clear()
            for key in list(self.pending):
                self._cancel(key, "explicit_mode_changed")
        self.wake.set()
        return self.status()

    async def hold_for_manual(self, seconds=60):
        """Cancel pending automation without changing user intent or mode leases.

        Only fresh ingress after the hold may act; queued work is never replayed.
        A manual control must not wake a sleeping home or resume paused tasks.
        """
        if type(seconds) is not int or not 1 <= seconds <= 300:
            raise ValueError('invalid_mode_window')
        async with self.manager.lock:
            self.manual_until = max(self.manual_until, time.monotonic() + seconds)
            if self.on_manual_hold is not None:self.on_manual_hold(seconds)
            self.queue.clear()
            for key in list(self.pending):
                self._cancel(key, 'explicit_console_action_takes_over')
        self.wake.set()
        return self.status()

    async def renew_awake(self, expected_modes):
        """A maintenance waiter cannot overwrite a newer sleep/unknown decision."""
        async with self.manager.lock:
            now = datetime.now(UTC)
            if (not self.execution_enabled or self.closed or self.failure
                    or self.modes is not expected_modes
                    or self.mode_generation != self.manager.generation
                    or time.monotonic() >= self.mode_deadline
                    or set(self.modes) != {'home.sleep', 'home.manual'}
                    or any(m.value or not m.issued_at <= now < m.valid_until for m in self.modes.values())):
                return
            self.manager._allowed()
            self.mode_deadline = time.monotonic() + 1800
            self.modes = {key: lease.model_copy(update={'valid_until': now + timedelta(seconds=1800)})
                          for key, lease in self.modes.items()}

    async def renew_intent(self, expected_modes, ttl, guard):
        """Renew the same explicit household choice without cancelling pending work."""
        if type(ttl) is not int or not 1 <= ttl <= 60:
            raise ValueError('invalid_mode_window')
        async with self.manager.lock:
            now = datetime.now(UTC)
            if (self.closed or self.failure or self.modes is not expected_modes
                    or self.mode_generation != self.manager.generation
                    or time.monotonic() >= self.mode_deadline
                    or set(self.modes) != {'home.sleep', 'home.manual'}
                    or any(not lease.issued_at <= now < lease.valid_until for lease in self.modes.values())
                    or self.modes['home.sleep'].value and self.modes['home.manual'].value):
                return
            self.manager._allowed()
            if guard() is not True:
                return
            self.mode_deadline = time.monotonic()+ttl
            self.modes = {key: lease.model_copy(update={'valid_until': now+timedelta(seconds=ttl)})
                          for key, lease in self.modes.items()}

    async def set_mode(self, mode, ttl=60):
        if (
            mode not in {"awake", "sleep", "manual", "unknown"}
            or type(ttl) is not int
            or not 1 <= ttl <= 1800
        ):
            raise ValueError("invalid_mode_window")
        self.queue.clear()
        self.modes = {}
        self.mode_deadline = 0
        async with self.manager.lock:
            if mode != "unknown":
                self.manager._allowed()
            if mode != "unknown" and (self.closed or self.failure):
                raise ValueError("core_runtime_unavailable")
            self.queue.clear()
            for key in list(self.pending):
                self._cancel(key, "explicit_mode_changed")
            now = datetime.now(UTC)
            self.mode_deadline = time.monotonic() + ttl
            self.mode_generation = self.manager.generation
            self.modes = (
                {}
                if mode == "unknown"
                else {
                    k: ModeLease(value=(mode == v), issued_at=now, valid_until=now + timedelta(seconds=ttl))
                    for k, v in [("home.sleep", "sleep"), ("home.manual", "manual")]
                }
            )
        self.start()
        self.wake.set()
        return self.status()

    def get(self, identifier):
        row = self.store.connection.execute(
            "SELECT body FROM core_rule_runs WHERE id=?", (identifier,)
        ).fetchone()
        if not row:
            raise ValueError("not_found")
        return CoreRuleRun.model_validate_json(row[0])

    def status(self):
        available = self.manager.available() and not self.closed and not self.failure
        mono, now = time.monotonic(), datetime.now(UTC)
        worker_running = bool(self.worker and not self.worker.done())
        mode_current = (self.mode_generation == self.manager.generation
                        and mono < self.mode_deadline
                        and set(self.modes) == {'home.sleep', 'home.manual'}
                        and all(m.issued_at <= now < m.valid_until for m in self.modes.values()))
        execution_state = ('unavailable' if not available else
                           'paused' if not self.execution_enabled else
                           'manual' if mono < self.manual_until else
                           'awaiting_mode' if not mode_current else
                           'manual' if self.modes['home.manual'].value else
                           'sleeping' if self.modes['home.sleep'].value else
                           'starting' if not worker_running else 'ready')
        records = self.manager.records()
        clock = self.clock.status(records)
        # 已完成或过期的一次性任务不再等待家庭模式。沿用同一次读取的记录。
        active_count = clock["scheduled_count"] + sum(
            r.enabled and not isinstance(r.rule.trigger, CLOCK_TRIGGERS) for r in records)
        return {
            "active_rule_count": active_count,
            "available": available,
            "simulated": False,
            "backend": "home_core",
            "core_independent": False,
            "wan_independent": "unverified",
            "modes": {k: v.model_dump(mode="json") for k, v in self.modes.items()},
            "mode_revision_valid": self.mode_generation == self.manager.generation,
            "mode_window_current": mode_current,
            "execution_state": execution_state,
            "automatic_enabled": self.execution_enabled,
            "manual_hold_active": time.monotonic() < self.manual_until,
            "pending_count": len(self.pending),
            "queued_count": len(self.queue),
            "worker_running": worker_running,
            "worker_failure": self.failure,
            "seen_live_ingress_count": self.seen_ingress,
            "clock": clock,
            "task_attention": self.attention.status(clock, records),
            "runs": [
                json.loads(r[0])
                for r in self.store.connection.execute(
                    "SELECT body FROM core_rule_runs ORDER BY rowid DESC LIMIT 20"
                )
            ],
            "external_rules_intercepted": False,
            "replay_policy": "never_actuate",
        }

    def _guard(self, item):
        now = datetime.now(UTC)
        mono = time.monotonic()
        record = item["record"]
        run = item["run"]
        if (
            self.closed
            or self.failure
            or item.get("cancelled")
            or not self.manager.available()
            or item["adapter"] is not self.core.adapter
        ):
            return "source_or_runtime_unavailable"
        if not self._current_connection(item["adapter"], item["event"]):
            return "old_connection_event_no_replay"
        if isinstance(record.rule.trigger, CLOCK_TRIGGERS) and not self.clock.current(item):
            return 'unregistered_clock_occurrence'
        if mono >= item["deadline"] or now < run.created_at or now >= run.expires_at:
            return "expired_event_no_replay"
        if not self.execution_enabled or mono < self.manual_until:
            return "guard_unknown_or_protected"
        if self.mode_source_guard is not None and self.mode_source_guard() is not True:
            return 'household_mode_source_unavailable'
        if self.mode_generation != self.manager.generation:
            return "rule_change_requires_fresh_mode_window"
        if mono >= self.mode_deadline or any(
            k not in self.modes
            or not self.modes[k].issued_at <= now < self.modes[k].valid_until
            or (self.modes[k].value and not (k == "home.sleep" and record.rule.safety.allow_during_sleep))
            for k in ("home.sleep", "home.manual")
        ):
            return "guard_unknown_or_protected"
        if (
            item["event"].wall_time < self.modes["home.sleep"].issued_at
            or (item["event"].received_at or item["event"].wall_time) < self.modes["home.sleep"].issued_at
        ):
            return "event_precedes_current_mode_window"
        revision = self.core.actions.authority_revision()
        if revision != record.authority_revision:
            return "authority_changed_requires_review"
        if self.manager.read(record.id) != record or not record.enabled:
            return "rule_paused_replaced_or_edited"
        return None

    @staticmethod
    def _live_trigger(event):
        return (event.kind == "state-transition" or event.kind == "source-report" and event.source == "miloco"
                and bool(event.source_context) and event.payload.get("live_packet") is True
                and event.payload.get("ingest_source") == "local_central" and bool(event.payload.get("event_iid")))

    @staticmethod
    def _current_connection(adapter, event):
        connection = getattr(adapter, "connection_id", None)
        return bool(connection and event.source_seq and event.source_seq.startswith(connection + ":"))

    async def ingest(self, adapter, event):
        async with self.manager.lock:
            if (
                self.closed
                or self.failure
                or not self.manager.available()
                or adapter is not self.core.adapter
                or event.simulated
                or not self._live_trigger(event)
                or event.payload.get("trigger_eligible") is not True
                or event.boot_id != adapter._boot
                or not self._current_connection(adapter, event)
                or not any(e == event for e in adapter._events)
            ):
                return {"accepted": False, "code": "unregistered_replay_or_foreign_event"}
            self.prune()
            now = datetime.now(UTC)
            mono = time.monotonic()
            age = (now - event.wall_time).total_seconds()
            if not 0 <= age <= 30 or not 0 <= mono - event.monotonic_time <= 30:
                return {"accepted": False, "code": "expired_or_future_event"}
            matching = [r.rule for r in self.manager.records() if r.enabled
                        and not isinstance(r.rule.trigger, CLOCK_TRIGGERS)
                        and event.payload.get("entity_id") == r.rule.trigger.entity]
            snapshot = await self._live_snapshot(matching)
            if snapshot is None:
                return {"accepted": False, "code": "snapshot_interrupted_no_replay"}
            if adapter is not self.core.adapter:
                return {"accepted": False, "code": "source_changed"}
            for record in self.manager.records():
                if (not record.enabled or isinstance(record.rule.trigger, CLOCK_TRIGGERS)
                        or event.payload.get("entity_id") != record.rule.trigger.entity):
                    continue
                if self.store.connection.execute(
                    "SELECT 1 FROM core_rule_runs WHERE event_id=? AND rule_id=?",
                    (event.event_id, record.rule.id),
                ).fetchone():
                    continue
                self._cancel(record.rule.id, "new_event_cancels_pending")
                now = datetime.now(UTC)
                mono = time.monotonic()
                remaining = min(
                    record.rule.execution.max_event_age_ms / 1000 - (now - event.wall_time).total_seconds(),
                    record.rule.execution.max_event_age_ms / 1000 - (mono - event.monotonic_time),
                )
                if remaining <= 0:
                    continue
                evaluated = evaluate_rule(
                    record.rule, snapshot, RuleTrial(event=event, modes=self.modes), now=now, allow_core=True
                )
                run = CoreRuleRun(
                    id=str(uuid4()),
                    record_id=record.id,
                    rule_id=record.rule.id,
                    fingerprint=record.fingerprint,
                    event_id=event.event_id,
                    boot_id=self.boot_id,
                    created_at=now,
                    expires_at=event.wall_time
                    + timedelta(milliseconds=record.rule.execution.max_event_age_ms),
                    status="running" if evaluated.outcome == "matched" else "suppressed",
                    code="live_event_admitted" if evaluated.outcome == "matched" else evaluated.reasons[0],
                )
                if not self._save(run, new=True):
                    continue
                if evaluated.outcome == "matched":
                    item = {
                        "run": run,
                        "record": record,
                        "adapter": adapter,
                        "event": event,
                        "cursor": 0,
                        "deadline": mono + remaining,
                        "due": mono,
                    }
                    code = self._guard(item)
                    if code or self.manager.scope(record.rule, snapshot) != record.source_scope:
                        self._stage(run, "suppressed", code or "source_binding_changed")
                    else:
                        self.pending[record.rule.id] = item
        await self.tick()
        return {"accepted": True, "simulated": False}

    async def tick(self):
        await self.clock.poll()
        async with self.manager.lock:
            for key, item in list(self.pending.items()):
                if code := self._guard(item):
                    self._cancel(key, code)
                    continue
                snapshot = await self._live_snapshot([item["record"].rule])
                if snapshot is None:
                    return
                if code := self._guard(item):
                    self._cancel(key, code)
                    continue
                if self.manager.scope(item["record"].rule, snapshot) != item["record"].source_scope:
                    self._cancel(key, "source_binding_changed")
                    continue
                guarded_rule = item["record"].rule.model_copy(
                    update={
                        "actions": [
                            a
                            for a in item["record"].rule.actions
                            if not isinstance(a, (DelayInstruction, CancelInstruction))
                        ]
                    }
                )
                checked = evaluate_rule(
                    guarded_rule,
                    snapshot,
                    RuleTrial(event=item["event"], modes=self.modes),
                    now=datetime.now(UTC),
                    allow_core=True,
                )
                if checked.outcome != "matched":
                    self._cancel(key, "revalidation:" + checked.reasons[0])
                    continue
                if time.monotonic() < item["due"]:
                    continue
                actions = item["record"].rule.actions
                while item["cursor"] < len(actions):
                    action = actions[item["cursor"]]
                    item["cursor"] += 1
                    if isinstance(action, DelayInstruction):
                        item["due"] = time.monotonic() + action.milliseconds / 1000
                        item["run"] = self._stage(item["run"], "waiting", "cancellable_delay")
                        break
                    if isinstance(action, CancelInstruction):
                        continue
                    fresh = await self._live_snapshot([item["record"].rule])
                    if fresh is None:
                        return
                    if code := self._guard(item):
                        self._cancel(key, code)
                        break
                    if self.manager.scope(item["record"].rule, fresh) != item["record"].source_scope:
                        self._cancel(key, "source_binding_changed")
                        break
                    result = evaluate_rule(
                        item["record"].rule.model_copy(update={"actions": [action]}),
                        fresh,
                        RuleTrial(event=item["event"], modes=self.modes),
                        now=datetime.now(UTC),
                        allow_core=True,
                    )
                    if result.outcome != "matched":
                        self._cancel(key, "send_guard:" + result.reasons[0])
                        break
                    if not result.commands:
                        item["run"] = self._stage(
                            item["run"], "running", "target_temporarily_unavailable",
                            effects=[*item["run"].effects, {
                                "instruction_id": action.id,
                                "target": action.target,
                                "status": "skipped_unavailable",
                                "code": "target_temporarily_unavailable",
                            }],
                        )
                        continue
                    command = result.commands[0]
                    entity = next(e for e in fresh.entities if e.id == command["target"])
                    operation = action.operation if isinstance(action, DeviceInstruction) else action.type
                    request = CoreRuleEffect(
                        target=entity.id,
                        operation=operation,
                        desired=command["desired"],
                        expected_state_version=entity.state_version,
                        expires_at=min(item["run"].expires_at, *[v.valid_until for v in self.modes.values()]),
                        idempotency_key="core:"
                        + digest([item["event"].event_id, item["record"].fingerprint, action.id]),
                        rule_id=item["record"].rule.id,
                        rule_fingerprint=item["record"].fingerprint,
                        run_id=item["run"].id,
                        source_event_id=item["event"].event_id,
                    )

                    def guard(current_snapshot):
                        if failure := self._guard(item):
                            return failure
                        if (
                            self.manager.scope(item["record"].rule, current_snapshot)
                            != item["record"].source_scope
                        ):
                            return "source_binding_changed"
                        evaluated = evaluate_rule(
                            item["record"].rule.model_copy(update={"actions": [action]}),
                            current_snapshot,
                            RuleTrial(event=item["event"], modes=self.modes),
                            now=datetime.now(UTC),
                            allow_core=True,
                        )
                        if evaluated.outcome != "matched":
                            return "guard:" + evaluated.reasons[0]
                        if not evaluated.commands:
                            return "target_temporarily_unavailable"
                        return None

                    async def inputs():
                        return await self.manager.live_inputs([item["record"].rule])

                    trace = await self.core.actions.plan(request, managed_guard=guard, managed_inputs=inputs)
                    item["run"] = self._stage(
                        item["run"],
                        "running",
                        "effect_prepared",
                        effects=[
                            *item["run"].effects,
                            {"action_id": trace.action_id, "instruction": command},
                        ],
                    )
                    if trace.status == "planned":
                        trace = await self.core.actions.execute(trace.action_id, managed_guard=guard, managed_inputs=inputs)
                    skipped = (trace.code == "target_temporarily_unavailable" and not trace.real_write_attempted)
                    effects = [
                        *item["run"].effects[:-1],
                        {"action_id": trace.action_id, "instruction": command,
                         "status": "skipped_unavailable" if skipped else trace.status, "code": trace.code},
                    ]
                    item["run"] = self._stage(
                        item["run"],
                        "running",
                        "effect_result_recorded",
                        effects=effects,
                        real_write_attempted=item["run"].real_write_attempted or trace.real_write_attempted,
                    )
                    if failure := self._guard(item):
                        self.pending.pop(key, None)
                        self._stage(
                            item["run"],
                            "unknown_outcome"
                            if trace.real_write_attempted and trace.status != "reported_match"
                            else "cancelled",
                            failure,
                        )
                        break
                    if not skipped and trace.status != "reported_match":
                        self.pending.pop(key, None)
                        self._stage(
                            item["run"],
                            "unknown_outcome" if trace.real_write_attempted else "cancelled",
                            "effect_not_verified_no_retry",
                        )
                        break
                else:
                    self.pending.pop(key, None)
                    statuses = {effect["status"] for effect in item["run"].effects}
                    if "skipped_unavailable" in statuses:
                        if "reported_match" in statuses:
                            self._stage(item["run"], "partial", "some_targets_temporarily_unavailable")
                        else:
                            self._stage(item["run"], "suppressed", "all_targets_temporarily_unavailable")
                    else:
                        self._stage(item["run"], "completed", "ha_reported_sequence_complete_not_physical")

    async def _worker(self):
        while not self.closed and not self.failure:
            try:
                while self.queue:
                    adapter, event = self.queue.pop(0)
                    await self.ingest(adapter, event)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._fail("core_worker_failed")
                return
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=0.1 if self.pending else self.clock.wait_seconds())
            except TimeoutError:
                pass
            finally:
                self.wake.clear()

    async def close(self):
        self.closed = True
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        await self.invalidate("runtime_closed_no_replay")
