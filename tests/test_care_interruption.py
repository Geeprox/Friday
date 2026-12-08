"""验证重点取样中断、持久化恢复及原始视角边界。"""

import asyncio
import json
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from homeplane import care_reviews
from homeplane.care_reviews import CareReviews, ReviewSettings
from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.care_activity import ActivityInbox, CareActivity
from homeplane.embodied.safety import SafetyRuntime, SafetyStore

CAMERA = "cam_0000000001"
CONTEXT = "e" * 64
SESSION = "a" * 32
WALL_OFFSET = 1_788_000_000.
BED = dict(kind="sleep", visibility="visible", box=[0., 0., 1., 1.])


def image(marker):
    return f"\xff\xd8{marker}\xff\xd9".encode("latin1")


class Capture:
    def __init__(self, directory):
        self.tick = 100.
        self.activity = CareActivity(directory, clock=self.clock, steady=lambda: self.tick)
        self.activity.reload_at = float("inf")
        self.activity.enabled = self.activity.scene_enabled = True
        self.activity._current_regions = lambda _: [BED]

    def clock(self):
        return WALL_OFFSET + self.tick

    def offer(self, stamp, *, people=True, usable=True, session=SESSION, view="old", x=None):
        self.tick = float(stamp)
        if x is None:
            x = .15 + (stamp - 100) / 12
        people = [dict(id=1, box=dict(x=x, y=.3, w=.2, h=.3))] if people else []
        self.activity.offer(CAMERA, session, CONTEXT, view, "回放镜头", self.tick,
                            usable=usable, people=people, jpeg=image(str(self.tick)))

    async def begin(self):
        self.offer(100., people=False)
        self.offer(101.)
        self.offer(102.)
        await self.drain()

    async def drain(self):
        activity = self.activity
        await asyncio.gather(*(task for task in (
            activity.feedback_task, *activity.writes.values(), *activity.probes.values()) if task is not None))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["motor", "eof", "unusable", "capture_session", "same_session_view", "timestamp_gap"])
async def test_interrupted_priority_keeps_its_frames_and_cannot_focus_new_view(tmp_path, ending):
    capture = Capture(tmp_path)
    activity = capture.activity
    safety = SafetyRuntime(SafetyStore(tmp_path / "safety.sqlite"), activity=activity)
    try:
        await capture.begin()
        original = activity.views[CAMERA]
        assert original.critical and activity.review_pending(CAMERA, "old")
        assert activity.inbox.pending(now=capture.clock()) == []
        if ending == "motor":
            safety.clear_view(CAMERA)
        elif ending == "eof":
            safety.clear(CAMERA)
        elif ending == "unusable":
            capture.offer(103., usable=False)
        elif ending == "capture_session":
            capture.offer(103., session="b"*32, people=False)
        elif ending == "same_session_view":
            capture.offer(103., view="new", people=False)
        else:
            capture.offer(105., people=False)
        await capture.drain()

        source, = activity.inbox.pending(now=capture.clock())
        assert source["critical"] and source["capture_interrupted"]
        assert (source["view_token"], source["capture_session"], source["camera_source_context"]) == (
            original.token, SESSION, CONTEXT)
        assert (source["captured"], source["started"], source["ended"]) == (
            WALL_OFFSET + 101., WALL_OFFSET + 100., WALL_OFFSET + 102.)
        assert activity.inbox.frames(source["id"]) == [
            (WALL_OFFSET + stamp, image(str(stamp))) for stamp in (100., 101., 102.)]
        replacement = activity.views.get(CAMERA)
        if replacement is None:
            capture.offer(106., view="new", people=False)
            replacement = activity.views[CAMERA]
        assert replacement.token != original.token
        assert not activity.review_pending(CAMERA, replacement.source[2])
        activity.inbox.confirm_focus(original.token, source["id"], "possible_fall", 102.,
                                    capture.clock() + 5., now=capture.clock())
        await capture.drain()
        await activity._receive_feedback()
        assert activity.confirmed_focus(CAMERA, replacement.source[2]) is None
        assert len(activity.inbox.pending(now=capture.clock())) == 1
    finally:
        await safety.close()


