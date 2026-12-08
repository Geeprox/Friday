"""核对四路只读观测的时间、帧计数和缺样口径。"""

from types import SimpleNamespace

import httpx
import pytest

from scripts.embodied import observe_care


CAMERAS = [dict(id=f"cam_{i:010d}", name=f"镜头 {i}") for i in range(1, 5)]


def status(at, frames, *, changes=()):
    rows = []
    for index, camera in enumerate(CAMERAS):
        override = changes[index] if index < len(changes) else {}
        rows.append({
            "camera": camera["id"],
            "source_context": f"source-{camera['id']}",
            "recognition": "running",
            "state": "live",
            "preview_fresh": True,
            "recognition_at": at,
            "preview_at": at,
            "view_state": "usable",
            "latency_ms": 100,
            "frame_counter_id": "run",
            "frames": frames,
            **override,
        })
    return dict(owned=True, camera_sessions=rows)


def test_coverage_does_not_credit_expired_frames_or_skipped_samples(monkeypatch):
    monkeypatch.setattr(observe_care, "time", SimpleNamespace(time=lambda: 100., monotonic=lambda: 0.))
    run = observe_care.Observation(CAMERAS, .5)
    run.add(status(99.7, 1), 101., 1.)
    run.add(status(101.45, 2, changes=({"view_state": "adjusting"},)), 101.5, 1.5)
    run.add(status(102., 3), 102., 2.)
    run.add(status(103.5, 4, changes=({"recognition_at": None},)), 103.5, 3.5)
    run.add(status(104., 5, changes=({"source_context": "replaced"},)), 104., 4.)
    run.add(status(104.5, 6), 104.5, 4.5)

    report = run.report(True)
    assert report["four_way_recognizing_seconds"] == .7
    assert report["four_way_usable_seconds"] == .2
    assert report["four_way_longest_recognition_gap_seconds"] == 2.5
    assert report["unsampled_seconds"] == 2.5
    assert report["four_way_at_least_95_percent"] is False
    assert report["cameras"][CAMERAS[0]["id"]]["status_seconds"]["worker_unreadable"] == .5
    assert report["cameras"][CAMERAS[1]["id"]]["missed_publications"] == 0


def test_latency_goal_accounts_for_missing_publications_and_counter_replacement(monkeypatch):
    monkeypatch.setattr(observe_care, "time", SimpleNamespace(time=lambda: 100., monotonic=lambda: 0.))
    run = observe_care.Observation(CAMERAS, .2)
    run.add(status(100, 20), 100, 0)
    for seq in range(1, 21):
        at = 100 + seq / 5
        reading = status(at, 20 + seq, changes=(
            {"latency_ms": None if seq == 20 else 100},
            {"latency_ms": 1010 if seq in (19, 20) else 100},
            {"frames": 20 + seq + 3},
            {"frame_counter_id": "replacement" if seq == 20 else "run"},
        ))
        run.add(reading, at, seq / 5)
    result = run.report(True)
    assert result["four_way_at_least_95_percent"] is True
    rows = list(result["cameras"].values())
    assert rows[0]["p95_at_most_1000_ms"] is True and rows[0]["missed_publications"] == 1
    assert rows[1]["p95_at_most_1000_ms"] is False and rows[1]["p95_ms"] == 1010
    assert rows[2]["p95_at_most_1000_ms"] is None and rows[2]["missed_publications"] == 3
    assert rows[3]["p95_at_most_1000_ms"] is None and rows[3]["counter_resets"] == 1


@pytest.mark.asyncio
async def test_observer_only_reads_existing_state_and_checkpoints(tmp_path):
    sequence = 0

    def endpoint(request):
        nonlocal sequence
        assert request.method == "GET"
        if request.url.path == "/api/embodied/cameras":
            return httpx.Response(200, json=dict(cameras=CAMERAS))
        assert request.url.path == "/api/embodied/status"
        sequence += 1
        if sequence == 2:
            return httpx.Response(503)
        return httpx.Response(200, json=status(observe_care.time.time(), sequence))

    reports = []
    output = tmp_path / "partial-then-final.json"

    def checkpoint(result):
        reports.append(result)
        observe_care.snapshot(output, result)

    async with httpx.AsyncClient(base_url="http://127.0.0.1:8740", transport=httpx.MockTransport(endpoint)) as client:
        report = await observe_care.observe(client, .25, .05, checkpoint)
    assert sequence > 2 and reports[0]["complete"] is False
    assert reports[-1] == report and report["complete"]
    assert "worker_unreadable" in report["cameras"][CAMERAS[0]["id"]]["status_seconds"]
    assert [path.name for path in tmp_path.iterdir()] == [output.name]
