"""在合成 Miloco 服务上验证原生规则与任务的归属、定义和运行记录。"""

import json
from uuid import uuid4

import httpx
import pytest

from homeplane.miloco_device_access import MilocoAccess
from homeplane.miloco_native_commands import RECORD_COMMANDS
from tests.test_miloco_scenes import FakeMiloco

BASE = "/api/home/miloco/automations"


class NativeService(FakeMiloco):
    def __init__(self, directory):
        super().__init__(directory)
        self.rules = {"r-one": {"id": "r-one", "name": "读书", "task_id": "reading", "enabled": True}}
        self.tasks = {
            "reading": {
                "task_id": "reading",
                "description": "阅读时间",
                "status": "active",
                "rule_briefs": [],
                "actions": {},
            }
        }
        self.log_id = "r-one"
        self.writes = []

    async def serve(self, req):
        if req.url.path.startswith("/api/miot/"):
            return await super().serve(req)
        assert req.headers["authorization"] == "Bearer synthetic-token"
        route = req.url.path.removeprefix("/api/")
        if req.method == "POST" and route == "tasks/reading/record/compute":
            assert dict(req.url.params) == {"window": "week"}
            return httpx.Response(200, json={"code": 0, "data": {"completed": False}})
        if req.method != "GET":
            self.writes.append(
                (req.method, route, json.loads(req.content) if req.content else None, dict(req.url.params))
            )
            if self.lose_reply:
                raise httpx.ReadTimeout("模拟响应丢失", request=req)
            return httpx.Response(200, json={"code": 0, "data": self.reply})
        if route == "rules":
            value = list(self.rules.values())
        elif route == "tasks":
            value = list(self.tasks.values())
        elif route == "tasks/summary":
            assert req.url.params["window"] == "day"
            value = [{**task, "record": None} for task in self.tasks.values()]
        elif route == "rules/iot/diagnostics":
            value = {"running": False}
        elif route.startswith("rules/") and route.endswith("/logs"):
            assert req.url.params["limit"] == "10"
            value = {
                "rule_logs": [{"rule_id": self.log_id, "kind": "RULE_TRIGGER_SUCCESS", "timestamp": 123456}],
                "total_items": 1,
            }
        elif route.endswith("/record") or route.endswith("/record/archives"):
            return httpx.Response(404, json={"code": 404})
        elif "/" in route:
            kind, item = route.split("/", 1)
            source = self.rules if kind == "rules" else self.tasks
            if item not in source:
                return httpx.Response(404, json={"code": 404})
            value = source[item]
        else:
            pytest.fail(route)
        return httpx.Response(200, json={"code": 0, "data": value})


@pytest.mark.asyncio
async def test_native_service_records_distinguish_scope_details_history_and_read_only(tmp_path):
    upstream = NativeService(tmp_path)
    async with upstream.client(read_only=True) as client:
        catalog = (await client.get(BASE)).json()
        assert catalog["record_scope"] == "service" and not catalog["can_manage"]
        assert catalog["rules"][0]["id"] == "r-one" and catalog["tasks"][0]["id"] == "reading"
        rule = (await client.get(BASE + "/rules/r-one")).json()
        assert (
            rule["record"] == upstream.rules["r-one"] and rule["revision"] == catalog["rules"][0]["revision"]
        )
        history = (await client.get(BASE + "/rules/r-one/history")).json()["history"]
        assert history["rule_logs"][0]["rule_id"] == "r-one"
        upstream.log_id = "foreign"
        assert (await client.get(BASE + "/rules/r-one/history")).status_code == 409
        assert (await client.get(BASE + "/tasks/reading/history")).json()["history"] == {
            "record": None,
            "archives": None,
        }
        assert (await client.get(BASE + "/tasks/summary")).json()["tasks"][0]["record"] is None
        assert (await client.get(BASE + "/rules/absent")).status_code == 404
        assert (await client.get(BASE + "/other/somewhere")).status_code == 422
        assert (await client.get(BASE + "/rules/iot/diagnostics")).json()["diagnostics"] == {"running": False}
        assert (await client.get(BASE + "/rules/logs")).json()["history"]["rule_logs"]
        assert (await client.get(BASE + "/tasks/reading/record/compute?window=week")).json()["computed"] == {
            "completed": False
        }
        assert not (tmp_path / "credentials").exists()


