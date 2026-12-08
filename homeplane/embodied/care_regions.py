"""看护关键区域使用视角内的归一化坐标。"""

CARE_REGIONS = ("sleep", "play", "feeding_prep")
CRITICAL_REGIONS = {"sleep", "feeding_prep"}
REGION_SCAN_SECONDS = 45
REGION_FRESH_SECONDS = 90


def region_status(regions):
    return {row["kind"]: row["visibility"] for row in regions
            if row.get("kind") in CARE_REGIONS and row.get("visibility") in {"visible", "partial"}}


def valid_region_box(box):
    if not isinstance(box, (list, tuple)) or len(box) != 4 or not all(type(value) in (int, float) for value in box):
        return False
    left, top, right, bottom = box
    return 0 <= left < right <= 1 and 0 <= top < bottom <= 1


def motion_regions(points, regions):
    for region in regions:
        if region["visibility"] != "visible" or not valid_region_box(region["box"]):
            continue
        left, top, right, bottom = region["box"]
        inside = [(key, (x, y)) for key, (x, y) in points.items()
                  if left <= x <= right and top <= y <= bottom]
        if inside:
            yield region, inside
