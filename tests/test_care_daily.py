"""验证覆盖缺口、事件摘要保留和日报的家庭日期边界。"""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from homeplane.care_archive import CareOriginalArchive
from homeplane.care_archive_api import create_router
from homeplane.care_coverage import CareCoverage
from homeplane.care_daily import CareDaily
from homeplane.embodied.safety import SafetyStore
from homeplane.embodied.safety_storage import SafetyIO

CAMERAS = [dict(id=f"cam_{i:010d}", name=f"镜头 {i}", source_context=str(i) * 64) for i in range(1, 5)]


def observed(history, at, *changes, cameras=CAMERAS, tick=None):
    changes = [*changes, *({} for _ in range(len(cameras) - len(changes)))]
    sessions = [dict(
        dict(camera=c["id"], source_context=c["source_context"], state="live", preview_fresh=True,
             recognition="running", view_state="usable"),
        **change,
    ) for c, change in zip(cameras, changes, strict=True)]
    history.observe(cameras, dict(owned=True, capture_enabled=True, camera_sessions=sessions),
                    at=at, tick=at if tick is None else tick)


def find(report, number):
    return next(row for row in report["cameras"] if row["id"] == CAMERAS[number]["id"])


@pytest.mark.asyncio
async def test_four_lanes_separate_stream_recognition_and_view(tmp_path):
    history = CareCoverage(tmp_path)
    try:
        faults = (dict(state="stale", preview_fresh=False, recognition="waiting"),
                  dict(state="connecting", recognition="recovering"),
                  dict(view_state="limited"),
                  dict(state="shutter_closed"))
        observed(history, 1000)
        observed(history, 1005, *faults)
        observed(history, 1010, *faults)
        observed(history, 1015, {}, {}, dict(view_state="adjusting"))
        observed(history, 1020)
        observed(history, 1025)
        report = history.window(1000, 1025)
        assert report["four_way_seconds"] == 10
        assert report["four_way_recognizing_seconds"] == 15
        assert report["four_way_longest_recognition_gap_seconds"] == 10
        assert [find(report, i)["feed_seconds"] for i in range(4)] == [15, 25, 25, 15]
        assert [find(report, i)["recognizing_seconds"] for i in range(4)] == [15, 15, 25, 15]
        assert [find(report, i)["usable_seconds"] for i in range(4)] == [15, 15, 10, 15]
        outages = [find(report, i)["intervals"][1] for i in range(4)]
        assert [(part["start"], part["end"], part["reason"]) for part in outages] == [
            (1005, 1015, "stream_stale"),
            (1005, 1015, "recognition_delayed"),
            (1005, 1015, "limited"),
            (1005, 1015, "shutter_closed"),
        ]
        assert find(report, 2)["intervals"][2]["reason"] == "adjusting"
        clipped = history.window(1007, 1011)
        assert find(clipped, 0)["intervals"] == [dict(start=1007, end=1011, feed="lost",
            recognition="stopped", view="unknown", reason="stream_stale")]
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_reconnect_attempts_stay_in_one_incident_while_other_lenses_keep_covering(tmp_path):
    history = CareCoverage(tmp_path)
    waiting = dict(state="connecting", preview_fresh=False, recognition="waiting")
    lost = dict(state="stale", preview_fresh=False, recognition="waiting")
    recognizing_again = dict(state="connecting", preview_fresh=True, recognition="recovering")
    try:
        observed(history, 1000)
        observed(history, 1005, waiting, dict(view_state="adjusting"))
        observed(history, 1010, lost)
        observed(history, 1015, waiting)
        observed(history, 1020, lost)
        assert history.faults(1020, 20) == []
        observed(history, 1025, recognizing_again)
        fault, = history.faults(1025, 20)
        assert (fault["id"], fault["start"], fault["recovered_at"]) == (CAMERAS[0]["id"], 1005, None)
        # 回复在排队时已有过期的识别帧。有新鲜预览也不能把这次中断标成恢复。
        observed(history, 1030, dict(recognition_at=1028, preview_at=1029.9))
        (still_active,) = history.faults(1030, 20)
        assert still_active["recovered_at"] is None
        observed(history, 1035, dict(view_state="adjusting", recognition_at=1034.9))
        assert history.faults(1035, 20) == []
        observed(history, 1040)
        observed(history, 1045)
        restored, = history.faults(1045, 20, finished_after=1000)
        assert (restored["start"], restored["recovered_at"]) == (1005, 1035)
        report = history.window(1000, 1045)
        assert [find(report, i)["usable_seconds"] for i in range(4)] == [10, 40, 45, 45]
        assert report["four_way_seconds"] == 10
        interrupted, = report["interruptions"]
        assert interrupted == dict(name="镜头 1", type="waiting", latest_type="recognition", started_at=1005,
                                   ended_at=1035, outcome="recovered")
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_capture_restart_between_two_healthy_samples_is_visible_in_daily_coverage(tmp_path):
    history = CareCoverage(tmp_path)
    try:
        observed(history, 1000)
        observed(history, 1005)
        gap = dict(started_at=1005.25, ended_at=1008.5)
        observed(history, 1010, {}, dict(capture_gaps=[gap]),
                 dict(source_context="f" * 64, capture_gaps=[gap]))
        observed(history, 1015, {}, dict(capture_gaps=[gap]))
        report = history.window(1005, 1010)
        interrupted, = report["interruptions"]
        assert interrupted == dict(name="镜头 2", type="camera", latest_type="camera", started_at=1005.25,
                                   ended_at=1008.5, outcome="recovered")
        assert report["four_way_recognizing_seconds"] == 1.75
        assert report["four_way_longest_recognition_gap_seconds"] == 3.25
        assert [part["reason"] for part in find(report, 1)["intervals"]] == [
            "usable", "stream_unavailable", "usable"]
        assert [part["reason"] for part in find(report, 2)["intervals"]] == ["usable"]
        assert not any(row["type"] == "camera" for row in history.faults(1015, 4, finished_after=1000))
        qualifying, = (row for row in history.faults(1015, 3, finished_after=1000) if row["type"] == "camera")
        assert qualifying["id"] == CAMERAS[1]["id"]
        assert qualifying["recovered_at"] == 1008.5
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_capture_timestamps_refine_one_incident_across_multiple_four_camera_samples(tmp_path):
    history = CareCoverage(tmp_path)
    actual_start, preview_at, actual_end = 1002.25, 1007.75, 1011.5
    lost = dict(state="unavailable", recognition="waiting", preview_fresh=False,
                capture_interrupted_at=actual_start)
    preview = dict(lost, state="connecting", recognition="recovering", preview_fresh=True,
                   capture_preview_at=preview_at)
    recovered = dict(capture_gaps=[dict(started_at=actual_start, preview_recovered_at=preview_at, ended_at=actual_end)])
    try:
        observed(history, 1000)
        observed(history, 1005, lost)
        observed(history, 1010, preview)
        active_notice, = history.faults(1010, 7)
        assert (active_notice["start"], active_notice["recovered_at"]) == (actual_start, None)

        observed(history, 1015, recovered)
        observed(history, 1020, recovered)
        report = history.window(1000, 1020)
        restored, = history.faults(1020, 7, finished_after=1000)
        assert (restored["start"], restored["recovered_at"]) == (actual_start, actual_end)
        assert restored["id"] == active_notice["id"]
        assert report["four_way_recognizing_seconds"] == 10.75
        assert find(report, 0)["feed_seconds"] == 14.5
        assert report["four_way_longest_recognition_gap_seconds"] == 9.25
        assert [find(report, index)["recognizing_seconds"] for index in range(1, 4)] == [20, 20, 20]
        assert [(part["start"], part["end"], part["reason"]) for part in find(report, 0)["intervals"]] == [
            (1000, actual_start, "usable"),
            (actual_start, preview_at, "stream_unavailable"),
            (preview_at, actual_end, "recognition_delayed"),
            (actual_end, 1015, "view_unverified"),
            (1015, 1020, "usable"),
        ]
        event, = report["interruptions"]
        assert (event["started_at"], event["ended_at"]) == (actual_start, actual_end)
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_status_loss_has_one_service_incident_and_requires_new_recognition_to_close(tmp_path):
    selector = dict(owned=True, state="unavailable", camera_sessions=[])
    history = CareCoverage(tmp_path)
    try:
        observed(history, 1000)
        history.observe(CAMERAS, selector, at=1005, tick=1005)
        history.observe(CAMERAS, selector, at=1010, tick=1010)
    finally:
        await history.close()

    history = CareCoverage(tmp_path)
    try:
        # 采集观察者退出期间缺失的时间保留为空档，重启后沿用中断编号。
        history.observe(CAMERAS, selector, at=1030, tick=1)
        assert history.faults(1030, 10) == []
        warming = dict(state="connecting", preview_fresh=True, recognition="recovering")
        observed(history, 1035, *(warming for _ in CAMERAS), tick=6)
        (fault,) = history.faults(1035, 10)
        assert (fault["id"], fault["type"], fault["start"], fault["recovered_at"]) == (
            "service", "service_unreadable", 1005, None)
        observed(history, 1040, dict(view_state="adjusting"), warming, warming, warming, tick=11)
        assert history.faults(1040, 10) == []
        recovered, = history.faults(1040, 10, finished_after=1000)
        assert (recovered["id"], recovered["start"], recovered["recovered_at"]) == ("service", 1005, 1040)
        history.observe(CAMERAS, dict(selector, capture_enabled=False), at=1045, tick=16)
        assert history.faults(1045, 10) == []
        report = history.window(1000, 1045)
        assert find(report, 0)["unsampled_seconds"] == 20
        assert report["four_way_seconds"] == 5
        assert report["interruptions"][0]["outcome"] == "recovered"
        assert all(row["outcome"] == "paused" for row in report["interruptions"][1:])
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_unknown_gaps_survive_restart_and_do_not_manufacture_outages(tmp_path):
    history = CareCoverage(tmp_path)
    try:
        observed(history, 1000)
        observed(history, 1005)
        history.observe(CAMERAS, dict(owned=False, state="stopped"), at=1010, tick=1010)
        history.observe(CAMERAS, dict(owned=False, state="stopped"), at=1015, tick=1015)
    finally:
        await history.close()

    history = CareCoverage(tmp_path)
    try:
        before_recovery = history.window(2000, 2020)
        assert all(row["unsampled_seconds"] == 20 for row in before_recovery["cameras"])
        assert len(before_recovery["cameras"]) == 4
        observed(history, 1014, tick=1)
        observed(history, 1030, tick=2)
        observed(history, 1035, tick=7)
        observed(history, 1050, tick=10)
        observed(history, 1055, tick=15)
        report = history.window(1000, 1055)
        assert [(part["start"], part["end"], part["reason"]) for part in find(report, 0)["intervals"]] == [
            (1000, 1010, "usable"), (1010, 1015, "worker_stopped"), (1015, 1030, "unsampled"),
            (1030, 1035, "usable"), (1035, 1050, "unsampled"), (1050, 1055, "usable"),
        ]
        assert report["four_way_seconds"] == 20
    finally:
        await history.close()


