"""使用 Slack 协议测试端验收看护通知；无需访问外部服务。"""

import asyncio
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from homeplane.care_archive import CareOriginalArchive
from homeplane.care_coverage import CareCoverage
from homeplane.care_cry_timeline import CryWindow
from homeplane.care_daily import CareDaily
from homeplane.care_delivery import CareDelivery, daily_text
from homeplane.embodied import safety as safety_module
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_storage import SafetyIO


@pytest.fixture
def notification_clock(monkeypatch):
    timezone = ZoneInfo("Asia/Shanghai")
    now = [datetime(2026, 8, 14, 7, 59, 35, tzinfo=timezone).timestamp()]
    monkeypatch.setattr(safety_module, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    return timezone, now


@pytest.mark.asyncio
async def test_slack_delivers_after_outage_rate_limit_and_restart(tmp_path, notification_clock):
    timezone, now = notification_clock
    began = now[0]
    schedule = dict(enabled=True, slack_channel="C123SAMPLE", report_at="08:00:00",
                    open_url="https://friday.example.test/", request_acknowledgment=["face_obscured"],
                    fault_after_seconds=30)
    (tmp_path / "care-notifications.json").write_text(json.dumps(schedule))
    shelf = SafetyStore(tmp_path / "safety.sqlite")
    shelf.cry_timeline.write([
        CryWindow("camera-1", "source-1", "session-1", 0, i * 32000, (i + 1) * 32000,
                  began - 12 * 3600 + (i + 1) * 2, True)
        for i in range(2)
    ])
    safety_io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    archive.attach(SimpleNamespace(store=shelf), safety_io)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    failures = ["offline", "rate_limited", "reply_lost"]
    requests = []
    received = {}

    async def transport(request):
        assert request.url == "https://slack.com/api/chat.postMessage"
        payload = json.loads(request.content)
        requests.append(payload)
        failure = failures.pop(0) if failures else None
        if failure == "offline":
            raise httpx.ConnectError("offline", request=request)
        if failure == "rate_limited":
            return httpx.Response(429, headers={"Retry-After": "11"})
        key = payload["client_msg_id"]
        remote = received.setdefault(key, f"1786682000.{len(received):06d}")
        if failure == "reply_lost":
            raise httpx.ReadTimeout("reply lost", request=request)
        return httpx.Response(200, json=dict(ok=True, channel=payload["channel"], ts=remote))

    async def zone():
        return timezone

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")
    try:
        config = sender.settings()
        await sender.collect_alerts(config)
        await sender.collect_reports(config)
        assert sender.status()["pending"] == 0
        now[0] = began + 2
        urgent = shelf.create(dict(
            kind="visual_review", visual_kind="face_obscured", basis="two_disjoint_local_windows",
            captured_at=now[0], camera_name="婴儿房 <镜头>", simulated=False,
        ))
        shelf.create(dict(kind="sound_review", sound_kind="crying", simulated=False, captured_at=now[0]))
        shelf.update(urgent["id"], review="acknowledged")
        rejected = shelf.create(dict(kind="fall", simulated=False, captured_at=now[0]))
        shelf.update(rejected["id"], review="false_alarm")
        camera = dict(id="cam_" + "1" * 10, source_context="a" * 64, name="婴儿房")
        for tick in range(0, 41, 5):
            session = dict(camera=camera["id"], source_context=camera["source_context"],
                           state="unavailable", recognition="waiting", preview_fresh=False)
            coverage.observe([camera], dict(owned=True, camera_sessions=[session]), at=began + tick, tick=tick)
        now[0] = began + 40
        await sender.collect_alerts(config)
        await sender.collect_reports(config)
        await sender.collect_alerts(config)
        await sender.collect_reports(config)
        assert sender.status()["pending"] == 3
        assert await sender.deliver(config)
        assert sender.status()["problem"] == "network_unavailable"
        await sender.close()

        sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")
        assert not await sender.deliver(config)
        now[0] += 4
        assert await sender.deliver(config)
        assert sender.status()["problem"] == "slack_rate_limited"
        now[0] += 10
        assert not await sender.deliver(config) and len(requests) == 2
        now[0] += 1
        assert await sender.deliver(config)
        assert sender.status()["uncertain"] == 1 and len(received) == 1
        now[0] += 16
        assert await sender.deliver(config)
        assert await sender.deliver(config)
        assert await sender.deliver(config)
        assert not await sender.deliver(config)
        assert sender.status()["pending"] == 0
        assert sender.status()["uncertain"] == 0
        assert len(received) == 3
        assert len({row["client_msg_id"] for row in requests[:4]}) == 1
        assert "看护中断" in requests[0]["text"]
        assert "面部遮挡待核对" in requests[-2]["text"]
        assert "标记已查看" in requests[-2]["text"]
        assert "&lt;镜头&gt;" in requests[-2]["text"]
        assert "event=" + urgent["id"] in requests[-2]["text"]
        assert "2026-08-13" in requests[-1]["text"] and "day=2026-08-13" in requests[-1]["text"]
        assert "观察到婴儿哭声开始 1 次 · 累计约 4 秒 · 声音分析覆盖 4 秒" in requests[-1]["text"]
        assert "Authorization" not in (tmp_path / "care-notifications.json").read_text()
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 0
        queued_false_alarm = shelf.create(dict(kind="fall", simulated=False, captured_at=now[0]))
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 1
        shelf.update(queued_false_alarm["id"], review="false_alarm")
        count = len(requests)
        assert await sender.deliver(config)
        assert len(requests) == count and sender.status()["pending"] == 0
    finally:
        await sender.close()
        await client.aclose()
        await safety_io.close()
        await archive.close()
        await coverage.close()


@pytest.mark.asyncio
async def test_pausing_notifications_stops_a_prepared_report_and_keeps_it_for_resume(tmp_path, notification_clock):
    timezone, now = notification_clock
    settings_file = tmp_path / "care-notifications.json"
    options = dict(enabled=True, alerts=False, slack_channel="C123SAMPLE",
                   open_url="https://friday.example.test/first")
    settings_file.write_text(json.dumps(options))
    queued = asyncio.Event()
    allow_report = asyncio.Event()
    sent = asyncio.Event()
    requests = []

    async def report(day, zone):
        assert zone == timezone
        queued.set()
        await allow_report.wait()
        return dict(day=day.isoformat(), observation_state="recorded", counts={}, cameras=[])

    async def zone():
        return timezone

    async def transport(request):
        assert request.url.host == "slack.com"
        payload = json.loads(request.content)
        requests.append(payload)
        sent.set()
        return httpx.Response(200, json=dict(ok=True, channel=payload["channel"], ts="1786682000.123456"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    sender = CareDelivery(tmp_path, SimpleNamespace(report=report), zone,
                          clock=lambda: now[0], client=client, credentials=lambda: "xoxb-fixture")
    try:
        config = sender.settings()
        day = datetime.fromtimestamp(now[0], timezone).date()
        prior = day - timedelta(days=1)
        target, = config.targets()
        sender._destination_state(target, now[0])
        with sender.db:
            sender.db.execute("UPDATE care_destinations SET summary_through=?", (day.isoformat(),))
            sender._add(target.queue, "daily/" + prior.isoformat(), 0, now[0], "待发送日报",
                        config.link(prior.isoformat()), now[0])
        sender.start(lambda: True)
        await asyncio.wait_for(queued.wait(), 3)
        pending = sender.inflight[target.queue]
        settings_file.write_text(json.dumps(dict(options, enabled=False)))
        allow_report.set()
        await asyncio.wait_for(pending, 3)
        assert requests == []
        row = sender.db.execute("SELECT sent, attempts, claim FROM care_messages").fetchone()
        assert tuple(row) == (None, 0, None)

        settings_file.write_text(json.dumps(dict(options, open_url="https://friday.example.test/updated")))
        await asyncio.wait_for(sent.wait(), 3)
        assert len(requests) == 1
        assert requests[0]["client_msg_id"]
        assert "看护日报" in requests[0]["text"] and str(prior) in requests[0]["text"]
        assert "https://friday.example.test/updated#care?" in requests[0]["text"]
    finally:
        allow_report.set()
        await sender.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_late_daily_report_does_not_delay_alerts_or_outages(tmp_path, notification_clock, monkeypatch):
    timezone, now = notification_clock
    began = now[0]
    monkeypatch.setenv("FRIDAY_CARE_WECOM_WEBHOOK", "12345678-abcd-4abc-9abc-0123456789ab")
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", wecom_group="家庭看护", fault_after_seconds=15,
        open_url="https://friday.example.test/",
    )))
    shelf = SafetyStore(tmp_path / "safety.sqlite")
    safety_io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    archive.attach(SimpleNamespace(store=shelf), safety_io)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    read_report = daily.report
    report_entered, release_report = asyncio.Event(), asyncio.Event()
    alerts_received, reports_received = asyncio.Event(), asyncio.Event()
    messages = {"slack": [], "wecom": []}

    async def held_report(day, zone):
        report_entered.set()
        await release_report.wait()
        return await read_report(day, zone)

    daily.report = held_report

    async def zone():
        return timezone

    async def transport(request):
        payload = json.loads(request.content)
        if request.url.host == "slack.com":
            messages["slack"].append(payload["text"])
            reply = dict(ok=True, channel=payload["channel"], ts=f"1786682000.{len(messages['slack']):06d}")
        else:
            assert request.url.host == "qyapi.weixin.qq.com"
            messages["wecom"].append(payload["markdown"]["content"])
            reply = dict(errcode=0)
        if all(any("喂养容器疑似加入不明物品" in text for text in entries)
               and any("看护中断 · 镜头 1" in text for text in entries) for entries in messages.values()):
            alerts_received.set()
        if all(any("看护日报 · 2026-08-13" in text for text in entries) for entries in messages.values()):
            reports_received.set()
        return httpx.Response(200, json=reply)

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")
    cameras = [dict(id=f"cam_{i:010d}", source_context=str(i) * 64, name=f"镜头 {i}") for i in range(1, 5)]
    try:
        # 两个目的地均已启用，今日的日报随后开始读取。
        with sender.db:
            sender.db.executemany("INSERT INTO care_destinations (channel,activated) VALUES (?,?)",
                                  ((target.queue, began) for target in sender.settings().targets()))
        now[0] = began + 30
        sender.start(lambda: True)
        await asyncio.wait_for(report_entered.wait(), 3)

        for tick in range(30, 51, 5):
            now[0] = began + tick
            sessions = [dict(camera=camera["id"], source_context=camera["source_context"],
                             state="live", recognition="running", preview_fresh=True, view_state="usable")
                        for camera in cameras]
            sessions[0].update(state="unavailable", recognition="waiting", preview_fresh=False)
            coverage.observe(cameras, dict(owned=True, camera_sessions=sessions), at=now[0], tick=tick)
        event = shelf.create(dict(kind="visual_review", visual_kind="unidentified_item_added",
                                  basis="care_model_activity", captured_at=now[0], simulated=False,
                                  camera_name="冲奶区"))
        await asyncio.wait_for(alerts_received.wait(), 9)
        assert all(len(entries) == 2 and any(event["id"] in text for text in entries)
                   for entries in messages.values())
        assert not reports_received.is_set()

        release_report.set()
        await asyncio.wait_for(reports_received.wait(), 3)
        assert all(len(entries) == 3 for entries in messages.values())
    finally:
        release_report.set()
        await sender.close()
        await client.aclose()
        await archive.close()
        await coverage.close()
        await safety_io.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["refresh", "before_request", "in_flight"])
