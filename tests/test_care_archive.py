"""使用合成可播放音视频验收实际文件复制，模拟独立目标掉线和复工。"""

import asyncio
import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from homeplane.api import create_app
from homeplane.archive_contracts import ArchiveCameraEdit, ArchiveSegmentRef, ArchiveTimeRange
from homeplane.archive_index import ArchiveIndex
from homeplane.archive_worker import signature
from homeplane.care_archive import CareOriginalArchive
from homeplane.care_archive_api import create_router
from homeplane.care_coverage import CareCoverage
from homeplane.care_daily import CareDaily
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_archive import SafetyArchive
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.media_tools import ffmpeg_executable, ffprobe_executable
from homeplane.settings import SettingsService
from homeplane.store import TraceStore

CAMERA = {"id": "cam_1111111111", "name": "合成镜头", "source_context": "a" * 64}


def test_console_allows_temporary_video_playback(tmp_path):
    app = create_app(db_path=tmp_path / "traces.sqlite", settings_path=tmp_path / "settings.json")
    with TestClient(app, base_url="http://127.0.0.1:8740", client=("127.0.0.1", 47001)) as client:
        for method, path in (("GET", "/"), ("GET", "/index.html"), ("HEAD", "/")):
            page = client.request(method, path)
            assert page.status_code == 200
            policy = page.headers["content-security-policy"]
            directives = dict(entry.strip().split(maxsplit=1) for entry in policy.split(";"))
            assert directives["media-src"] == "'self' blob:"
            assert directives["script-src"] == "'self'"
        assert "blob:" not in client.get("/api/archive/care").headers["content-security-policy"]
        media_path = app.openapi()["paths"]["/api/archive/care/{event_id}/{media_ref}"]
        assert media_path["get"]["operationId"] != media_path["head"]["operationId"]