@pytest.mark.asyncio
async def test_cry_followup_keeps_a_checkpoint_and_stays_with_its_original_view(tmp_path):
    capture = Capture(tmp_path)
    activity = capture.activity
    safety = SafetyRuntime(SafetyStore(tmp_path / "safety.sqlite"), activity=activity)
    try:
        for stamp in range(100, 106):
            capture.offer(stamp, people=False)
        original = activity.views[CAMERA]
        assert not activity.note_cry(CAMERA, ("b"*32, CONTEXT, "old"), 102., 105.)
        assert not activity.note_cry(CAMERA, (SESSION, "f"*64, "old"), 102., 105.)
        assert not activity.note_cry(CAMERA, original.source, 90., 97.)
        assert activity.note_cry(CAMERA, original.source, 102., 105.)
        capture.offer(106, people=False)
        capture.offer(107, people=False)
        await capture.drain()

        restarted = ActivityInbox(tmp_path)
        assert restarted.pending(now=capture.clock()) == []
        checkpoint, = restarted.pending(now=WALL_OFFSET + 116.)
        assert checkpoint["cry_followup"] and checkpoint["capture_interrupted"]
        safety.clear_view(CAMERA)
        capture.offer(108, view="new", people=False)
        assert not activity.note_cry(CAMERA, original.source, 102., 105.)
        for stamp in range(109, 120):
            capture.offer(stamp, view="new", people=False)
        await capture.drain()

        source, = restarted.pending(now=capture.clock())
        assert source["id"] == checkpoint["id"]
        assert not source["critical"] and source["view_token"] == original.token
        assert source["started"] == WALL_OFFSET + 101. and source["ended"] == WALL_OFFSET + 107.
        assert restarted.frames(source["id"]) == [
            (WALL_OFFSET + stamp, image(str(float(stamp)))) for stamp in range(101, 108)]
        assert not activity.review_pending(CAMERA, "new")
        assert not activity.confirmed_focus(CAMERA, "new")
    finally:
        await safety.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("routine_phase", ["open_window", "cooldown", "blocked_write", "cry_followup"])
async def test_priority_motion_gets_its_own_window_and_holds_cruise(tmp_path, routine_phase):
    capture = Capture(tmp_path)
    activity = capture.activity
    activity._offer_probe = lambda *_: None
    activity._current_regions = lambda _: [dict(BED, box=[.58, .2, .95, .75])]
    entering, release = Event(), Event()
    saved_priorities = []
    original_save = activity.inbox.save

    def save(source, frames, *, ready_at):
        saved_priorities.append(source["critical"])
        if routine_phase == "blocked_write" and len(saved_priorities) == 1:
            entering.set()
            assert release.wait(5.)
            raise sqlite3.OperationalError("模拟普通取样首次写入失败")
        original_save(source, frames, ready_at=ready_at)

    activity.inbox.save = save

    def frame(when):
        return dict(status="live", session_id="old", tracking_current=True, scene_visible=True,
                    _local_received=when, people=[], room={"registration": {"status": "locked"}},
                    _patrol_view=("pose", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), when))

    open_window = routine_phase in ("open_window", "cry_followup")
    entry = 106 if open_window else 109
    routine_end = 105 if open_window else 107
    try:
        for stamp in range(100, entry):
            capture.offer(stamp, x=.1)
            if routine_phase == "cry_followup" and stamp == 103:
                assert activity.note_cry(CAMERA, (SESSION, CONTEXT, "old"), 101., 103.)
        if routine_phase == "blocked_write":
            assert await asyncio.to_thread(entering.wait, 3.)
        else:
            await capture.drain()
        assert not activity.review_pending(CAMERA, "old")

        director = CameraDirector()
        director.apply_mode("cruise", "回放")
        for at in (entry - 16.5, entry - 16.):
            director.choose(frame(at), at)
        direction = director.choose(frame(entry), entry)
        assert direction == "right"
        capture.offer(entry, x=.65)
        assert activity.review_pending(CAMERA, "old")
        assert not director.decision_current(frame(entry), entry, direction,
                                             review_pending=activity.review_pending(CAMERA, "old"))
        for stamp in (entry + 1, entry + 2):
            capture.offer(stamp, x=.65)
        assert all(not row["critical"] for row in activity.inbox.pending(now=capture.clock()))
        capture.offer(entry + 3, x=.65)
        release.set()
        await capture.drain()
        if routine_phase == "blocked_write":
            assert saved_priorities == [False, True, False]
        regular, urgent = sorted(activity.inbox.pending(now=capture.clock()), key=lambda row: row["critical"])
        assert not regular["critical"] and regular["ended"] == WALL_OFFSET + routine_end
        assert regular.get("cry_followup", False) == (routine_phase == "cry_followup")
        assert urgent["critical"] and not urgent["capture_interrupted"]
        assert (urgent["started"], urgent["captured"], urgent["ended"]) == (
            WALL_OFFSET + entry - 2, WALL_OFFSET + entry, WALL_OFFSET + entry + 3)
        assert [stamp for stamp, _ in activity.inbox.frames(urgent["id"])] == [
            WALL_OFFSET + stamp for stamp in range(entry - 2, entry + 4)]
        assert urgent["view_token"] == regular["view_token"]
    finally:
        release.set()
        await activity.close()


