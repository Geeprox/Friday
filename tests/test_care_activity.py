"""演练四路已有画面的活动入队、离线原片、复核和警报分流。"""

import asyncio
import json
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from homeplane.archive_worker import signature
from homeplane.care_archive import CareOriginalArchive
from homeplane.care_coverage import CareCoverage
from homeplane.care_daily import CareDaily, count_rollovers
from homeplane.care_delivery import CareDelivery, DeliverySettings
from homeplane.care_review_frames import sample_originals
from homeplane.care_reviews import CareReviews, ReviewSettings, activity_findings
from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.care_activity import CareActivity
from homeplane.embodied.safety import SafetyRuntime, SafetyStore
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.intelligence.budget import EnhancementUnavailable
from homeplane.media_tools import ffmpeg_executable


CLIP = Path(__file__).resolve().parents[1] / "fixtures/homeplane/archive-simulated.mp4"

def two_views():
    import cv2
    import numpy as np

    width, height = 640, 480
    image = np.full((height, width), 185, np.uint8)
    rng = np.random.default_rng(613)
    for x, y, size, tone in rng.integers([95, 80, 2, 12], [480, 390, 13, 244], (420, 4)):
        cv2.circle(image, (int(x), int(y)), int(size), int(tone), int(1 + size % 3))
    first_box = np.float32([[140, 105], [450, 105], [450, 365], [140, 365]])
    second_box = np.float32([[133, 58], [536, 76], [552, 411], [153, 398]])
    shift = cv2.getPerspectiveTransform(first_box, second_box)
    second_image = cv2.warpPerspective(image, shift, (width, height), borderValue=185)
    point = np.float32([[[250, 201]]])
    other = cv2.perspectiveTransform(point, shift)[0, 0]
    scale = np.array([width, height])

    def frame(pixels, outline, action):
        low, high = outline.min(axis=0) / scale, outline.max(axis=0) / scale
        return cv2.imencode(".jpg", pixels)[1].tobytes(), {
            "box": [*low.tolist(), *high.tolist()], "point": (action / scale).tolist(),
        }

    return frame(image, first_box, point[0, 0]), frame(second_image, second_box, other)


def test_only_geometrically_corresponding_action_points_share_an_event():
    from homeplane.care_view_matching import compare_care_views

    (first, first_scope), (second, second_scope) = two_views()
    _, matched = compare_care_views(first, first_scope, [
        ("same", second_scope, second),
        ("different_action", dict(second_scope, point=[.79, .75]), second),
        ("different_region", dict(second_scope, box=[.01, .64, .21, .98]), second),
        ("unreadable", second_scope, b"unreadable"),
    ])
    assert matched == ["same"]


def test_incident_link_rechecks_spatial_and_temporal_scope_at_commit(tmp_path):
    store = SafetyStore(tmp_path / "safety.sqlite")
    now = time.time()
    region = dict(room="餐区", area="feeding_prep", start=now - 3, end=now - 1,
                  box=[.1, .1, .9, .9], point=[.4, .6])

    def event(camera, scope):
        return dict(kind="visual_review", visual_kind="unidentified_item_added", simulated=False,
                    captured_at=now - 2, basis="care_model_activity", camera=camera, care_scope=scope)

    primary, separate, alternate, ambiguous, after = [str(i) * 32 for i in range(1, 6)]
    source = event("cam_0000000001", region)
    store.create(source, event_id=primary)
    wrong_room = event("cam_0000000002", dict(region, room="客厅"))
    result = store.create(wrong_room, event_id=separate, matched_care_views=(primary,))
    assert "care_group" not in result
    third = event("cam_0000000003", region)
    result = store.create(third, event_id=alternate, matched_care_views=(primary,))
    assert result["care_group"]["id"] == primary
    assert store.create(dict(source, care_scope=dict(region, room="新房间")), event_id=primary)["care_scope"] == region
    wait = event("cam_0000000004", dict(region, start=now + 4, end=now + 6))
    assert "care_group" not in store.create(wait, event_id=ambiguous, matched_care_views=(primary,))
    store.update(primary, review="false_alarm")
    assert "care_group" not in store.create(event("cam_0000000005", region), event_id=after,
                                            matched_care_views=(primary,))
    assert {item["id"] for _, item in store.care_alerts(0, 0)} == {separate, ambiguous, after}