def command(report, revision, operation, arguments=None):
    return {
        "scope": report["scope"],
        "pause_generation": report["pause_generation"],
        "revision": revision,
        "request_id": str(uuid4()),
        "operation": operation,
        "arguments": arguments or {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "item", "op", "args", "route", "method", "reply"),
    [
        (
            "rules",
            "reading",
            "create",
            {"task_id": "reading", "name": "示例"},
            "rules",
            "POST",
            {"rule_id": "from-server", "task_id": "reading"},
        ),
        ("rules", "r-one", "replace", {"name": "替换"}, "rules/r-one", "PUT", None),
        ("rules", "r-one", "update", {"name": "改名"}, "rules/r-one", "PATCH", None),
        ("rules", "r-one", "enable", {}, "rules/r-one", "PATCH", None),
        ("rules", "r-one", "disable", {}, "rules/r-one", "PATCH", None),
        ("rules", "r-one", "delete", {}, "rules/r-one", "DELETE", None),
        (
            "rules",
            "r-one",
            "trigger",
            {"context": "测试"},
            "rules/r-one/trigger",
            "POST",
            {"event": "ENTERED", "action_results": [{"result": True}]},
        ),
        (
            "tasks",
            "new_task",
            "create",
            {"description": "示例", "task_id": "new_task"},
            "tasks",
            "POST",
            {"task_id": "new_task"},
        ),
        ("tasks", "reading", "update", {"description": "新说明"}, "tasks/reading", "PATCH", None),
        ("tasks", "reading", "actions", {"on_enter_actions": []}, "tasks/reading/actions", "PATCH", None),
        (
            "tasks",
            "reading",
            "enable",
            {},
            "tasks/reading/enable",
            "POST",
            {
                "task_id": "reading",
                "status": "active",
                "backend_synced": {"meta_status": "ok", "rules": []},
                "agent_pending": [],
            },
        ),
        (
            "tasks",
            "reading",
            "disable",
            {},
            "tasks/reading/disable",
            "POST",
            {
                "task_id": "reading",
                "status": "paused",
                "backend_synced": {"meta_status": "ok", "rules": []},
                "agent_pending": [],
            },
        ),
        (
            "tasks",
            "reading",
            "delete",
            {"reason": "expired"},
            "tasks/reading",
            "DELETE",
            {"task_id": "reading", "backend_synced": {"rules_deleted": []}, "agent_pending": []},
        ),
        (
            "tasks",
            "reading",
            "record_init",
            {"kind": "event", "content": {}},
            "tasks/reading/record",
            "POST",
            {"kind": "event"},
        ),
        (
            "tasks",
            "reading",
            "record_update",
            {"description": "记录"},
            "tasks/reading/record",
            "PATCH",
            {"kind": "event"},
        ),
        (
            "tasks",
            "reading",
            "progress_increment",
            {"delta": 2},
            "tasks/reading/record/progress/increment",
            "POST",
            {"progress": 2},
        ),
        (
            "tasks",
            "reading",
            "event_append",
            {"description": "事件"},
            "tasks/reading/record/event/append",
            "POST",
            {"history": []},
        ),
        (
            "tasks",
            "reading",
            "session_start",
            {},
            "tasks/reading/record/session/start",
            "POST",
            {"active": True},
        ),
        (
            "tasks",
            "reading",
            "session_end",
            {},
            "tasks/reading/record/session/end",
            "POST",
            {"active": False},
        ),
    ],
)
async def test_exact_native_operation_route_and_idempotency(
    tmp_path, kind, item, op, args, route, method, reply
):
    upstream = NativeService(tmp_path)
    upstream.reply = reply
    async with upstream.client() as client:
        catalog = (await client.get(BASE)).json()
        if op == "create":
            revision = catalog["new_task_revision"] if kind == "tasks" else catalog["tasks"][0]["revision"]
        elif op in RECORD_COMMANDS:
            revision = (await client.get(BASE + "/tasks/reading/history")).json()["revision"]
        else:
            revision = catalog[kind][0]["revision"]
        endpoint = BASE + "/" + kind + "/" + item
        cmd = command(catalog, revision, op, args)
        assert (await client.post(endpoint + "/execute", json=cmd)).status_code == 403
        assert (await client.put(endpoint + "/grant", json=cmd)).json() == {"granted": True}
        first = (await client.post(endpoint + "/execute", json=cmd)).json()
        assert first["status"] == "accepted" and not first["physically_confirmed"]
        if kind == "rules" and op == "delete":
            upstream.rules.pop(item)
        second = (await client.post(endpoint + "/execute", json=cmd)).json()
        assert second == first and len(upstream.writes) == 1
        sent_method, sent_path, body, query = upstream.writes[0]
        assert (sent_method, sent_path) == (method, route)
        if op in {"enable", "disable"} and kind == "rules":
            assert body == {"enabled": op == "enable"}
        elif op == "delete" and kind == "tasks":
            assert query == {"reason": "expired"}
        else:
            assert (body or {}) == args