@pytest.mark.asyncio
async def test_later_ordinary_sampling_keeps_the_pending_priority_hold(tmp_path):
    capture = Capture(tmp_path)
    activity = capture.activity
    activity._offer_probe = lambda *_: None
    activity._current_regions = lambda _: [dict(BED, box=[.58, .2, .95, .75])]

    try:
        for stamp in range(100, 104):
            capture.offer(stamp, x=.65)
        await capture.drain()
        priority, = activity.inbox.pending(now=capture.clock())
        assert priority["critical"] and activity.review_pending(CAMERA, "old")
        capture.offer(104, x=.1)
        assert activity.views[CAMERA].triggered == 104.
        assert not activity.views[CAMERA].critical and activity.review_pending(CAMERA, "old")
        activity.inbox.complete_activity(priority["view_token"], priority["anchor_mono"], capture.clock())
        await capture.drain()
        await activity._receive_feedback()
        assert not activity.review_pending(CAMERA, "old")
    finally:
        await activity.close()


@pytest.mark.asyncio
async def test_priority_motion_preserves_separate_regions_and_rearms_after_quiet(tmp_path):
    capture = Capture(tmp_path)
    activity = capture.activity
    activity._offer_probe = lambda *_: None
    activity._current_regions = lambda _: [
        dict(BED, box=[.24, .2, .53, .75]),
        dict(kind="feeding_prep", visibility="visible", box=[.62, .2, .95, .75]),
    ]

    try:
        for stamp in range(100, 104):
            capture.offer(stamp, x=.33 if stamp % 2 else .26)
        await capture.drain()
        capture.offer(104, x=.26)
        for stamp in range(105, 109):
            capture.offer(stamp, x=.65 if stamp % 2 else .72)
        await capture.drain()
        capture.offer(109, x=.72)
        capture.offer(110, x=.72)
        for stamp in range(111, 115):
            capture.offer(stamp, x=.65 if stamp % 2 else .72)
        await capture.drain()

        events = activity.inbox.pending(now=capture.clock())
        priority = [(row["anchor_mono"], set(row["affected_regions"])) for row in events if row["critical"]]
        assert priority == [(100., {"sleep"}), (105., {"feeding_prep"}), (111., {"feeding_prep"})]
    finally:
        await activity.close()