async def test_pending_alert_precedes_unsent_daily_on_same_channel(tmp_path, notification_clock, stage):
    timezone, now = notification_clock
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", open_url="https://friday.example.test/",
    )))
    shelf = SafetyStore(tmp_path / "safety.sqlite")
    safety_io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    archive.attach(SimpleNamespace(store=shelf), safety_io)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    report_started, report_release = asyncio.Event(), asyncio.Event()
    request_started, request_release = asyncio.Event(), asyncio.Event()
    read_report = daily.report
    requests = []

    async def held_report(day, zone):
        report_started.set()
        if stage != "in_flight":
            await report_release.wait()
        return await read_report(day, zone)

    async def transport(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if stage == "in_flight" and "看护日报" in payload["text"]:
            request_started.set()
            await request_release.wait()
        return httpx.Response(200, json=dict(
            ok=True, channel=payload["channel"], ts=f"1786682000.{len(requests):06d}",
        ))

    async def zone():
        return timezone

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")
    try:
        config = sender.settings()
        await sender.collect_reports(config)
        now[0] += 30
        await sender.collect_reports(config)
        assert sender.status()["pending"] == 1
        daily.report = held_report
        await sender._dispatch(config)
        first_send = sender.inflight[config.slack_channel]
        blocked = request_started if stage == "in_flight" else report_started
        await asyncio.wait_for(blocked.wait(), 2.)

        event = shelf.create(dict(kind="visual_review", visual_kind="unidentified_item_added",
                                  basis="care_model_activity", captured_at=now[0], simulated=False,
                                  camera_name="冲奶区"))
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 2
        if stage == "before_request":
            # 日报正好读完，轮询尚未来得及中断等待。
            report_release.set()
        else:
            await sender._dispatch(config)
        if stage == "in_flight":
            assert not first_send.done() and len(requests) == 1
            assert "看护日报" in requests[0]["text"]
            request_release.set()
        done, _ = await asyncio.wait({first_send}, timeout=1.)
        assert first_send in done, "重点提醒已入队，日报仍占用同一频道"
        await first_send

        await sender._dispatch(config)
        await sender.inflight[config.slack_channel]
        assert event["id"] in requests[-1]["text"]
        if stage != "in_flight":
            assert len(requests) == 1
            report_release.set()
            await sender._dispatch(config)
            await sender.inflight[config.slack_channel]
            assert "看护日报" in requests[-1]["text"]
        assert len(requests) == 2 and sender.status()["pending"] == 0
        assert sender.status()["uncertain"] == 0
        assert len({request["client_msg_id"] for request in requests}) == 2
        assert [row["attempts"] for row in sender.db.execute("SELECT attempts FROM care_messages")] == [1, 1]
    finally:
        report_release.set()
        request_release.set()
        await sender.close()
        await client.aclose()
        await archive.close()
        await coverage.close()
        await safety_io.close()


@pytest.mark.asyncio
async def test_full_sampling_gap_across_midnight_is_noticed_once_after_reconnect(tmp_path, notification_clock):
    timezone, now = notification_clock
    now[0] = datetime(2026, 8, 14, 23, 59, 0, tzinfo=timezone).timestamp()
    began = now[0]
    last_sample = began + 5
    resumed = last_sample + 180
    cameras = [dict(id=f"cam_{i:010d}", source_context=str(i) * 64, name=f"镜头 {i}") for i in range(1, 5)]
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", daily=False, fault_after_seconds=120,
        open_url="https://friday.example.test/",
    )))
    originals = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    online = False
    requests = []

    async def zone():
        return timezone

    def endpoint(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if not online:
            raise httpx.ConnectError("隔离网络中断", request=request)
        return httpx.Response(200, json=dict(ok=True, channel=payload["channel"], ts="1786712000.100001"))

    def sample(coverage, at, tick):
        now[0] = at
        lanes = [dict(camera=camera["id"], source_context=camera["source_context"], state="live",
                      recognition="running", preview_fresh=True, view_state="usable") for camera in cameras]
        coverage.observe(cameras, dict(owned=True, capture_enabled=True, camera_sessions=lanes), at=at, tick=tick)

    client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))

    def reopen():
        coverage = CareCoverage(tmp_path)
        daily = CareDaily(coverage, originals, clock=lambda: now[0])
        sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")
        return coverage, daily, sender

    coverage, daily, sender = reopen()
    try:
        settings = sender.settings()
        sample(coverage, began, 10)
        await sender.collect_alerts(settings)
        sample(coverage, last_sample, 15)
        await sender.close()
        await coverage.close()

        coverage, daily, sender = reopen()
        sample(coverage, resumed, 1)
        uncovered = coverage.window(last_sample, resumed)
        assert all(row["unsampled_seconds"] == 180 for row in uncovered["cameras"])
        assert uncovered["four_way_recognizing_seconds"] == 0
        assert [row["type"] for row in uncovered["interruptions"]] == ["sampling"]
        gap, = uncovered["interruptions"]
        assert (gap["started_at"], gap["ended_at"], gap["outcome"]) == (last_sample, resumed, "sampling_resumed")
        past = await daily.report(datetime.fromtimestamp(last_sample, timezone).date(), timezone)
        assert past["interruptions"] == [gap]
        assert "看护覆盖记录缺口 1 次" in daily_text(past, datetime.fromtimestamp(last_sample, timezone).date())
        assert coverage.faults(resumed, 181, finished_after=began) == []
        await sender.collect_alerts(settings)
        assert sender.status()["pending"] == 1 and await sender.deliver(settings)
        assert sender.status()["problem"] == "network_unavailable"
        await sender.close()
        await coverage.close()

        coverage, daily, sender = reopen()
        sample(coverage, resumed + 10, 2)
        online = True
        await sender.collect_alerts(settings)
        assert await sender.deliver(settings) and not await sender.deliver(settings)
        assert len(requests) == 2 and requests[0] == requests[1]
        assert "看护记录缺口" in requests[1]["text"]
        assert "23:59:05" in requests[1]["text"] and "00:02:05" in requests[1]["text"]
        assert "day=2026-08-14" in requests[1]["text"]
        assert "读到新识别结果" not in requests[1]["text"]
        assert sender.status()["pending"] == 0
    finally:
        await sender.close()
        await coverage.close()
        await originals.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_recognition_loss_notifies_once_even_if_the_stream_later_drops(tmp_path, notification_clock):
    timezone, now = notification_clock
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", daily=False, fault_after_seconds=30,
    )))
    coverage = CareCoverage(tmp_path)
    daily = SimpleNamespace(coverage=coverage, originals=SimpleNamespace(recordings=None))

    async def household_timezone():
        return timezone

    sender = CareDelivery(tmp_path, daily, household_timezone, clock=lambda: now[0])
    camera = dict(id="cam_" + "1" * 10, source_context="a" * 64, name="合成镜头")
    began = now[0]

    def point(offset, state, *, preview=False):
        now[0] = began + offset
        session = dict(camera=camera["id"], source_context=camera["source_context"],
                       state=state, preview_fresh=preview, recognition="recovering")
        coverage.observe([camera], dict(owned=True, camera_sessions=[session]), at=now[0], tick=offset)

    try:
        config = sender.settings()
        for seconds in range(0, 30, 5):
            point(seconds, "connecting", preview=True)
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 0
        point(30, "connecting", preview=True)
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 1
        result = sender.db.execute("SELECT occurred,content FROM care_messages").fetchone()
        assert result["occurred"] == began
        assert "镜头识别持续中断" in json.loads(result["content"])["text"]
        point(35, "unavailable")
        await sender.collect_alerts(config)
        assert sender.status()["pending"] == 1
        point(40, "shutter_closed")
        assert coverage.faults(now[0], 30) == []
    finally:
        await sender.close()
        await coverage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["not_sent", "reply_lost", "sender_cancelled"])
