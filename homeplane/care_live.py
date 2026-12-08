"""读取采集端已封存的短片。只从事件自身的镜头与时间取得原片。"""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from .archive_contracts import ArchiveSegmentRef, ArchiveTimeRange
from .archive_index import fingerprint
from .archive_worker import signature

CAMERA = re.compile(r"cam_[a-f0-9]{10}")
CONTEXT = re.compile(r"[a-f0-9]{64}")
CHUNK_NAME = re.compile(r"[a-f0-9]{32}_[0-9]{1,16}_[a-f0-9]{8}")
AUDIO = {None, "pcm_mulaw", "pcm_alaw", "opus"}
MEDIA_EXTS = {".mp4", ".mov", ".mkv"}


def overlaps(span, ranges):
    return any(span.start < gap.end and gap.start < span.end for gap in ranges)


def segment_times(meta):
    if not isinstance(meta, dict):
        return None
    start, end = meta.get("start_ms"), meta.get("end_ms")
    if (type(start) is int and type(end) is int and 0 < start < end < 253402300785000
            and end - start <= 120_000):
        return start, end


def read_segment(marker, event):
    if marker.is_symlink() or not CHUNK_NAME.fullmatch(marker.stem):
        return None
    with marker.open("rb") as f:
        meta = json.loads(f.read(4096))
    if not isinstance(meta, dict) or meta.get("camera") != event["camera"] or meta.get("context") != event["camera_source_context"]:
        return None
    if event.get("capture_session") is not None and event["capture_session"] != meta.get("session"):
        return None
    name, period = meta.get("name"), segment_times(meta)
    if (not isinstance(name, str) or name not in {marker.stem + ext for ext in MEDIA_EXTS}
            or not period or meta.get("video") not in ("h264", "hevc") or meta.get("audio") not in AUDIO):
        return None
    start, end = period
    media = marker.with_name(name)
    if not media.is_file() or media.is_symlink():
        return None
    info = media.stat()
    if info.st_size <= 0 or info.st_size != meta.get("size") or signature(info) != meta.get("signature"):
        return None
    span = ArchiveTimeRange(start=datetime.fromtimestamp(start / 1000, UTC),
                            end=datetime.fromtimestamp(end / 1000, UTC))
    path = f"{marker.parent.name}/{media.name}"
    return (ArchiveSegmentRef(
        media_ref=fingerprint(["friday-live", event["camera_source_context"], path, meta["signature"]]),
        camera_id=event["camera"], time_range=span, status="ready", reason="care_live_segment_sealed",
        file_signature=meta["signature"], size_bytes=info.st_size, audio_track=meta["audio"] is not None,
        codecs=[codec for codec in (meta["video"], meta["audio"]) if codec], simulated=False,
        time_basis="friday_capture_reception", completion_basis="sealed_live_segment",
    ), path)


def live_bindings(root, event, ranges):
    camera, context = event.get("camera"), event.get("camera_source_context")
    if (not ranges or not isinstance(camera, str) or not CAMERA.fullmatch(camera)
            or not isinstance(context, str) or not CONTEXT.fullmatch(context)):
        return []
    directory = root / camera
    if directory.is_symlink() or not directory.is_dir():
        return []
    bindings = []
    for marker in directory.glob("*.json"):
        try:
            candidate = read_segment(marker, event)
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
        if candidate and overlaps(candidate[0].time_range, ranges):
            bindings.append(candidate)
    return sorted(bindings, key=lambda entry: entry[0].time_range.start)


def live_directories(root):
    if root.is_dir() and not root.is_symlink():
        for entry in root.iterdir():
            if CAMERA.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
                yield entry


def earlier_live_window(root, cutoff):
    periods = []
    for camera in live_directories(root):
        for marker in camera.glob("*.json"):
            if (marker.is_symlink() or not CHUNK_NAME.fullmatch(marker.stem)
                    or int(marker.stem.split("_")[1]) / 1000 >= cutoff):
                continue
            try:
                with marker.open("rb") as file:
                    period = segment_times(json.loads(file.read(4096)))
                if period:
                    periods.append(period)
            except (OSError, ValueError):
                continue
    if periods:
        return min(start for start, _ in periods) / 1000, max(end for _, end in periods) / 1000


def prune_live(root, cutoff, protected):
    kept = {Path(source).with_suffix("").as_posix() for source in protected}
    for camera in live_directories(root):
        for path in camera.iterdir():
            stem = path.stem.lstrip(".")
            if (path.suffix not in MEDIA_EXTS | {".json", ".pending", ".receipt", ".opening"}
                    or f"{camera.name}/{stem}" in kept or not CHUNK_NAME.fullmatch(stem)
                    or path.is_symlink() or not path.is_file()):
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
