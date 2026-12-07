"""按当前账号、家庭、条目以及本次确切内容派发 Miloco 原生管理操作。"""

from __future__ import annotations

from .miloco_automations import NativeAutomations, record_revision, segment
from .miloco_device_access import ControlScope, MilocoAccess
from .miloco_protocol import MilocoError, miloco_digest
from .miloco_scope import selected_home

RULE_FIELDS = set(
    "name task_id mode direction lifecycle enabled condition condition_dnf actions action_descriptions on_enter_actions on_enter_desc on_exit_actions on_exit_desc on_target_desc terminate_when exit_debounce_seconds duration_seconds duration_ratio".split()
)
TASK_FIELDS = {"description", "lifecycle", "expires_at"}
ACTION_FIELDS = set(
    "on_enter_actions on_enter_desc on_exit_actions on_exit_desc on_target_actions on_target_desc".split()
)
RECORD_COMMANDS = {
    "record_init": ("POST", "/record", {"kind", "content"}),
    "record_update": ("PATCH", "/record", None),
    "progress_increment": ("POST", "/record/progress/increment", {"delta"}),
    "event_append": ("POST", "/record/event/append", {"description", "at"}),
    "session_start": ("POST", "/record/session/start", {"at"}),
    "session_end": ("POST", "/record/session/end", {"at"}),
}


def native_request(kind, item, op, args):
    path = kind + "/" + segment(item)

    def body(method, route, fields, value=args):
        if fields is not None and not value.keys() <= fields:
            raise MilocoError("miloco_automation_arguments")
        return method, route, {"json": value}

    if kind == "rules":
        if op == "create":
            if args.get("task_id") != item:
                raise MilocoError("miloco_automation_arguments")
            return body("POST", kind, RULE_FIELDS)
        if op in {"replace", "update"}:
            return body("PUT" if op == "replace" else "PATCH", path, RULE_FIELDS)
        if op == "trigger":
            return body("POST", path + "/trigger", {"context"})
        if op in {"enable", "disable"} and not args:
            return body("PATCH", path, {"enabled"}, {"enabled": op == "enable"})
    else:
        if op == "create":
            if args.get("task_id") != item:
                raise MilocoError("miloco_automation_arguments")
            return body("POST", kind, TASK_FIELDS | {"task_id"})
        if op == "update":
            return body("PATCH", path, TASK_FIELDS)
        if op == "actions":
            return body("PATCH", path + "/actions", ACTION_FIELDS)
        if op in {"enable", "disable"} and not args:
            return "POST", path + "/" + op, {}
        if op == "delete" and args.keys() <= {"reason"}:
            reason = args.get("reason", "completed")
            if reason not in ("completed", "expired", "abandoned"):
                raise MilocoError("miloco_automation_arguments")
            return "DELETE", path, {"params": {"reason": reason}}
        if op in RECORD_COMMANDS:
            method, suffix, fields = RECORD_COMMANDS[op]
            return body(method, path + suffix, fields)
    if op == "delete" and not args:
        return "DELETE", path, {}
    raise MilocoError("miloco_automation_arguments")


def acknowledgement(kind, item, operation, data):
    # 仅保留上游正式结果，不根据 HTTP 成功把设备动作晋升为现场完成。
    if operation in {"replace", "update", "actions"} or (
        kind == "rules" and operation in {"delete", "enable", "disable"}
    ):
        return "accepted" if data is None else "unknown"
    if not isinstance(data, dict):
        return "unknown"
    if operation == "create":
        if kind == "rules":
            return (
                "accepted"
                if data.get("task_id") == item and isinstance(data.get("rule_id"), str) and data["rule_id"]
                else "unknown"
            )
        return "accepted" if data.get("task_id") == item else "unknown"
    if operation == "trigger":
        if not isinstance(data.get("action_results"), list) or not isinstance(data.get("event"), str):
            return "unknown"
        if any(
            not isinstance(row, dict) or row.get("result") is not True and not row.get("skipped")
            for row in data["action_results"]
        ):
            return "partial"
        return "accepted"
    if operation in {"disable", "enable", "delete"}:
        if data.get("task_id") != item:
            return "unknown"
        backend = data.get("backend_synced")
        if not isinstance(backend, dict):
            return "unknown"
        pending = data.get("agent_pending")
        if not isinstance(pending, list):
            return "unknown"
        if operation == "delete":
            if not isinstance(backend.get("rules_deleted"), list):
                return "unknown"
        else:
            expected_status = "active" if operation == "enable" else "paused"
            rules = backend.get("rules")
            if data.get("status") != expected_status or not isinstance(rules, list):
                return "unknown"
            if any(not isinstance(row, dict) or row.get("result") != "ok" for row in rules):
                return "partial"
        if pending:
            return "partial"
    return "accepted"


class NativeCommands(NativeAutomations):
    async def apply(self, kind, item, command, *, grant=False):
        op, args = command.operation, command.arguments
        method, path, options = native_request(kind, item, op, args)
        request_id = str(command.request_id)
        fingerprint = miloco_digest(
            ["native", command.scope, kind, item, op, args, command.revision, command.pause_generation]
        )
        grant_value = miloco_digest([fingerprint, request_id])
        access = MilocoAccess(self.service.settings.path.parent)
        async with self.session() as (client, scope, home):
            if command.scope != scope:
                raise MilocoError("miloco_scope_changed")
            location = ControlScope(scope, "native")
            _, generation, paused, _ = access.permissions(location)
            if paused:
                raise MilocoError("miloco_authority_required")
            if generation != command.pause_generation:
                raise MilocoError("miloco_authority_changed")
            prior = access.receipt(request_id, fingerprint)
            if prior is not None:
                return {"granted": True} if grant else {"request_id":request_id, "physically_confirmed":False, **prior}
            if kind == "tasks" and op == "create":
                try:
                    await self.record(client, kind, item)
                except MilocoError as exc:
                    if str(exc) != "miloco_automation_not_found":
                        raise
                else:
                    raise MilocoError("miloco_automation_changed")
                revision = miloco_digest([scope, "new-task", generation])
            else:
                target_kind = "tasks" if op == "create" else kind
                row = await self.record(client, target_kind, item)
                revision = record_revision(scope, target_kind, row)
                if op in RECORD_COMMANDS:
                    revision = miloco_digest(
                        [revision, await self.optional_record(client, "tasks/" + segment(item) + "/record")]
                    )
            if command.revision != revision:
                raise MilocoError("miloco_automation_changed")
            if await selected_home(self.service, client, self.service.settings.miloco_origin) != (
                scope,
                home,
            ):
                raise MilocoError("miloco_scope_changed")
            entry = kind + ":" + item
            if grant:
                access.grant(location, entry, op, grant_value, True, pause_generation=generation)
                return {"granted": True}
            previous = access.claim(
                request_id,
                fingerprint,
                location,
                entry,
                {op: grant_value},
                pause_generation=generation,
                consume=True,
            )
            if previous is not None:
                return {"request_id":request_id, "physically_confirmed":False, **previous}
            receipt = {"status": "unknown", "request_id": request_id, "physically_confirmed": False}
            try:
                data = await self.request(client, method, path, **options)
                receipt["status"] = acknowledgement(kind, item, op, data)
                if receipt["status"] != "unknown":
                    receipt["data"] = data
            except MilocoError as exc:
                if str(exc) in {
                    "miloco_authorization_required",
                    "miloco_automation_not_found",
                    "miloco_automation_rejected",
                }:
                    receipt.update(status="rejected", code=str(exc))
            access.finish(request_id, receipt)
            return receipt
