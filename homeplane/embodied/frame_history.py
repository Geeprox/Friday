"""短时帧回执。只保留合并后的有效区间，不持有画面或人物信息。"""

import math
from collections import deque

from .care_regions import CARE_REGIONS

FRESH = 1.5
PREVIEW_FRESH = 2.
# 覆盖一次正常采样和调度抖动。超出历史区间时，读取方只能记为未知。
HISTORY_SECONDS = 12
MAX_SPANS = 128
VIEWS = ("usable", "limited", "adjusting", "unknown")


def valid_number(value):
    return type(value) in (float, int) and 0 <= value < 1e12 and math.isfinite(value)


def _cut(rows, at):
    if rows and rows[-1][1] > at:
        rows[-1][1] = at
        if rows[-1][0] >= at:
            rows.pop()


def _append(rows, at, end, *fields):
    if rows and rows[-1][1] >= at and rows[-1][2:] == list(fields):
        rows[-1][1] = end
    else:
        _cut(rows, at)
        rows.append([at, end, *fields])


class FrameHistory:
    def __init__(self):
        self.preview = deque(maxlen=MAX_SPANS)
        self.recognition = deque(maxlen=MAX_SPANS)
        self.shutters = deque(maxlen=MAX_SPANS)
        self.closed_at = None
        self.tracking_since = None
        self.last = 0.
        self.received = -1.

    def _advance(self, now):
        if now < self.last:
            self.preview.clear()
            self.recognition.clear()
            self.shutters.clear()
            self.closed_at = None
            self.tracking_since = None
            self.received = -1.
        self.last = now

    def shutter(self, now, closed):
        """仅记录已确认的遮蔽边界。重新探测本身不代表镜头已开启。"""
        self._advance(now)
        if closed:
            if self.closed_at is None:
                self.closed_at = now
            self.clear(now)
        elif self.closed_at is not None:
            if self.closed_at < now:
                _append(self.shutters, self.closed_at, now)
            self.closed_at = None

    def clear(self, now, *, preview=True):
        self._advance(now)
        _cut(self.recognition, now)
        if preview:
            _cut(self.preview, now)
            self.tracking_since = None
            self.received = -1.

    def show(self, now, stamp):
        self._advance(now)
        if self.closed_at is None and valid_number(stamp) and 0 <= now - stamp < PREVIEW_FRESH:
            _append(self.preview, now, stamp + PREVIEW_FRESH)

    def publish(self, now, stamp, view, regions):
        self._advance(now)
        if (self.closed_at is not None or not valid_number(stamp)
                or not 0 <= now - stamp < FRESH or stamp <= self.received):
            return False
        self.received = stamp
        if self.tracking_since is None:
            self.tracking_since = now
        if view not in VIEWS:
            view = "unknown"
        areas = {k: regions[k] for k in CARE_REGIONS if regions.get(k) in ("visible", "partial")} if (
            view == "usable" and isinstance(regions, dict)) else {}
        # 起点不能早于结果交付，截止时间始终依据原帧接收时刻。
        _append(self.recognition, now, stamp + FRESH, view, areas)
        return True

    def moving(self, now):
        self._advance(now)
        if self.recognition and self.recognition[-1][1] > now:
            _append(self.recognition, now, self.recognition[-1][1], "adjusting", {})

    def snapshot(self, now):
        self._advance(now)
        def recent(rows):
            while rows and rows[0][1] <= now - HISTORY_SECONDS:
                rows.popleft()
            return [row.copy() for row in rows]
        result = dict(at=now, preview=recent(self.preview), recognition=recent(self.recognition))
        if self.tracking_since is not None:
            result["tracking_since"] = self.tracking_since
        if spans := recent(self.shutters):
            result["shutters"] = spans
        if self.closed_at is not None:
            result["shutter_since"] = self.closed_at
        return result
