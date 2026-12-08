"""不外发消息，在隔离端点验收各渠道的回执、节流和视频。"""

import asyncio
import hashlib
import json
import logging
import subprocess
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from homeplane.archive_contracts import ArchiveSegmentRef, ArchiveTimeRange
from homeplane.archive_worker import signature
from homeplane.care_archive import CareOriginalArchive
from homeplane.care_channels import Target
from homeplane.care_delivery import CareDelivery
from homeplane.care_slack import DeliveryReceipt
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.media_tools import ffmpeg_executable, ffprobe_executable

SOURCE = Path(__file__).resolve().parents[1] / "fixtures/homeplane/archive-simulated.mp4"
GROUP_KEY = "0" * 32
CHAT_KEY = "123456:syntheticTelegram_bot-token"
NOTION_ID = "d9824bdc-8445-4327-be8b-5b47500af6ce"
NOTION_PAGE = "9c24456a-692a-4927-aba3-cf44a83fc23f"


@pytest.mark.asyncio
async def test_channel_protocols_queue_video_only_after_the_alert_and_recover_notion_ack(tmp_path, monkeypatch, caplog):
    if not ffmpeg_executable() or not ffprobe_executable():
        pytest.skip("预览需要实际的媒体编解码器")
    monkeypatch.setenv("FRIDAY_CARE_WECOM_WEBHOOK", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + GROUP_KEY)
    monkeypatch.setenv("FRIDAY_CARE_TELEGRAM_TOKEN", CHAT_KEY)
    monkeypatch.setenv("FRIDAY_CARE_NOTION_TOKEN", "ntn_fake_fixture_token_YYYYYYYY")
    config = dict(enabled=True, slack_channel="C123SAMPLE", wecom_group="家庭看护",
                  telegram_chat="-10012345678", telegram_video=True, notion_data_source=NOTION_ID,
                  open_url="https://friday.example.test/")
    (tmp_path / "care-notifications.json").write_text(json.dumps(config))
    timezone = ZoneInfo("Asia/Shanghai")
    original = datetime(2026, 8, 14, 7, 59, 35, tzinfo=timezone).timestamp()
    now = [original]
    store = SafetyStore(tmp_path / "safety.sqlite")
    storage_io = SafetyIO()
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=lambda: now[0])
    archive.attach(SimpleNamespace(store=store), storage_io)

    async def no_rolling():
        return None, []

    archive._current_rolling = no_rolling
    nas = tmp_path / "permanent"
    nas.mkdir()
    requests = dict(slack=[], wecom=[], telegram=[], notion=[])
    saved = tmp_path / "received.mp4"
    reference = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    caplog.set_level(logging.INFO, logger="httpx")

    async def report(day, _timezone):
        return dict(day=str(day), observation_state="recorded", counts={"feeding": 1},
                    cameras=[dict(name="示例镜头", usable_seconds=3640, unsampled_seconds=0)])

    async def zone():
        return timezone

    async def network(request):
        url = request.url
        content = await request.aread()
        if url.host == "slack.com":
            requests["slack"].append(json.loads(content))
            return httpx.Response(200, json={"ok": True, "channel": "C123SAMPLE", "ts": "1786682000.123456"})
        if url.host == "qyapi.weixin.qq.com":
            assert url.params["key"] == GROUP_KEY
            requests["wecom"].append(json.loads(content))
            if len(requests["wecom"]) == 1:
                return httpx.Response(200, json={"errcode": 45009})
            return httpx.Response(200, json={"errcode": 0})
        if url.host == "api.telegram.org":
            case = url.path.split("/")[-1]
            requests["telegram"].append(case)
            if case == "sendVideo":
                header = ("Content-Type: " + request.headers["Content-Type"] + "\r\n\r\n").encode()
                mime = BytesParser(policy=policy.default).parsebytes(header + content)
                items = {part.get_param("name", header="Content-Disposition"): part.get_payload(decode=True)
                         for part in mime.iter_parts()}
                assert items["chat_id"] == b"-10012345678"
                assert items["supports_streaming"] == b"true" and items["disable_notification"] == b"true"
                assert json.loads(items["reply_parameters"])["message_id"] == 41
                saved.write_bytes(items["video"])
            else:
                payload = json.loads(content)
                assert payload["chat_id"] == "-10012345678"
                assert payload["link_preview_options"]["is_disabled"]
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 40 + len(requests["telegram"]),
                                                                    "chat": {"id": -10012345678}}})
        assert url.host == "api.notion.com"
        assert request.headers["Notion-Version"] == "2026-12-01"
        command = url.path.split("/")[-1]
        requests["notion"].append(command)
        payload = json.loads(content)
        if command == "query":
            assert payload["filter"] == {"property": "名称", "title": {"equals": "看护日报 · 2026-08-13"}}
            pages = [{"object": "page", "id": NOTION_PAGE}] if "pages" in requests["notion"] else []
            return httpx.Response(200, json={"object": "list", "results": pages})
        assert payload["parent"] == {"type": "data_source_id", "data_source_id": NOTION_ID}
        assert payload["properties"]["名称"]["title"][0]["text"]["content"] == "看护日报 · 2026-08-13"
        assert payload["children"][-1]["paragraph"]["rich_text"][0]["text"]["link"]["url"].endswith("care?day=2026-08-13")
        raise httpx.ReadTimeout("reply lost after page was created", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(network))
    service = CareDelivery(tmp_path, SimpleNamespace(originals=archive, coverage=SimpleNamespace(faults=lambda *_, **__: []),
                                                     report=report), zone, clock=lambda: now[0], client=client,
                           credentials=lambda: "xoxb-safe-fixture")
    try:
        settings = service.settings()
        await service.collect_alerts(settings)
        await service.collect_reports(settings)
        event = store.create(dict(kind="fall", simulated=False, captured_at=original + 4, camera_name="示例镜头"))
        media_ref = "7" * 64
        clip = tmp_path / "activity.mp4"
        clip.write_bytes(SOURCE.read_bytes())
        segment = ArchiveSegmentRef(
            media_ref=media_ref, camera_id="cam_1111111111",
            time_range=ArchiveTimeRange(start=datetime.fromtimestamp(original, UTC),
                                        end=datetime.fromtimestamp(original + 28, UTC)),
            status="ready", reason="care_live_segment_sealed", file_signature=signature(clip.stat()),
            size_bytes=clip.stat().st_size, audio_track=False, codecs=["h264"], simulated=False,
            time_basis="friday_capture_reception", completion_basis="sealed_live_segment",
        )
        await archive.configure(str(nas))
        with archive.db:
            archive.db.execute("INSERT INTO care_events(id,captured,event) VALUES(?,?,?)",
                               (event["id"], original + 4, json.dumps(event)))
        await archive._stage(event["id"], original + 4, str(clip.parent), clip.name, segment, live=True)
        await archive.publish()
        local = archive.local_media(event["id"], media_ref)
        permanent, = nas.rglob("*.mp4")
        assert local.read_bytes() == permanent.read_bytes() == SOURCE.read_bytes()
        local.unlink()
        now[0] += 35
        await service.collect_alerts(settings)
        await service.collect_reports(settings)
        assert await service.deliver(settings)
        assert requests["telegram"] == ["sendMessage"]
        assert requests["notion"] == ["query", "pages"]
        assert "疑似跌倒" in requests["slack"][0]["text"]
        assert service.status()["channels"][1]["problem"] == "wecom_rate_limited"
        await service.collect_alerts(settings)
        offline = tmp_path / "offline"
        nas.rename(offline)
        now[0] += 6
        assert await service.deliver(settings)
        assert requests["notion"] == ["query", "pages", "query"]
        assert requests["telegram"] == ["sendMessage", "sendMessage"]
        assert len(requests["wecom"]) == 1
        assert not local.exists()
        assert any(row["problem"] == "telegram_preview_unavailable" and row["pending"] == 1
                   for row in service.status()["channels"])
        offline.rename(nas)
        now[0] += 60
        assert await service.deliver(settings)
        assert sorted(requests["telegram"]) == ["sendMessage", "sendMessage", "sendVideo"]
        assert saved.is_file()
        assert local.read_bytes() == permanent.read_bytes() == SOURCE.read_bytes()
        probe = subprocess.run([ffprobe_executable(), "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(saved)],
                               capture_output=True, text=True, check=True, timeout=8)
        assert probe.stdout.strip() == "h264"
        assert hashlib.sha256(SOURCE.read_bytes()).hexdigest() == reference
        assert await service.deliver(settings)
        assert len(requests["wecom"]) == 3
        assert "打开 Friday 看护" in requests["wecom"][1]["markdown"]["content"]
        assert all(row["pending"] == 0 for row in service.status()["channels"])
        assert GROUP_KEY not in caplog.text and CHAT_KEY not in caplog.text
    finally:
        await service.close()
        await client.aclose()
        await archive.close()
        await storage_io.close()


@pytest.mark.asyncio
async def test_dispatch_keeps_sending_new_alerts_while_one_channel_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("FRIDAY_CARE_WECOM_WEBHOOK", GROUP_KEY)
    settings = dict(enabled=True, slack_channel="C123SAMPLE", wecom_group="家庭看护")
    (tmp_path / "care-notifications.json").write_text(json.dumps(settings))
    now = [1.0]
    entered = asyncio.Event()
    released = asyncio.Event()
    second = asyncio.Event()
    calls = []

    async def send(_client, target, **payload):
        calls.append((target.kind, payload["text"]))
        if target.kind == "wecom":
            entered.set()
            await released.wait()
        if payload["text"] == "new":
            second.set()
        return DeliveryReceipt(accepted=True)

    service = CareDelivery(tmp_path, None, None, clock=lambda: now[0], client=SimpleNamespace(),
                           credentials=lambda: "xoxb-safe-fixture")
    service.channels = SimpleNamespace(send=send)
    config = service.settings()
    try:
        with service.db:
            for target in config.targets():
                service.db.execute("INSERT INTO care_destinations (channel,activated) VALUES (?,?)", (target.queue, now[0]))
                service._add(target.queue, "fault/first", 3, now[0], "first", None, now[0])
        await service._dispatch(config)
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(50):
            if "C123SAMPLE" not in service.inflight:
                break
            await asyncio.sleep(.01)
        with service.db:
            service._add(Target("slack", "C123SAMPLE").queue, "fault/new", 3, now[0], "new", None, now[0])
        await service._dispatch(config)
        await asyncio.wait_for(second.wait(), 3)
        assert "wecom:家庭看护" in service.inflight and not released.is_set()
        assert ("slack", "new") in calls
    finally:
        released.set()
        await service.close()