@pytest.mark.asyncio
async def test_shared_incident_notifies_once_and_preserves_each_independent_source(tmp_path):
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        pytest.skip("隔离回放需要 ffmpeg")
    pictures = two_views()
    lenses = [(f"cam_{i:010d}", str(i) * 64, str(i) * 32) for i in (1, 2)]
    clock = [100.]
    base = time.time()
    wall = lambda: base + clock[0] - 100
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=wall)
    archive._current_rolling = no_rolling
    coverage = CareCoverage(tmp_path)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    workers = [CareActivity(tmp_path, clock=wall, steady=lambda: clock[0]) for _ in lenses]
    for worker in workers:
        worker.enabled = worker.scene_enabled = True
        worker.reload_at = float("inf")

    async def model(_client, *, model, kind, frames, request_id):
        if kind == "scene":
            image = frames[-1][1]
            scope = next(scope for jpeg, scope in pictures if jpeg == image)
            return dict(regions=[dict(kind="feeding_prep", visibility="visible", box=scope["box"])])
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind="unidentified_item_added", frames=[2, 3], note="回放中可见的操作")])

    settings = ReviewSettings(enabled=True, openai_zdr=True)
    review = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=wall, openai=model,
                         camera_room=lambda camera, context: "冲奶区")
    daily = CareDaily(coverage, archive, clock=wall)
    daily.reviews = review
    nas = tmp_path / "permanent"
    nas.mkdir()

    async def offer(stamp, *, motion=False, lanes=(0, 1)):
        clock[0] = float(stamp)
        for i in lanes:
            camera, context, session = lenses[i]
            worker = workers[i]
            jpeg, scope = pictures[i]
            x, y = scope["point"]
            people = [dict(id=12 + i, box=dict(x=x - .06, y=y - .1, w=.12, h=.2))] if motion else []
            worker.offer(camera, session, context, camera + "-view", "镜头 " + str(i + 1), clock[0],
                         usable=True, people=people, jpeg=jpeg)
            tasks = [worker.feedback_task, *worker.probes.values(), *worker.writes.values()]
            await asyncio.gather(*(task for task in tasks if task))

    try:
        await archive.configure(str(nas))
        media = [sealed_segment(archive, camera, context, session, base) for camera, context, session in lenses]
        revised = media[1].with_name("second-input.mp4")
        process = await asyncio.create_subprocess_exec(
            ffmpeg, "-loglevel", "error", "-nostdin", "-i", str(media[1]), "-c", "copy",
            "-metadata", "comment=second camera input", str(revised))
        assert await process.wait() == 0
        revised.replace(media[1])
        sidecar = media[1].with_suffix(".json")
        meta = json.loads(sidecar.read_text())
        info = media[1].stat()
        sidecar.write_text(json.dumps(dict(meta, size=info.st_size, signature=signature(info))))
        expected = [path.read_bytes() for path in media]
        assert expected[0] != expected[1]

        await offer(100)
        await offer(101)
        assert await review.process_scene(settings)
        assert await review.process_scene(settings)
        await offer(102)
        for stamp in range(103, 107):
            await offer(stamp, motion=True)

        await review.collect(settings)
        candidates = {row["camera"]: row["id"] for row in archive.db.execute(
            "SELECT id,json_extract(event,'$.camera') AS camera FROM care_events")}
        assert len(candidates) == 2
        await archive.collect()
        assert await review.process(settings)
        await review.collect(settings)
        (_, first_alert), = store.care_alerts(0, 0)
        primary = first_alert["id"]
        assert await review.process(settings)
        await review.collect(settings)
        assert [(item["id"], item["kind"]) for _, item in store.care_alerts(0, 0)] == [
            (primary, "unidentified_item_added")]
        await offer(107, motion=True)
        assert workers[0].confirmed_focus(lenses[0][0], lenses[0][0] + "-view") is None
        assert workers[1].confirmed_focus(lenses[1][0], lenses[1][0] + "-view")[0] == primary
        workers[1].retire(lenses[1][0])
        await offer(109, motion=True, lanes=(0,))
        assert workers[0].confirmed_focus(lenses[0][0], lenses[0][0] + "-view")[0] == primary
        await archive.collect()
        await archive.publish()
        saved = {entry["event_id"]: entry for entry in archive.entries()}
        assert set(saved) == set(candidates.values())
        for lens, data in zip(lenses, expected, strict=True):
            entry = saved[candidates[lens[0]]]
            segment, = entry["segments"]
            assert segment["saved_to_nas"]
            assert archive.local_media(entry["event_id"], segment["ref"]).read_bytes() == data
        assert sorted(path.read_bytes() for path in nas.rglob("*.mp4")) == sorted(expected)

        report = await daily.report(None, ZoneInfo("UTC"))
        assert report["counts"] == {"unidentified_item_added": 1}
        event, = report["events"]
        alternate, = event["views"]
        assert event["id"] == primary
        assert {event["camera_name"], alternate["camera_name"]} == {"镜头 1", "镜头 2"}
        assert event["original"]["event_id"] == event["id"]
        assert alternate["original"]["event_id"] == alternate["id"]
        store.update(primary, review="false_alarm")
        assert store.care_alerts(0, 0) == []
        assert (await daily.report(None, ZoneInfo("UTC")))["counts"] == {}
        assert len(archive.entries()) == 2
    finally:
        await asyncio.gather(*(worker.close() for worker in workers))
        await review.close()
        await coverage.close()
        await archive.close()
        await io.close()



