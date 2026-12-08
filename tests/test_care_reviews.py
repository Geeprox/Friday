"""用真实可解码原片和替身服务验收复核队列、原片回溯与本机回退。"""

import asyncio
import json
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from homeplane import care_reviews
from homeplane.archive_contracts import ArchiveSegmentRef, ArchiveTimeRange
from homeplane.care_archive import CareOriginalArchive
from homeplane.care_coverage import CareCoverage
from homeplane.care_daily import CareDaily
from homeplane.care_review_frames import sample_originals
from homeplane.care_review_provider import checked_answer, codex_review
from homeplane.care_reviews import CareReviews, ReviewSettings
from homeplane.embodied import safety as safety_module
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.intelligence.budget import EnhancementUnavailable
from homeplane.intelligence.runtime import IntelligenceRuntime
from homeplane.media_tools import ffmpeg_executable

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/homeplane/archive-simulated.mp4"
OBSERVED = {
    "visibility": "sufficient", "request_more_frames": False,
    "findings": [{"kind": "face_obscured", "frames": [1, 2], "mouth_evidence": "unclear",
                  "note": "第二帧面部部分离开可见视角。"}],
}


def test_review_discards_explicit_denial_of_soothing_without_losing_other_observations():
    contradiction = dict(kind="soothing", frames=[1, 2, 3], mouth_evidence="none",
                         note="宝宝仰卧，无明显动作或被抱持，画面中无可见安抚动作。")
    observed = dict(kind="soothing", frames=[1, 2], mouth_evidence="none",
                    note="照护者连续轻拍宝宝背部，画面中未见其他照护动作。")
    urgent = dict(kind="mouth_nose_covered", frames=[2, 3], mouth_evidence="mouth_and_nose_covered",
                  note="两张画面可见口鼻被盖住。")
    answer = dict(OBSERVED, findings=[contradiction, observed, urgent])
    assert checked_answer(json.dumps(answer), 3)["findings"] == [observed, urgent]


def test_mouth_findings_require_matching_visible_evidence():
    frames = [1, 2]
    hand = dict(kind="feeding", frames=frames, mouth_evidence="other_contact", note="宝宝将自己的手伸到嘴里。")
    cup = dict(kind="feeding", frames=frames, mouth_evidence="cup_contact", note="杯缘接触宝宝嘴部。")
    blocked_view = dict(kind="mouth_nose_covered", frames=frames, mouth_evidence="unclear",
                        note="画面前景看不清是否有实际接触。")
    cup_overlap = dict(kind="mouth_nose_covered", frames=frames, mouth_evidence="cup_contact",
                       note="杯缘接触嘴部，鼻部可见。")
    answer = checked_answer(json.dumps(dict(OBSERVED, findings=[hand, cup, blocked_view, cup_overlap])), 4)
    assert answer["findings"] == [cup]
    assert answer["request_more_frames"] is True