@pytest.mark.asyncio
async def test_never_dispatch_changed_scopes_or_definitions_and_unknown_is_not_replayed(tmp_path):
    upstream = NativeService(tmp_path)
    endpoint = BASE + "/rules/r-one"
    access = MilocoAccess(tmp_path)
    async with upstream.client() as client:
        catalog = (await client.get(BASE)).json()
        grant = command(catalog, catalog["rules"][0]["revision"], "trigger", {"context": "第一次"})
        assert (await client.put(endpoint + "/grant", json=grant)).is_success
        changed = {**grant, "arguments": {"context": "不同"}}
        assert (await client.post(endpoint + "/execute", json=changed)).status_code == 403
        upstream.uid = "other"
        assert (await client.post(endpoint + "/execute", json=grant)).status_code == 409
        upstream.uid = "uid-a"
        upstream.rules["r-one"]["name"] = "新名"
        assert (await client.post(endpoint + "/execute", json=grant)).status_code == 409
        upstream.rules["r-one"]["name"] = "读书"
        access.set_paused(catalog["scope"], True)
        assert not (await client.get(BASE)).json()["can_manage"]
        assert (await client.post(endpoint + "/execute", json=grant)).status_code == 403
        access.set_paused(catalog["scope"], False)
        assert (await client.post(endpoint + "/execute", json=grant)).status_code == 409
        assert not upstream.writes
        catalog = (await client.get(BASE)).json()
        grant = command(catalog, catalog["rules"][0]["revision"], "trigger", {"context": "第二次"})
        assert (await client.put(endpoint + "/grant", json=grant)).is_success
        upstream.lose_reply = True
        for _ in range(2):
            assert (await client.post(endpoint + "/execute", json=grant)).json()["status"] == "unknown"
        assert len(upstream.writes) == 1
        assert (
            await client.post(endpoint + "/execute", json={**grant, "arguments": {"context": "意图已变"}})
        ).status_code == 409


@pytest.mark.asyncio
async def test_read_only_and_undefined_task_trigger_do_not_write(tmp_path):
    upstream = NativeService(tmp_path)
    async with upstream.client() as client:
        catalog = (await client.get(BASE)).json()
        cmd = command(catalog, catalog["tasks"][0]["revision"], "trigger")
        assert (await client.put(BASE + "/tasks/reading/grant", json=cmd)).status_code >= 400
    async with upstream.client(read_only=True) as client:
        for suffix, method in [("grant", client.put), ("execute", client.post)]:
            assert (
                await method(BASE + "/tasks/reading/" + suffix, json={**cmd, "operation": "enable"})
            ).status_code == 403
    assert not upstream.writes