async def test_one_outage_keeps_its_message_key_when_it_recovers_before_network_receipt(
        tmp_path, notification_clock, outcome):
    timezone, now = notification_clock
    began = now[0]
    outage = began + 5
    restored = began + 35
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", daily=False, fault_after_seconds=20,
        open_url="https://friday.example.test/",
    )))
    coverage = CareCoverage(tmp_path)
    cameras = [dict(id=f"cam_{i:010d}", source_context=str(i) * 64, name=f"镜头 {i}") for i in range(1, 5)]
    requests = []
    entered = asyncio.Event()
    release = asyncio.Event()
    sending = None
    daily = SimpleNamespace(coverage=coverage, originals=SimpleNamespace(recordings=None))

    async def zone():
        return timezone

    async def transport(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            entered.set()
            await release.wait()
            error = httpx.ConnectError if outcome == "not_sent" else httpx.ReadTimeout
            raise error("offline", request=request)
        return httpx.Response(200, json=dict(ok=True, channel=payload["channel"], ts="1786682000.100001"))

    def point(seconds, state):
        now[0] = began + seconds
        lanes = [dict(camera=camera["id"], source_context=camera["source_context"], state="live",
                      recognition="running", preview_fresh=True, view_state="usable") for camera in cameras]
        if state != "live":
            lanes[0].update(state=state, recognition="waiting", preview_fresh=False)
        coverage.observe(cameras, dict(owned=True, camera_sessions=lanes), at=now[0], tick=seconds)

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))

    def sender():
        return CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: "xoxb-test")

    active = sender()
    try:
        config = active.settings()
        point(0, "live")
        await active.collect_alerts(config)
        for offset in (5, 10, 15, 20, 25):
            point(offset, "connecting" if offset % 10 else "unavailable")
        await active.collect_alerts(config)
        assert active.status()["pending"] == 1
        sending = asyncio.create_task(active.deliver(config))
        await asyncio.wait_for(entered.wait(), 2)
        assert "看护中断 · 镜头 1" in requests[0]["text"]
        point(30, "connecting")
        point(35, "live")
        await active.collect_alerts(config)
        if outcome == "sender_cancelled":
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
        else:
            release.set()
            assert await sending
        await active.close()
        active = sender()
        await active.collect_alerts(config)
        await active.collect_alerts(config)
        assert active.status()["pending"] == 1
        now[0] += 30
        assert active.status()["uncertain"] == (outcome != "not_sent")
        assert await active.deliver(config)
        assert not await active.deliver(config)
        assert len(requests) == 2 and requests[0]["client_msg_id"] == requests[1]["client_msg_id"]
        text = requests[1]["text"]
        if outcome != "not_sent":
            assert text == requests[0]["text"]
        else:
            assert "看护中断已恢复 · 镜头 1" in text
            assert datetime.fromtimestamp(outage, timezone).strftime("%H:%M:%S") in text
            assert datetime.fromtimestamp(restored, timezone).strftime("%H:%M:%S") in text
        assert active.status()["pending"] == 0
        report = coverage.window(began, restored)
        assert report["interruptions"][0]["ended_at"] == restored
        assert [lane["usable_seconds"] for lane in report["cameras"]] == [5, 35, 35, 35]
    finally:
        release.set()
        if sending is not None:
            await asyncio.gather(sending, return_exceptions=True)
        await active.close()
        await client.aclose()
        await coverage.close()


