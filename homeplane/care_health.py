"""从覆盖采样保留可核对的中断、状态变化和恢复记录。"""

SERVICE = ("service", "")
SERVICE_NAME = "本机感知服务"
SAMPLER = ("sampler", "")
SAMPLER_NAME = "看护覆盖记录"
CAMERA_FAULT = {
    "stream_stale": "camera",
    "stream_unavailable": "camera",
    "stream_waiting": "waiting",
    "recognition_delayed": "recognition",
    "worker_unreadable": "unreadable",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS care_faults (
    camera TEXT NOT NULL, source TEXT NOT NULL, started REAL NOT NULL, name TEXT NOT NULL,
    initial TEXT NOT NULL, latest TEXT NOT NULL, observed REAL NOT NULL,
    confirmed_seconds REAL NOT NULL DEFAULT 0, ended REAL, outcome TEXT,
    PRIMARY KEY(camera,source,started)
);
CREATE UNIQUE INDEX IF NOT EXISTS care_fault_open ON care_faults(camera,source) WHERE ended IS NULL;
CREATE INDEX IF NOT EXISTS care_fault_completed ON care_faults(ended);
"""


def _finish(db, row, at, outcome, previous, elapsed):
    duration = elapsed if row["observed"] == previous else 0
    db.execute("""
        UPDATE care_faults SET ended=?,outcome=?,confirmed_seconds=confirmed_seconds+?
        WHERE camera=? AND source=? AND ended IS NULL
    """, (at, outcome, duration, row["camera"], row["source"]))


def _observe(db, key, name, category, active, at, previous, elapsed, capture_start=None):
    if active is None:
        started = at if capture_start is None else capture_start
        db.execute("""
            INSERT INTO care_faults(camera,source,started,name,initial,latest,observed,confirmed_seconds)
            VALUES(?,?,?,?,?,?,?,?)
        """, (*key, started, name, category, category, at, at - started))
    else:
        duration = elapsed if active["observed"] == previous else 0
        confirmed = max(0., at - max(active["started"], capture_start)) if capture_start is not None else 0.
        db.execute("""
            UPDATE care_faults SET name=?,latest=?,observed=?,confirmed_seconds=MAX(confirmed_seconds+?,?)
            WHERE camera=? AND source=? AND ended IS NULL
        """, (name, category, at, duration, confirmed, *key))


def _recovered_capture(db, key, name, prior, start, end, category):
    if prior is None or prior["started"] >= end:
        record_closed_interval(db, key, name, category, start, end, "recovered")
        return prior
    # 保持故障的开始键，已经排队或送达的提醒继续关联同一条恢复记录。
    tail = max(0., end - max(start, prior["observed"]))
    confirmed = end - max(start, prior["started"])
    db.execute("""
        UPDATE care_faults SET name=?,latest=?,observed=?,ended=?,outcome='recovered',
          confirmed_seconds=MAX(confirmed_seconds+?,?)
        WHERE camera=? AND source=? AND ended IS NULL
    """, (name, category, end, end, tail, confirmed, *key))
    return None


def observe_faults(db, status, signals, at, previous, elapsed, captures):
    active = {(row["camera"], row["source"]): row for row in
              db.execute("SELECT * FROM care_faults WHERE ended IS NULL")}
    service = active.pop(SERVICE, None)
    for key, row in active.items():
        if key not in signals:
            _finish(db, row, at, "source_changed", previous, elapsed)

    paused = all(signal.feed == "paused" for _, signal in signals.values())
    recognized = any(signal.feed == "live" and signal.recognition == "running"
                     for _, signal in signals.values())
    unresponsive = all(signal.reason == "worker_unreadable" for _, signal in signals.values())
    stopped = not status.get("owned") and status.get("state") in ("stopped", "restore_pending")
    service_kind = None
    if not paused:
        if stopped or unresponsive:
            service_kind = "service" if stopped else "service_unreadable"
        elif service is not None and not recognized:
            # 重启时状态接口先响应。首次读到新鲜识别之前，沿用本次服务中断。
            service_kind = service["latest"]

    if service_kind is not None:
        _observe(db, SERVICE, SERVICE_NAME, service_kind, service, at, previous, elapsed)
        for key, (_, signal) in signals.items():
            prior = active.get(key)
            if prior is not None and signal.feed == "paused":
                _finish(db, prior, at, "paused", previous, elapsed)
        return
    if service is not None:
        _finish(db, service, at, "paused" if paused else "recovered", previous, elapsed)

    for key, (name, signal) in signals.items():
        prior = active.get(key)
        evidence = captures[key]
        for gap in evidence.completed:
            prior = _recovered_capture(db, key, name, prior, gap.start, gap.end, gap.category)
        capture_start = evidence.active.start if evidence.active is not None else None
        category = evidence.active.category if capture_start is not None else CAMERA_FAULT.get(signal.reason)
        if category is not None:
            _observe(db, key, name, category, prior, at, previous, elapsed, capture_start)
        elif prior is not None:
            answer = "paused" if signal.feed == "paused" else "recovered"
            _finish(db, prior, at, answer, previous, elapsed)


def record_closed_interval(db, key, name, category, start, end, outcome):
    db.execute("""
        INSERT OR IGNORE INTO care_faults
        (camera,source,started,name,initial,latest,observed,confirmed_seconds,ended,outcome)
        VALUES(?,?,?,?,?,?,?,?,?,?)
    """, (*key, start, name, category, category, end, end - start, end, outcome))


def notifications(db, now, oldest_active, minimum, finished_after):
    return [dict(id=row["camera"], type=row["initial"], start=row["started"], name=row["name"],
                 recovered_at=row["ended"])
            for row in db.execute("""
                SELECT f.* FROM care_faults f WHERE f.confirmed_seconds>=? AND (
                  (f.ended IS NULL AND f.observed BETWEEN ? AND ? AND
                   (f.camera='service' OR NOT EXISTS (
                     SELECT 1 FROM care_faults s WHERE s.camera='service' AND s.source='' AND s.ended IS NULL
                   )))
                  OR (f.outcome IN ('recovered','sampling_resumed') AND f.ended BETWEEN ? AND ?)
                ) ORDER BY f.started,f.camera
            """, (minimum, oldest_active, now, finished_after, now))]


def report_faults(db, start, through):
    rows = db.execute("""
        SELECT * FROM care_faults WHERE started<? AND (ended IS NULL OR ended>?)
        ORDER BY started,camera
    """, (through, start))
    result = []
    for row in rows:
        ended = row["ended"]
        if ended is not None and ended > through and row["initial"] != "sampling":
            ended = None
        result.append(dict(name=row["name"], type=row["initial"], latest_type=row["latest"], started_at=row["started"],
                           ended_at=ended, outcome=row["outcome"] if ended is not None else None))
    return result
