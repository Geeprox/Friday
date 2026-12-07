"""在正式会话入口核对米家目录、身份和按需状态读取，全部使用内存中枢。"""

import httpx
import pytest

from homeplane.miloco_home import _identity
from tests.test_homeplane_home_flow import bootstrap, domain, request, turn
from tests.test_miloco_query_selection import house


@pytest.mark.asyncio
async def test_bootstrap_registers_all_rooms_and_functions_without_polling(house):
    core, flow = house.app.state.core, house.app.state.home_flow
    ready = await bootstrap(house.client)
    session = flow.sessions[ready["session_id"]]
    assert not house.sdk and core._diagnostic_snapshot is None
    assert {p.rsplit("/", 1)[-1] for p in house.upstream} == {"home", "device_list", "user_info"}
    assert session.scope.rooms == {"east", "west"} and session.scope.all_home
    assert _identity(house.adapter.scope, "light") + ":prop.9.1" in session.scope.entities
    original = await core.snapshot()
    assert session.scope.entities == {e.id for e in original.entities}
    house.row("light").update(room="north", room_id="north")
    house.sdk.clear()
    moved = await bootstrap(house.client)
    assert flow.sessions[moved["session_id"]].scope.rooms == {"east", "west", "north"}
    assert not house.sdk and core._diagnostic_snapshot is None
    answer = await turn(house.client, request(moved["session_id"], operation="question:temp", text="east温度多少"))
    assert answer["phase"] == "result" and all(item["room"] == "east" for item in domain(answer)["query"]["items"])
    assert {did for did, _ in house.sdk} == {"sensor", "second"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["home", "grant"])
async def test_cold_source_or_grant_changed_during_timezone_lookup_cannot_mint_session(house, monkeypatch, change):
    flow = house.app.state.home_flow

    async def timezone():
        if change == "home":
            house.home = "new-synthetic-home"
            await house.adapter.question_registry()
        else:
            await house.grants(did="light")
        return "Asia/Shanghai"

    monkeypatch.setattr(house.adapter, "household_timezone", timezone, raising=False)
    response = await house.client.post("/api/home-flow/bootstrap")
    assert response.json()["code"] == "flow_context_changed"
    assert not flow.sessions and not house.sdk


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [True, False])
async def test_empty_home_and_registry_failure_cannot_transfer_an_old_session(house, monkeypatch, selected):
    flow = house.app.state.home_flow
    rows, house.rows = house.rows, []
    transport = house.settings.transport

    async def serve(request):
        if request.url.path.endswith("/scope/homes"):
            return httpx.Response(200, json={"code": 0, "data": [{"home_id": house.home, "in_use": selected}]})
        return await transport.handle_async_request(request)

    monkeypatch.setattr(house.settings, "transport", httpx.MockTransport(serve))
    empty = await bootstrap(house.client)
    session = flow.sessions[empty["session_id"]]
    assert not session.scope.entities and not session.scope.rooms and bool(house.adapter.scope) == selected
    house.rows, house.rejected = rows, True
    failed = await house.client.post("/api/home-flow/bootstrap")
    assert not failed.is_success and not house.adapter.scope
    house.rejected = False
    house.home = "other-synthetic-home"
    fresh = await bootstrap(house.client)
    assert flow.sessions[fresh["session_id"]].scope.entities and not flow._current(session) and not house.sdk


@pytest.mark.asyncio
async def test_cold_mode_status_hydrates_granted_targets_once_after_registry_only_bootstrap(house):
    core, adapter = house.app.state.core, house.adapter
    await house.grants(did="light")
    ready = await bootstrap(house.client)
    adapter._event_sink = core.store.append_events
    house.seq = 1
    adapter._receive(dict(kind="open", stream_id="example-mode", seq=house.seq, scope=adapter.scope))
    house.push("light", "prop.7.1", True)
    assert not house.sdk
    for index in range(2):
        result = await turn(house.client, request(ready["session_id"], operation=f"mode:{index}", lane="mode", kind="status"))
        assert result["phase"] == "result", result
        assert house.app.state.core_rules.available()
        assert len(house.sdk) == (len(house.rows) if index == 0 else 0)
        house.sdk.clear()