def sealed_segment(archive, camera, context, session, anchor):
    root = archive.live_root / camera
    root.mkdir(parents=True, exist_ok=True)
    name = f"{session}_0000000001_12345678"
    media = root / (name + ".mp4")
    shutil.copyfile(CLIP, media)
    (root / (name + ".json")).write_text(json.dumps(dict(
        name=media.name, session=session, camera=camera, context=context,
        start_ms=round((anchor - 20) * 1000), end_ms=round((anchor + 40) * 1000),
        video="h264", audio=None, size=media.stat().st_size, signature=signature(media.stat()),
    )))
    return media


@pytest.mark.asyncio
async def test_motion_review_holds_source_until_models_and_nas_recover(tmp_path):
    if not ffmpeg_executable():
        pytest.skip("隔离回放需要 ffmpeg")
    begin = time.time()
    now = [begin]
    mono = [100.]
    (tmp_path / "care-review.json").write_text('{"enabled": true}')
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=lambda: now[0])
    archive._current_rolling = no_rolling
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    activity = CareActivity(tmp_path, clock=lambda: now[0], steady=lambda: mono[0])
    lookups = []
    quota = [True]

    async def model(_client, *, model, kind, frames, request_id):
        assert kind == "activity"
        lookups.append((request_id, len(frames)))
        if quota[0]:
            raise EnhancementUnavailable("api_quota_exhausted")
        label = "unidentified_item_added" if request_id.split("/")[1] == urgent_id else "feeding"
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind=label, frames=[1, 2], note="隔离场景中的可见操作"),
        ])

    review = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=lambda: now[0], openai=model)
    daily = CareDaily(coverage, archive, clock=lambda: now[0])
    daily.reviews = review
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    target = tmp_path / "permanent"
    offline = tmp_path / "unmounted"
    target.mkdir()
    try:
        await archive.configure(str(target))
        target.rename(offline)
        await activity.refresh()
        activity.reload_at = float("inf")
        cameras = [(f"cam_{i:010d}", str(i) * 64, str(i) * 32) for i in range(1, 5)]
        media = [sealed_segment(archive, camera, context, session, begin) for camera, context, session in cameras[:2]]
        picture = (await sample_originals([(begin - 20, begin + 40, media[0])], begin, [0]))[0][1]
        for index in range(8):
            now[0], mono[0] = begin + index, 100 + index
            for lane, (camera, context, session) in enumerate(cameras):
                # 三号画面没有人物。四号转向时结束了当时的候选。
                people = [dict(id=1, box=dict(x=.12, y=.18, w=.16, h=.35))] if lane != 2 else []
                activity.offer(camera, session, context, "scene", "镜头 " + str(lane + 1), mono[0],
                               usable=lane != 3 or index != 4, people=people, jpeg=picture)
        await activity.close()
        entries = sorted(activity.inbox.pending(), key=lambda item: item["camera"])
        assert [item["camera"] for item in entries] == [camera[0] for camera in cameras[:2]]
        urgent_id, routine_id = (entry["id"] for entry in entries)
        await review.collect(settings)
        await archive.collect()
        assert archive.entries() == []
        assert archive.review_sources(urgent_id) and archive.review_sources(routine_id)
        await archive.publish()
        assert not list(offline.rglob("*.mp4"))
        assert not target.exists()

        assert await review.process(settings)
        assert await review.process(settings)
        await review.close()
        now[0] += 160
        archive.next_prune = 0
        # 回放的原始文件可能被滚动覆盖，保留的候选仍可复核。
        for item in media:
            item.unlink()
        await archive.collect()
        assert all(archive.review_sources(item) for item in (urgent_id, routine_id))
        quota[0] = False
        review = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=lambda: now[0], openai=model)
        daily.reviews = review
        assert await review.process(settings)
        assert await review.process(settings)
        await review.collect(settings)
        await review.collect(settings)
        await archive.collect()
        assert [row["event_id"] for row in archive.entries()] == [urgent_id]
        assert not archive.review_sources(routine_id)
        assert len(lookups) == 4
        alerts = store.care_alerts(0, 0)
        assert [(row["id"], row["kind"]) for _, row in alerts] == [(urgent_id, "unidentified_item_added")]
        day = datetime.fromtimestamp(begin, UTC).date()
        report = await daily.report(day, ZoneInfo("UTC"))
        assert report["counts"] == {"unidentified_item_added": 1, "feeding": 1}
        routine = next(row for row in report["events"] if row["id"] == routine_id)
        assert routine["model_review"]["state"] == "reviewed"
        assert "original" not in routine

        offline.rename(target)
        await archive.publish()
        saved, = target.rglob("*.mp4")
        assert saved.read_bytes() == CLIP.read_bytes()
        assert archive.entries()[0]["segments"][0]["saved_to_nas"]
    finally:
        await review.close()
        await archive.close()
        await io.close()
        await coverage.close()