@pytest.mark.asyncio
async def test_failed_draft_write_retries_latest_final_while_camera_is_silent(tmp_path):
    capture = Capture(tmp_path)
    activity = capture.activity
    entering, release = Event(), Event()
    saves = []
    original = activity.inbox.save

    def save(source, frames, *, ready_at):
        saves.append((source["id"], ready_at))
        if len(saves) == 1:
            entering.set()
            assert release.wait(4.)
            raise sqlite3.OperationalError("模拟短暂的 SQLite 占用")
        original(source, frames, ready_at=ready_at)

    activity.inbox.save = save
    try:
        capture.offer(100., people=False)
        capture.offer(101.)
        assert await asyncio.to_thread(entering.wait, 3.)
        capture.offer(102.)
        activity.retire(CAMERA)
        release.set()
        await asyncio.wait_for(capture.drain(), 4.)
        source, = activity.inbox.pending(now=capture.clock())
        assert [identifier for identifier, _ in saves] == [source["id"]] * 2
        assert saves[0][1] > capture.clock() and saves[1][1] == 0
        assert len(activity.inbox.frames(source["id"])) == 3
        assert source["capture_interrupted"]
    finally:
        release.set()
        await activity.close()


def test_inbox_keeps_legacy_entries_and_seals_an_expired_checkpoint(tmp_path):
    inbox = ActivityInbox(tmp_path)
    legacy = dict(id="legacy", ended=50., critical=False)
    with sqlite3.connect(inbox.path) as db:
        db.execute("CREATE TABLE care_activity(id TEXT PRIMARY KEY, ended REAL NOT NULL, source TEXT NOT NULL)")
        db.execute("INSERT INTO care_activity VALUES(?,?,?)", (legacy["id"], legacy["ended"], json.dumps(legacy)))
    assert inbox.pending(now=97.) == [legacy]

    draft = dict(id="interrupted", ended=102., critical=True, capture_interrupted=True)
    evidence = [(100., image("first")), (102., image("last"))]
    inbox.save(draft, evidence, ready_at=106.5)
    restarted = ActivityInbox(tmp_path)
    assert restarted.read_ready(draft["id"], 106.49) is None
    assert restarted.read_ready(draft["id"], 106.5) == (draft, evidence)
    inbox.save(dict(draft, ended=110., capture_interrupted=False), [(110., image("late"))])
    assert restarted.read_ready(draft["id"], 110.) == (draft, evidence)
    restarted.accept(draft["id"])
    assert restarted.pending(now=120.) == [legacy]


@pytest.mark.asyncio
async def test_dense_review_never_steps_past_an_interrupted_view(tmp_path, monkeypatch):
    clock = [WALL_OFFSET + 102.]
    requests = []
    sampled = []

    async def model(*_, frames, **__):
        requests.append(frames)
        return dict(visibility="sufficient", findings=[], request_more_frames=len(requests) == 1)

    async def denser(sources, captured, offsets):
        assert sources == ["same-old-session"] and captured == WALL_OFFSET + 101.
        sampled.extend(offsets)
        return [(offset, image("rescanned")) for offset in offsets]

    monkeypatch.setattr(care_reviews, "sample_originals", denser)
    originals = SimpleNamespace(review_sources=lambda _: ["same-old-session"])
    worker = CareReviews(tmp_path, originals, SimpleNamespace(client=None), clock=lambda: clock[0], openai=model)
    config = ReviewSettings(enabled=True, openai_zdr=True)
    identifier = "2"*32
    worker.record(dict(id=identifier, kind="activity", urgent=True, captured=WALL_OFFSET + 101.),
                  [(-1., image("first")), (0., image("action")), (1., image("last"))],
                  activity=dict(critical=True, capture_interrupted=True, capture_session=SESSION))
    try:
        assert await worker.process_live(config)
        clock[0] += 16.
        assert await worker.process(config)
        assert len(sampled) == 8 and min(sampled) == -1. and max(sampled) == 1.
        assert requests[1][-1] == (1., image("rescanned"))
        result = worker.for_day(WALL_OFFSET, clock[0])[identifier]["result"]
        assert result["source"] == "archived_original" and result["capture_interrupted"]
    finally:
        await worker.close()
