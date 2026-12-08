"""验证关键区域来自当前摄像头画面，短窗优先复核与覆盖分开记录。"""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from homeplane.care_archive import CareOriginalArchive
from homeplane.care_coverage import CareCoverage
from homeplane.care_review_provider import checked_regions
from homeplane.care_reviews import CareReviews, ReviewSettings
from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.care_activity import CareActivity
from homeplane.embodied.safety import SafetyRuntime, SafetyStore
from homeplane.embodied.safety_storage import SafetyIO
from homeplane.intelligence.budget import EnhancementUnavailable

LENSES = tuple("cam_" + str(n) * 10 for n in range(1, 5))
PREP = dict(kind="feeding_prep", visibility="visible", box=[.1, .2, .45, .7])
BED = dict(kind="sleep", visibility="visible", box=[0., .1, .65, .8])


def image(label):
    return b"\xff\xd8" + label.encode() + b"\xff\xd9"


def test_scene_responses_only_accept_known_regions_and_in_frame_bounds():
    assert checked_regions(json.dumps({"regions": [PREP, BED]}))["regions"] == [PREP, BED]
    for invalid in (
        [PREP, PREP],
        [dict(PREP, box=[0., 0., 1.01, 1.])],
        [dict(PREP, box=[0., 0., 1.])],
        [dict(PREP, kind="bathroom")],
    ):
        with pytest.raises(EnhancementUnavailable, match="review_response_invalid"):
            checked_regions(json.dumps({"regions": invalid}))


@pytest.mark.asyncio
async def test_stable_scenes_find_regions_without_people_and_prioritize_only_relevant_motion(tmp_path):
    initial = time.time()
    mono = [100.]
    wall = lambda: initial + (mono[0] - 100.)
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=wall)
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    activity = CareActivity(tmp_path, clock=wall, steady=lambda: mono[0])
    activity.enabled = activity.scene_enabled = True
    activity.reload_at = float("inf")
    safety = SafetyRuntime(store, activity=activity)
    scans = []
    settings = ReviewSettings(enabled=True, openai_zdr=True)

    async def model(_client, *, kind, frames, **kwargs):
        if kind == "scene":
            label = frames[0][1][2:-2].decode()
            assert frames[0][0] == -1. and frames[1] == (0., image(label))
            scans.append(label)
            regions = {
                LENSES[0]: [PREP], LENSES[1]: [BED], LENSES[2]: [dict(BED, visibility="partial")], LENSES[3]: [],
            }[label]
            return dict(regions=regions)
        assert kind == "activity"
        return dict(visibility="sufficient", request_more_frames=False, findings=[])

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=wall, openai=model)

    async def capture(at, *, motion=False):
        mono[0] = float(at)
        for lens in LENSES:
            people = [dict(id=1, box=dict(x=.2, y=.35, w=.14, h=.2))] if motion and lens in (LENSES[0], LENSES[3]) else []
            activity.offer(lens, "a" * 32, "e" * 64, "current", lens, mono[0],
                           usable=True, people=people, jpeg=image(lens))
        tasks = [activity.feedback_task, *activity.probes.values(), *activity.writes.values()]
        await asyncio.gather(*(task for task in tasks if task))

    try:
        await capture(100)
        await capture(101)
        for _ in LENSES:
            await reviews.process_scene(settings)
        await capture(102)
        assert scans == list(LENSES)
        assert [activity.regions(lens) for lens in LENSES] == [
            {"feeding_prep": "visible"}, {"sleep": "visible"}, {"sleep": "partial"}, {},
        ]

        await capture(103, motion=True)
        assert safety.review_pending(LENSES[0], "current")
        assert not safety.review_pending(LENSES[3], "current")
        for at in range(104, 107):
            await capture(at, motion=True)
        entries = activity.inbox.pending()
        assert len(entries) == 1 and entries[0]["camera"] == LENSES[0] and entries[0]["critical"]
        await reviews.collect(settings)
        assert await reviews.process(settings)
        await reviews.collect(settings)
        await capture(107, motion=True)
        assert not safety.review_pending(LENSES[0], "current")
        assert not store.care_alerts(0, 0)
        for at in range(108, 111):
            await capture(at, motion=True)
        assert [(item["camera"], item["critical"]) for item in activity.inbox.pending()] == [(LENSES[3], False)]

        safety.clear_view(LENSES[1])
        assert activity.regions(LENSES[1]) == {}
        await capture(111, motion=True)
        assert activity.regions(LENSES[1]) == {}
        mono[0] = 400.
        assert not activity.regions(LENSES[0])
    finally:
        await reviews.close()
        await safety.close()
        await archive.close()
        await io.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["confirmed", "unavailable", "camera_moved", "expired"])
