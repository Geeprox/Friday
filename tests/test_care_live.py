"""以合成原码流演练四路并行留证、镜头断流和 NAS 恢复。"""

import asyncio
import hashlib
import json
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import av
import pytest

from homeplane.archive_index import ArchiveIndex
from homeplane.care_archive import CareOriginalArchive, time_range
from homeplane.care_live import live_bindings
from homeplane.embodied.care_buffer import (
    JOURNAL_RECORD,
    MAX_QUEUE_BYTES,
    CaptureBuffer,
    EncodedPacket,
    Segmenter,
    recover_live,
)
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_archive import SafetyArchive
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.embodied.video_relay import units
from homeplane.settings import SettingsService
from homeplane.store import TraceStore


def generate(ffmpeg, directory, video, sound):
    def encode(*args):
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", *args], check=True, timeout=40, capture_output=True)

    video_path = directory / f"input.{video}"
    if not video_path.exists():
        video_args = ["-c:v", "libx264", "-threads", "1", "-g", "8", "-keyint_min", "8", "-sc_threshold", "0"]
        if video == "hevc":
            video_args = ["-c:v", "libx265", "-x265-params", "keyint=8:min-keyint=8:pools=1:open-gop=0:repeat-headers=1"]
        encode("-f", "lavfi", "-i", "testsrc2=size=96x64:rate=8:duration=46",
               *video_args, "-bf", "0", "-f", video, str(video_path))
    with av.open(str(video_path)) as source:
        records = [(125 * seq, 4 if video == "h264" else 5, bytes(packet))
                   for seq, packet in enumerate(p for p in source.demux(video=0) if p.size)]

    sound_path = directory / f"input.{sound}"
    if not sound_path.exists():
        codec = {"alaw": "pcm_alaw", "mulaw": "pcm_mulaw", "ogg": "libopus"}[sound]
        sample_rate = 48000 if sound == "ogg" else 8000
        encode("-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration=46",
               "-c:a", codec, "-f", sound, str(sound_path))
    if sound == "ogg":
        with av.open(str(sound_path)) as source:
            records += [(round(packet.pts * packet.time_base * 1000), 1032, bytes(packet))
                        for packet in source.demux(audio=0) if packet.size and packet.pts is not None and packet.pts >= 0]
    else:
        pcm = sound_path.read_bytes()
        records += [(offset // 8, 1027 if sound == "alaw" else 1026, pcm[offset:offset + 160])
                    for offset in range(0, len(pcm), 160)]
    return records


@pytest.mark.asyncio
async def test_four_live_cameras_preserve_original_streams_despite_nas_and_source_gap(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    metadata = [
        (f"cam_{i + 1:010d}", str(i + 1) * 64, f"{i + 1:032x}", video, sound)
        for i, (video, sound) in enumerate([("h264", "alaw"), ("h264", "mulaw"), ("hevc", "ogg"), ("h264", "alaw")])
    ]
    sources = [dict(id=camera, name=camera, source_context=context) for camera, context, *_ in metadata]
    case = tmp_path / "case"
    traces = TraceStore(case / "trace.sqlite")
    archive = ArchiveIndex(traces, SettingsService(case / "settings.json"), lambda: False,
                           capture_cameras=lambda: sources)
    store = SafetyStore(case / "safety.sqlite")
    storage_io = SafetyIO()
    now = [time.time()]
    care = CareOriginalArchive(archive, case, clock=lambda: now[0])
    care.attach(SafetyArchive(store, archive), storage_io)
    recorders = []
    rolling_task = None
    release = asyncio.Event()
    target = tmp_path / "permanent"
    target.mkdir()
    try:
        await care.configure(str(target))
        offline = tmp_path / "disconnected"
        target.rename(offline)

        axis = int(time.time() * 1000) - 48_000
        inputs = {}
        packets = []
        for i, (camera, context, session, video, sound) in enumerate(metadata):
            inputs[camera] = generate(ffmpeg, tmp_path, video, sound)
            packets.extend((offset, i, typ, data) for offset, typ, data in inputs[camera]
                           if i != 0 or not 15_000 <= offset < 23_000)
            recorders.append(CaptureBuffer(care.database, camera, context, session))
        for n, (stamp, index, codec, payload) in enumerate(sorted(packets)):
            recorders[index].offer(SimpleNamespace(channel=0, codec_id=codec, data=payload,
                timestamp=stamp, recv_unix_ms=axis + stamp))
            if (n + 1) % 60 == 0:
                # 用录制线程的实际进度给回放定速，保留注入的源缺口。
                async with asyncio.timeout(10):
                    while any(not recorder.queue.empty() for recorder in recorders):
                        await asyncio.sleep(0.003)
        await asyncio.gather(*(asyncio.to_thread(recorder.close) for recorder in recorders))
        assert all(not recorder.thread.is_alive() for recorder in recorders)

        captured = (axis + 25_000) / 1000
        # 旧事件的米家回补正在等待网络。新事件收到后仍先冻结各路本机原片。
        other = store.create(dict(kind="fall", camera=metadata[0][0], camera_source_context="0" * 64,
                                  captured_at=captured, simulated=False))
        await care.collect()
        entering = asyncio.Event()
        real_binding = archive.original_bindings

        async def stalled_rolling(request):
            entering.set()
            await release.wait()
            raise ValueError("archive_mount_required")

        reference = {"request": {"expected_context": "a" * 64, "camera_id": "synthetic-slow-mount",
                    "time_range": {"start": datetime.fromtimestamp(captured - 15, UTC),
                                   "end": datetime.fromtimestamp(captured + 15, UTC)}}}
        original_lookup = care.recordings.references_for_event
        monkeypatch.setattr(care.recordings, "references_for_event",
                            lambda event: {"code": "configured_camera_time_lookup", "recordings": [reference]}
                            if event["id"] == other["id"] else original_lookup(event))
        monkeypatch.setattr(archive, "original_bindings", stalled_rolling)
        rolling_task = asyncio.create_task(care.collect_rolling())
        await asyncio.wait_for(entering.wait(), 2)
        ids = {}
        for camera, context, *_ in metadata:
            event = store.create(dict(kind="fall", camera=camera, camera_source_context=context,
                                      captured_at=captured, simulated=False))
            ids[camera] = event["id"]
        await asyncio.wait_for(care.collect(), 10)
        assert not rolling_task.done()
        release.set()
        await rolling_task
        monkeypatch.setattr(archive, "original_bindings", real_binding)
        rows = {row["event_id"]: row for row in care.report()["events"]}
        first = rows[ids[metadata[0][0]]]
        assert len(first["gaps"]) == 1
        gap, = first["gaps"]
        assert datetime.fromisoformat(gap["start"]) == datetime.fromtimestamp((axis + 14_875) / 1000, UTC)
        assert datetime.fromisoformat(gap["end"]) == datetime.fromtimestamp((axis + 23_000) / 1000, UTC)
        assert rows[other["id"]]["segments"] == []
        for camera, *_ in metadata[1:]:
            assert rows[ids[camera]]["gaps"] == []
        local = {}
        for camera, _, _, video_codec, sound in metadata:
            parts = rows[ids[camera]]["segments"]
            assert len(parts) >= 3
            audio_codec = {"alaw": "pcm_alaw", "mulaw": "pcm_mulaw", "ogg": "opus"}[sound]
            audio_packets = [payload for _, typ, payload in inputs[camera] if typ > 1000]
            input_audio = set(audio_packets) if sound == "ogg" else b"".join(audio_packets)
            for part in parts:
                media = care.local_media(ids[camera], part["ref"])
                local[media.name] = media.read_bytes()
                with av.open(str(media)) as item:
                    assert item.streams.video[0].codec_context.name == video_codec
                    assert item.streams.audio[0].codec_context.name == audio_codec
                    assert sum(1 for _ in item.decode(video=0)) > 5
                with av.open(str(media)) as item:
                    assert sum(frame.samples for frame in item.decode(audio=0)) > 1000
                with av.open(str(media)) as item:
                    compressed = [bytes(packet) for packet in item.demux(audio=0) if packet.size]
                    assert compressed
                    if sound == "ogg":
                        assert all(packet in input_audio for packet in compressed)
                    else:
                        assert b"".join(compressed) in input_audio
        await care.publish()
        assert any(segment["publish_error"] for row in care.report()["events"] for segment in row["segments"])
        assert not target.exists()

        offline.rename(target)
        now[0] += 135
        await care.collect()
        assert not list(care.live_root.glob("*/*.json"))
        for _ in range((len(local) + 3) // 4):
            await care.publish()
        archived = {path.name: path.read_bytes() for path in target.glob("*/*/*")}
        assert archived == local
        assert all(part["saved_to_nas"] for row in care.report()["events"] for part in row["segments"])
    finally:
        release.set()
        if rolling_task is not None:
            await asyncio.gather(rolling_task, return_exceptions=True)
        await asyncio.gather(*(asyncio.to_thread(recorder.close) for recorder in recorders))
        await care.close()
        await storage_io.close()
        await archive.close()
        traces.close()


@pytest.mark.parametrize("rolled_history", [False, True])
@pytest.mark.asyncio
async def test_restart_files_important_sealed_clips_before_cleaning_the_old_ring(tmp_path, monkeypatch, rolled_history):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    primary = ("cam_0000000001", "1" * 64, "1" * 32)
    secondary = ("cam_0000000002", "2" * 64, "2" * 32)
    wrong_session = (primary[0], primary[1], "3" * 32)
    sources = [dict(id=camera, name=camera, source_context=context) for camera, context, _ in (primary, secondary)]
    now = [time.time()]
    axis = int((now[0] - 50) * 1000)
    captured = (axis + 23_000) / 1000
    case = tmp_path / "case"
    traces = TraceStore(case / "trace.sqlite")
    archive = ArchiveIndex(traces, SettingsService(case / "settings.json"), lambda: False, capture_cameras=lambda: sources)
    store, storage = SafetyStore(case / "safety.sqlite"), SafetyIO()
    care = CareOriginalArchive(archive, case, clock=lambda: now[0])
    care.attach(SafetyArchive(store, archive), storage)
    target = tmp_path / "permanent"
    offline = tmp_path / "offline"
    target.mkdir()
    events, expected = [], {}
    try:
        await care.configure(str(target))
        target.rename(offline)
        packets = sorted(generate(ffmpeg, tmp_path, "h264", "alaw"))
        for camera, context, session in (primary, secondary, wrong_session):
            directory = care.live_root / camera
            recorder = Segmenter(directory, dict(camera=camera, context=context, session=session))
            for stamp, kind, data in packets:
                codec = "h264" if kind == 4 else "pcm_alaw"
                recorder.accept(EncodedPacket(codec, stamp, axis + stamp, data))
            recorder.finish()
        for camera, context, session in (primary, secondary):
            event = dict(kind="fall", simulated=False, captured_at=captured, camera=camera, camera_name=camera,
                         camera_source_context=context, capture_session=session)
            if events:
                event["care_group"] = dict(id=events[0]["id"], captured=captured)
            saved = store.create(event)
            events.append(saved)
            expected[saved["id"]] = {source: (care.live_root / source).read_bytes()
                                     for _, source in live_bindings(care.live_root, event, [time_range(captured)])}
            assert len(expected[saved["id"]]) == 6
        ignored = store.create(dict(events[0], captured_at=captured + 1))
        store.update(ignored["id"], review="false_alarm")
        if rolled_history:
            monkeypatch.setattr(store, "MAX_EVENTS", 1)
            store.create(dict(kind="visual_review", visual_kind="prone_posture", simulated=False,
                              captured_at=captured + 10))
            assert not {item["id"] for item in store.events()} & {event["id"] for event in events}
        else:
            # 升级前已有近期记录时，没有单独的归档请求。
            _, pending = store.pending_care_recordings()
            store.finish_care_recording_requests(pending)

        assert care.entries() == []
        initial_files = list(care.live_root.glob("*/*.json"))
        await care.close()
        now[0] += 180
        care = CareOriginalArchive(archive, case, clock=lambda: now[0])
        care.attach(SafetyArchive(store, archive), storage)
        assert all(marker.stat().st_mtime < now[0] - 120 for marker in initial_files)
        if rolled_history:
            original_call = storage.call

            async def interrupted_after_ack(operation, *args, **kwargs):
                value = await original_call(operation, *args, **kwargs)
                if operation == store.finish_care_recording_requests:
                    raise asyncio.CancelledError()
                return value

            with monkeypatch.context() as patched:
                patched.setattr(storage, "call", interrupted_after_ack)
                with pytest.raises(asyncio.CancelledError):
                    await care.collect()
            assert store.pending_care_recordings() == ([], [])
            assert {row["event_id"] for row in care.entries()} == set(expected)
            assert all(marker.exists() for marker in initial_files)
            await care.close()
            care = CareOriginalArchive(archive, case, clock=lambda: now[0])
            care.attach(SafetyArchive(store, archive), storage)

        original_worker = care.worker
        fail_staging = rolled_history

        async def fail_one_source(operation, **payload):
            if (fail_staging and operation == "copy" and payload["source_root"] == str(care.live_root)
                    and Path(payload["source_path"]).parts[0] == primary[0]):
                raise OSError("temporary staging failure")
            return await original_worker(operation, **payload)

        care.worker = fail_one_source
        await care.collect()
        rows = {row["event_id"]: row for row in care.entries()}
        assert set(rows) == set(expected)
        if rolled_history:
            assert rows[events[0]["id"]]["segments"] == []
            markers = {marker.stem for marker in care.live_root.glob("*/*.json")}
            protected = {Path(source).stem for source in expected[events[0]["id"]]}
            assert markers == protected
            fail_staging = False
            now[0] += 16
            await care.collect()
            rows = {row["event_id"]: row for row in care.entries()}
        assert all(not row["gaps"] for row in rows.values())
        assert not list(care.live_root.glob("*/*.json"))
        local = {}
        for event_id, row in rows.items():
            for part in row["segments"]:
                media = care.local_media(event_id, part["ref"])
                source_name = media.stem.rsplit("_", 1)[0] + media.suffix
                source = next(path for path in expected[event_id] if Path(path).name == source_name)
                content = media.read_bytes()
                assert content == expected[event_id][source]
                with av.open(media) as playback:
                    assert sum(1 for _ in playback.decode(video=0)) > 5
                local[media.name] = content
            assert len(row["segments"]) == len(expected[event_id])

        await care.publish()
        assert not target.exists()
        assert any(part["publish_error"] for row in care.entries() for part in row["segments"])
        offline.rename(target)
        now[0] += 20
        for _ in range(4):
            await care.publish()
        assert {path.name: path.read_bytes() for path in target.glob("*/*/*")} == local
    finally:
        await care.close()
        await storage.close()
        await archive.close()
        traces.close()


def test_large_sdk_keyframe_keeps_the_original_video_and_audio(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    video = tmp_path / "large.h264"
    pixels = random.Random(23).randbytes(1920 * 1080 * 3 // 2)
    subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "1920x1080",
         "-r", "2", "-i", "pipe:0", "-an", "-frames:v", "2", "-c:v", "libx264", "-qp", "0",
         "-preset", "ultrafast", "-threads", "1", "-x264-params", "keyint=30:scenecut=0:repeat-headers=1",
         "-f", "h264", str(video)],
        input=pixels + pixels, check=True, capture_output=True, timeout=20,
    )
    with av.open(str(video), format="h264") as source:
        keyframe, following = [bytes(packet) for packet in source.demux(video=0) if packet.size]
    assert 2 * 1024 * 1024 < len(keyframe) < MAX_QUEUE_BYTES
    assert {5, 7, 8} <= {kind for kind, _ in units(keyframe, "h264")}

    database = tmp_path / "care-archive.sqlite"
    with closing(sqlite3.connect(database)) as config:
        config.executescript("CREATE TABLE care_destination (key INTEGER PRIMARY KEY);"
                             "INSERT INTO care_destination VALUES (1);")
    origin_ms = int(time.time() * 1000)
    pcm = bytes((0x2A, 0x7F, 0xD5, 0x55)) * 40
    packets = [(0, 4, keyframe), (500, 4, following)]
    packets.extend((stamp, 1027, pcm) for stamp in range(0, 500, 20))

    recorder = CaptureBuffer(database, "cam_0000000001", "1" * 64, "2" * 32)
    try:
        for stamp, codec, payload in sorted(packets):
            recorder.offer(SimpleNamespace(channel=0, codec_id=codec, data=payload,
                                           timestamp=stamp, recv_unix_ms=origin_ms + stamp))
    finally:
        recorder.close()
    assert not recorder.thread.is_alive()
    marker, = recorder.segmenter.directory.glob("*.json")
    segment = json.loads(marker.read_text())
    assert segment["audio"] == "pcm_alaw"
    media = marker.with_name(segment["name"])
    with av.open(str(media)) as source:
        assert len(list(source.decode(video=0))) == 2
    with av.open(str(media)) as source:
        assert sum(frame.samples for frame in source.decode(audio=0)) == 25 * len(pcm)


@pytest.mark.asyncio
async def test_sdk_packet_admission_keeps_running_while_local_muxer_is_stalled(tmp_path, monkeypatch):
    from homeplane.embodied import care_buffer

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    packets = sorted(generate(ffmpeg, tmp_path, "h264", "alaw"))
    database = tmp_path / "care-archive.sqlite"
    with closing(sqlite3.connect(database)) as config:
        config.executescript("CREATE TABLE care_destination (key INTEGER PRIMARY KEY, path TEXT);"
                             "INSERT INTO care_destination VALUES (1, 'synthetic');")
    writing, release = Event(), Event()
    real_publish = care_buffer.publish_chunk

    def stalled_mux(*args):
        writing.set()
        if not release.wait(10):
            raise TimeoutError("synthetic disk stall")
        real_publish(*args)

    monkeypatch.setattr(care_buffer, "publish_chunk", stalled_mux)
    recorder = CaptureBuffer(database, "cam_0000000001", "1" * 64, "1" * 32)
    axis = int(time.time() * 1000)

    def offer(packet):
        stamp, codec, payload = packet
        recorder.offer(SimpleNamespace(channel=0, codec_id=codec, data=payload,
                    timestamp=stamp, recv_unix_ms=axis + stamp))

    def burst():
        for packet in packets:
            if packet[0] >= 7000:
                offer(packet)

    try:
        for i, packet in enumerate(p for p in packets if p[0] < 7000):
            offer(packet)
            if i % 30 == 0:
                await asyncio.sleep(0.004)
        assert await asyncio.to_thread(writing.wait, 3)
        await asyncio.wait_for(asyncio.to_thread(burst), 2.5)
        assert not release.is_set()
    finally:
        release.set()
        await asyncio.to_thread(recorder.close)
    assert not recorder.thread.is_alive()


def timed_original_packets(packets, stop_ms):
    arrivals = [(stamp + (80 if kind > 1000 else 0), stamp, kind, payload) for stamp, kind, payload in packets]
    return sorted(item for item in arrivals if item[0] < stop_ms)


@pytest.mark.parametrize(("video", "sound", "audio_codec", "stop_ms", "expected_parts"), [
    ("h264", "alaw", "pcm_alaw", 6_261, 2),
    ("hevc", "ogg", "opus", 2_981, 1),
    ("h264", "alaw", None, 1, 1),
])
@pytest.mark.asyncio
async def test_capture_process_kill_recovers_originals_and_preserves_the_gap(
    tmp_path, video, sound, audio_codec, stop_ms, expected_parts,
):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    recorder_code = """
import runpy
import sys
from pathlib import Path
from threading import Event
from time import sleep
from types import SimpleNamespace
from homeplane.embodied.care_buffer import CaptureBuffer

tests, ffmpeg, folder, video, sound, database, camera, context, session, origin, stop = sys.argv[1:]
fixture = runpy.run_path(tests)
packets = fixture["timed_original_packets"](fixture["generate"](ffmpeg, Path(folder), video, sound), int(stop))
recorder = CaptureBuffer(Path(database), camera, context, session)
ready = Event()
accept = recorder.segmenter.accept
_, last_time, _, last_data = packets[-1]

def track(packet):
    accept(packet)
    if packet.pts == last_time and packet.data == last_data:
        ready.set()

recorder.segmenter.accept = track
for i, (received, pts, kind, payload) in enumerate(packets):
    recorder.offer(SimpleNamespace(channel=0, codec_id=kind, data=payload,
                                   timestamp=pts, recv_unix_ms=int(origin) + received))
    if i % 30 == 0:
        sleep(0.005)
if not ready.wait(8):
    raise RuntimeError("没有写到最后一个回放包")
print("ready", flush=True)
Event().wait()
"""
    camera, context, session = "cam_0000000001", "1" * 64, "1" * 32
    now = time.time()
    axis = int((now - 240) * 1000)
    captured = (axis + 1_500) / 1000
    packets = timed_original_packets(generate(ffmpeg, tmp_path, video, sound), stop_ms)
    target = tmp_path / "permanent"
    target.mkdir()
    case = tmp_path / "case"
    traces = TraceStore(case / "trace.sqlite")
    archive = ArchiveIndex(traces, SettingsService(case / "settings.json"), lambda: False,
                           capture_cameras=lambda: [dict(id=camera, name=camera, source_context=context)])
    store, storage = SafetyStore(case / "safety.sqlite"), SafetyIO()
    care = CareOriginalArchive(archive, case, clock=lambda: now)
    care.attach(SafetyArchive(store, archive), storage)
    process = None
    try:
        await care.configure(str(target))
        valid = store.create(dict(kind="fall", camera=camera, camera_source_context=context, capture_session=session,
                                  captured_at=captured, simulated=False))
        wrong = store.create(dict(kind="fall", camera=camera, camera_source_context=context, capture_session="2" * 32,
                                  captured_at=captured, simulated=False))
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-u", "-c", recorder_code, str(Path(__file__).resolve()), ffmpeg, str(tmp_path),
            video, sound, str(care.database), camera, context, session, str(axis), str(stop_ms),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        assert await asyncio.wait_for(process.stdout.readline(), 12) == b"ready\n"
        camera_dir = care.live_root / camera
        journals = sorted(camera_dir.glob("*.journal"))
        assert len(journals) == expected_parts
        await asyncio.to_thread(recover_live, care.live_root)
        assert not list(camera_dir.glob("*.json"))
        assert sorted(camera_dir.glob("*.journal")) == journals

        process.kill()
        assert await process.wait() == -signal.SIGKILL
        saved = journals[0].read_bytes()
        # 模拟最后一次写调用只留下记录头和不完整的数据负载。
        last_frame = max(stamp for _, stamp, codec, _ in packets if codec in (4, 5))
        last_covered_ms = max(1, last_frame)
        with journals[-1].open("ab") as file:
            file.write(JOURNAL_RECORD.pack(4 if video == "h264" else 5, last_frame + 125,
                                           axis + last_frame + 125, 160) + b"partial")
        await care.collect()
        assert not list(camera_dir.glob("*.journal"))
        markers = sorted(camera_dir.glob("*.json"))
        assert len(markers) == expected_parts
        metadata = [json.loads(marker.read_text()) for marker in markers]
        assert [(row["start_ms"] - axis, row["end_ms"] - axis) for row in metadata] == (
            [(0, 6000), (6000, last_covered_ms)] if expected_parts == 2 else [(0, last_covered_ms)])
        first_media = camera_dir / metadata[0]["name"]
        before = first_media.stat()
        journals[0].write_bytes(saved)
        await asyncio.to_thread(recover_live, care.live_root)
        assert first_media.stat() == before
        assert not journals[0].exists()

        await care.publish()
        entries = {row["event_id"]: row for row in care.report()["events"]}
        assert entries[wrong["id"]]["segments"] == []
        event = entries[valid["id"]]
        assert len(event["segments"]) == expected_parts
        assert all(part["saved_to_nas"] for part in event["segments"])
        assert [(datetime.fromisoformat(gap["start"]).timestamp(), datetime.fromisoformat(gap["end"]).timestamp())
                for gap in event["gaps"]] == [
            (captured - 15, axis / 1000), ((axis + last_covered_ms) / 1000, captured + 15)]

        saved_paths = sorted(target.glob("*/*/*"))
        assert len(saved_paths) == expected_parts
        expected_frames = frame_hashes(tmp_path / f"input.{video}")[:last_frame // 125 + 1]
        assert [digest for path in saved_paths for digest in frame_hashes(path)] == expected_frames
        for path, meta in zip(saved_paths, metadata, strict=True):
            assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(
                (camera_dir / meta["name"]).read_bytes()).digest()
            with av.open(path) as media:
                if audio_codec:
                    assert media.streams.audio[0].codec_context.name == audio_codec
                    audio = [bytes(packet) for packet in media.demux(audio=0) if packet.size]
                else:
                    assert not media.streams.audio
                    audio = []
            start, end = meta["start_ms"] - axis, meta["end_ms"] - axis
            end_pts = last_frame + 1 if end == last_covered_ms else end
            expected_audio = [payload for _, stamp, kind, payload in packets if kind > 1000 and start <= stamp < end_pts]
            assert b"".join(audio) == b"".join(expected_audio)
            expected_video = [payload for _, stamp, kind, payload in packets if kind in (4, 5) and start <= stamp < end_pts]
            with av.open(path) as media:
                bitstream = av.bitstream.BitStreamFilterContext(f"{video}_mp4toannexb", media.streams.video[0])
                remuxed = [bytes(encoded) for packet in media.demux(video=0) if packet.size
                           for encoded in bitstream.filter(packet)]
            assert picture_units(remuxed, video) == picture_units(expected_video, video)
    finally:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        await care.close()
        await storage.close()
        await archive.close()
        traces.close()


def picture_units(packets, codec):
    return [data for packet in packets for kind, data in units(packet, codec)
            if (1 <= kind <= 5 if codec == "h264" else kind <= 31)]


def frame_hashes(path):
    with av.open(str(path)) as media:
        return [hashlib.sha256(frame.to_ndarray(format="yuv420p").tobytes()).hexdigest()
                for frame in media.decode(video=0)]


def test_stream_remux_keeps_display_order_when_camera_sends_b_frames(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    source = tmp_path / "bframes.mp4"
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=96x64:rate=8:duration=10", "-c:v", "libx264", "-threads", "1",
                    "-g", "16", "-keyint_min", "16", "-sc_threshold", "0", "-bf", "3", str(source)],
                   check=True, timeout=20, capture_output=True)

    folder = tmp_path / "segments"
    recorder = Segmenter(folder, {"camera": "cam_0000000001", "context": "1" * 64, "session": "1" * 32})
    with av.open(str(source)) as file:
        stream = file.streams.video[0]
        bitstream = av.bitstream.BitStreamFilterContext("h264_mp4toannexb", stream)
        timestamps = []
        for i, packet in enumerate(p for p in file.demux(stream) if p.size):
            display = round(packet.pts * packet.time_base * 1000)
            timestamps.append(display)
            for encoded in bitstream.filter(packet):
                recorder.accept(EncodedPacket("h264", display, 1_750_000_000_000 + i * 125, bytes(encoded)))
    assert any(t1 > t2 for t1, t2 in zip(timestamps, timestamps[1:]))
    recorder.finish()

    outputs = sorted(folder.glob("*.mp4"))
    assert len(outputs) == 2
    assert [frame for result in outputs for frame in frame_hashes(result)] == frame_hashes(source)
