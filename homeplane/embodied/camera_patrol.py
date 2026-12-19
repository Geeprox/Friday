"""只允许同一摄像头沿曾由实际画面确认的转向移动。"""

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat

from .camera_state import atomic


AXES = {'right': (0, 1), 'left': (0, -1), 'down': (1, 1), 'up': (1, -1)}
MAX_EDGES = 24
MATCH_RADIUS = .018


@dataclass(frozen=True)
class Position:
    reference: str
    coordinates: tuple[float, float]
    observed: float
    session: str


@dataclass(frozen=True)
class Edge:
    reference: str
    direction: str
    start: tuple[float, float]
    end: tuple[float, float]

    def __post_init__(self):
        if (not re.fullmatch('[a-f0-9]{24}:[a-f0-9]{24}', self.reference)
                or self.direction not in AXES or not valid_coordinates(self.start)
                or not valid_coordinates(self.end) or not moves_toward(self.start, self.end, self.direction)):
            raise ValueError('invalid_camera_patrol_edge')


@dataclass
class Movement:
    origin: Position
    direction: str
    sent: float
    expected: Edge | None
    candidate: Position | None = None


def valid_coordinates(values):
    return len(values) == 2 and all(type(v) in (int, float) and .12 <= v <= .88 for v in values)


def moves_toward(origin, destination, direction):
    axis, sign = AXES[direction]
    offset = tuple(b - a for a, b in zip(origin, destination))
    step = offset[axis] * sign
    return .035 <= step <= .32 and abs(offset[1 - axis]) <= .5 * step


def visible_position(sample, now):
    reference = sample.get('room_coverage') or {}
    captured, observed = sample.get('_local_received'), reference.get('at')
    pose, session = reference.get('pose'), sample.get('session_id')
    if (sample.get('status') != 'live' or sample.get('scene_visible') is not True
            or sample.get('tracking_current') is not True or sample.get('_patrol_view') is None
            or not isinstance(session, str) or not session or reference.get('state') != 'covered'
            or type(reference.get('overlap')) not in (int, float) or not .65 <= reference['overlap'] <= 1
            or type(captured) not in (float, int) or not 0 <= now - captured <= 1.5
            or type(observed) not in (float, int) or not 0 <= now - observed <= 1.5
            or not isinstance(pose, (tuple, list)) or not valid_coordinates(pose)):
        return None
    basis = f"{reference.get('revision')}:{reference.get('pose_reference')}"
    if not re.fullmatch('[a-f0-9]{24}:[a-f0-9]{24}', basis):
        return None
    return Position(basis, tuple(pose), observed, session)