@pytest.mark.asyncio
async def test_archive_restart_preserves_unclaimed_candidate_before_dense_review(tmp_path):
    if not ffmpeg_executable():
        pytest.skip("隔离回放需要 ffmpeg")
    captured = round(time.time(), 3)
    now = [captured + 3]

    def clock():
        return now[0]

    identifier = "4" * 32
    camera, context, session = "cam_0000000001", "1" * 64, "2" * 32
    source = dict(id=identifier, camera=camera, camera_name="回放镜头", camera_source_context=context,
                  capture_session=session, captured=captured, started=captured - 1, ended=captured + 1,
                  critical=True, capture_interrupted=True)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    coverage = CareCoverage(tmp_path)
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    nas = tmp_path / "permanent"
    offline = tmp_path / "offline"
    nas.mkdir()
    calls = []
    quota_available = False

    async def model(_client, *, frames, **_):
        calls.append(tuple(offset for offset, _ in frames))
        if not quota_available:
            raise EnhancementUnavailable("api_quota_exhausted")
        if len(frames) < 8:
            return dict(visibility="partial", request_more_frames=True, findings=[])
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind="unidentified_item_added", frames=[1, len(frames)], note="回放中的可见操作")])

    def originals():
        service = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=clock)
        service._current_rolling = no_rolling
        service.attach(SimpleNamespace(store=store), io)
        return service

    def reviewer(archive):
        return CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=clock, openai=model,
                           camera_room=lambda *_: None)

    archive = originals()
    reviews = reviewer(archive)
    try:
        await archive.configure(str(nas))
        nas.rename(offline)
        original = sealed_segment(archive, camera, context, session, captured)
        wrong = sealed_segment(archive, camera, context, "3" * 32, captured)
        stills = await sample_originals([(captured - 20, captured + 40, original)], captured, [-1., 0., 1.])
        assert len(stills) == 3
        reviews.activity.save(source, [(captured + dt, jpeg) for dt, jpeg in stills], ready_at=captured + 6)
        assert reviews.activity.pending(now=clock()) == []
        await reviews.close()
        await archive.close()

        now[0] += 180
        archive = originals()
        reviews = reviewer(archive)
        await archive.collect()
        assert original.is_file()
        assert not wrong.exists() and not wrong.with_suffix(".json").exists()
        assert archive.entries() == [] and archive.review_sources(identifier) == []
        assert reviews.activity.pending(now=clock()) == [source]
        assert reviews.for_day(captured - 2, captured + 2) == {}

        await reviews.collect(settings)
        assert reviews.activity.pending(now=clock()) == []
        now[0] += 16
        await archive.collect()
        assert not original.exists() and not original.with_suffix(".json").exists()
        (_, _, frozen), = archive.review_sources(identifier)
        assert frozen.read_bytes() == CLIP.read_bytes()
        assert await reviews.process(settings)
        status = reviews.for_day(captured - 2, captured + 2)[identifier]
        assert status["state"] == "pending" and status["problem"] == "api_quota_exhausted"
        await archive.publish()
        assert not nas.exists() and archive.entries() == [] and store.care_alerts(0, 0) == []

        await reviews.close()
        await archive.close()
        now[0] += 40
        archive = originals()
        reviews = reviewer(archive)
        quota_available = True
        assert await reviews.process(settings)
        now[0] += 16
        assert await reviews.process(settings)
        result = reviews.for_day(captured - 2, captured + 2)[identifier]["result"]
        assert result["source"] == "archived_original" and result["capture_interrupted"]
        assert calls[:2] == [(-1., 0., 1.), (-1., 0., 1.)]
        assert len(calls[2]) == 8 and min(calls[2]) == -1. and max(calls[2]) == 1.
        await reviews.collect(settings)
        await reviews.collect(settings)
        offline.rename(nas)
        await archive.publish()
        saved, = nas.rglob("*.mp4")
        assert saved.read_bytes() == CLIP.read_bytes()
        assert [event["id"] for _, event in store.care_alerts(0, 0)] == [identifier]
        daily = CareDaily(coverage, archive, clock=clock)
        daily.reviews = reviews
        report = await daily.report(datetime.fromtimestamp(captured, UTC).date(), ZoneInfo("UTC"))
        event, = report["events"]
        assert event["id"] == identifier and event["captured"] == captured
        assert report["pending_priority_reviews"] == 0
    finally:
        await reviews.close()
        await archive.close()
        await io.close()
        await coverage.close()