async def test_live_model_keeps_its_current_view_through_a_slow_first_review(tmp_path, outcome):
    initial = time.time()
    mono = [100.]

    def wall():
        return initial + mono[0] - 100.

    camera = LENSES[0]
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=wall)
    store = SafetyStore(tmp_path / "safety.sqlite")
    storage = SafetyIO()
    archive.attach(SimpleNamespace(store=store), storage)
    activity = CareActivity(tmp_path, clock=wall, steady=lambda: mono[0])
    activity.enabled = activity.scene_enabled = True
    activity.reload_at = float("inf")
    safety = SafetyRuntime(store, activity=activity)
    started, answer = asyncio.Event(), asyncio.Event()
    ordinary_ids = {f"{index:032x}" for index in range(1, 13)}

    async def model(_client, *, kind, request_id, **_):
        if kind == "scene":
            return dict(regions=[BED])
        if request_id.split("/")[1] in ordinary_ids:
            return dict(visibility="sufficient", request_more_frames=False, findings=[])
        started.set()
        await answer.wait()
        if outcome == "unavailable":
            raise EnhancementUnavailable("api_unavailable")
        return dict(visibility="sufficient", request_more_frames=False, findings=[
            dict(kind="mouth_nose_covered", frames=[1, 2], note="受控复核结果。")])

    settings = ReviewSettings(enabled=True, openai_zdr=True)
    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=wall, openai=model)
    director = CameraDirector()
    director.apply_mode("cruise", "replay")

    def patrol(view):
        at = mono[0]
        basis = (view, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), at)
        sample = dict(status="live", _local_received=at, people=[], scene_visible=True,
                      session_id=view, _patrol_view=basis)
        return director.choose(sample, at, review_pending=safety.review_pending(camera, view),
                               event_focus=safety.event_focus(camera, view))

    async def offer(at, *, motion=False, view="fixed"):
        mono[0] = float(at)
        people = [dict(id=1, box=dict(x=.2, y=.35, w=.14, h=.2))] if motion else []
        activity.offer(camera, "a" * 32, "e" * 64, view, "样本镜头", mono[0],
                       usable=True, people=people, jpeg=image(camera))
        tasks = [activity.feedback_task, *activity.probes.values(), *activity.writes.values()]
        await asyncio.gather(*(task for task in tasks if task))

    work = None
    try:
        await offer(100)
        await offer(101)
        assert await reviews.process_scene(settings)
        await offer(102)
        for at in range(103, 107):
            await offer(at, motion=True)
        await reviews.collect(settings)
        work = asyncio.create_task(reviews.process_live(settings))
        await asyncio.wait_for(started.wait(), 2)
        for at in range(107, 123):
            await offer(at)
            assert patrol("fixed") is None
        assert director.phase == "review_held"
        assert safety.review_pending(camera, "fixed")
        assert not safety.review_pending(LENSES[1], "fixed")
        if outcome == "confirmed":
            for identifier in sorted(ordinary_ids):
                reviews.record(dict(id=identifier, kind="activity", captured=wall() - 60, urgent=False),
                               [(-1., image(camera)), (0., image(camera))], activity=dict(id=identifier))
                assert await reviews.process(settings)
        changed_view = "turned" if outcome == "camera_moved" else "fixed"
        await offer(123, view=changed_view)
        await offer(124, view=changed_view)
        if outcome == "camera_moved":
            assert not safety.review_pending(camera, changed_view)
        if outcome == "expired":
            for at in range(125, 135):
                await offer(at)
            assert not work.done()
            assert not safety.review_pending(camera, "fixed")
            assert patrol("fixed") == "right"
        answer.set()
        assert await asyncio.wait_for(work, 2)
        await reviews.collect(settings)
        await offer(mono[0] + 1, view=changed_view)
        assert not safety.review_pending(camera, changed_view)
        alert_ids = [event["id"] for _, event in store.care_alerts(0, 0)]
        focus = safety.event_focus(camera, changed_view)
        if outcome == "confirmed":
            assert [focus.event_id] == alert_ids
            assert focus.observed < 109 and focus.until > 125
            assert patrol(changed_view) is None and director.event_focus == focus
            assert reviews.db.execute("SELECT COUNT(*) FROM care_review_jobs WHERE published=0").fetchone()[0] == 1
        else:
            assert focus is None
            assert len(alert_ids) == (0 if outcome == "unavailable" else 1)
    finally:
        if work is not None and not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        await reviews.close()
        await safety.close()
        await archive.close()
        await storage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("registration_locked", [False, True])