@pytest.mark.asyncio
async def test_review_survives_quota_exhaustion_and_uses_denser_original_frames(tmp_path, monkeypatch):
    if not ffmpeg_executable():
        pytest.skip("原画质回溯需要 ffmpeg")
    now = [datetime(2026, 8, 14, 15, 0, tzinfo=UTC).timestamp()]
    monkeypatch.setattr(safety_module, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    requests = []
    quota = [True]

    async def transport(request):
        assert request.url == "https://api.openai.com/v1/responses"
        body = json.loads(request.content)
        requests.append(body)
        assert body["store"] is False
        assert body["model"] == "gpt-6.2-sol"
        assert body["text"]["format"]["schema"]["additionalProperties"] is False
        images = body["input"][0]["content"][1:]
        assert all(image["image_url"].startswith("data:image/jpeg;base64,") for image in images)
        if quota[0]:
            return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
        output = dict(OBSERVED, request_more_frames=len(images) == 3)
        return httpx.Response(200, json=dict(
            status="completed", output=[dict(type="message", content=[dict(type="output_text", text=json.dumps(output))])],
            usage={"input_tokens": 100, "output_tokens": 40},
        ))

    model = IntelligenceRuntime(None, tmp_path / "intelligence", transport=httpx.MockTransport(transport),
                                key_resolver=lambda: "sk-fixture-account",
                                now=lambda: datetime.fromtimestamp(now[0], UTC))
    model.settings.update({"provider": "openai"})
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    coverage = CareCoverage(tmp_path)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    config = ReviewSettings(enabled=True, openai_zdr=True)
    reviews = CareReviews(tmp_path, archive, model, clock=lambda: now[0])
    try:
        await reviews.collect(config)
        now[0] += 1
        observed = now[0]
        clip = archive.local_root / "fixture.mp4"
        clip.parent.mkdir()
        shutil.copyfile(FIXTURE, clip)
        local = [(observed - 5, observed + 20, clip)]
        snapshots = await sample_originals(local, observed, (-2, -1, 0, 1, 2))
        assert len(snapshots) == 5
        captured = store.create(dict(kind="visual_review", visual_kind="face_obscured", simulated=False,
            camera="cam_1234567890", camera_name="样本镜头", basis="two_disjoint_local_windows", captured_at=observed),
            [(observed + offset, jpeg) for offset, jpeg in snapshots])
        identifier = captured["id"]
        with archive.db:
            archive.db.execute("INSERT INTO care_events (id,captured,event) VALUES (?,?,?)",
                               (identifier, observed, json.dumps(captured)))
            segment = ArchiveSegmentRef(media_ref="b"*64, camera_id="cam_1234567890",
                time_range=ArchiveTimeRange(start=datetime.fromtimestamp(observed - 5, UTC),
                                            end=datetime.fromtimestamp(observed + 20, UTC)),
                status="ready", reason="local_test", time_basis="simulated", completion_basis="simulated", simulated=True)
            archive.db.execute(
                "INSERT INTO care_parts (event_id,ref,path,content_hash,evidence,rolling) VALUES (?,?,?,?,?,?)",
                (identifier, segment.media_ref, clip.name, "c"*64, segment.model_dump_json(), "{}"),
            )
        now[0] += 10
        await reviews.collect(config)
        await reviews.collect(config)
        assert await reviews.process(config)
        first = reviews.for_day(observed - 60, now[0])[identifier]
        assert first["problem"] == "api_quota_exhausted" and first["state"] == "pending"
        assert len(requests) == 1
        await reviews.close()

        monkeypatch.setattr(store, "MAX_EVENTS", 1)
        store.create(dict(kind="sound_review", sound_kind="crying", captured_at=now[0]))
        assert not store.care_review_input(identifier)
        reviews = CareReviews(tmp_path, archive, model, clock=lambda: now[0])
        daily.reviews = reviews
        now[0] += 901
        quota[0] = False
        assert await reviews.process(config)
        assert await reviews.process(config)
        assert not await reviews.process(config)
        assert [len(body["input"][0]["content"]) - 1 for body in requests] == [3, 3, 8]
        report = await daily.report(datetime.fromtimestamp(observed, UTC).date(), ZoneInfo("UTC"))
        item = next(item for item in report["events"] if item["id"] == identifier)
        result = item["model_review"]
        assert result["state"] == "reviewed"
        assert result["result"]["source"] == "archived_original"
        assert result["result"]["offsets"] == list(range(-4, 4))
        assert item["captured"] == observed
    finally:
        await reviews.close()
        await coverage.close()
        await io.close()
        await archive.close()


@pytest.mark.asyncio
async def test_llama_cpp_review_keeps_images_and_schema_without_codex_interactive_tools(tmp_path):
    image = b"\xff\xd8review-frame\xff\xd9"
    observed = []
    fake = tmp_path / "codex-http-fixture"
    seen_url = tmp_path / "listener.txt"
    fake.write_text(f"#!{sys.executable}\n" + """
import base64
import json
import sys
import tomllib
import urllib.request
from pathlib import Path

args = sys.argv[1:]
for value in args:
    if value.startswith("model_providers.friday_vision="):
        endpoint = tomllib.loads(value)["model_providers"]["friday_vision"]["base_url"]
        break
else:
    raise RuntimeError("没有收到本机模型地址")
Path(__file__).with_name("listener.txt").write_text(endpoint)
schema = json.loads(Path(args[args.index("--output-schema")+1]).read_text())
model = args[args.index("--model")+1]
assert json.load(urllib.request.urlopen(endpoint + "/models"))["data"][0]["id"] == model
images = [base64.b64encode(Path(arg.split("=", 1)[1]).read_bytes()).decode("ascii")
          for arg in args if arg.startswith("--image=")]
payload = {"model": model, "input": [{"role": "user", "content": [
    {"type": "input_text", "text": sys.stdin.read()},
    *({"type": "input_image", "image_url": "data:image/jpeg;base64," + jpeg} for jpeg in images),
]}], "stream": True, "store": False, "tools": [{"type": "function", "name": "request_user_input"}],
    "tool_choice": "auto", "parallel_tool_calls": False,
    "text": {"format": {"type": "json_schema", "schema": schema}}}
request = urllib.request.Request(endpoint + "/responses", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
with urllib.request.urlopen(request) as reply:
    assert reply.headers.get_content_type() == "text/event-stream"
    payload = next(line for line in reply.read().decode().splitlines() if line.startswith("data: "))
    proof = json.loads(payload[6:])["text"]
Path(args[args.index("--output-last-message")+1]).write_text(proof)
""")
    fake.chmod(0o700)

    async def upstream(reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
            method, path, _ = header.splitlines()[0].split()
            length = httpx.Headers([line.split(": ", 1) for line in header.splitlines()[1:] if ": " in line])
            data = await reader.readexactly(int(length.get("content-length", 0)))
            status, content_type = "200 OK", "application/json"
            if method == "GET":
                assert path == "/v1/models"
                content = json.dumps({"data": [{"id": "public-vision"}]}).encode()
            else:
                assert path == "/v1/responses"
                body = json.loads(data)
                observed.append(body)
                if body.get("tools"):
                    status = "400 Bad Request"
                    content = b'{"error":{"message":"structured response does not accept tools"}}'
                else:
                    content_type = "text/event-stream"
                    text = "data: " + json.dumps({"text": json.dumps(OBSERVED, ensure_ascii=False)}) + "\n\n"
                    content = text.encode()
            writer.write((f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
                          f"Content-Length: {len(content)}\r\nConnection: close\r\n\r\n").encode() + content)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        result = await codex_review(executable=str(fake), provider="llama_cpp", model="public-vision",
                                    kind="activity", frames=[(-1., image), (0., image)], port=port)
    assert result == OBSERVED
    request, = observed
    assert request["stream"] is True and request["store"] is False
    assert {"tools", "tool_choice", "parallel_tool_calls"}.isdisjoint(request)
    assert request["text"]["format"]["schema"]["required"] == ["visibility", "request_more_frames", "findings"]
    assert [item["type"] for item in request["input"][0]["content"]] == ["input_text", "input_image", "input_image"]
    relay = httpx.URL(seen_url.read_text())
    assert relay.port != port
    with pytest.raises(OSError):
        await asyncio.open_connection(relay.host, relay.port)


@pytest.mark.asyncio
@pytest.mark.parametrize(("poses", "rolls"), [
    (["supine", "supine", "supine", "supine", "supine"], 0),
    (["prone", "side", "supine", "supine", "prone"], 2),
    (["prone", "unclear", "supine", "supine", "supine"], 0),
])
async def test_local_rollover_check_survives_restart_without_delaying_urgent_finding(
    tmp_path, monkeypatch, poses, rolls,
):
    now = [datetime(2026, 8, 14, 15, 0, tzinfo=UTC).timestamp()]
    monkeypatch.setattr(safety_module, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    store = SafetyStore(tmp_path / "safety.sqlite")
    safety_io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    archive.attach(SimpleNamespace(store=store), safety_io)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    settings = ReviewSettings(enabled=True, codex_provider="llama_cpp", codex_model="test-vision")
    frames = [(now[0] - 7 + offset, b"\xff\xd8" + bytes([offset + 3]) + b"\xff\xd9") for offset in range(-2, 3)]
    identifier = "1" * 32
    sampled = []

    async def activity(**request):
        assert request["kind"] == "activity" and len(request["frames"]) == 3
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind="mouth_nose_covered", frames=[1, 2], note="连续两张画面可见口鼻被盖住。"),
            dict(kind="rollover", frames=[1, 3], note="候选序列中疑似翻身。"),
        ])

    async def posture(*, port, model, frames):
        sampled.extend(frames)
        return dict(poses=[dict(frame=i, pose=pose, evidence="逐帧朝向")
                           for i, pose in enumerate(poses, 1)])

    def worker():
        return CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=lambda: now[0],
                           codex=activity, posture=posture)

    review = worker()
    try:
        source = dict(id=identifier, captured=now[0] - 7, started=frames[0][0], ended=frames[-1][0],
                      camera="cam_0000000011", camera_name="公开样本", camera_source_context="a" * 64,
                      capture_session="b" * 32, view_token="c" * 32, critical=True)
        review.activity.save(source, frames)
        await review.collect(settings)
        assert await review.process_live(settings)
        assert not await review.process_live(settings) and not sampled

        await review.close()
        review = worker()
        daily.reviews = review
        await review.collect(settings)
        assert [event["id"] for _, event in store.care_alerts(0, 0)] == [identifier]
        assert (await daily.report(None, ZoneInfo("UTC")))["counts"] == {"mouth_nose_covered": 1}
        assert await review.process(settings)
        assert sampled == [(stamp - source["captured"], jpeg) for stamp, jpeg in frames]
        await review.collect(settings)
        report = await daily.report(None, ZoneInfo("UTC"))
        assert report["counts"].get("rollover", 0) == rolls
        assert report["counts"]["mouth_nose_covered"] == 1
        assert not await review.process(settings)
    finally:
        await review.close()
        await coverage.close()
        await archive.close()
        await safety_io.close()


