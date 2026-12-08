"""收录实际分析窗口，分别检验哭声次数、时长及覆盖口径。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeplane.care_archive import CareOriginalArchive
from homeplane.care_coverage import CareCoverage
from homeplane.care_cry_timeline import CryRecorder, CryTimeline, CryWindow
from homeplane.care_review_provider import checked_answer
from homeplane.care_reviews import CareReviews, ReviewSettings
from homeplane.care_daily import CareDaily
from homeplane.embodied.camera_audio import SAMPLE_RATE
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_storage import SafetyIO
from test_care_daily import CAMERAS, observed


def window(sample_second, at, positive, *, camera="cam-one", context="source",
           epoch=1, capture="recording-one", brief=False):
    first = int(sample_second * SAMPLE_RATE)
    return CryWindow(camera, context, capture, epoch, first, first + 2 * SAMPLE_RATE, at + 2, positive, brief=brief)


def test_one_episode_per_overlapping_multicamera_cry_and_counts_are_restartable(tmp_path):
    path = tmp_path / "cry.sqlite"
    timeline = CryTimeline(path)
    decisions = [False, True, True, False, True, True, False, False]
    for camera, offset in (("cam-one", 0), ("cam-two", .25)):
        windows = [window(i * 2, 100 + i * 2 + offset, label, camera=camera)
                   for i, label in enumerate(decisions)]
        timeline.write(windows[:4])
        timeline.write(windows)
    timeline = CryTimeline(path)
    report = timeline.report(100, 120)
    assert (report["state"], report["started_count"], report["observed_seconds"],
            report["analyzed_seconds"]) == ("observed", 2, 8.5, 16.25)
    assert [(row["start"], row["end"], row["cameras"]) for row in report["episodes"]] == [
        (102, 106.25, ["cam-one", "cam-two"]), (108, 112.25, ["cam-one", "cam-two"]),
    ]


def test_overlapping_model_windows_are_not_independent_and_a_gap_is_not_a_sound(tmp_path):
    timeline = CryTimeline(tmp_path / "cry.sqlite")
    timeline.write([window(0, 100, True), window(1, 101, True), window(1, 101, True),
                    window(2.1, 102.1, False), window(6, 106, True), window(8.5, 108.5, True)])
    report = timeline.report(100, 112)
    assert report["started_count"] == 1
    assert report["episodes"] == [dict(start=106, end=110.5, began_before_day=False,
                                      continues_after_period=False, observed_seconds=4, cameras=["cam-one"])]
    assert report["analyzed_seconds"] == 8.1


def test_restart_or_loss_cannot_supply_missing_corroboration(tmp_path):
    timeline = CryTimeline(tmp_path / "cry.sqlite")
    timeline.write([window(0, 100, True), window(0, 102, True, epoch=2),
                    window(4, 106, True, epoch=2), window(6, 108, False, epoch=2),
                    window(0, 110, True, capture="recording-two")])
    report = timeline.report(100, 114)
    assert report["state"] == "observed" and report["analyzed_seconds"] == 10
    assert report["started_count"] == 0 and not report["episodes"]


def test_brief_witnesses_are_deduplicated_across_cameras_and_split_at_midnight(tmp_path):
    path = tmp_path / "cry.sqlite"
    timeline = CryTimeline(path)
    # 两路听到同一次哭声，随后有一个不满足单段条件的候选。
    for camera, offset in (("cam-one", 0), ("cam-two", .25)):
        observations = [window(0, 102 + offset, True, camera=camera, brief=True),
                        window(2, 104 + offset, False, camera=camera),
                        window(4, 106 + offset, True, camera=camera)]
        timeline.write(observations)
        timeline.write(observations)
    yesterday = CryTimeline(path).report(100, 103)
    today = CryTimeline(path).report(103, 109)
    assert (yesterday["started_count"], yesterday["observed_seconds"]) == (1, 1)
    assert (today["started_count"], today["observed_seconds"]) == (0, 1.25)
    assert today["episodes"][0]["began_before_day"] is True
    assert today["episodes"][0]["cameras"] == ["cam-one", "cam-two"]


def test_existing_timeline_reads_before_and_after_brief_witness_upgrade(tmp_path):
    path = tmp_path / "cry.sqlite"
    with closing(sqlite3.connect(path)) as opened, opened as db:
        db.executescript("""
            CREATE TABLE cry_runs (
                camera TEXT, context TEXT, capture TEXT, epoch INTEGER,
                first_sample INTEGER, last_sample INTEGER, start_at REAL, end_at REAL,
                positive INTEGER, witness_end INTEGER, witnesses INTEGER,
                PRIMARY KEY(camera,context,capture,epoch,first_sample));
        """)
        db.execute("INSERT INTO cry_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ("cam-one", "source", "recording-one", 1, 0, 64000, 100, 104, 1, 64000, 2))
    timeline = CryTimeline(path)
    assert timeline.report(100, 112)["started_count"] == 1
    timeline.write([window(7, 107, True, brief=True)])
    report = timeline.report(100, 112)
    assert report["started_count"] == 2
    assert report["observed_seconds"] == 6


@pytest.mark.asyncio
async def test_daily_report_counts_across_midnight_and_distinguishes_missing_audio(tmp_path):
    zone = ZoneInfo("Asia/Shanghai")
    midnight = datetime(2026, 12, 8, 0, 0, 0, tzinfo=zone)
    start = midnight.timestamp()
    store = SafetyStore(tmp_path / "safety.sqlite")
    coverage = SimpleNamespace(window=lambda *_: dict(cameras=[]))
    storage_io = SafetyIO()
    originals = SimpleNamespace(archive=SimpleNamespace(simulated=lambda: False),
                                storage_io=storage_io, recordings=SimpleNamespace(store=store), entries=lambda *_: [])
    daily = CareDaily(coverage, originals, clock=lambda: start + 20)
    try:
        before = await daily.report(midnight.date(), zone)
        assert before["crying_timeline"]["state"] == "no_audio"
        recorder = CryRecorder(store.cry_timeline)
        recorder.offer(window(0, start - 2, True))
        recorder.offer(window(2, start, True))
        recorder.offer(window(4, start + 2, False))
        await recorder.close()
        assert recorder.dropped == 0 and recorder.error is None
        stored = store.create(dict(kind="visual_review", visual_kind="feeding", basis="care_model_activity",
                                   camera="cam-one", camera_name="婴儿床镜头", simulated=False, captured_at=start + 1.,
                                   camera_source_context="source", capture_session="recording-one",
                                   care_interval=dict(start=start + 1., end=start + 2.)),
                              [(start + 1., b"first"), (start + 2., b"second")], event_id="a" * 32)
        today = (await daily.report(midnight.date(), zone))["crying_timeline"]
        yesterday = (await daily.report(datetime.fromtimestamp(start - 1, zone).date(), zone))["crying_timeline"]
        assert today["analyzed_seconds"] == 4 and yesterday["analyzed_seconds"] == 2
        assert today["started_count"] == 0 and yesterday["started_count"] == 1
        assert today["observed_seconds"] == 2 and yesterday["observed_seconds"] == 2
        assert today["episodes"][0]["began_before_day"] is True
        assert yesterday["episodes"][0]["continues_after_period"] is True
        assert today["episodes"][0]["care"]["action"]["id"] == stored["id"]
        assert today["episodes"][0]["care"]["action"]["delay_seconds"] == 1.
        assert "action" not in yesterday["episodes"][0]["care"]
    finally:
        await storage_io.close()


@pytest.mark.asyncio
async def test_daily_cry_links_only_timed_care_from_matching_capture(tmp_path):
    zone = ZoneInfo("UTC")
    day = datetime(2026, 8, 15, tzinfo=zone).date()
    base = datetime(2026, 8, 15, 12, tzinfo=zone).timestamp()
    camera = CAMERAS[0]
    context = camera["source_context"]
    session = "a" * 32
    storage = SafetyIO()
    store = SafetyStore(tmp_path / "safety.sqlite")
    coverage = CareCoverage(tmp_path)
    originals = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    originals.attach(SimpleNamespace(store=store), storage)
    now = base + 135
    messages = [
        dict(at=base + 8, kind="diaper_change", line="刚换了尿布", source="回放群"),
        dict(at=base + 67, kind="soothing", line="刚安抚了", source="回放群"),
    ]
    sensing = SimpleNamespace(snapshot=lambda *_: dict(sources=[], messages=messages))
    daily = CareDaily(coverage, originals, clock=lambda: now, sensing=sensing)

    async def review(_client, *, frames, request_id, **_):
        key = request_id.split("/")[1][0]
        selected = [1] if key == "8" else [1, 2]
        visibility = "partial" if key == "9" else "sufficient"
        response = dict(visibility=visibility, request_more_frames=False,
                        findings=[dict(kind="soothing", frames=selected, mouth_evidence="none",
                                       note="画面中照护者轻拍宝宝背部")])
        return checked_answer(json.dumps(response), len(frames))

    reviews = CareReviews(tmp_path, originals, SimpleNamespace(client=None), clock=lambda: now, openai=review)
    daily.reviews = reviews
    config = ReviewSettings(enabled=True, openai_zdr=True)
    positions = (
        ("1", 6, camera, session),
        ("2", 37, camera, session),
        ("3", 63, camera, "b" * 32),
        ("4", 64, CAMERAS[1], session),
        ("5", 77, camera, session),
        ("7", 65, dict(camera, source_context="e" * 64), session),
        ("6", 95.5, camera, session),
        ("8", 104, camera, session),
        ("9", 107, camera, session),
    )
    try:
        for at in range(0, 126, 5):
            observed(coverage, base + at, {"view_state": "limited"} if 45 <= at < 70 else {})
        windows = [window(at, base + at, True, camera=camera["id"], context=context,
                          capture=session, brief=True) for at in (5, 7, 30, 32, 62, 64, 77, 96, 105)]
        store.cry_timeline.write(windows)
        # 同时听到的第二路只补充时段证据，没有重复计时。
        second = CAMERAS[2]
        store.cry_timeline.write([window(5, base + 5.25, True, camera=second["id"],
                                         context=second["source_context"], capture=session, brief=True)])
        for char, at, source, capture in positions:
            identifier = char * 32
            candidate = dict(id=identifier, kind="activity", captured=base + at, urgent=False)
            metadata = dict(id=identifier, kind="visual_review", basis="care_model_activity", simulated=False,
                            camera=source["id"], camera_name=source["name"], captured_at=base + at,
                            camera_source_context=source["source_context"], capture_session=capture)
            reviews.record(candidate, [(0., b"first"), (1., b"second")], activity=metadata)
            assert await reviews.process(config)
        await reviews.collect(config)
        result = await daily.report(day, zone)
        found = {int(row["start"] - base): row for row in result["crying_timeline"]["episodes"]}
        assert len(found) == 6
        assert found[5]["care"]["picture_seconds"] == 4.
        assert found[5]["care"]["action"] == {
            "id": "1" * 32, "kind": "soothing", "at": base + 6, "camera_name": camera["name"],
            "timing": "during", "delay_seconds": 1.,
        }
        assert found[5]["care"]["wechat"] == [
            {"kind": "diaper_change", "at": base + 8, "source": "回放群"}]
        assert found[30]["care"]["action"]["timing"] == "after"
        assert found[30]["care"]["action"]["delay_seconds"] == 3.
        assert found[62]["care"] == {"picture_seconds": 0., "wechat": [
            {"kind": "soothing", "at": base + 67, "source": "回放群"}]}
        # 下一段正好开始时的动作留给该段。前段余下的允许时间不会抢走它。
        assert found[77]["care"]["action"]["id"] == "5" * 32
        assert found[96]["care"]["action"]["timing"] == "already_active"
        assert "delay_seconds" not in found[96]["care"]["action"]
        assert "action" not in found[105]["care"]
        assert "source_windows" not in found[5] and "capture_scope" not in json.dumps(result)
        assert not store.care_alerts(0, 0)
        assert not {"8" * 32, "9" * 32}.intersection(row["id"] for row in result["events"])

        store.update("1" * 32, review="false_alarm")
        corrected = await daily.report(day, zone)
        assert "action" not in corrected["crying_timeline"]["episodes"][0]["care"]
    finally:
        await reviews.close()
        await originals.close()
        await coverage.close()
        await storage.close()