async def test_capture_can_keep_the_area_view_independent_of_local_safety_policy(tmp_path, monkeypatch, registration_locked):
    at = [100.]
    wall = lambda: 1800000000.0 + at[0]
    monkeypatch.setattr("homeplane.embodied.safety.time", SimpleNamespace(monotonic=lambda: at[0], time=wall))
    activity = CareActivity(tmp_path, clock=wall, steady=lambda: at[0])
    activity.scene_enabled = True
    activity.reload_at = float("inf")
    safety = SafetyRuntime(SafetyStore(tmp_path / "safety.sqlite"), activity=activity)
    lens, session, context = LENSES[0], "a" * 32, "e" * 64
    try:
        assert not safety._cached_policy().enabled
        for now in (100., 101., 102.):
            at[0] = now
            safety.capture_frame(lens, session, context, now)
            safety.offer(lens, "view", [], now, now, stable=registration_locked, activity_view=True,
                         source_context=context, capture_session=session, jpeg=image("area"))
            tasks = [activity.feedback_task, *activity.probes.values()]
            await asyncio.gather(*(task for task in tasks if task))
        current = activity.inbox.ready_probe(wall())
        assert current["view"] == activity.views[lens].token
        safety.clear_view(lens)
        assert lens not in activity.views
    finally:
        await safety.close()


@pytest.mark.asyncio
async def test_scene_response_cannot_replace_a_newer_view_probe(tmp_path):
    mono = [200.]
    activity = CareActivity(tmp_path, clock=lambda: 1800000000. + mono[0], steady=lambda: mono[0])
    activity.scene_enabled = True
    activity.reload_at = float("inf")
    lens = LENSES[0]

    async def capture(at, marker):
        mono[0] = float(at)
        activity.offer(lens, "a" * 32, "e" * 64, "same-tracking-session", lens, mono[0],
                       usable=True, people=[], jpeg=image(marker))
        await asyncio.gather(*(task for task in (activity.feedback_task, *activity.probes.values()) if task))

    try:
        await capture(200, "old")
        await capture(201, "old")
        pending = activity.inbox.ready_probe(activity.clock())
        assert activity.inbox.ready_probe(activity.clock()) is None
        activity.retire(lens)
        await capture(202, "new")
        await capture(203, "new")
        activity.inbox.resolve_probe(pending, regions=[BED])
        current = activity.inbox.ready_probe(activity.clock())
        assert current["view"] != pending["view"]
        assert current["frames"][-1][1] == image("new")
        await capture(204, "new")
        assert activity.regions(lens) == {}
    finally:
        await activity.close()