@pytest.mark.asyncio
async def test_codex_local_provider_is_used_when_cloud_quota_is_exhausted(tmp_path):
    anchor = 1786670000
    answer_file = tmp_path / "codex-fixture"
    answer_file.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, sys
args = sys.argv[1:]
assert 'model_provider="friday_vision"' in args
assert any('base_url="http://127.0.0.1:11434/v1"' in value and 'wire_api="responses"' in value for value in args)
assert 'web_search="disabled"' in args
assert "CODEX_APP_TOOLS_PIPE_PATH" not in os.environ
assert "OPENAI_API_KEY" not in os.environ
assert {args[index + 1] for index, value in enumerate(args) if value == "--disable"} >= {"shell_tool", "apps", "plugins", "goals"}
assert args[args.index("--sandbox") + 1] == "read-only"
assert "--ephemeral" in args
for arg in args:
    if arg.startswith("--image="):
        assert pathlib.Path(arg.split("=", 1)[1]).is_file()
out = pathlib.Path(args[args.index("--output-last-message") + 1])
out.write_text(json.dumps({"visibility": "partial", "request_more_frames": False, "findings": []}))
''')
    os.chmod(answer_file, 0o700)
    setting = ReviewSettings(enabled=True, openai_zdr=True, codex_provider="ollama",
                             codex_model="synthetic-vision", codex_binary=str(answer_file))
    attempted = []

    async def api(_client, **request):
        attempted.append(request["request_id"])
        raise EnhancementUnavailable("api_quota_exhausted")

    reviews = CareReviews(tmp_path, SimpleNamespace(), SimpleNamespace(client=None), clock=lambda: anchor, openai=api)
    try:
        reviews.record(dict(id="c"*32, captured=anchor, urgent=False, kind="prone_posture"),
                       [(0, b"synthetic attachment"), (1, b"second attachment")])
        assert await reviews.process(setting)
        report = reviews.for_day(anchor - 10, anchor + 10)["c"*32]
        assert len(attempted) == 1
        assert report["state"] == "reviewed" and report["result"]["provider"] == "codex_local"
    finally:
        await reviews.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("locally_confirmed", [False, True])
async def test_live_priority_starts_local_during_slow_cloud_and_requires_complete_local_evidence(
        tmp_path, monkeypatch, locally_confirmed):
    monkeypatch.setattr(care_reviews, "LIVE_CLOUD_HEAD_START_SECONDS", .01)
    anchor = 1786670000
    cloud_started, finish_cloud, local_finished = (asyncio.Event() for _ in range(3))
    cloud_cancelled = []
    answer = dict(visibility="sufficient", request_more_frames=False, findings=[
        dict(kind="mouth_nose_covered", frames=[1, 2], note="合成观察"),])

    async def cloud(_client, **request):
        cloud_started.set()
        try:
            await finish_cloud.wait()
            return answer
        except asyncio.CancelledError:
            cloud_cancelled.append(request["request_id"])
            raise

    async def local(**_):
        assert cloud_started.is_set()
        local_finished.set()
        if locally_confirmed:
            return answer
        return dict(answer, visibility="partial")

    config = ReviewSettings(enabled=True, openai_zdr=True, codex_provider="ollama", codex_model="fixture")
    reviews = CareReviews(tmp_path, SimpleNamespace(), SimpleNamespace(client=None), clock=lambda: anchor,
                          openai=cloud, codex=local)
    identifier = "c" * 32
    reviews.record(dict(id=identifier, captured=anchor, urgent=True, kind="activity"),
                   [(0., b"frame-1"), (1., b"frame-2")], activity=dict(critical=True))
    work = asyncio.create_task(reviews.process_live(config))
    try:
        await asyncio.wait_for(local_finished.wait(), 2)
        if not locally_confirmed:
            assert not work.done()
            assert reviews.pending_priority(anchor - 1, anchor + 1) == 1
            finish_cloud.set()
        assert await asyncio.wait_for(work, 2)
        item = reviews.for_day(anchor - 1, anchor + 1)[identifier]
        assert item["state"] == "reviewed"
        assert item["result"]["provider"] == ("codex_local" if locally_confirmed else "openai")
        assert len(cloud_cancelled) == int(locally_confirmed)
        assert not await reviews.process(config)
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        await reviews.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("background_kind", ["activity", "posture", "scene"])
async def test_live_local_review_takes_over_a_busy_slot_and_resumes_the_original_frames(tmp_path, background_kind):
    anchor = 1786670000
    slot = asyncio.Lock()
    occupied, background_released, live_started, finish_live = (asyncio.Event() for _ in range(4))
    background_frames = [(-1., b"previous-frame"), (0., b"ordinary-frame")]
    live_frames = [(-1., b"earlier-frame"), (0., b"urgent-frame")]
    calls = []

    async def model(kind, frames):
        async with slot:
            if frames == live_frames:
                live_started.set()
                await finish_live.wait()
                return dict(visibility="sufficient", request_more_frames=False, findings=[
                    dict(kind="mouth_nose_covered", frames=[1, 2], note="受控重点观察。")])
            calls.append(frames)
            if len(calls) == 1:
                occupied.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    background_released.set()
            if kind == "posture":
                return dict(poses=[dict(frame=index, pose="supine", evidence="仰卧")
                                   for index in range(1, len(frames) + 1)])
            if kind == "scene":
                return dict(regions=[])
            return dict(visibility="sufficient", request_more_frames=False, findings=[])

    async def codex(*, kind, frames, **_):
        return await model(kind, frames)

    async def posture(*, frames, **_):
        return await model("posture", frames)

    settings = ReviewSettings(enabled=True, codex_provider="llama_cpp", codex_model="single-slot")
    reviews = CareReviews(tmp_path, SimpleNamespace(), SimpleNamespace(client=None), clock=lambda: anchor,
                          codex=codex, posture=posture)
    background_id, urgent_id = "8" * 32, "9" * 32
    if background_kind == "scene":
        reviews.activity.offer_probe("cam_0000000001", background_id, "view", anchor, -1.,
                                     background_frames[0][1], background_frames[1][1])
        routine = asyncio.create_task(reviews.process_scene(settings))
    else:
        reviews.record(dict(id=background_id, captured=anchor, urgent=False, kind=background_kind), background_frames)
        routine = asyncio.create_task(reviews.process(settings))

    live = None
    try:
        await asyncio.wait_for(occupied.wait(), 2)
        reviews.record(dict(id=urgent_id, captured=anchor, urgent=True, kind="activity"),
                       live_frames, activity=dict(critical=True))
        live = asyncio.create_task(reviews.process_live(settings))
        await asyncio.wait_for(live_started.wait(), 2)
        assert background_released.is_set() and not routine.done()
        assert calls == [background_frames]
        finish_live.set()
        assert await asyncio.wait_for(live, 2)
        assert await asyncio.wait_for(routine, 2)
        assert calls == [background_frames, background_frames]
        result = reviews.for_day(anchor - 1, anchor + 1)
        assert result[urgent_id]["result"]["findings"][0]["kind"] == "mouth_nose_covered"
        if background_kind != "scene":
            assert result[background_id]["state"] == "reviewed"
    finally:
        work = [routine, live] if live is not None else [routine]
        for task in work:
            if not task.done():
                task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        await reviews.close()


@pytest.mark.asyncio
async def test_graceful_close_releases_model_review_claim(tmp_path):
    start = asyncio.Event()

    async def holding(_client, **_):
        start.set()
        await asyncio.Event().wait()

    async def recovered(_client, **_):
        return OBSERVED

    anchor = 1786670000
    original, intelligence = SimpleNamespace(), SimpleNamespace(client=None)
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    reviews = CareReviews(tmp_path, original, intelligence, clock=lambda: anchor, openai=holding)
    identifier = "e" * 32
    reviews.record(dict(id=identifier, captured=anchor, urgent=False, kind="face_obscured"),
                   [(0., b"frame-1"), (1., b"frame-2")])
    task = asyncio.create_task(reviews.process(settings))
    try:
        await asyncio.wait_for(start.wait(), 2)
    finally:
        task.cancel()
        results = await asyncio.gather(task, return_exceptions=True)
        await reviews.close()
    assert isinstance(results[0], asyncio.CancelledError)
    active = CareReviews(tmp_path, original, intelligence, clock=lambda: anchor, openai=recovered)
    try:
        assert await active.process(settings)
        assert active.for_day(anchor - 1, anchor + 1)[identifier]["state"] == "reviewed"
    finally:
        await active.close()


def test_candidate_requires_existing_frame_references():
    result = dict(OBSERVED, findings=[dict(OBSERVED["findings"][0], frames=[1, 8])])
    with pytest.raises(EnhancementUnavailable, match="review_response_invalid"):
        checked_answer(json.dumps(result), 3)
