"""隔离群消息源，验证重读、覆盖恢复和应用日报。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeplane.care_daily import CareDaily
from homeplane.care_notes import care_message_lines
from homeplane.wechat_sensing import WeChatSensing, WeChatSensingSettings, WeChatUnavailable


GROUP = "fixture@chatroom"
NAME = "示例群"


def group(username=GROUP, *, is_group=True):
    return dict(username=username, display_name=NAME, is_group=is_group)


def message(stamp, server, text):
    return dict(timestamp=stamp, server_id=server, sender="示例照护者", content=text)


class Query:
    def __init__(self):
        self.readable = ["message_0.db"]
        self.missing = ["message_1.db"]
        self.contacts = [group(), group("wxid_private", is_group=False)]
        self.messages = []
        self.calls = []
        self.offline = False

    async def __call__(self, *args):
        self.calls.append(args)
        if self.offline:
            raise WeChatUnavailable("wechat_query_unavailable")
        if "status" in args:
            return dict(readable_shards=self.readable, missing_keys=self.missing, rejected_keys=[])
        if "contacts" in args:
            assert "--query=" + NAME in args
            return dict(contacts=self.contacts)
        assert args[1:3] == ("history", GROUP)
        before = int(datetime.fromisoformat(args[args.index("--end-time") + 1]).timestamp())
        after = int(datetime.fromisoformat(args[args.index("--start-time") + 1]).timestamp())
        offset = int(args[args.index("--offset") + 1])
        limit = int(args[args.index("--limit") + 1])
        rows = sorted((row for row in self.messages if after <= row["timestamp"] <= before),
                      key=lambda row: -row["timestamp"])
        return dict(username=GROUP, chat=NAME, messages=rows[offset:offset + limit])


@pytest.fixture
def midday():
    return int(datetime(2026, 12, 8, 13, 0).timestamp())


@pytest.mark.asyncio
async def test_coverage_recovers_and_recopies_missing_older_shard_without_duplicates(tmp_path, midday, monkeypatch):
    monkeypatch.setattr("homeplane.wechat_sensing.PAGE_SIZE", 2)
    query = Query()
    initial = [message(midday - 3600, 1, "10:55 喂奶 65ml\n11:05 换尿布"),
               message(midday - 120, 2, "明天记得换尿片"),
               message(midday - 60, 3, "刚刚哄睡了")]
    now = [midday]
    query.messages = initial
    sensing = WeChatSensing(tmp_path, extract=care_message_lines, query=query, clock=lambda: now[0])
    assert sensing.configure(WeChatSensingSettings(groups=[NAME, " " + NAME])) == {"groups": [NAME]}
    await sensing.collect()
    status = sensing.snapshot(midday - 7200, midday + 3600)
    assert status["sources"][0]["state"] == "partial"
    assert status["sources"][0]["readable"] == status["sources"][0]["missing"] == 1
    assert {row["line"] for row in status["messages"]} == {"10:55 喂奶 65ml", "11:05 换尿布", "刚刚哄睡了"}
    assert [args[-1] for args in query.calls if "history" in args] == ["0", "2"]

    now[0] += 15 * 60
    query.offline = True
    await sensing.collect()
    assert sensing.snapshot(midday - 7200, now[0])["sources"][0]["state"] == "unavailable"
    assert len(sensing.snapshot(midday - 7200, now[0])["messages"]) == 3

    query.offline = False
    query.readable += query.missing
    query.missing = []
    query.messages += [message(midday - 3000, 4, "11:43 喂奶 45毫升")]
    await sensing.collect()
    now[0] += 300
    await sensing.collect()

    originals = SimpleNamespace(archive=SimpleNamespace(simulated=lambda: False), recordings=None,
                                entries=lambda *_: [])
    zone = ZoneInfo("UTC")
    daily = CareDaily(SimpleNamespace(window=lambda *_: {"cameras": []}), originals,
                     sensing=sensing, clock=lambda: now[0])
    result = await daily.report(datetime.fromtimestamp(midday, zone).date(), zone)
    supplemental = result["supplemental"]
    assert supplemental["sources"][0]["state"] == "ready"
    assert len(supplemental["messages"]) == 4
    assert [row["amount_ml"] for row in supplemental["messages"] if row["kind"] == "feeding"] == [65, 45]
    assert result["counts"] == {}
    assert len([args for args in query.calls if "contacts" in args]) == 1


@pytest.mark.asyncio
async def test_ambiguous_groups_and_retired_source_do_not_read_unselected_conversations(tmp_path, midday):
    query = Query()
    query.contacts.append(group("other@chatroom"))
    sensing = WeChatSensing(tmp_path, extract=care_message_lines, query=query, clock=lambda: midday)
    sensing.configure(WeChatSensingSettings(groups=[NAME]))
    await sensing.collect()
    assert sensing.snapshot(0, midday)["sources"][0]["problem"] == "wechat_group_ambiguous"
    assert not any("history" in args for args in query.calls)

    started = asyncio.Event()
    release = asyncio.Event()

    async def paused(*args):
        if "history" in args:
            started.set()
            await release.wait()
        return await query(*args)

    query.messages = [message(midday - 60, 1, "已换尿布")]
    sensing.query = paused
    sensing.configure(WeChatSensingSettings(groups=[GROUP]))
    task = asyncio.create_task(sensing.collect())
    await started.wait()
    sensing.configure(WeChatSensingSettings())
    release.set()
    await task
    assert sensing.snapshot(0, midday) == {"sources": [], "messages": []}


def test_care_text_requires_own_log_line_and_completion_evidence():
    messages = [
        "还没喂奶 70ml", "请换尿布", "换尿布", "哄睡失败", "20:30 要喂奶 80ml",
        "14:09 奶80ml", "刚刚换了纸尿裤。", "已安抚",
    ]
    assert list(care_message_lines("\n".join(messages))) == [
        {"kind": "feeding", "line": "14:09 奶80ml", "amount_ml": 80},
        {"kind": "diaper_change", "line": "刚刚换了纸尿裤。"},
        {"kind": "soothing", "line": "已安抚"},
    ]
