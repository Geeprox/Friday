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
    """同一时刻以采集中断、识别、预览的顺序判定；没有帧的区间单列。"""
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
        received = gap.preview_at if gap.preview_at is not None else gap.end
        layer(3, max(cursor, gap.start), received, "lost", {})
        layer(3, max(cursor, received), gap.end, "restarting", {})
        cursor = max(cursor, gap.end)
    active = {0: ("unseen", {})}
    parts = []
    left = start
    for right, events in sorted(changes.items()):
        if left < right:
            kind, areas = active[max(active)]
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
