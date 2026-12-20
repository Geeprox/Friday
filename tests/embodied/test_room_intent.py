"""四个房间只使用合成目录、静音语音回执和本地时钟。"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeplane.embodied import home_service
from homeplane.embodied.household import DeviceCommands, basic_command, resolve_targets


def item(i, room, name, kind="light", *, allowed=True):
    return dict(id=f"miloco:example-{i}", room=room, name=name, kind=kind, controllable=allowed,
                source_kind=kind, capabilities=["cover.state" if kind == "cover" else "light.set"])


def test_room_context_precedes_a_bare_exact_name_in_another_room():
    lamps = [item(1, "餐厅", "灯"), item(2, "书房", "书房主灯"), item(3, "门厅", "台灯")]
    assert resolve_targets("灯", lamps, room="书房") == lamps[1:2]
    assert not resolve_targets("灯", lamps, room="卧室")
    assert not resolve_targets("灯", lamps)
    assert resolve_targets("全屋灯", lamps, room="餐厅") == lamps
    assert resolve_targets("门厅台灯", lamps, room="书房") == lamps[2:]
    assert not resolve_targets("餐厅门厅灯", lamps, room="书房")


def test_no_name_match_can_override_registry_or_hide_a_competing_target():
    lamps = [item(1, "餐厅", "书房主灯"), item(2, "书房", "壁灯")]
    assert not resolve_targets("书房主灯", lamps)
    curtains = [item(3, "卧室", "卧室窗帘", "cover"), item(4, "卧室", "纱帘", "cover"),
                item(5, "书房", "窗帘", "cover")]
    assert not resolve_targets("窗帘", curtains, room="卧室")
    assert resolve_targets("卧室的窗帘", curtains, room="书房") == curtains[:1]
    assert resolve_targets("卧室纱帘", curtains, room="书房") == curtains[1:2]
    curtains[1]["controllable"] = False
    assert not resolve_targets("窗帘", curtains, room="卧室")
    assert not resolve_targets("卧室纱帘", curtains, room="书房")


@pytest.mark.parametrize("noun", ["纱帘", "布帘", "遮光帘", "卷帘"])
def test_specific_cover_names_are_never_collapsed_to_generic_curtain(noun):
    plan = basic_command(f"Friday，把小屋的{noun}拉开", False)
    assert plan and plan["device"].replace("的", "") == "小屋" + noun
    assert basic_command(f"不要拉开小屋{noun}", True)["route"] == "no_op"


@pytest.mark.asyncio
async def test_ambiguity_is_spoken_with_only_local_relevant_choices():
    devices = DeviceCommands(SimpleNamespace(), asyncio.Lock())
    devices.inventory = AsyncMock(return_value=[
        item(1, "起居室", "主灯"), item(2, "起居室", "灯带"), item(3, "小屋", "落地灯"),
        item(4, "起居室", "窗帘", "cover")])
    result = await devices.command("灯", "off", "room-ask", room="起居室")
    assert result["status"] == "clarify" and not result["write_attempted"]
    assert all(word in result["reply"] for word in ("起居室", "主灯", "灯带"))
    assert [x["name"] for x in result["candidates"]] == ["主灯", "灯带"]
    assert home_service.voice_command_outcome(result) == "clarify"


@pytest.mark.asyncio
async def test_named_cover_uses_spoken_room_and_speaks_selection_request(monkeypatch, tmp_path):
    monkeypatch.setattr(home_service, "DATA", tmp_path)
    monkeypatch.setattr(home_service, "VOICE_INPUT_PAUSED", tmp_path / "voice-input-paused")
    speaker = home_service.HomeService("cam_0000000001", input_revision=lambda: 0,
                                       voice_preferences=lambda: SimpleNamespace(wake_word="Friday", revision=0))
    speaker.armed = speaker.selected = True
    speaker.last_video = time.monotonic()
    speaker.request = AsyncMock(return_value={"text": "Friday，请把客厅的梦幻帘拉开一下",
                                             "address": {"admitted": True, "wake_word": True}})
    reply = "客厅有两幅帘，请说明名称。"
    send = AsyncMock(return_value=dict(status="clarify", write_attempted=False, reply=reply))
    monkeypatch.setattr(home_service.bridge, "command", send)
    speaker.speak_reply = AsyncMock()
    try:
        await speaker.transcribe(b"example", None, time.monotonic(), False)
        send.assert_awaited_once()
        assert send.await_args.args[0].replace("的", "") == "客厅梦幻帘"
        assert speaker.state["voice_command"]["state"] == "clarify"
        assert speaker.state["voice_command"]["reply"] == speaker.speak_reply.await_args.args[0] == reply
    finally:
        await speaker.close()


@pytest.mark.asyncio
async def test_retry_cannot_redirect_an_event_after_an_inventory_change(tmp_path):
    from tests.test_homeplane_actions import close
    from tests.test_homeplane_device_controls import rig
    from homeplane.store import TraceStore

    core, rows, calls, *_ = await rig(tmp_path, second_light=True)
    try:
        devices = DeviceCommands(core, asyncio.Lock())
        first, second = [i for i in await devices.inventory() if i["kind"] == "light"]
        first_result = await devices.command(None, "on", "original", target=first["id"])
        assert first_result["write_attempted"] and len(calls) == 1
        # 重新打开同一账本。新连接不能接手旧输入并向另一个设备发命令。
        reopened = TraceStore(core.store.path)
        try:
            other = SimpleNamespace(adapter=core.adapter, actions=core.actions, store=reopened,
                                    snapshot=core.snapshot, display_snapshot=core.display_snapshot)
            reconnect = DeviceCommands(other, asyncio.Lock())
            refused = await reconnect.command(None, "on", "original", target=second["id"])
            assert not refused["write_attempted"] and len(calls) == 1
            assert refused["outcomes"][0]["code"] == "source_conflict"
            assert await reconnect.command(None, "on", "original", target=first["id"]) == first_result
            assert len(calls) == 1
            assert (await reconnect.command(None, "on", "new", target=second["id"]))["write_attempted"]
            assert len(calls) == 2
        finally:
            reopened.close()
    finally:
        await close(core)


@pytest.mark.asyncio
async def test_retry_cannot_finish_an_interrupted_group(tmp_path, monkeypatch):
    from tests.test_homeplane_actions import close
    from tests.test_homeplane_device_controls import rig

    core, _, calls, *_ = await rig(tmp_path, second_light=True)
    try:
        commands = DeviceCommands(core, asyncio.Lock())
        with monkeypatch.context() as pause:
            pause.setattr(core.actions, "execute", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await commands.command("全屋灯", "on", "aborted")
        assert not calls
        for action in ("on", "off"):
            denied = await commands.command("全屋灯", action, "aborted")
            assert not denied["write_attempted"] and not calls
            assert [i["code"] for i in denied["outcomes"]] == ["source_conflict"] * 2
    finally:
        await close(core)


def test_input_digest_budget_and_expiry(tmp_path):
    from datetime import UTC, datetime, timedelta
    from homeplane.store import TraceStore

    now = datetime.now(UTC)
    store = TraceStore(tmp_path / "inputs.sqlite", max_rows=2, retention_days=1, wall_now=lambda: now)
    try:
        assert store.bind_interaction("one", "a") == "new"
        assert store.bind_interaction("one", "a") == "existing"
        assert store.bind_interaction("one", "b") == "conflict"
        assert store.bind_interaction("two", "b") == "new"
        assert store.bind_interaction("three", "c") == "new"
        assert store.connection.execute("SELECT count(*) FROM interaction_inputs").fetchone()[0] == 2
        now += timedelta(days=2)
        store.prune()
        assert not store.connection.execute("SELECT * FROM interaction_inputs").fetchall()
    finally:
        store.close()
