"""将符合时序条件的本机声音复核结果交给私有留档。"""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections import deque
from dataclasses import dataclass, field

from ..care_cry_timeline import MAX_WINDOW_GAP, CryWindow
from .media_packet import media_bytes
from .camera_audio import MAX_AGE, MAX_GAP, PCM_BYTES, SAMPLE_RATE, AdmittedAudio
from .review_health import review_progress
from .safety_recording import ReviewReceipt
from .sound_model import AppleSoundProcess

INFANT_CRY_MAX_GAP_SAMPLES = int(SAMPLE_RATE * .4)
INFANT_CRY_INTERVAL = 2.6
INFANT_CRY_DEADLINE = INFANT_CRY_INTERVAL + MAX_AGE
REVIEW_MAX_AGE = 6
REVIEW_PACKETS = 10
KEYFRAME_LOOKBACK = REVIEW_MAX_AGE + (REVIEW_PACKETS - 1) * MAX_GAP
SOUND_SEARCH_START_AGE = 8
SOUND_SEARCH_MAX_AGE = 20
MAX_RECORDING_RECEIPTS = 40


@dataclass(frozen=True)
class SoundPacket:
    received_mono: float
    received_at: float
    sequence: int
    sample_start: int
    pcm: bytes


@dataclass(frozen=True)
class SoundEvidence:
    kind: str
    sample_end: int
    captured: float
    captured_at: float
    confidence: float
    infant_cry: bool
    keyframe: tuple[float, bytes] | None


@dataclass
class CryEpisode:
    started: float
    first_sample_end: int
    last_sample_end: int
    heard: float
    requested: bool = False


@dataclass
class SoundWindow:
    session: str
    context: str
    capture: str
    epoch: int
    revision: int
    packets: deque[SoundPacket] = field(default_factory=lambda: deque(maxlen=REVIEW_PACKETS))
    seen: float = -math.inf
    opened_at: float = 0
    last_result_at: float | None = None
    submitted: float = -math.inf
    recorded_sample_end: int = 0
    candidate: SoundEvidence | None = None
    followup: bool = False
    cry_episode: CryEpisode | None = None


@dataclass(frozen=True)
class QualifiedCry:
    source: SoundWindow
    evidence: tuple[SoundEvidence, SoundEvidence]


@dataclass(frozen=True, eq=False)
class SoundSearchCue:
    """已留档异响的来源和时效，不含音频、画面或方向。"""

    camera: str
    session: str
    context: str
    capture: str
    revision: int
    generation: int
    captured: float
    captured_at: float
    receipt: ReviewReceipt
    source_token: object = field(repr=False)