@pytest.mark.asyncio
async def test_inconclusive_fallback_keeps_original_and_cloud_backfills_the_original_date(tmp_path):
    if not ffmpeg_executable():
        pytest.skip("隔离回放需要 ffmpeg")
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    captured = midnight - 30
    now = [captured + 5.]
    clock = lambda: now[0]
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=clock)
    archive._current_rolling = no_rolling
    io = SafetyIO()
    store = SafetyStore(tmp_path / "safety.sqlite")
    archive.attach(SimpleNamespace(store=store), io)
    coverage = CareCoverage(tmp_path)
    daily = CareDaily(coverage, archive, clock=clock)
    unavailable = [True]
    cloud_attempts, local_attempts, messages = [], [], []

    async def timezone():
        return ZoneInfo("UTC")

    def slack(request):
        assert str(request.url) == "https://slack.com/api/chat.postMessage"
        message = json.loads(request.content)
        messages.append(message)
        return httpx.Response(200, json=dict(ok=True, channel=message["channel"],
                                              ts=f"1796680000.{len(messages):06d}"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(slack))
    delivery = CareDelivery(tmp_path, daily, timezone, clock=clock, client=client, credentials=lambda: "fixture")
    notification = DeliverySettings(enabled=True, slack_channel="C123SAMPLE", report_at="00:00:00",
                                    open_url="https://friday.example.test/")

    async def api(_client, **request):
        cloud_attempts.append(request["request_id"])
        if unavailable[0]:
            raise EnhancementUnavailable("api_quota_exhausted")
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind="unidentified_item_added", frames=[1, 2], note="隔离回放确认的可见动作")])

    async def local(**request):
        local_attempts.append(request["kind"])
        return dict(visibility="partial", request_more_frames=False, findings=[
            dict(kind="unidentified_item_added", frames=[1], note="本机只有一张可用画面")])

    def worker():
        return CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=clock, openai=api, codex=local)

    reviews = worker()
    daily.reviews = reviews
    settings = ReviewSettings(enabled=True, openai_zdr=True, codex_provider="ollama", codex_model="fixture")
    identifier = "2" * 32
    camera, context, session = "cam_0000000001", "1" * 64, "2" * 32
    nas = tmp_path / "permanent"
    offline = tmp_path / "offline"
    nas.mkdir()
    try:
        await archive.configure(str(nas))
        nas.rename(offline)
        original = sealed_segment(archive, camera, context, session, captured)
        jpeg = (await sample_originals([(captured - 20, captured + 40, original)], captured, [0]))[0][1]
        source = dict(id=identifier, camera=camera, camera_name="回放镜头", camera_source_context=context,
                      capture_session=session, captured=captured, started=captured - 1., ended=captured + 1.,
                      critical=True)
        reviews.activity.save(source, [(captured + dt, jpeg) for dt in (-1., 0., 1.)])
        await reviews.collect(settings)
        await archive.collect()
        assert await reviews.process_live(settings)
        await reviews.collect(settings)
        day = datetime.fromtimestamp(captured, UTC).date()
        pending = await daily.report(day, ZoneInfo("UTC"))
        assert pending["pending_priority_reviews"] == 1
        assert pending["events"] == [] and store.care_alerts(0, 0) == []
        assert archive.review_sources(identifier) and not archive.entries()
        assert reviews.for_day(captured - 1, captured + 1)[identifier]["problem"] == "review_cloud_pending"
        await delivery.collect_alerts(notification)
        await delivery.collect_reports(notification)
        assert not await delivery.deliver(notification)

        await reviews.close()
        now[0] += 150
        original.unlink()
        reviews = worker()
        daily.reviews = reviews
        assert await reviews.process(settings)
        assert local_attempts == ["activity"]
        assert (await daily.report(day, ZoneInfo("UTC")))["pending_priority_reviews"] == 1
        assert archive.review_sources(identifier)
        await delivery.collect_reports(notification)
        assert await delivery.deliver(notification)
        assert "重点观察 1 条待复核。" in messages[0]["text"]
        assert "看护日报" in messages[0]["text"]

        unavailable[0] = False
        now[0] += 150
        assert await reviews.process(settings)
        await reviews.collect(settings)
        await reviews.collect(settings)
        await archive.collect()
        offline.rename(nas)
        await archive.publish()
        alerts = store.care_alerts(0, 0)
        assert [alert["id"] for _, alert in alerts] == [identifier]
        assert len(cloud_attempts) == 3 and local_attempts == ["activity"]
        await delivery.collect_alerts(notification)
        await delivery.collect_alerts(notification)
        assert await delivery.deliver(notification)
        assert not await delivery.deliver(notification)
        assert len(messages) == 2 and "看护提醒" in messages[1]["text"]
        assert f"day={day.isoformat()}" in messages[1]["text"] and f"event={identifier}" in messages[1]["text"]
        past = await daily.report(day, ZoneInfo("UTC"))
        assert past["pending_priority_reviews"] == 0
        row, = past["events"]
        assert row["captured"] == captured and row["model_review"]["result"]["provider"] == "openai"
        assert past["counts"] == {"unidentified_item_added": 1}
        saved, = nas.rglob("*.mp4")
        assert saved.read_bytes() == CLIP.read_bytes()
    finally:
        await delivery.close()
        await client.aclose()
        await reviews.close()
        await archive.close()
        await io.close()
        await coverage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("view_changed", [False, True])