@pytest.mark.asyncio
async def test_upgrade_treats_an_old_unresolved_send_as_possibly_delivered(tmp_path, notification_clock):
    timezone, now = notification_clock
    (tmp_path / "care-notifications.json").write_text(json.dumps(dict(
        enabled=True, slack_channel="C123SAMPLE", daily=False,
    )))

    async def zone():
        return timezone

    def make():
        return CareDelivery(tmp_path, None, zone, clock=lambda: now[0])

    prior = make()
    config = prior.settings()
    target, = config.targets()
    with prior.db:
        prior.db.execute("INSERT INTO care_destinations(channel,activated) VALUES (?,?)", (target.queue, now[0]))
        prior._add(target.queue, "fault/old", 3, now[0], "原来的正文", None, now[0])
    assert prior._claim(config, target, now[0])
    with prior.db:
        prior._add(target.queue, "fault/old", 3, now[0], "已恢复", None, now[0], refresh_pending=True)
        prior.db.execute("ALTER TABLE care_messages DROP COLUMN dispatched")
    await prior.close()

    current = make()
    try:
        now[0] += 30
        assert current.status()["uncertain"] == 1
        row, claim = current._claim(config, target, now[0])
        body = current._begin_request((target.queue, row["ref"], claim), 8)
        assert body["text"] == "原来的正文"
    finally:
        await current.close()