@pytest.mark.parametrize("boundary", ["policy", "shutters", "admission", "source_change"])
@pytest.mark.asyncio
async def test_deliberate_pause_or_changed_sources_leave_unknown_without_sampling_alert(tmp_path, boundary):
    coverage = CareCoverage(tmp_path)
    cameras = CAMERAS
    try:
        observed(coverage, 1000)
        observed(coverage, 1005)
        if boundary == "policy":
            coverage.observe(CAMERAS, dict(owned=False, capture_enabled=False), at=1010, tick=1010)
        elif boundary == "shutters":
            observed(coverage, 1010, *(dict(state="shutter_closed") for _ in CAMERAS))
        elif boundary == "admission":
            coverage._pause_sampling()
        else:
            cameras = [dict(CAMERAS[0], source_context="a" * 64), *CAMERAS[1:]]
    finally:
        await coverage.close()

    coverage = CareCoverage(tmp_path)
    try:
        observed(coverage, 1200, cameras=cameras, tick=1)
        report = coverage.window(1020, 1200)
        assert all(row["unsampled_seconds"] == 180 for row in report["cameras"])
        assert coverage.faults(1200, 120, finished_after=1000) == []
        assert all(row["type"] != "sampling" for row in report["interruptions"])
    finally:
        await coverage.close()


