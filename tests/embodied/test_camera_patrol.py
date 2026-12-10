"""用受控的同源画面模拟巡航动作，覆盖重启、超界和无运动。"""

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