class SoundReviewer:
    def __init__(self, *, policy, current, deliver, keyframe=None, engine=None, clock=time.monotonic,
                 timeline=None, cry_cue=None):
        self.policy, self.current, self.deliver = policy, current, deliver
        self.keyframe = keyframe
        self.engine = engine or AppleSoundProcess()
        self.clock = clock
        self.timeline = timeline
        self.cry_cue = cry_cue
        self.windows = {}
        self.qualified_cries: dict[str, QualifiedCry] = {}
        self.served = {}
        self.recorded = {}
        self.search_cues = {}
        self.search_generation = 0
        self.task = self.active_camera = None
        self.active_refinement = None
        self.last_camera = None
        self.cleanup_task = None
        self.last_used = -math.inf
        self.retry_after = 0
        self.error = None
        self.completed = self.skipped = 0
        self.closed = False

    def readiness(self):
        return self.engine.readiness()

    def clear(self, camera, *, keep_qualified=False, keep_search=False):
        if not keep_search:
            self.search_cues.pop(camera, None)
        state = self.windows.pop(camera, None)
        if state is not None:
            state.packets.clear()
            state.candidate = None
            state.followup = False
        if not keep_qualified:
            self.qualified_cries.pop(camera, None)
        if self.task and self.active_camera == camera:
            if not self.task.cancelling():
                self.task.cancel()
        elif not self.task and self.last_camera == camera and (not self.cleanup_task or self.cleanup_task.done()):
            self.cleanup_task = asyncio.create_task(self.engine.close())
        if self.last_camera == camera:
            self.last_camera = None

    def retire_view(self, camera, capture_session):
        """丢弃旧视角的声音复核，保留仍由同一采集会话证明的分类窗口。"""
        state = self.windows.get(camera)
        if state is None or state.session != capture_session:
            self.clear(camera, keep_search=True)

    def offer(self, camera, session, context, revision, admission):
        now = self.clock()
        if (self.closed or not isinstance(admission, AdmittedAudio) or admission.packet is None
                or admission.received_mono is None):
            self.clear(camera)
            return
        p = admission.packet
        state = self.windows.get(camera)
        qualified = self.qualified_cries.get(camera)
        previous_source = state or (qualified.source if qualified is not None else None)
        capture, epoch = p['capture_session'], p['audio_epoch']
        if previous_source and (session, context, capture, revision) != (
                previous_source.session, previous_source.context, previous_source.capture, previous_source.revision):
            same_capture = (context, capture, revision) == (
                previous_source.context, previous_source.capture, previous_source.revision)
            self.clear(camera, keep_search=same_capture)
            state = None
        if not 0 <= now-admission.received_mono <= MAX_AGE or not self.readiness()['available']:
            self.clear(camera, keep_qualified=True, keep_search=True)
            return
        if state and (admission.reset or state.epoch != epoch):
            self.clear(camera, keep_qualified=True, keep_search=True)
            state = None
        if state is None:
            tracked = self.windows.keys() | self.qualified_cries.keys()
            if camera not in tracked and len(tracked) >= 8:
                self.skipped += 1
                return
            state = self.windows[camera] = SoundWindow(session, context, capture, epoch, revision,
                                                        opened_at=admission.received_mono,
                                                        submitted=self.served.get(camera, -math.inf))
        if (state.packets and (p['audio_sequence'] != state.packets[-1].sequence+1
                or p['sample_start'] != state.packets[-1].sample_start+PCM_BYTES//2)):
            self.clear(camera, keep_qualified=True, keep_search=True)
            return
        state.seen = admission.received_mono
        state.packets.append(SoundPacket(admission.received_mono, p['received_at'], p['audio_sequence'],
                                         p['sample_start'], media_bytes(p, 'pcm')))
        if (not self._window_ready(state, now) or now < self.retry_after
                or self.task or self.cleanup_task and not self.cleanup_task.done()):
            return
        # 每个阳性候选可优先取得一次复核。连续两段婴儿哭声可再取一段，随后让给其他镜头。
        eligible = [(s.submitted, index, cid) for index, (cid, s) in enumerate(self.windows.items())
                    if self._window_ready(s, now)]
        priority = [item for item in eligible if self._followup_ready(item[2], self.windows[item[2]])]
        if eligible and min(priority or eligible)[2] != camera:
            return
        followup = self._followup_ready(camera, state)
        state.followup = False
        state.submitted = now
        # Retiring a view discards its PCM and candidate, but must not let the
        # same camera repeatedly jump ahead of feeds still awaiting analysis.
        self.served[camera] = now
        if len(self.served) > 8:
            self.served = dict(sorted(self.served.items(), key=lambda item: item[1])[-8:])
        packets = tuple(state.packets)
        self.active_camera = camera
        self.last_camera = camera
        self.active_refinement = qualified if followup and qualified and qualified.source is state else None
        self.task = asyncio.create_task(self._review(camera, state, packets, allow_followup=not followup))
        self.task.add_done_callback(self._finished)

    @staticmethod
    def _window_ready(state, now):
        return (len(state.packets) == REVIEW_PACKETS and 0 <= now-state.seen <= MAX_AGE and now-state.submitted >= 2
                and state.packets[0].sample_start >= state.recorded_sample_end)

    def _followup_ready(self, camera, state):
        previous = state.candidate
        qualified = self.qualified_cries.get(camera)
        max_interval = INFANT_CRY_INTERVAL if qualified and qualified.source is state else REVIEW_MAX_AGE
        return bool(state.followup and previous and state.packets
                    and state.packets[0].sample_start >= previous.sample_end
                    and 0 < state.packets[-1].received_mono - previous.captured <= max_interval)

    def stability_pending(self, camera, session, revision):
        """Retain the current view for analysis or a live corroborating window.

        The camera owner supplies its existing finite hold and motion guards.
        This hint neither locates a sound nor requests a camera direction.
        """
        qualified = self.qualified_cries.get(camera)
        if qualified is not None:
            source = qualified.source
            if (source.session == session and source.revision == revision
                    and 0 <= self.clock()-qualified.evidence[-1].captured <= REVIEW_MAX_AGE
                    and self._source_current(camera, source)):
                return True
        state = self.windows.get(camera)
        if (state is None or state.session != session or state.revision != revision
                or len(state.packets) != REVIEW_PACKETS
                or not self._current(camera, state, tuple(state.packets))):
            return False
        active = (self.active_camera == camera and self.task is not None
                  and not self.task.done() and not self.task.cancelling())
        if state.candidate is None:
            # 正在分析的普通声音给已留档的同源异响让路。已有阳性证据仍可请求复核。
            return active and self.search_cue(camera, session) is None
        candidate = state.candidate
        if (not 0 <= self.clock()-candidate.captured <= 12
                or self._suppressed(camera, state, candidate.kind, infant=candidate.infant_cry)):
            return False
        return bool(state.followup or active)

    def _finished(self, task):
        if self.task is task:
            self.task = self.active_camera = None
            self.active_refinement = None

    def _source_current(self, camera, state):
        p = self.policy()
        return (not self.closed and p.enabled and p.sound_review and p.revision == state.revision
                and self.current(camera, state.session, state.context))

    def owns_search_cue(self, cue):
        """同一采集来源可以换视角，也可以有更新的异响回执。"""
        latest = self.search_cues.get(cue.camera)
        return (not self.closed and latest is not None and latest.source_token is cue.source_token
                and cue.generation == self.search_generation)

    def search_cue(self, camera, session, active=None):
        """只有原采集来源重新提供新鲜画面后，才能使用保留的回执。"""
        cue = active if active is not None else self.search_cues.get(camera)
        if cue is None or cue.camera != camera or cue.session != session or not self.owns_search_cue(cue):
            return None
        now = self.clock()
        max_age = SOUND_SEARCH_MAX_AGE if active is not None else SOUND_SEARCH_START_AGE
        if (cue.receipt.pending or cue.receipt.saved_at is None or not 0 <= now-cue.receipt.saved_at
                or not 0 <= now-cue.captured <= max_age or not self._source_current(camera, cue)):
            return None
        return cue

    def _current(self, camera, state, packets):
        now = self.clock()
        return (self.windows.get(camera) is state and 0 <= now-state.seen <= MAX_AGE
                and 0 <= now-packets[-1].received_mono <= REVIEW_MAX_AGE and self._source_current(camera, state))

    def _suppressed(self, camera, state, kind, *, infant=False):
        now = self.clock()
        if kind == 'crying':
            sustained = self.recorded.get((camera, state.context, kind, True))
            if sustained is not None and sustained.suppresses(now):
                return True
            if infant:
                return False
        ordinary = self.recorded.get((camera, state.context, kind, False))
        return ordinary is not None and ordinary.suppresses(now)

    async def _deliver(self, camera, state, evidence):
        latest = evidence[-1]
        sustained = len(evidence) == 3
        if (not 0 <= self.clock()-latest.captured <= REVIEW_MAX_AGE or not self._source_current(camera, state)
                or self._suppressed(camera, state, latest.kind, infant=sustained)):
            return
        frames = [window.keyframe for window in evidence if window.keyframe is not None]
        result = dict(kind=latest.kind, confidence=min(window.confidence for window in evidence),
                      captured_mono=latest.captured, captured_at=latest.captured_at,
                      corroborating_windows=len(evidence), audio_seconds=2*len(evidence),
                      age_basis='local_sdk_receive', policy_revision=state.revision,
                      keyframes=[(latest.captured_at + (stamp-latest.captured), jpeg) for stamp, jpeg in frames])
        if sustained:
            result['pattern'] = 'sustained_infant_cry'
        search_generation = self.search_generation
        delivered = self.deliver(camera, state.session, state.context, result)
        if inspect.isawaitable(delivered):
            delivered = await delivered
        if delivered is False:
            return
        # 已提交的分析段归属原记录。下一条提醒从这些采样之后开始取证。
        state.recorded_sample_end = max(state.recorded_sample_end, latest.sample_end)
        key = (camera, state.context, latest.kind, sustained)
        self.recorded.pop(key, None)
        self.recorded[key] = (delivered if isinstance(delivered, ReviewReceipt)
                              else ReviewReceipt(pending=False, saved_at=self.clock()))
        if len(self.recorded) > MAX_RECORDING_RECEIPTS:
            self.recorded.pop(next(iter(self.recorded)))
        if (isinstance(delivered, ReviewReceipt) and self.policy().sound_search
                and search_generation == self.search_generation
                and self._source_current(camera, state)):
            previous = self.search_cues.get(camera)
            same_source = previous and (previous.session, previous.context, previous.capture, previous.revision) == (
                state.session, state.context, state.capture, state.revision)
            token = previous.source_token if same_source else object()
            self.search_cues[camera] = SoundSearchCue(camera, state.session, state.context, state.capture,
                                                     state.revision, self.search_generation, latest.captured,
                                                     latest.captured_at, delivered, token)
            if len(self.search_cues) > 8:
                self.search_cues.pop(next(iter(self.search_cues)))

    def _offer_cry_cue(self, camera, state, window, heard):
        if not window.positive:
            state.cry_episode = None
            return
        started = heard - (window.last_sample - window.first_sample) / SAMPLE_RATE
        episode = state.cry_episode
        if (episode is None
                or window.first_sample - episode.last_sample_end > MAX_WINDOW_GAP * SAMPLE_RATE
                or started - episode.heard > MAX_WINDOW_GAP + .001):
            episode = state.cry_episode = CryEpisode(started, window.last_sample, window.last_sample, heard)
        episode.last_sample_end = window.last_sample
        episode.heard = heard
        # 强短哭或两段不重叠的声音证据可触发一次同视角取样。提醒按原有声音规则处理。
        if not episode.requested and (window.brief or window.first_sample >= episode.first_sample_end):
            episode.requested = self.cry_cue(
                camera, (state.capture, state.context, state.session), episode.started, heard)

    async def _review(self, camera, state, packets, *, allow_followup=True):
        try:
            if not self._current(camera, state, packets):
                return
            first, last = packets[0], packets[-1]
            keyframe = (self.keyframe(camera, state.session, state.context, first.received_mono, last.received_mono)
                        if self.keyframe is not None else None)
            result = await self.engine.analyze(b''.join(p.pcm for p in packets))
            self.last_used = self.clock()
            if (not self._current(camera, state, packets)
                    or first.sample_start < state.recorded_sample_end):
                return
            self.completed += 1
            state.last_result_at = last.received_mono
            self.error = None
            previous = state.candidate
            candidate = None
            corroborates = False
            continuous_infant = False
            if result is not None:
                candidate = SoundEvidence(result['kind'], last.sample_start+PCM_BYTES//2, last.received_mono,
                                          last.received_at, result['confidence'],
                                          result['kind'] == 'crying' and result.get('infant_cry') is True, keyframe)
            if ((self.timeline is not None or self.cry_cue is not None)
                    and self.readiness().get('infant_cry_supported') is True):
                infant = bool(candidate and candidate.infant_cry)
                brief = infant and result.get('brief_infant_cry') is True
                window = CryWindow(camera, state.context, state.capture, state.epoch, first.sample_start,
                                   last.sample_start+PCM_BYTES//2, last.received_at, infant, brief=brief)
                if self.timeline is not None:
                    self.timeline.offer(window)
                if self.cry_cue is not None:
                    self._offer_cry_cue(camera, state, window, last.received_mono)
            if candidate is not None:
                if previous and previous.sample_end > state.recorded_sample_end and previous.kind == candidate.kind:
                    gap = first.sample_start - previous.sample_end
                    interval = candidate.captured - previous.captured
                    corroborates = gap >= 0 and 0 < interval <= REVIEW_MAX_AGE
                    continuous_infant = (corroborates and previous.infant_cry and candidate.infant_cry
                                         and gap <= INFANT_CRY_MAX_GAP_SAMPLES and interval <= INFANT_CRY_INTERVAL)
            qualified = self.qualified_cries.pop(camera, None)
            state.candidate = candidate
            if qualified is not None:
                same_pair = qualified.source is state and qualified.evidence[-1] is previous
                if (same_pair and continuous_infant
                        and self.clock()-previous.captured <= INFANT_CRY_DEADLINE):
                    await self._deliver(camera, state, (*qualified.evidence, candidate))
                    return
                await self._deliver(camera, qualified.source, qualified.evidence)
                if not self._current(camera, state, packets):
                    return
                # 已留档的两段证据不能和迟到的第三段再次印证。
                if same_pair:
                    corroborates = continuous_infant = False
            if candidate is None:
                return
            if self._suppressed(camera, state, candidate.kind, infant=candidate.infant_cry):
                return
            if continuous_infant:
                self.qualified_cries[camera] = QualifiedCry(state, (previous, candidate))
                state.followup = True
            elif corroborates and not self._suppressed(camera, state, candidate.kind):
                await self._deliver(camera, state, (previous, candidate))
            else:
                state.followup = allow_followup
        except asyncio.CancelledError:
            await self.engine.close()
            raise
        except Exception as error:
            state.candidate = None
            state.followup = False
            await self.engine.close()
            self.retry_after = self.clock()+15
            self.error = str(error) if str(error) in {
                'sound_runtime_missing', 'macos_required', 'sound_model_busy', 'sound_labels_unavailable',
                'sound_memory_pressure', 'sound_cpu_busy',
            } else 'sound_review_deferred'

    async def maintain(self):
        for camera, state in list(self.windows.items()):
            if not self._source_current(camera, state):
                self.clear(camera)
            elif not 0 <= self.clock()-state.seen <= MAX_AGE:
                self.clear(camera, keep_qualified=True, keep_search=True)
        for camera, qualified in list(self.qualified_cries.items()):
            if self.qualified_cries.get(camera) is not qualified:
                continue
            state = qualified.source
            if not self._source_current(camera, state):
                self.qualified_cries.pop(camera)
                continue
            attached = self.windows.get(camera) is state
            if not attached or self.clock()-qualified.evidence[-1].captured > INFANT_CRY_DEADLINE:
                self.qualified_cries.pop(camera)
                if attached and self.active_refinement is qualified:
                    # 淘汰这次额外复核，保留其他分析任务。
                    self.clear(camera)
                elif attached:
                    state.candidate = None
                    state.followup = False
                await self._deliver(camera, state, qualified.evidence)
        if (not self.task and not (self.cleanup_task and not self.cleanup_task.done())
                and self.clock()-self.last_used > 30):
            await self.engine.close()

    async def invalidate(self):
        self.search_generation += 1
        self.search_cues.clear()
        self.windows.clear()
        self.qualified_cries.clear()
        self.served.clear()
        if self.task:
            task = self.task
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.task = self.active_camera = None
            self.active_refinement = None
        if self.cleanup_task:
            await asyncio.gather(self.cleanup_task, return_exceptions=True)
            self.cleanup_task = None
        await self.engine.close()
        self.last_camera = None
        self.error = None
        self.retry_after = 0

    def status(self):
        now = self.clock()
        live = [state for camera, state in self.windows.items()
                if 0 <= now - state.seen <= MAX_AGE and self._source_current(camera, state)]
        return dict(self.readiness(), state='reviewing' if self.task else 'deferred' if self.error else 'idle',
                    completed_windows=self.completed, skipped_windows=self.skipped, error=self.error,
                    camera_count=len(self.windows), parallel_requests=1, window_seconds=2,
                    progress=review_progress(live, now, REVIEW_MAX_AGE * max(1, len(live))),
                    raw_audio_stored=False, thresholds_calibrated=False,
                    cry_timeline_error=self.timeline.error if self.timeline is not None else None,
                    cry_timeline_dropped=self.timeline.dropped if self.timeline is not None else 0)

    async def close(self):
        self.closed = True
        try:
            await self.invalidate()
        finally:
            if self.timeline is not None:
                await self.timeline.close()