@pytest.mark.asyncio
async def test_same_history_stays_consistent_when_sampler_is_replaced(tmp_path):
    first = CareCoverage(tmp_path)
    second = CareCoverage(tmp_path)
    try:
        observed(first, 1000)
        observed(second, 1003)
        observed(second, 1008)
        observed(first, 1006)
        observed(first, 1010)
        observed(first, 1015)
        report = first.window(1000, 1015)
        assert [(part["start"], part["end"], part["reason"]) for part in find(report, 0)["intervals"]] == [
            (1000, 1003, "unsampled"), (1003, 1008, "usable"),
            (1008, 1010, "unsampled"), (1010, 1015, "usable"),
        ]
        assert second.window(1000, 1015) == report
    finally:
        await second.close()
        await first.close()


@pytest.mark.asyncio
async def test_replaced_capture_source_cannot_credit_previous_camera(tmp_path):
    history = CareCoverage(tmp_path)
    try:
        observed(history, 1000)
        observed(history, 1005)
        replacement = dict(CAMERAS[0], name="新镜头", source_context="e" * 64)
        roster = [replacement, *CAMERAS[1:]]
        observed(history, 1010, dict(source_context=CAMERAS[0]["source_context"]), cameras=roster)
        observed(history, 1015, cameras=roster)
        observed(history, 1020, cameras=roster)
        report = history.window(1000, 1020)
        new = next(camera for camera in report["cameras"] if camera["name"] == "新镜头")
        assert [part["reason"] for part in new["intervals"]] == ["unsampled", "worker_unreadable", "usable"]
        assert new["usable_seconds"] == 5
        assert len(report["cameras"]) == 5
        assert report["four_way_seconds"] == report["four_way_recognizing_seconds"] == 10
        assert report["four_way_longest_recognition_gap_seconds"] == 10
        assert history.window(1011, 1020)["four_way_seconds"] == 5
    finally:
        await history.close()