async def test_confirmed_model_activity_only_holds_the_lens_with_the_same_view(tmp_path, view_changed):
    base = time.time()
    lens, other = "cam_" + "1" * 10, "cam_" + "2" * 10
    tick = [100.]
    wall = lambda: base + tick[0] - 100.
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=wall)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    activity = CareActivity(tmp_path, clock=wall, steady=lambda: tick[0])
    safety = SafetyRuntime(store, activity=activity)
    setting = ReviewSettings(enabled=True, openai_zdr=True)
    activity.enabled = True
    activity.reload_at = float("inf")

    async def model(*args, **kwargs):
        return dict(visibility="sufficient", request_more_frames=True, findings=[
            dict(kind="unidentified_item_added", frames=[2, 3], note="看见有物品进入待喂容器。"),
        ])

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=wall, openai=model)

    def observe(camera):
        activity.offer(camera, "2" * 32, "e" * 64, camera + "-view", camera, tick[0], usable=True,
                       people=[dict(id=1, box=dict(x=.1, y=.2, w=.3, h=.4))] if camera == lens else [],
                       jpeg=b"\xff\xd8generated\xff\xd9")

    def frame(camera, when):
        return dict(status="live", session_id=camera + "-view", tracking_current=True, scene_visible=True,
                    _local_received=when, people=[], room={"registration": {"status": "locked"}},
                    _patrol_view=(camera, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), when))

    try:
        for stamp in range(100, 108):
            tick[0] = float(stamp)
            for camera in (lens, other):
                observe(camera)
            await asyncio.gather(*(task for task in [activity.feedback_task, *activity.writes.values()] if task))
        await reviews.collect(setting)
        assert await reviews.process(setting)
        if view_changed:
            safety.clear_view(lens)
        await reviews.collect(setting)
        alerts = store.care_alerts(0, 0)
        assert len(alerts) == 1 and alerts[0][1]["kind"] == "unidentified_item_added"
        identifier = alerts[0][1]["id"]
        assert reviews.for_day(base - 1, wall())[identifier]["state"] == "reviewed"
        tick[0] += .5
        for camera in (lens, other):
            observe(camera)
        await activity.feedback_task
        quiet_director = CameraDirector()
        quiet_director.apply_mode("cruise", "quiet")
        assert safety.event_focus(other, other + "-view") is None
        director = CameraDirector()
        director.apply_mode("cruise", "baseline")
        for t in (tick[0] - 16.5, tick[0] - 16):
            director.choose(frame(lens, t), t)
            quiet_director.choose(frame(other, t), t)
        current = frame(lens, tick[0])
        assert director.choose(current, tick[0]) == "right"
        focus = safety.event_focus(lens, lens + "-view")
        if view_changed:
            assert focus is None
            assert director.decision_current(current, tick[0], "right", event_focus=focus)
        else:
            assert focus.public() == {"event_id": identifier, "kind": "unidentified_item_added"}
            assert not director.decision_current(current, tick[0], "right", event_focus=focus)
            assert director.choose(current, tick[0], event_focus=focus) is None
            assert director.public()["phase"] == "event_held"
            tick[0] = focus.until
            for camera in (lens, other):
                observe(camera)
            assert safety.event_focus(lens, lens + "-view") is None
        assert quiet_director.choose(frame(other, tick[0]), tick[0]) == "right"
    finally:
        await reviews.close()
        await safety.close()
        await archive.close()
        await io.close()


async def no_rolling():
    return None, []


def test_activity_requires_temporal_evidence_for_urgent_case():
    finding = dict(kind="unidentified_item_added", frames=[1, 2], note="候选")
    review = dict(visibility="sufficient", offsets=[0, .05], findings=[finding])
    assert activity_findings(review) == []
    assert activity_findings(dict(review, visibility="partial", offsets=[0, 1])) == []
    assert activity_findings(dict(review, offsets=[0, 1])) == [finding]


