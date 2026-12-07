"""读取 Miloco 实例的原生规则、任务和执行记录。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx

from .miloco_device_access import ControlScope, MilocoAccess
from .miloco_devices import _path_addressable
from .miloco_protocol import MilocoError, index_rows, miloco_digest
from .miloco_scope import selected_home


def segment(item):
    if not _path_addressable(item):
        raise MilocoError("miloco_automation_not_addressable")
    return quote(item, safe="")


def resource_id(kind, row):
    key = "id" if kind == "rules" else "task_id"
    if not isinstance(row, dict) or not isinstance(row.get(key), str):
        raise MilocoError("miloco_invalid_response")
    segment(row[key])
    return row[key]


def record_revision(scope, kind, row):
    # 运行态和最后一次判定会自行变化，任务授权仅绑定配置及其关联规则。
    values = row
    if kind == "tasks":
        values = {
            key: value
            for key, value in row.items()
            if key not in {"record", "runtime_state", "last_decision"}
        }
    return miloco_digest([scope, kind, values])


class NativeAutomations:
    def __init__(self, service):
        self.service = service

    @asynccontextmanager
    async def session(self):
        origin = self.service.settings.miloco_origin
        async with self.service._client(expected_origin=origin) as client:
            scope, home_id = await selected_home(self.service, client, origin)
            yield client, scope, home_id
            if (scope, home_id) != await selected_home(self.service, client, origin):
                raise MilocoError("miloco_scope_changed")

    @staticmethod
    async def request(client, method, path, *, read_only=False, **options):
        try:
            reply = await client.request(method, "/api/" + path, **options)
            if reply.status_code in {401, 403}:
                raise MilocoError("miloco_authorization_required")
            if reply.status_code == 404:
                raise MilocoError("miloco_automation_not_found")
            if reply.status_code in {400, 409, 422}:
                raise MilocoError("miloco_automation_rejected")
            reply.raise_for_status()
            payload = reply.json()
            if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0:
                raise ValueError
            return payload["data"]
        except (httpx.HTTPError, TypeError, KeyError, ValueError) as exc:
            if isinstance(exc, MilocoError):
                raise
            raise MilocoError(
                "miloco_automation_unavailable"
                if read_only or method == "GET"
                else "miloco_write_outcome_unknown"
            ) from None

    async def catalog(self):
        async with self.session() as (client, scope, home_id):
            rules, tasks = await asyncio.gather(
                self.request(client, "GET", "rules"), self.request(client, "GET", "tasks")
            )

            def summaries(kind, rows):
                keyed = index_rows(rows, "id" if kind == "rules" else "task_id")
                return [
                    {
                        "id": key,
                        "addressable": _path_addressable(key),
                        "name": row.get("name") or row.get("description") or key,
                        "enabled": row.get("enabled") if kind == "rules" else row.get("status") == "active",
                        "task_id": row.get("task_id"),
                        "revision": record_revision(scope, kind, row),
                    }
                    for key, row in keyed.items()
                ]

            _, generation, paused, _ = MilocoAccess(self.service.settings.path.parent).permissions(
                ControlScope(scope, "native")
            )
            return {
                "new_task_revision": miloco_digest([scope, "new-task", generation]),
                "pause_generation": generation,
                "paused": paused,
                "source": "miloco",
                "record_scope": "service",
                "scope": scope,
                "selected_home": home_id,
                "rules": summaries("rules", rules),
                "tasks": summaries("tasks", tasks),
            }

    async def record(self, client, kind, item):
        record = await self.request(client, "GET", kind + "/" + segment(item))
        if resource_id(kind, record) != item:
            raise MilocoError("miloco_scope_changed")
        return record

    async def detail(self, kind, item):
        async with self.session() as (client, scope, _):
            row = await self.record(client, kind, item)
            return {
                "scope": scope,
                "kind": kind,
                "id": item,
                "revision": record_revision(scope, kind, row),
                "record": row,
            }

    async def optional_record(self, client, path):
        try:
            return await self.request(client, "GET", path)
        except MilocoError as exc:
            if str(exc) != "miloco_automation_not_found":
                raise
            return None

    async def history(self, kind, item, *, params):
        async with self.session() as (client, scope, _):
            definition = await self.record(client, kind, item)
            base = kind + "/" + segment(item)
            if kind == "rules":
                result = await self.request(client, "GET", base + "/logs", params=params)
                if not isinstance(result, dict) or not isinstance(result.get("rule_logs"), list):
                    raise MilocoError("miloco_invalid_response")
                if any(
                    not isinstance(row, dict) or row.get("rule_id") != item for row in result["rule_logs"]
                ):
                    raise MilocoError("miloco_scope_changed")
            else:
                record, archives = await asyncio.gather(
                    self.optional_record(client, base + "/record"),
                    self.optional_record(client, base + "/record/archives"),
                )
                result = {"record": record, "archives": archives}
            revision = record_revision(scope, kind, definition)
            if kind == "tasks":
                revision = miloco_digest([revision, result["record"]])
            return {"scope": scope, "id": item, "kind": kind, "history": result, "revision": revision}

    async def diagnostics(self):
        async with self.session() as (client, scope, _):
            data = await self.request(client, "GET", "rules/iot/diagnostics")
            return {"scope": scope, "diagnostics": data}

    async def rule_logs(self, params):
        async with self.session() as (client, scope, _):
            result = await self.request(client, "GET", "rules/logs", params=params)
            if not isinstance(result, dict) or not isinstance(result.get("rule_logs"), list):
                raise MilocoError("miloco_invalid_response")
            return {"scope": scope, "history": result}

    async def record_stats(self, item, params):
        async with self.session() as (client, scope, _):
            await self.record(client, "tasks", item)
            result = await self.request(
                client, "POST", "tasks/" + segment(item) + "/record/compute", read_only=True, params=params
            )
            return {"scope": scope, "task_id": item, "computed": result}

    async def summary(self, window):
        async with self.session() as (client, scope, _):
            result = await self.request(client, "GET", "tasks/summary", params={"window": window})
            index_rows(result, "task_id")
            return {"scope": scope, "tasks": result}