@pytest.mark.asyncio
async def test_live_activity_can_publish_while_a_normal_model_call_is_still_waiting(tmp_path):
    initial = time.time()
    clock = [initial]
    archive = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path, clock=lambda: clock[0])
    store = SafetyStore(tmp_path / "safety.sqlite")
    io = SafetyIO()
    archive.attach(SimpleNamespace(store=store), io)
    regular, earlier, live = "a" * 32, "b" * 32, "c" * 32
    normal_started = asyncio.Event()
    normal_response = asyncio.Event()
    called = []

    async def model(_client, *, request_id, **kwargs):
        identifier = request_id.split("/")[1]
        called.append(identifier)
        if identifier == regular:
            normal_started.set()
            await normal_response.wait()
        findings = [dict(kind="mouth_nose_covered", frames=[1, 2], note="隔离测试的高风险证据。")] if identifier == live else []
        return dict(visibility="sufficient", request_more_frames=False, findings=findings)

    reviews = CareReviews(tmp_path, archive, SimpleNamespace(client=None), clock=lambda: clock[0], openai=model)
    settings = ReviewSettings(enabled=True, openai_zdr=True)
    frames = [(-1., image("first")), (0., image("second"))]

    def enqueue(identifier, captured, urgent):
        event = dict(id=identifier, kind="visual_review", captured_at=captured, simulated=False, camera=LENSES[0],
                     camera_source_context="e" * 64, basis="care_model_activity")
        reviews.record(dict(id=identifier, captured=captured, kind="activity", urgent=urgent), frames, activity=event)

    job = None
    try:
        enqueue(regular, initial, False)
        job = asyncio.create_task(reviews.process(settings))
        async with asyncio.timeout(2):
            await normal_started.wait()
        clock[0] += 30
        enqueue(earlier, initial + 1, True)
        enqueue(live, clock[0], True)
        assert await reviews.process_live(settings)
        assert not await reviews.process_live(settings)
        await reviews.collect(settings)
        assert called == [regular, live] and not job.done()
        assert [alert["id"] for _, alert in store.care_alerts(0, 0)] == [live]
        normal_response.set()
        assert await job
        assert await reviews.process(settings)
        assert called[-1] == earlier
    finally:
        if job is not None:
            normal_response.set()
            await asyncio.gather(job, return_exceptions=True)
        await reviews.close()
        await archive.close()
        await io.close()


@pytest.mark.asyncio
async def test_area_timeline_does_not_double_count_coverage_or_credit_a_turning_lens(tmp_path):
    coverage = CareCoverage(tmp_path)
    sources = [dict(id=lens, name=lens, source_context=str(index) * 64) for index, lens in enumerate(LENSES, 1)]

    def point(at, first, second, *, moving=False):
        states = [dict(camera=device["id"], source_context=device["source_context"], state="live",
                       recognition="running", view_state="usable") for device in sources]
        states[0].update(care_regions=first, view_state="adjusting" if moving else "usable")
        states[1].update(care_regions=second)
        coverage.observe(sources, dict(owned=True, camera_sessions=states), at=at, tick=at)

    try:
        point(100, {"sleep": "visible"}, {"sleep": "visible"})
        point(105, {"sleep": "visible"}, {"sleep": "partial"}, moving=True)
        point(110, {}, {})
        point(115, {}, {})
        report = coverage.window(100, 115)
        assert report["four_way_seconds"] == 10
        area = next(row for row in report["areas"] if row["kind"] == "sleep")
        assert [area[key] for key in ("visible_seconds", "limited_seconds", "unverified_seconds")] == [5, 5, 5]
        assert [(part["start"], part["end"], part["reason"]) for part in area["intervals"]] == [
            (100, 105, "usable"), (105, 110, "limited"), (110, 115, "unsampled"),
        ]
        assert all(row["unverified_seconds"] == 15 for row in report["areas"] if row["kind"] != "sleep")
    finally:
        await coverage.close()