@pytest.mark.asyncio
async def test_routine_evidence_groups_one_observed_action_and_keeps_later_actions(tmp_path):
    zone = ZoneInfo("UTC")
    midnight = datetime(2026, 8, 15, tzinfo=zone).timestamp()
    now = midnight + 60
    session, view = "a" * 32, "b" * 32
    samples = [
        ("1" * 32, -1, session, view, [("feeding", [1, 3])]),
        ("2" * 32, 2, session, view, [("feeding", [1, 3])]),
        ("3" * 32, 7, session, view, [("feeding", [1, 2]), ("diaper_change", [2, 3])]),
        ("4" * 32, 3, "c" * 32, view, [("feeding", [1, 3])]),
        ("5" * 32, 4, session, "d" * 32, [("feeding", [1, 3])]),
    ]
    answers = {identifier: evidence for identifier, _, _, _, evidence in samples}
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)

    async def model(_client, *, kind, frames, request_id, **_):
        assert kind == "activity" and tuple(offset for offset, _ in frames) == (-2, 0, 2)
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind=action, frames=selected, note="合成回放中的照护观察")
            for action, selected in answers[request_id.split("/")[1]]
        ])

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), openai=model, clock=lambda: now)
    daily = CareDaily(coverage, archive, clock=lambda: now)
    daily.reviews = reviews
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    yesterday = datetime.fromtimestamp(midnight - 1, zone).date()
    today = datetime.fromtimestamp(midnight, zone).date()
    try:
        for identifier, offset, capture, view_token, _ in samples:
            captured = midnight + offset
            reviews.record(dict(id=identifier, captured=captured, kind="activity", urgent=False),
                           [(-2, b"start"), (0, b"middle"), (2, b"end")],
                           activity=dict(id=identifier, kind="visual_review", basis="care_model_activity",
                                         camera="cam_1111111111", camera_name="合成照护镜头", captured_at=captured,
                                         camera_source_context="a" * 64, capture_session=capture,
                                         view_token=view_token, simulated=False))
            assert await reviews.process(settings)
        await reviews.collect(settings)
        assert not store.care_alerts(0, 0)
        previous = await daily.report(yesterday, zone)
        current = await daily.report(today, zone)
        assert previous["counts"] == {"feeding": 1}
        assert current["counts"] == {"feeding": 3, "diaper_change": 1}
        continuation = next(row for row in current["events"] if row["id"] == "2" * 32)
        assert continuation["same_routine_as"] == "1" * 32
        assert (continuation["routine"]["start"], continuation["routine"]["end"]) == (midnight, midnight + 4)
        assert {row["id"] for row in current["events"] if row.get("same_routine_as")} == {"2" * 32}
        diaper, = (row for row in current["events"] if row["kind"] == "diaper_change")
        assert (diaper["routine"]["start"], diaper["routine"]["end"]) == (midnight + 7, midnight + 9)
        assert diaper["model_review"]["state"] == "reviewed"

        store.update("1" * 32, review="false_alarm")
        assert (await daily.report(yesterday, zone))["counts"] == {}
        corrected = await daily.report(today, zone)
        assert corrected["counts"] == {"feeding": 4, "diaper_change": 1}
        assert not any(row.get("same_routine_as") for row in corrected["events"])
    finally:
        await reviews.close()
        await archive.close()
        await io.close()
        await coverage.close()