@pytest.mark.asyncio
async def test_original_survives_destination_outage_source_rollover_and_restart(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not ffprobe_executable():
        pytest.skip("合成可播放文件需要 ffmpeg 和 ffprobe")
    rolling = tmp_path / "rolling"
    camera_folder = rolling / "synthetic-camera"
    camera_folder.mkdir(parents=True)
    sample = camera_folder / "00_20200101000000_20200101000100.mp4"
    sample.write_bytes(b"onboarding sample")
    target = tmp_path / "permanent"
    target.mkdir()
    case = tmp_path / "case"
    traces = TraceStore(case / "trace.sqlite")
    settings = SettingsService(case / "settings.json")
    settings.update({"nas_path": str(rolling)})
    now = [datetime.now(UTC)]
    archive = ArchiveIndex(traces, settings, lambda: False, clock=lambda: now[0], capture_cameras=lambda: [CAMERA])
    store = SafetyStore(case / "safety.sqlite")
    storage_io = SafetyIO()
    care = CareOriginalArchive(archive, case, clock=lambda: now[0].timestamp())
    care.attach(SafetyArchive(store, archive), storage_io)
    try:
        catalog = await archive.scan(archive.context()["fingerprint"])
        catalog = archive.save_camera(ArchiveCameraEdit(
            expected_context=catalog["fingerprint"], folder_ref=catalog["folders"][0]["folder_ref"],
            capture_camera_id=CAMERA["id"], name="合成源目录", timezone="UTC", timing_reviewed=True,
            clock_offset_seconds=0, clock_uncertainty_seconds=0,
            completion_convention="closed_files_operator_reviewed",
        ))
        with pytest.raises(ValueError, match="care_target_inside_rolling_archive"):
            await care.configure(str(camera_folder))
        await care.configure(str(target))
        offline = tmp_path / "unmounted"
        target.rename(offline)

        start = (now[0] - timedelta(minutes=2)).replace(microsecond=0)
        end = start + timedelta(minutes=1)
        source = camera_folder / f"00_{start:%Y%m%d%H%M%S}_{end:%Y%m%d%H%M%S}.mp4"
        subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=navy:s=64x64:r=4:d=60",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=60",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(source)],
            check=True, timeout=30, capture_output=True,
        )
        original = source.read_bytes()
        sha = hashlib.sha256(original).hexdigest()
        event = {
            "camera": CAMERA["id"], "camera_source_context": CAMERA["source_context"], "simulated": False,
            "captured_at": (start + timedelta(seconds=30)).timestamp(), "camera_name": CAMERA["name"],
        }
        saved = store.create(dict(event, kind="fall"))
        store.create(dict(event, kind="sound_review", sound_kind="crying"))
        store.create(dict(event, kind="visual_review", visual_kind="prone_posture"))
        store.create(dict(event, kind="fall", simulated=True))

        await care.collect()
        await care.collect_rolling()
        report = care.report()
        assert report["events"][0]["event_id"] == saved["id"]
        assert len(report["events"]) == 1 and not report["events"][0]["segments"]
        assert report["events"][0]["gaps"]

        now[0] += timedelta(seconds=6)
        normal_worker = care.worker

        async def interrupted_worker(operation, **payload):
            outcome = await normal_worker(operation, **payload)
            if operation == "copy":
                raise asyncio.CancelledError()
            return outcome

        care.worker = interrupted_worker
        with pytest.raises(asyncio.CancelledError):
            await care.collect_rolling()
        assert not care.report()["events"][0]["segments"]

        source.unlink()
        await care.close()
        care = CareOriginalArchive(archive, case, clock=lambda: now[0].timestamp())
        care.attach(SafetyArchive(store, archive), storage_io)
        await care.collect_rolling()
        assert catalog["fingerprint"] == archive.context()["fingerprint"]
        await care.publish()
        event_report = care.report()["events"][0]
        assert event_report["gaps"] == []
        segment, = event_report["segments"]
        assert segment["publish_error"] == "care_original_io_unavailable"
        assert not segment["saved_to_nas"]
        file_path = care.local_media(saved["id"], segment["ref"])
        assert file_path.read_bytes() == original
        assert not target.exists()

        await care.close()
        care = CareOriginalArchive(archive, case, clock=lambda: now[0].timestamp())
        care.attach(SafetyArchive(store, archive), storage_io)
        offline.rename(target)
        now[0] += timedelta(seconds=6)
        await care.publish()
        await care.publish()
        segment, = care.report()["events"][0]["segments"]
        assert segment["saved_to_nas"] and segment["publish_error"] is None
        assert segment["preview_url"] is None
        archived, = target.rglob("*.mp4")
        assert hashlib.sha256(archived.read_bytes()).hexdigest() == sha
        assert sorted(path for path in target.rglob("*") if path.is_file()) == [archived]
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(archived), "-f", "null", "-"],
                       check=True, timeout=30, capture_output=True)

        app = FastAPI()
        app.include_router(create_router(care))
        file_path.unlink()
        normal_worker = care.worker
        restore_requests = []

        async def worker(operation, **payload):
            if operation == "copy" and payload["source_root"] == str(target):
                restore_requests.append(payload["source_path"])
            return await normal_worker(operation, **payload)

        care.worker = worker
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            media_url = segment["media_url"]
            headers = {"Sec-Fetch-Site": "same-origin", "Range": "bytes=8-24"}
            assert (await client.get(media_url, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
            assert not restore_requests and not file_path.exists()
            target.rename(offline)
            assert (await client.get(media_url, headers=headers)).status_code == 404
            assert not file_path.exists()
            offline.rename(target)
            # 模拟归档目录只剩不完整片段。恢复失败时也不能留下可播放的半成品。
            archived.write_bytes(original[:64])
            assert (await client.get(media_url, headers=headers)).status_code == 404
            assert not file_path.exists() and not list(care.local_root.rglob("*.care-part"))
            archived.write_bytes(original)
            result, head = await asyncio.gather(
                client.get(media_url, headers=headers),
                client.head(media_url, headers={"Sec-Fetch-Site": "same-origin"}),
            )
            assert result.status_code == 206 and result.content == original[8:25]
            assert head.status_code == 200 and int(head.headers["content-length"]) == len(original)
            assert len(restore_requests) == 3
            assert file_path.read_bytes() == archived.read_bytes() == original
    finally:
        await care.close()
        await storage_io.close()
        await archive.close()
        traces.close()


@pytest.mark.parametrize(("container", "video_codec", "audio_codec"), [
    ("mkv", "hevc", "opus"),
    ("mov", "h264", "pcm_alaw"),
])
@pytest.mark.asyncio
async def test_daily_playback_preserves_original_and_converts_event_window(tmp_path, container, video_codec, audio_codec):
    ffmpeg, ffprobe = ffmpeg_executable(), ffprobe_executable()
    if not ffmpeg or not ffprobe:
        pytest.skip("编码回放需要 ffmpeg 和 ffprobe")
    source_root = tmp_path / "capture"
    source_root.mkdir()
    source = source_root / f"camera.{container}"
    video_args = ["-c:v", "libx264"] if video_codec == "h264" else [
        "-c:v", "libx265", "-x265-params", "pools=1:frame-threads=1:log-level=error",
    ]
    subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=160x90:r=5:d=40",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=40",
         *video_args, "-threads", "2", "-pix_fmt", "yuv420p",
         "-c:a", "libopus" if audio_codec == "opus" else audio_codec, str(source)],
        check=True, timeout=30, capture_output=True,
    )
    zone = ZoneInfo("UTC")
    start = datetime(2026, 8, 14, 12, tzinfo=zone)
    stamp = (start + timedelta(seconds=20)).timestamp()
    event_id, media_ref = "1" * 32, "2" * 64
    event = dict(id=event_id, kind="fall", camera_name=CAMERA["name"])
    archived = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    coverage = CareCoverage(tmp_path)
    daily = CareDaily(coverage, archived, clock=lambda: stamp + 60)

    async def timezone():
        return zone

    async def no_rolling_source():
        return None, []

    archived._current_rolling = no_rolling_source
    nas = tmp_path / "permanent"
    nas.mkdir()
    segment = ArchiveSegmentRef(
        media_ref=media_ref, camera_id=CAMERA["id"],
        time_range=ArchiveTimeRange(start=start, end=start + timedelta(seconds=40)),
        status="ready", reason="care_live_segment_sealed", file_signature=signature(source.stat()),
        size_bytes=source.stat().st_size, audio_track=True, codecs=[video_codec, audio_codec], simulated=False,
        time_basis="friday_capture_reception", completion_basis="sealed_live_segment",
    )
    app = FastAPI()
    app.include_router(create_router(archived, daily=daily, timezone=timezone))
    try:
        await archived.configure(str(nas))
        with archived.db:
            archived.db.execute("INSERT INTO care_events(id,captured,event) VALUES(?,?,?)",
                                (event_id, stamp, json.dumps(event)))
        await archived._stage(event_id, stamp, str(source_root), source.name, segment, live=True)
        await archived.publish()
        original = source.read_bytes()
        local = archived.local_media(event_id, media_ref)
        permanent, = nas.rglob(f"*.{container}")
        assert local.read_bytes() == permanent.read_bytes() == original
        later_destination = tmp_path / "later-permanent"
        later_destination.mkdir()
        await archived.configure(str(later_destination))
        local.unlink()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            report = await client.get("/api/archive/care/daily", params={"day": start.date().isoformat()})
            part, = report.json()["events"][0]["original"]["segments"]
            preview_url = part["preview_url"]
            assert preview_url == part["media_url"] + "/preview"
            assert (await client.get(preview_url, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
            headers = {"Sec-Fetch-Site": "same-origin"}
            in_workbench, = (await client.get("/api/archive/care")).json()["events"][0]["segments"]
            assert in_workbench == part
            rendered = await client.get(preview_url, headers=headers)
            assert rendered.status_code == 200 and rendered.headers["content-type"] == "video/mp4"
            assert rendered.headers["cache-control"] == "no-store"
            download = await client.get(part["media_url"], headers=headers)
            assert download.status_code == 200 and download.content == original

        playable = tmp_path / "received.mp4"
        playable.write_bytes(rendered.content)
        probe = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                                "stream=codec_name:format=duration", "-of", "json", str(playable)],
                               check=True, timeout=8, capture_output=True, text=True)
        formats = json.loads(probe.stdout)
        assert [stream["codec_name"] for stream in formats["streams"]] == ["h264", "aac"]
        assert float(formats["format"]["duration"]) == pytest.approx(30, abs=.25)
        assert local.read_bytes() == permanent.read_bytes() == original
        assert list(path for path in nas.rglob("*") if path.is_file()) == [permanent]
        assert list(later_destination.iterdir()) == []
    finally:
        await archived.close()
        await coverage.close()