@pytest.mark.parametrize("first_attempt", ["missing_credential", "offline", "reply_lost"])
@pytest.mark.asyncio
async def test_delayed_daily_summary_refreshes_only_when_no_request_may_have_been_delivered(
    tmp_path, notification_clock, first_attempt,
):
    timezone, now = notification_clock
    began = now[0]
    schedule = dict(enabled=True, slack_channel="C123SAMPLE", alerts=False,
                    open_url="https://friday.example.test/")
    (tmp_path / "care-notifications.json").write_text(json.dumps(schedule))
    shelf = SafetyStore(tmp_path / "safety.sqlite")
    safety_io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    archive.attach(SimpleNamespace(store=shelf), safety_io)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    pending = [1]
    daily.reviews = SimpleNamespace(pending_priority=lambda *_: pending[0], for_day=lambda *_: {})
    credentials = [None if first_attempt == "missing_credential" else "xoxb-test"]
    requests = []

    async def zone():
        return timezone

    async def transport(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1 and first_attempt in {"offline", "reply_lost"}:
            error = httpx.ConnectError if first_attempt == "offline" else httpx.ReadTimeout
            raise error("fixture delayed delivery", request=request)
        return httpx.Response(200, json=dict(ok=True, channel=payload["channel"], ts="1786682000.100002"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    sender = CareDelivery(tmp_path, daily, zone, clock=lambda: now[0], client=client, credentials=lambda: credentials[0])
    try:
        config = sender.settings()
        await sender.collect_reports(config)
        now[0] += 30
        await sender.collect_reports(config)
        assert sender.status()["pending"] == 1
        assert await sender.deliver(config) == (first_attempt != "missing_credential")
        if requests:
            assert "重点观察 1 条待复核" in requests[0]["text"]
        credentials[0] = "xoxb-test"
        shelf.create(dict(kind="visual_review", visual_kind="mouth_nose_covered", basis="care_model_activity",
                          simulated=False, captured_at=began - 12 * 3600, camera_name="婴儿房"))
        pending[0] = 0
        now[0] += 30
        assert await sender.deliver(config)
        assert len({request["client_msg_id"] for request in requests}) == 1
        assert len(requests) == (1 if first_attempt == "missing_credential" else 2)
        assert "看护日报 · 2026-08-13" in requests[-1]["text"] and "day=2026-08-13" in requests[-1]["text"]
        if first_attempt == "reply_lost":
            assert requests[-1] == requests[0]
        else:
            assert "宝宝口鼻疑似被盖住 1 条" in requests[-1]["text"]
            assert "待复核" not in requests[-1]["text"]
        assert sender.status()["pending"] == 0 and not await sender.deliver(config)
    finally:
        await sender.close()
        await client.aclose()
        await safety_io.close()
        await archive.close()
        await coverage.close()


@pytest.mark.asyncio
async def test_channel_claim_prevents_overlapping_owners_and_respects_optional_delivery(tmp_path, notification_clock):
    timezone, now = notification_clock
    doc = {"enabled": True, "slack_channel": "C123SAMPLE", "alerts": False}
    (tmp_path / "care-notifications.json").write_text(json.dumps(doc))
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def zone():
        return timezone

    async def deliver(request):
        sent = json.loads(request.content)
        calls.append(sent)
        entered.set()
        await release.wait()
        return httpx.Response(200, json=dict(ok=True, channel=sent["channel"], ts="1786682000.123456"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(deliver))

    def make():
        return CareDelivery(tmp_path, None, zone, clock=lambda: now[0], client=client,
                            credentials=lambda: "xoxb-test")

    first, second = make(), make()
    task = None
    try:
        config = first.settings()
        channel = config.slack_channel
        with first.db:
            first.db.execute("INSERT INTO care_destinations(channel,activated) VALUES (?,?)", (channel, now[0]))
            first._add(channel, "event/any", 3, now[0], "留在队列", None, now[0])
            first._add(channel, "daily/1", 0, now[0], "先发日报", None, now[0])
            first._add(channel, "daily/2", 0, now[0], "再发日报", None, now[0])
        task = asyncio.create_task(first.deliver(config))
        await asyncio.wait_for(entered.wait(), 2)
        assert not await second.deliver(config)
        release.set()
        assert await task
        now[0] += 1
        assert await second.deliver(config)
        assert not await first.deliver(config)
        assert [entry["text"] for entry in calls] == ["先发日报", "再发日报"]
        alerts = config.model_copy(update={"alerts": True})
        assert await first.deliver(alerts)
        assert calls[-1]["text"] == "留在队列"
        with first.db:
            first._add(channel, "fault/expired", 3, now[0], "旧进程超时", None, now[0])
        row, expired = first._claim(alerts, alerts.targets()[0], now[0])
        now[0] += 30
        assert await second.deliver(alerts)
        assert first._begin_request((channel, row["ref"], expired), 8) is None
        assert [entry["text"] for entry in calls].count("旧进程超时") == 1
    finally:
        release.set()
        if task:
            await task
        await first.close()
        await second.close()
        await client.aclose()