@pytest.mark.parametrize("boundary", ["continuous", "track_changed", "action_ended"])
@pytest.mark.asyncio
async def test_routine_evidence_links_only_adjacent_continuous_camera_samples(tmp_path, boundary):
    zone = ZoneInfo("UTC")
    base = datetime(2026, 8, 15, 12, tzinfo=zone).timestamp()
    tick = [0.]
    camera = "cam_1111111111"
    activity = CareActivity(tmp_path, clock=lambda: base + tick[0], steady=lambda: tick[0])
    activity.reload_at = float("inf")
    activity.enabled = True
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    queued = []

    async def model(_client, *, kind, frames, request_id, **_):
        assert kind == "activity" and len(frames) == 3
        first = request_id.split("/")[1] == queued[0]["id"]
        supported = [1, 2] if first and boundary == "action_ended" else [1, 2, 3]
        return dict(visibility="sufficient", request_more_frames=False,
                    findings=[dict(kind="feeding", frames=supported, note="持续观察到喂养")])

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), openai=model, clock=lambda: base + 50)
    daily = CareDaily(coverage, archive, clock=lambda: base + 50)
    daily.reviews = reviews
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    try:
        for stamp in range(42):
            tick[0] = float(stamp)
            person = 2 if stamp >= 15 and boundary == "track_changed" else 1
            people = [dict(id=person, box=dict(x=.15 + (stamp % 2) * .09, y=.3, w=.2, h=.3))]
            activity.offer(camera, "a" * 32, "b" * 64, "stable-view", "合成照护镜头", tick[0],
                           usable=True, people=people, jpeg=b"\xff\xd8marked-sample\xff\xd9")
            await asyncio.gather(*(task for task in (
                activity.feedback_task, *activity.writes.values()) if task is not None))
        queued.extend(activity.inbox.pending(now=base + 50))
        first, following = queued
        assert following["started"] - first["ended"] == 20.
        assert following.get("previous_candidate_id") == (None if boundary == "track_changed" else first["id"])
        await reviews.collect(settings)
        for source in queued:
            assert await reviews.process(settings)
        await reviews.collect(settings)
        report = await daily.report(datetime.fromtimestamp(base, zone).date(), zone)
        earlier, later = sorted(report["events"], key=lambda event: event["captured"])
        if boundary == "continuous":
            assert report["counts"] == {"feeding": 1}
            assert later["same_routine_as"] == earlier["id"]
            assert later["routine_gap_seconds"] == 20.
        else:
            assert report["counts"] == {"feeding": 2}
            assert "same_routine_as" not in later
    finally:
        await activity.close()
        await reviews.close()
        await archive.close()
        await io.close()
        await coverage.close()


def test_same_rollover_is_counted_once_across_the_date_boundary():
    across_midnight = [
        dict(id="one", camera="first", captured=999.9, rollover=dict(start=998, end=999.9)),
        dict(id="two", camera="second", captured=1000.2, rollover=dict(start=998.4, end=1000.2)),
        dict(id="three", camera="second", captured=1004, rollover=dict(start=1002, end=1004)),
    ]
    assert count_rollovers(across_midnight, 800, 1000) == 1
    assert count_rollovers(across_midnight, 1000, 1200) == 1
    assert across_midnight[1]["same_rollover_as"] == "one"


@pytest.mark.asyncio
async def test_rollover_keeps_separate_transitions_and_counts_overlap_once(tmp_path):
    begin = time.time()
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    coverage = CareCoverage(tmp_path)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    now = begin + 11
    case = [
        ("a" * 32, "cam_1111111111", 0., [(1, 2), (2, 3), (1, 3)]),
        ("b" * 32, "cam_2222222222", .25, [(1, 2)]),
        ("c" * 32, "cam_3333333333", .4, [(2,)]),
    ]
    annotations = {item[0]: item[3] for item in case}

    async def model(_client, *, model, kind, frames, request_id):
        assert kind == "activity"
        identifier = request_id.split("/")[1]
        assert len(frames) == 3
        return dict(visibility="sufficient", request_more_frames=False,
                    findings=[dict(kind="rollover", frames=list(frames), note="同一宝宝躯干从仰卧转为俯卧。")
                              for frames in annotations[identifier]])

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), openai=model, clock=lambda: now)
    daily = CareDaily(coverage, archive, clock=lambda: now)
    daily.reviews = reviews
    try:
        for identifier, camera, latency, _ in case:
            anchor = begin + latency + 2
            reviews.record(dict(id=identifier, captured=anchor, kind="activity", urgent=False),
                           [(-2, b"START"), (0, b"POSTURE"), (2, b"END")],
                           activity=dict(id=identifier, kind="visual_review", basis="care_model_activity",
                                         camera=camera, camera_name=camera, captured_at=anchor, simulated=False))
            assert await reviews.process(settings)
        await reviews.collect(settings)
        await reviews.collect(settings)
        assert not store.care_alerts(0, 0)
        day = datetime.fromtimestamp(now, UTC).date()
        report = await daily.report(day, ZoneInfo("UTC"))
        assert report["counts"] == {"rollover": 2}
        assert len(report["events"]) == 3
        first = next(row for row in report["events"] if row["id"] == "a" * 32)
        alternate = next(row for row in report["events"] if row["id"] == "b" * 32)
        assert alternate["same_rollover_as"] == first["id"]
        assert {row["model_review"]["state"] for row in report["events"]} == {"reviewed"}
        assert all(row["rollover"]["end"] - row["rollover"]["start"] == 2 for row in report["events"])
        store.update(first["id"], review="false_alarm")
        report = await daily.report(day, ZoneInfo("UTC"))
        assert report["counts"] == {"rollover": 2}
        assert all(not row.get("same_rollover_as") for row in report["events"])
    finally:
        await reviews.close()
        await archive.close()
        await io.close()
        await coverage.close()
