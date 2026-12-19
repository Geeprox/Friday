"""用受控的同源画面模拟巡航动作，覆盖重启、超界和无运动。"""

import json

import pytest

from homeplane.embodied.camera_director import CameraDirector
from homeplane.embodied.camera_patrol import CameraPatrol


def frame(timestamp, x=.5, y=.5, *, visible=True, revision='b' * 24):
    matrix = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))
    return dict(status='live', tracking_current=True, scene_visible=visible, session_id='synthetic',
                _local_received=timestamp, _patrol_view=('room', matrix, timestamp), people=[],
                room_coverage=dict(state='covered', revision=revision, pose_reference=revision,
                                   pose=[x, y], overlap=.9, at=timestamp, preset=1))


def teach(patrol):
    patrol.dispatched(frame(1), 1, 'right', automatic=False)
    patrol.observe(frame(3, .62), 3)
    patrol.observe(frame(3.5, .62), 3.5)


def test_patrol_only_dispatches_previously_visible_steps(tmp_path):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    with pytest.raises(RuntimeError, match='camera_view_limit'):
        patrol.dispatched(frame(1), 1, 'right', automatic=True)
    teach(patrol)
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    director = CameraDirector(patrol=patrol)
    director.apply_mode('cruise', 1)
    sample = frame(10)
    assert director._patrol(sample, 10) == 'right'
    assert director.decision_current(sample, 10, 'right')
    assert not director.decision_current(frame(10, visible=False), 10, 'right')
    assert not director.decision_current(frame(10, revision='c' * 24), 10, 'right')
    assert not director.decision_current(sample, 12, 'right')
    patrol.dispatched(sample, 10, 'right', automatic=True)
    # 中断或断电时，失败前的转向凭据不能被下个进程取用。
    assert not CameraPatrol(tmp_path, 'a' * 64).permits(frame(11), 11, 'right')
    patrol.observe(frame(12, .62), 12)
    patrol.observe(frame(12.5, .62), 12.5)
    assert patrol.permits(frame(13), 13, 'right')
    assert not patrol.permits(frame(13, .62), 13, 'right')
    assert not CameraPatrol(tmp_path, 'c' * 64).permits(frame(13), 13, 'right')


@pytest.mark.parametrize('target', [.5, .70, .96])
def test_unexpected_direction_or_end_stop_cannot_be_repeated(tmp_path, target):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    teach(patrol)
    patrol.dispatched(frame(10), 10, 'right', automatic=True)
    patrol.observe(frame(12, target), 12)
    patrol.observe(frame(13, target), 13)
    patrol.observe(frame(19, target), 19)
    assert patrol.route(frame(20), 20, 'right') is None
    assert not CameraPatrol(tmp_path, 'a' * 64).permits(frame(20), 20, 'right')


def test_dense_feedback_and_manual_end_stop(tmp_path):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    patrol.dispatched(frame(1), 1, 'right', automatic=False)
    for t in (2.1, 2.2, 2.3, 2.4, 2.5):
        patrol.observe(frame(t, .62), t)
    assert patrol.permits(frame(3), 3, 'right')
    patrol.dispatched(frame(3), 3, 'right', automatic=False)
    with pytest.raises(RuntimeError, match='camera_view_limit'):
        patrol.dispatched(frame(4), 4, 'right', automatic=False)
    for t in (4.2, 4.7):
        patrol.observe(frame(t), t)
    assert not CameraPatrol(tmp_path, 'a' * 64).permits(frame(5), 5, 'right')
    for sample in (frame(15), frame(15, visible=False)):
        with pytest.raises(RuntimeError, match='camera_view_limit'):
            patrol.dispatched(sample, 15, 'right', automatic=False)
    patrol.dispatched(frame(16), 16, 'left', automatic=False)
    patrol.observe(frame(18, .38), 18)
    patrol.observe(frame(18.5, .38), 18.5)
    patrol.dispatched(frame(19, .38), 19, 'right', automatic=False)


def test_manual_reverse_does_not_wait_for_end_stop(tmp_path):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    patrol.dispatched(frame(1), 1, 'right', automatic=False)
    patrol.dispatched(frame(2), 2, 'left', automatic=False)
    assert patrol.movement.direction == 'left'


def test_no_motion_survives_reconnect_and_process_restart(tmp_path):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    teach(patrol)
    for start, x in ((10, .5), (20, .7)):
        patrol.dispatched(frame(start, x), start, 'right', automatic=False)
        for t in (start + 2, start + 2.5):
            patrol.observe(frame(t, x), t)
    restored = CameraPatrol(tmp_path, 'a' * 64)
    for owner in (patrol, restored):
        for x in (.501, .7):
            sample = dict(frame(32, x), session_id='reconnected')
            assert not owner.permits(sample, 32, 'right')
            with pytest.raises(RuntimeError, match='camera_view_limit'):
                owner.dispatched(sample, 32, 'right', automatic=False)
        with pytest.raises(RuntimeError, match='camera_view_limit'):
            owner.dispatched(frame(33, visible=False), 33, 'right', automatic=False)
        owner.dispatched(frame(34), 34, 'left', automatic=False)
    # 更换设备或定位参考时不复用旧位置。
    CameraPatrol(tmp_path, 'd' * 64).dispatched(frame(35), 35, 'right', automatic=False)
    CameraPatrol(tmp_path, 'a' * 64).dispatched(frame(36, revision='c' * 24), 36, 'right', automatic=False)


def test_legacy_route_is_readable_but_invalid_stops_invalidate_automatic_paths(tmp_path):
    patrol = CameraPatrol(tmp_path, 'a' * 64)
    teach(patrol)
    doc = json.loads(patrol.path.read_text())
    legacy = dict(doc, version=1)
    del legacy['stops']
    patrol.path.write_text(json.dumps(legacy))
    assert CameraPatrol(tmp_path, 'a' * 64).permits(frame(10), 10, 'right')
    for invalid in (None, {}, '', [['invalid', 'right', [.5, .5]]], [[doc['edges'][0]['reference'], 'up', [1, 2]]]):
        patrol.path.write_text(json.dumps(dict(doc, stops=invalid)))
        assert not CameraPatrol(tmp_path, 'a' * 64).permits(frame(10), 10, 'right')