class CameraPatrol:
    def __init__(self, directory, source):
        self.path = Path(directory) / 'verified-patrol.json'
        self.source = source
        self.edges, self.stops = self._load()
        self.movement = None

    def _load(self):
        if not isinstance(self.source, str) or not re.fullmatch('[a-f0-9]{64}', self.source):
            return [], []
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or not 0 < info.st_size <= 16384):
                    return [], []
                document = json.load(handle)
            version = document['version']
            if (document['source'] != self.source or type(version) is not int or version not in (1, 2)
                    or not isinstance(document['edges'], list) or len(document['edges']) > MAX_EDGES):
                return [], []
            rows = document['stops'] if version == 2 else []
            if not isinstance(rows, list) or len(rows) > MAX_EDGES:
                return [], []
            stops = []
            for reference, direction, coordinates in rows:
                if (direction not in AXES or not valid_coordinates(coordinates)
                        or not re.fullmatch('[a-f0-9]{24}:[a-f0-9]{24}', reference)):
                    return [], []
                stops.append((reference, direction, tuple(coordinates)))
            return [Edge(row['reference'], row['direction'], tuple(row['start']), tuple(row['end']))
                    for row in document['edges']], stops
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return [], []

    def _persist(self):
        if self.source is None:
            return False
        try:
            atomic(self.path, dict(version=2, source=self.source, stops=self.stops, edges=[
                dict(reference=e.reference, direction=e.direction, start=e.start, end=e.end) for e in self.edges]))
        except OSError:
            return False
        return True

    def _stopped(self, position, direction):
        # 位置随定位参考解释，采集会话重建不会改变同一参考的坐标系。
        return any(d == direction and (position is None or (
            ref == position.reference and math.dist(xy, position.coordinates) <= MATCH_RADIUS))
            for ref, d, xy in self.stops)

    def _edge(self, position, direction):
        if position is None or self.movement is not None or self._stopped(position, direction):
            return None
        matches = [edge for edge in self.edges if edge.reference == position.reference
                   and edge.direction == direction and math.dist(edge.start, position.coordinates) <= MATCH_RADIUS]
        return matches[0] if len(matches) == 1 else None

    def permits(self, sample, now, direction):
        return self._edge(visible_position(sample, now), direction) is not None

    def route(self, sample, now, preferred):
        position = visible_position(sample, now)
        return next((direction for direction in dict.fromkeys((preferred, *AXES))
                     if self._edge(position, direction) is not None), None)

    def dispatched(self, sample, now, direction, *, automatic):
        position = visible_position(sample, now)
        # 同一位置已经出现稳定的无位移反馈，不能仅靠等待就再次向外推。
        if self._stopped(position, direction):
            raise RuntimeError('camera_view_limit')
        # 手动同向连按也要等视觉反馈。反向退出可以立即中止上一动作。
        if not automatic and self.movement is not None:
            if self.movement.direction == direction and 0 <= now - self.movement.sent <= 8:
                raise RuntimeError('camera_view_limit')
            self.movement = None
        edge = self._edge(position, direction)
        if automatic and edge is None:
            raise RuntimeError('camera_view_limit')
        if edge is not None:
            # 派发前取下这一条。采集重启时没有成功反馈，旧转向也不会重试。
            self.edges.remove(edge)
            if not self._persist():
                raise RuntimeError('camera_view_limit')
        self.movement = Movement(position, direction, now, edge if automatic else None) if position else None

    def observe(self, sample, now):
        move = self.movement
        if move is None:
            return
        if now - move.sent > 8 or (sample.get('session_id') or move.origin.session) != move.origin.session:
            self.movement = None
            return
        position = visible_position(sample, now)
        if position is None or position.observed <= move.sent + 1.0:
            return
        if position.reference != move.origin.reference:
            return
        prior = move.candidate
        # 以稳定段首帧计时，避免高帧率下总用相邻两帧比较、永远无法确认。
        if prior is not None and position.observed <= prior.observed:
            return
        if prior is None or math.dist(prior.coordinates, position.coordinates) > MATCH_RADIUS:
            move.candidate = position
            return
        if position.observed - prior.observed < .35:
            return
        self.movement = None
        if math.dist(move.origin.coordinates, position.coordinates) <= MATCH_RADIUS:
            self.stops.append((move.origin.reference, move.direction, move.origin.coordinates))
            self.stops = self.stops[-MAX_EDGES:]
            # 清除与新限位重叠的旧起点，避免定位抖动再次触发同向自动移动。
            self.edges = [edge for edge in self.edges if edge.reference != move.origin.reference
                          or edge.direction != move.direction
                          or math.dist(edge.start, move.origin.coordinates) > 2 * MATCH_RADIUS]
            self._persist()
            return
        if not moves_toward(move.origin.coordinates, position.coordinates, move.direction):
            return
        if move.expected is not None and math.dist(position.coordinates, move.expected.end) > MATCH_RADIUS:
            return
        edge = move.expected or Edge(move.origin.reference, move.direction, move.origin.coordinates, position.coordinates)
        self.edges = [item for item in self.edges if item.reference != edge.reference or item.direction != edge.direction
                      or math.dist(item.start, edge.start) > 2 * MATCH_RADIUS][-(MAX_EDGES - 1):]
        self.edges.append(edge)
        self._persist()