@pytest.mark.asyncio
async def test_daily_route_joins_evidence_and_survives_rolling_keyframes(tmp_path, monkeypatch):
    now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=12, minute=0, second=0, microsecond=0)
    day = now.date()
    stamp = now.timestamp()
    history = CareCoverage(tmp_path)
    safety = SafetyStore(tmp_path / "safety.sqlite")
    monkeypatch.setattr(safety, "MAX_EVENTS", 2)
    io = SafetyIO()
    originals = CareOriginalArchive(SimpleNamespace(simulated=lambda: False), tmp_path)
    originals.attach(SimpleNamespace(store=safety), io)
    daily = CareDaily(history, originals, clock=lambda: stamp + 60)
    app = FastAPI()

    async def timezone():
        return now.tzinfo

    app.include_router(create_router(originals, daily=daily, timezone=timezone))
    try:
        cry = safety.create(dict(kind="sound_review", sound_kind="crying", captured_at=stamp,
                                 camera_name="客厅", simulated=False), [(stamp, b"keyframe")])
        fall = safety.create(dict(kind="fall", captured_at=stamp + 1, simulated=False))
        with originals.db:
            originals.db.execute("INSERT INTO care_events (id,captured,event) VALUES (?,?,?)",
                                 (fall["id"], fall["captured_at"], json.dumps(fall)))
        safety.update(fall["id"], review="false_alarm")
        safety.create(dict(kind="fall", captured_at=stamp + 2, simulated=True, status="test"))
        safety.create(dict(kind="visual_review", visual_kind="prone_posture", captured_at=stamp + 3))
        safety.create(dict(kind="sound_review", sound_kind="crying", captured_at=stamp - 86400))
        assert len(safety.events()) == 2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.get("/api/archive/care/daily")
            past = (await client.get("/api/archive/care/daily", params={"day": day - timedelta(days=1)})).json()
            future = await client.get("/api/archive/care/daily", params={"day": day + timedelta(days=1)})
        assert response.status_code == 200
        report = response.json()
        assert report["timezone"] == "Asia/Shanghai" and report["day"] == day.isoformat()
        assert report["through"] == stamp + 60 < report["end"]
        assert report["counts"] == {"crying": 1, "prone_posture": 1}
        events = {row["id"]: row for row in report["events"]}
        assert "frame" not in events[cry["id"]]
        assert events[fall["id"]]["review"] == "false_alarm"
        assert events[fall["id"]]["original"]["event_id"] == fall["id"]
        assert past["counts"] == {"crying": 1} and past["through"] == past["end"]
        assert future.status_code == 422
    finally:
        await io.close()
        await originals.close()
        await history.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("day", "hours"), [(date(2025, 3, 9), 23), (date(2025, 11, 2), 25)])
async def test_report_uses_household_midnights_across_clock_changes(tmp_path, day, hours):
    history = CareCoverage(tmp_path)
    dummy = SimpleNamespace(archive=SimpleNamespace(simulated=lambda: True), entries=lambda *_: [])
    try:
        report = await CareDaily(history, dummy).report(day, ZoneInfo("America/New_York"))
        assert report["through"] - report["start"] == hours * 3600
    finally:
        await history.close()
