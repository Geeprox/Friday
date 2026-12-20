"""将本机帧有效区间与断流回执按时间交叉，缺少依据时不推断连续覆盖。"""

from .embodied.frame_history import FRESH, MAX_SPANS, PREVIEW_FRESH, VIEWS, valid_number
from .embodied.care_regions import CARE_REGIONS


def _rows(rows, sampled, ttl, *, views):
    if not isinstance(rows, list) or len(rows) > MAX_SPANS:
        raise ValueError("invalid_spans")
    last = 0.
    for row in rows:
        if not isinstance(row, list) or len(row) != (4 if views else 2):
            raise ValueError("invalid_span")
        start, end = row[:2]
        if not (valid_number(start) and valid_number(end) and last <= start < end <= sampled + ttl
                and start <= sampled):
            raise ValueError("invalid_span_time")
        last = end
        if views:
            view, areas = row[2:]
            if view not in VIEWS or not isinstance(areas, dict) or any(
                    k not in CARE_REGIONS or v not in ("visible", "partial") for k, v in areas.items()):
                raise ValueError("invalid_view")
            yield start, end, view, areas if view == "usable" else {}
        else:
            yield start, end, "preview", {}


def split(history, start, end, gaps):
    """先核对遮蔽和采集中断，再按识别与预览的各自时限计算覆盖。"""
    changes = {start: {}, end: {}}

    def layer(rank, left, right, kind, areas):
        left, right = max(left, start), min(right, end)
        if left < right:
            changes.setdefault(left, {})[rank] = kind, areas
            changes.setdefault(right, {})[rank] = None

    if not isinstance(history, dict) or not valid_number(history.get("at")) or not start <= history["at"] <= end:
        raise ValueError("invalid_history_time")
    for rank, name, ttl in ((1, "preview", PREVIEW_FRESH), (2, "recognition", FRESH)):
        for span in _rows(history.get(name), history["at"], ttl, views=rank == 2):
            layer(rank, *span)
    cursor = start
    for gap in gaps:
        # 重连可能失败多次。各次收到的预览只在实际交付且未失效的区间有效。
        layer(3, max(cursor, gap.start), gap.end, "restarting", {})
        cursor = max(cursor, gap.end)
    if "tracking_since" in history:
        since = history["tracking_since"]
        if not valid_number(since) or since > history["at"]:
            raise ValueError("invalid_tracking_time")
    shutter_end = 0
    for left, right, _, _ in _rows(history.get("shutters", []), history["at"], 0, views=False):
        layer(4, left, right, "shutter", {})
        shutter_end = right
    if "shutter_since" in history:
        closed = history["shutter_since"]
        if not valid_number(closed) or not shutter_end <= closed <= history["at"]:
            raise ValueError("invalid_shutter_time")
        layer(4, closed, end, "shutter", {})
    active = {0: ("unseen", {})}
    parts = []
    left = start
    for right, events in sorted(changes.items()):
        if left < right:
            kind, areas = active[max(active)]
            if kind == "restarting" and 1 not in active:
                kind = "lost"
            if parts and parts[-1][2:] == (kind, areas):
                parts[-1] = (parts[-1][0], right, kind, areas)
            else:
                parts.append((left, right, kind, areas))
        for rank, value in events.items():
            if value is None:
                active.pop(rank, None)
            else:
                active[rank] = value
        left = right
    return parts


def recognition_gaps(parts, history, *, previously_recognizing, recognized_at_end, delayed_at_end):
    """只合并同一次采集中的识别缺口，保留画面时效和故障时长各自的依据。"""
    since = history.get("tracking_since")
    left = None
    entered = previously_recognizing
    for start, end, kind, _ in parts:
        if kind in VIEWS:
            if left is not None:
                yield left, start, True
            left = None
            entered = True
        elif kind == "preview" or (kind == "unseen" and since is not None and since <= start):
            if entered and left is None:
                left = start
        else:
            # 遮蔽、换源与采集重连均有独立的处理，不把恢复前的等待当作识别故障。
            left = None
            entered = False
    if left is not None and (recognized_at_end or delayed_at_end):
        yield left, end, recognized_at_end