@pytest.mark.asyncio
async def test_console_global_control_handles_scene_and_native_grants_with_no_device_entries(tmp_path):
    upstream = NativeService(tmp_path)
    async with upstream.client() as client:
        assert (await client.get("/api/snapshot")).is_success
        status = (await client.get("/api/settings/actions/status")).json()
        assert status["can_pause"] and not status["configured"] and not status["can_resume"]
        catalog = (await client.get(BASE)).json()
        pending = command(catalog, catalog["rules"][0]["revision"], "trigger")
        assert (await client.put(BASE + "/rules/r-one/grant", json=pending)).is_success
        scenes = (await client.get("/api/home/miloco/scenes")).json()
        first = scenes["scenes"][0]
        assert (
            await client.put(
                "/api/home/miloco/scenes/one/grant",
                json={"scope": scenes["scope"], "revision": first["revision"], "enabled": True},
            )
        ).is_success
        status = (await client.get("/api/settings/actions/status")).json()
        assert status["enabled"] and status["grant_counts"] == {
            "devices": 0,
            "scenes": 1,
            "native_requests": 1,
        }
        assert (await client.post("/api/settings/actions/pause", json={})).is_success
        stopped = (await client.get("/api/settings/actions/status")).json()
        assert (
            stopped["configured"]
            and stopped["can_resume"]
            and not stopped["can_pause"]
            and not stopped["enabled"]
        )
        assert (await client.post(BASE + "/rules/r-one/execute", json=pending)).status_code == 403
        resumed = await client.post(
            "/api/settings/actions/resume", json={"expected_revision": stopped["revision"]}
        )
        assert resumed.is_success and not resumed.json()["devices"]
        assert (await client.post(BASE + "/rules/r-one/execute", json=pending)).status_code == 409
        assert not upstream.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({"event": "ENTERED", "action_results": [{"result": False, "skipped": False}]}, "partial"),
        ({"event": "ENTERED"}, "unknown"),
    ],
)
async def test_upstream_rule_execution_reports_partial_or_unconfirmed(tmp_path, reply, status):
    source = NativeService(tmp_path)
    source.reply = reply
    async with source.client() as client:
        report = (await client.get(BASE)).json()
        cmd = command(report, report["rules"][0]["revision"], "trigger")
        assert (await client.put(BASE + "/rules/r-one/grant", json=cmd)).is_success
        result = (await client.post(BASE + "/rules/r-one/execute", json=cmd)).json()
        assert result["status"] == status and not result["physically_confirmed"]


def test_domain_grants_keep_unrelated_device_plans_and_household_pause_has_its_own_version(tmp_path):
    from homeplane.miloco_device_access import ControlScope

    access = MilocoAccess(tmp_path)
    home = "synthetic-family"
    access.grant(home, "lamp", "prop.1.1", "property-spec", True)
    device_epoch = access.state(home)[0]
    global_epoch = access.permissions(home, include_domains=True)[0]
    native = ControlScope(home, "native")
    access.grant(native, "rules:r-one", "trigger", "rule-request", True)
    assert access.state(home)[0] == device_epoch
    assert access.permissions(home, include_domains=True)[0] > global_epoch
    with pytest.raises(ValueError, match="miloco_authority_changed"):
        access.set_paused(home, True, expected_epoch=global_epoch)
    access.set_paused(home, True, expected_epoch=access.permissions(home, include_domains=True)[0])
    access.set_paused(home, False, expected_epoch=access.permissions(home, include_domains=True)[0])
    assert access.state(home)[0] > device_epoch
    assert not access.state(native)[1]
