"""把本机看护记录放入可重试的通知队列，独立于采集、识别和留档。"""

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from typing import Literal
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .care_channels import CareChannels, Target, checked_credential
from .care_slack import DeliveryReceipt
from .care_video import make_telegram_preview, preview_source
from .embodied.camera_event_focus import PRIORITY
from .embodied.safety_storage import SafetyStorageBusy
from .intelligence.settings import atomic_json

LOGGER = logging.getLogger(__name__)
LABELS = dict(fall="疑似跌倒", possible_fall="疑似跌落", face_obscured="面部遮挡待核对",
              rapid_movement="快速搬动待核对", prone_posture="疑似趴卧", crying="疑似哭声", rollover="观察到自主翻身",
              mouth_nose_covered="宝宝口鼻疑似被盖住", unidentified_item_added="喂养容器疑似加入不明物品",
              feeding="观察到喂养", diaper_change="观察到更换尿布", soothing="观察到安抚动作")


FAULT_DETAILS = {
    "camera": "镜头画面持续中断。",
    "recognition": "镜头识别持续中断。可在日报核对画面和识别状态。",
    "waiting": "镜头持续等不到新画面。",
    "unreadable": "镜头状态持续无法确认。",
    "service": "本机感知服务中断。",
    "service_unreadable": "持续无法读取本机感知状态。",
}


def duration_brief(seconds):
    return f"{round(seconds)} 秒" if seconds < 60 else f"{int(seconds // 60)} 分钟"


def daily_text(report, day):
    lines = ["看护日报 · " + day.isoformat()]
    if report["observation_state"] == "unavailable":
        lines.append("观察记录暂不可用。")
    if report.get("storage_error"):
        lines.append("覆盖记录部分时段暂不可用。")
    crying = report.get("crying_timeline", {})
    if crying.get("state") == "observed":
        lines.append(f"观察到婴儿哭声开始 {crying['started_count']} 次 · "
                     f"累计约 {round(crying['observed_seconds'])} 秒 · "
                     f"声音分析覆盖 {round(crying['analyzed_seconds'])} 秒")
        if related := sum(bool(item.get("care", {}).get("action")) for item in crying.get("episodes", ())):
            lines.append(f"其中 {related} 段有同一镜头的照护画面可查。")
    elif crying.get("state") in {"no_audio", "unavailable"}:
        lines.append("当天暂无声音分析记录。" if crying["state"] == "no_audio" else "声音分析记录暂不可用。")
    if report["counts"]:
        lines.append(" · ".join(f"{LABELS.get(kind, kind)} {count} {'次' if kind == 'rollover' else '条'}"
                                for kind, count in report["counts"].items()))
    elif report["observation_state"] == "recorded" and not report.get("pending_priority_reviews"):
        lines.append("暂无已记录的看护候选。")
    if pending := report.get("pending_priority_reviews"):
        lines.append(f"重点观察 {pending} 条待复核。")
    supplemental = report.get("supplemental") or {}
    if supplemental.get("messages"):
        lines.append(f"微信群补充记录 {len(supplemental['messages'])} 条，详见工作台。")
    if supplemental.get("storage_error") or any(
            source["state"] in {"partial", "unavailable"} for source in supplemental.get("sources", ())):
        lines.append("部分微信群消息暂不可读。")
    for camera in report["cameras"]:
        seconds = camera["usable_seconds"]
        coverage = f"{int(seconds // 3600)} 小时 {int(seconds // 60) % 60} 分钟"
        lines.append(f"{camera['name']}  可观察 {coverage}")
    area_labels = dict(sleep="婴儿床", play="活动区", feeding_prep="冲奶区")
    for area in report.get("areas", ()):
        label = area_labels[area["kind"]]
        if area["visible_seconds"] or area["limited_seconds"]:
            parts = [f"{label}可观察 {duration_brief(area['visible_seconds'])}"]
            if area["limited_seconds"]:
                parts.append(f"部分可见 {duration_brief(area['limited_seconds'])}")
            if area["unverified_seconds"]:
                parts.append(f"待确认 {duration_brief(area['unverified_seconds'])}")
            lines.append(" · ".join(parts))
        else:
            lines.append(f"{label}暂无已确认的区域覆盖。")
    rows = report.get("interruptions", ())
    interruptions = [row for row in rows if row["type"] != "sampling"]
    if gaps := len(rows) - len(interruptions):
        lines.append(f"看护覆盖记录缺口 {gaps} 次。")
    if interruptions:
        restored = sum(row["outcome"] == "recovered" for row in interruptions)
        active = sum(row["outcome"] is None for row in interruptions)
        lines.append(f"记录中断 {len(interruptions)} 次 · 确认恢复 {restored} 次 · 待确认恢复 {active} 次")
    unavailable = sum(row["unsampled_seconds"] > 60 for row in report["cameras"])
    if unavailable:
        lines.append(f"{unavailable} 路有待核对的覆盖区间。")
    return "\n".join(lines)


def message_body(text, url, reply_to=None):
    return json.dumps(dict(text=text, url=url, reply_to=reply_to), ensure_ascii=False)


class DeliverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slack_channel: str | None = Field(default=None, pattern=r"^[CDG][A-Z0-9]{7,31}$")
    wecom_group: str | None = Field(default=None, min_length=1, max_length=80)
    telegram_chat: str | None = Field(default=None, pattern=r"^(?:-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32})$")
    telegram_video: bool = False
    notion_data_source: str | None = None
    notion_title_property: str = Field(default="名称", min_length=1, max_length=100)
    enabled: bool = False
    report_at: wall_time = wall_time(8)
    alerts: bool = True
    daily: bool = True
    fault_after_seconds: int = Field(default=120, gt=0)
    open_url: str | None = None
    request_acknowledgment: set[Literal["fall", "possible_fall", "face_obscured", "rapid_movement",
                                        "mouth_nose_covered", "unidentified_item_added"]] = Field(default_factory=set)

    @field_validator("notion_data_source")
    @classmethod
    def notion_source(cls, value):
        return str(uuid.UUID(value)) if value else None

    def targets(self):
        destinations = []
        for kind, address in (
            ("slack", self.slack_channel), ("wecom", self.wecom_group),
            ("telegram", self.telegram_chat), ("notion", self.notion_data_source),
            ("telegram_video", self.telegram_chat if self.telegram_video and self.alerts else None),
        ):
            if address:
                destinations.append(Target(kind, address))
        return destinations

    @field_validator("open_url")
    @classmethod
    def console_url(cls, value):
        if value is not None:
            parts = urlsplit(value)
            if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                    or parts.fragment or any(char in value for char in "<>| \r\n\t")):
                raise ValueError("填写家庭可访问的 Friday HTTPS 地址")
        return value

    @field_validator("report_at")
    @classmethod
    def local_time(cls, value):
        if value.tzinfo is not None:
            raise ValueError("日报时刻使用家庭当地时间")
        return value

    def link(self, day, event_id=None):
        if not self.open_url:
            return None
        parts = urlsplit(self.open_url)
        query = {"day": day}
        if event_id:
            query["event"] = event_id
        return urlunsplit(parts._replace(fragment="care?" + urlencode(query)))


class CareDelivery:
    def __init__(self, directory, daily, timezone, *, clock=time.time, client=None, credentials=None):
        self.path = directory / "care-notifications.json"
        self.credential_path = directory / "credentials/care"
        self.daily, self.timezone, self.clock = daily, timezone, clock
        self.client = client
        self.own_client = client is None
        self.credentials = credentials
        self.channels = CareChannels()
        self.tasks = []
        self.admitted = None
        self.inflight = {}
        self.report_refreshes = {}
        self.failed_operations = set()
        self.settings_problem = None
        path = directory / "care-notifications.sqlite"
        self.db = sqlite3.connect(path, timeout=0.5, check_same_thread=False)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS care_destinations (
                channel TEXT PRIMARY KEY, activated REAL NOT NULL, alerts_through INTEGER NOT NULL DEFAULT 0,
                hold_until REAL NOT NULL DEFAULT 0, summary_through TEXT, faults_through REAL
            );
            CREATE TABLE IF NOT EXISTS care_messages (
                channel TEXT NOT NULL, ref TEXT NOT NULL, priority INTEGER NOT NULL, occurred REAL NOT NULL,
                content TEXT NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                claim TEXT, lease REAL NOT NULL DEFAULT 0, sent REAL, withdrawn REAL, remote_id TEXT,
                problem TEXT, uncertain INTEGER NOT NULL DEFAULT 0, next_content TEXT,
                dispatched INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(channel, ref)
            );
            CREATE INDEX IF NOT EXISTS care_messages_due ON care_messages(channel, sent, due, lease);
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if "faults_through" not in {col[1] for col in self.db.execute("PRAGMA table_info(care_destinations)")}:
                self.db.execute("ALTER TABLE care_destinations ADD COLUMN faults_through REAL")
            columns = {col[1] for col in self.db.execute("PRAGMA table_info(care_messages)")}
            if "next_content" not in columns:
                self.db.execute("ALTER TABLE care_messages ADD COLUMN next_content TEXT")
            if "dispatched" not in columns:
                self.db.execute("ALTER TABLE care_messages ADD COLUMN dispatched INTEGER NOT NULL DEFAULT 0")
                # 旧版队列的未决申领可能已发出请求，首次恢复时沿用原正文。
                self.db.execute("""
                    UPDATE care_messages SET dispatched=1
                    WHERE claim IS NOT NULL AND sent IS NULL AND withdrawn IS NULL
                """)

    def _read_token(self, target):
        kind = target.credential
        if kind == "slack" and self.credentials is not None:
            return self.credentials()
        setting = "FRIDAY_CARE_WECOM_WEBHOOK" if kind == "wecom" else f"FRIDAY_CARE_{kind.upper()}_TOKEN"
        token = os.environ.get(setting)
        if not token:
            try:
                token = (self.credential_path / kind).read_text().strip()
            except OSError:
                return None
        return checked_credential(kind, token)

    def configuration(self):
        try:
            return DeliverySettings.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return DeliverySettings()
        except (OSError, ValueError):
            raise ValueError("notification_settings_invalid") from None

    def configure(self, selection):
        atomic_json(self.path, selection.model_dump(mode="json"))
        self.settings_problem = None
        return selection

    def settings(self):
        try:
            config = self.configuration()
        except ValueError as exc:
            self.settings_problem = str(exc)
            return None
        self.settings_problem = None
        return config if config.enabled else None

    def start(self, admitted):
        if self.tasks:
            return
        self.admitted = admitted
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=httpx.Timeout(6, connect=3), follow_redirects=False)
        self.tasks = [
            asyncio.create_task(self._loop(self.collect_alerts, admitted, 5), name="friday-care-notify-alerts"),
            asyncio.create_task(self._loop(self.collect_reports, admitted, 5), name="friday-care-notify-reports"),
            asyncio.create_task(self._loop(self._dispatch, admitted, 1), name="friday-care-notify-send"),
        ]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        sending = tuple(self.inflight.values())
        for task in sending:
            task.cancel()
        await asyncio.gather(*sending, return_exceptions=True)
        if self.own_client and self.client is not None:
            await self.client.aclose()
        self.db.close()

    async def _loop(self, operation, admitted, period):
        while True:
            try:
                config = self.settings() if admitted() else None
                if config is not None:
                    await operation(config)
            except (OSError, sqlite3.Error, SafetyStorageBusy, httpx.HTTPError, ValueError):
                if operation not in self.failed_operations:
                    LOGGER.warning("看护通知队列暂不可用，稍后重试。")
                self.failed_operations.add(operation)
            else:
                self.failed_operations.discard(operation)
            await asyncio.sleep(period)

    def _destination_state(self, target, now):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO care_destinations (channel,activated) VALUES (?,?)",
                            (target.queue, now))
        return self.db.execute("SELECT * FROM care_destinations WHERE channel=?", (target.queue,)).fetchone()

    async def collect_alerts(self, config):
        if not config.alerts:
            return
        now, timezone = self.clock(), await self.timezone()
        for target in config.targets():
            if target.kind == "notion":
                continue
            state = self._destination_state(target, now)
            if target.kind == "telegram_video":
                self._queue_previews(config, target, timezone, now)
            else:
                await self._collect_event_alerts(config, timezone, state, now)
                self._collect_faults(config, timezone, state, now)

    async def collect_reports(self, config):
        if not config.daily:
            return
        now, timezone = self.clock(), await self.timezone()
        for target in config.targets():
            if target.kind != "telegram_video":
                state = self._destination_state(target, now)
                await self._collect_daily(config, timezone, state, now)

    async def _collect_event_alerts(self, config, timezone, state, now):
        originals = self.daily.originals
        if originals.recordings is None:
            return
        channel = state["channel"]
        alerts = await originals.storage_io.call(
            originals.recordings.store.care_alerts, state["alerts_through"], state["activated"]
        )
        with self.db:
            for _, event in alerts:
                captured = datetime.fromtimestamp(event["captured"], timezone)
                kind = event["kind"]
                title = "看护提醒 · " + LABELS[kind]
                description = " · ".join(piece for piece in (
                    captured.strftime("%m-%d %H:%M:%S"), event.get("camera_name"),
                    "请查看现场或回放片段。",
                ) if piece)
                if kind in config.request_acknowledgment:
                    description += " 方便时可在事件中标记已查看。"
                self._add(channel, "event/" + event["id"], PRIORITY[kind], event["captured"],
                          title + "\n" + description, config.link(captured.date().isoformat(), event["id"]), now)
            if alerts:
                self.db.execute(
                    "UPDATE care_destinations SET alerts_through=MAX(alerts_through,?) WHERE channel=?",
                    (alerts[-1][0], channel),
                )

    def _collect_faults(self, config, timezone, state, now):
        channel = state["channel"]
        since = state["faults_through"] if state["faults_through"] is not None else state["activated"]
        faults = self.daily.coverage.faults(now, config.fault_after_seconds, finished_after=since)
        with self.db:
            for fault in faults:
                began = datetime.fromtimestamp(fault["start"], timezone)
                restored = fault["recovered_at"]
                if fault["type"] == "sampling":
                    resumed = datetime.fromtimestamp(restored, timezone)
                    title = "看护记录缺口"
                    timing = began.strftime("%m-%d %H:%M:%S") + " 至 " + resumed.strftime("%m-%d %H:%M:%S")
                    text = title + "\n" + timing + " 未记录镜头状态。覆盖记录已恢复。"
                else:
                    title = "看护中断 · " + fault["name"]
                    timing = began.strftime("%m-%d %H:%M:%S") + " 起"
                    if restored is not None:
                        recovered = datetime.fromtimestamp(restored, timezone)
                        title = "看护中断已恢复 · " + fault["name"]
                        timing += "，" + recovered.strftime("%m-%d %H:%M:%S") + " 读到新识别结果。"
                    else:
                        timing += "。"
                    text = title + "\n" + timing + " " + FAULT_DETAILS[fault["type"]]
                self._add(channel, f"fault/{fault['id']}/{fault['start']}", 3, fault["start"],
                          text, config.link(began.date().isoformat()), now, refresh_pending=restored is not None)
            self.db.execute("""
                UPDATE care_destinations SET faults_through=MAX(COALESCE(faults_through,0),?) WHERE channel=?
            """, (now, channel))

    def _queue_previews(self, config, target, timezone, now):
        alert_channel = Target("telegram", target.address).queue
        rows = self.db.execute("""
            SELECT m.ref,m.occurred,m.remote_id FROM care_messages m
            WHERE m.channel=? AND m.sent IS NOT NULL AND m.ref LIKE 'event/%'
            AND NOT EXISTS (SELECT 1 FROM care_messages v WHERE v.channel=? AND v.ref='video/'||substr(m.ref,7))
            ORDER BY m.occurred
        """, (alert_channel, target.queue)).fetchall()
        for row in rows:
            identifier = row["ref"].split("/", 1)[1]
            sources = self.daily.originals.review_sources(identifier)
            if not any(start <= row["occurred"] < end for start, end, _ in sources):
                continue
            captured = datetime.fromtimestamp(row["occurred"], timezone)
            with self.db:
                self._add(target.queue, "video/" + identifier, 1, row["occurred"],
                          "看护片段 · " + captured.strftime("%m-%d %H:%M:%S"),
                          config.link(captured.date().isoformat(), identifier), now, reply_to=row["remote_id"])

    async def _collect_daily(self, config, timezone, state, now):
        local = datetime.fromtimestamp(now, timezone)
        activated = datetime.fromtimestamp(state["activated"], timezone).date()
        last = state["summary_through"]
        due_date = max(activated, date.fromisoformat(last) + timedelta(days=1)) if last else activated
        if due_date > local.date():
            return
        due = datetime.combine(due_date, config.report_at, timezone).timestamp()
        if due > now:
            return
        day = due_date - timedelta(days=1)
        if due >= state["activated"]:
            report = await self.daily.report(day, timezone)
            with self.db:
                self._add(state["channel"], "daily/" + day.isoformat(), 0, due, daily_text(report, day),
                          config.link(day.isoformat()), now)
                self.db.execute(
                    "UPDATE care_destinations SET summary_through=MAX(COALESCE(summary_through,''),?) WHERE channel=?",
                    (due_date.isoformat(), state["channel"]),
                )
        else:
            with self.db:
                self.db.execute("UPDATE care_destinations SET summary_through=? WHERE channel=? AND summary_through IS NULL",
                                (due_date.isoformat(), state["channel"]))

    async def _refresh_daily(self, config, ref):
        try:
            day = date.fromisoformat(ref.split("/", 1)[1])
            async with asyncio.timeout(5):
                report = await self.daily.report(day, await self.timezone())
        except (OSError, ValueError, sqlite3.Error, SafetyStorageBusy, TimeoutError):
            return None
        if report["observation_state"] == "unavailable":
            return None
        return message_body(daily_text(report, day), config.link(day.isoformat()))

    def _add(self, channel, ref, priority, occurred, text, url, now, *, reply_to=None, refresh_pending=False):
        content = message_body(text, url, reply_to)
        self.db.execute("""
            INSERT INTO care_messages(channel,ref,priority,occurred,content,due) VALUES(?,?,?,?,?,?)
            ON CONFLICT(channel,ref) DO UPDATE SET next_content=excluded.content
            WHERE ? AND care_messages.sent IS NULL AND care_messages.withdrawn IS NULL
              AND care_messages.uncertain=0
        """, (channel, ref, priority, occurred, content, now, refresh_pending))

    def _claim(self, config, target, now):
        channel = target.queue
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""
                SELECT m.* FROM care_messages m JOIN care_destinations d ON m.channel=d.channel
                WHERE m.channel=? AND d.hold_until<=? AND m.sent IS NULL AND m.withdrawn IS NULL AND m.due<=?
                AND ((? AND m.priority=0) OR (? AND m.priority>0))
                AND NOT EXISTS (SELECT 1 FROM care_messages active
                                WHERE active.channel=m.channel AND active.sent IS NULL AND active.lease>?)
                ORDER BY m.priority DESC, m.occurred, m.ref LIMIT 1
            """, (channel, now, now, config.daily and target.kind != "telegram_video",
                  config.alerts and target.kind != "notion", now)).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            self.db.execute("""
                UPDATE care_messages SET claim=?,lease=?,attempts=attempts+1,
                    uncertain=MAX(uncertain,dispatched),dispatched=0
                WHERE channel=? AND ref=?
            """, (token, now + (100 if target.kind == "telegram_video" else 20), channel, row["ref"]))
            return dict(row, uncertain=bool(row["uncertain"] or row["dispatched"])), token

    def _alert_ready(self, channel, now):
        return self.db.execute("""
            SELECT 1 FROM care_messages m JOIN care_destinations d ON m.channel=d.channel
            WHERE m.channel=? AND m.priority>0 AND m.sent IS NULL AND m.withdrawn IS NULL
              AND m.due<=? AND m.lease<=? AND d.hold_until<=?
            LIMIT 1
        """, (channel, now, now, now)).fetchone() is not None

    def _release_unsent(self, condition):
        self.db.execute("""
            UPDATE care_messages SET claim=NULL,lease=0,attempts=MAX(attempts-1,0)
            WHERE channel=? AND ref=? AND claim=? AND sent IS NULL AND dispatched=0
        """, condition)

    def _begin_request(self, condition, timeout, refreshed=None, *, yield_to_alerts=False):
        now = self.clock()
        with self.db:
            if yield_to_alerts:
                self.db.execute("BEGIN IMMEDIATE")
                if self._alert_ready(condition[0], now):
                    self._release_unsent(condition)
                    return None
            # 先固定已开始发送的正文。申领后退出和发出请求后退出在队列中有不同记录。
            row = self.db.execute("""
                UPDATE care_messages SET dispatched=1,lease=?,
                    content=CASE WHEN uncertain=0 THEN COALESCE(?,next_content,content) ELSE content END,
                    next_content=NULL
                WHERE channel=? AND ref=? AND claim=? AND lease>? AND dispatched=0
                AND sent IS NULL AND withdrawn IS NULL
                RETURNING content
            """, (now + timeout + 12, refreshed, *condition, now)).fetchone()
        return json.loads(row["content"]) if row is not None else None

    async def deliver(self, config):
        if self.client is None:
            return False
        return any(await asyncio.gather(*(self._deliver_target(config, target) for target in config.targets())))

    async def _dispatch(self, config):
        for target in config.targets():
            channel = target.queue
            if channel not in self.inflight:
                self.inflight[channel] = asyncio.create_task(
                    self._scheduled_send(config, target), name="friday-care-send-" + target.kind
                )
                continue
            refresh = self.report_refreshes.get(channel)
            if (config.alerts and target.kind != "notion" and refresh is not None and not refresh.done()
                    and self._alert_ready(channel, self.clock())):
                refresh.cancel()

    async def _scheduled_send(self, config, target):
        try:
            await self._deliver_target(config, target)
        except (OSError, sqlite3.Error, ValueError):
            LOGGER.warning("看护渠道 %s 暂未送达，保留队列稍后继续。", target.kind)
        finally:
            self.inflight.pop(target.queue, None)

    async def _deliver_target(self, config, target):
        token = self._read_token(target)
        if token is None:
            return False
        claimed = self._claim(config, target, self.clock())
        if claimed is None:
            return False
        row, claim = claimed
        condition = row["channel"], row["ref"], claim
        if row["ref"].startswith(("event/", "video/")) and self.daily is not None:
            originals = self.daily.originals
            if originals.recordings is not None:
                try:
                    current = await originals.storage_io.call(
                        originals.recordings.store.care_alert_current, row["ref"].split("/", 1)[1]
                    )
                except (OSError, sqlite3.Error, SafetyStorageBusy):
                    current = True
                if not current:
                    with self.db:
                        self.db.execute("""
                            UPDATE care_messages SET withdrawn=?,claim=NULL,lease=0,dispatched=0
                            WHERE channel=? AND ref=? AND claim=?
                        """, (self.clock(), *condition))
                    return True
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"friday-care/{target.kind}/{target.address}/{row['ref']}"))
        is_report = row["ref"].startswith("daily/")
        refreshed = None
        if self.daily is not None and is_report and not row["uncertain"]:
            channel = row["channel"]
            refresh = asyncio.create_task(self._refresh_daily(config, row["ref"]), name="friday-care-report-refresh")
            self.report_refreshes[channel] = refresh
            try:
                refreshed = await refresh
            except asyncio.CancelledError:
                with self.db:
                    self._release_unsent(condition)
                if asyncio.current_task().cancelling():
                    raise
                return False
            finally:
                if self.report_refreshes.get(channel) is refresh:
                    del self.report_refreshes[channel]
        with ExitStack() as temporary:
            video = None
            if target.kind == "telegram_video":
                folder = temporary.enter_context(tempfile.TemporaryDirectory(prefix="friday-care-preview-"))
                originals = self.daily.originals
                event_id = row["ref"].split("/", 1)[1]
                captured = row["occurred"]
                sources = originals.review_sources(event_id)
                if preview_source(sources, captured) is None:
                    try:
                        async with asyncio.timeout(60):
                            await originals.restore_preview_source(event_id, captured)
                    except TimeoutError:
                        pass
                video = await make_telegram_preview(sources, captured, folder)
            # 准备正文或视频期间可能暂停通知或切换渠道，尚未发送的请求退回原队列。
            if self.admitted is not None and (
                not self.admitted() or config != self.settings() or token != self._read_token(target)
            ):
                with self.db:
                    self._release_unsent(condition)
                return False
            if target.kind == "telegram_video" and video is None:
                result = DeliveryReceipt(code="telegram_preview_unavailable", retry_after=60)
            else:
                timeout = 48 if video is not None else 8
                content = self._begin_request(condition, timeout, refreshed,
                                              yield_to_alerts=is_report and config.alerts and target.kind != "notion")
                if content is None:
                    return False
                try:
                    async with asyncio.timeout(timeout):
                        result = await self.channels.send(self.client, target, token=token, key=key, video=video,
                                                          title_property=config.notion_title_property, **content)
                except TimeoutError:
                    result = DeliveryReceipt(code=target.credential + "_response_missing", uncertain=True)
        now = self.clock()
        with self.db:
            if result.remote_id or result.accepted:
                self.db.execute("""
                    UPDATE care_messages SET sent=?,remote_id=?,claim=NULL,lease=0,problem=NULL,uncertain=0,
                        dispatched=0,next_content=NULL
                    WHERE channel=? AND ref=? AND claim=?
                """, (now, result.remote_id, *condition))
            else:
                delay = result.retry_after or min(120, 4 * 2 ** min(row["attempts"], 5))
                if result.retry_after is not None or result.code == "network_unavailable":
                    self.db.execute("UPDATE care_destinations SET hold_until=MAX(hold_until,?) WHERE channel=?",
                                    (now + delay, row["channel"]))
                self.db.execute("""
                    UPDATE care_messages SET due=?,problem=?,uncertain=MAX(uncertain,?),claim=NULL,lease=0,dispatched=0
                    WHERE channel=? AND ref=? AND claim=?
                """, (now + delay, result.code, int(result.uncertain), *condition))
        return True

    def status(self):
        config = self.settings()
        problem = self.settings_problem or ("notification_queue_unavailable" if self.failed_operations else None)
        if config is None:
            return dict(state="unavailable" if problem else "disabled", problem=problem, pending=0)
        channels = [self._target_status(target, problem) for target in config.targets()]
        if not channels:
            return dict(state="disabled", problem=problem, pending=0, channels=[])
        return dict(channels[0], channels=channels)

    def _target_status(self, target, queue_problem):
        channel = target.queue
        queued = self.db.execute(
            """SELECT COUNT(*),COALESCE(SUM(uncertain=1 OR (dispatched=1 AND lease<=?)),0) FROM care_messages
               WHERE channel=? AND sent IS NULL AND withdrawn IS NULL""",
            (self.clock(), channel),
        ).fetchone()
        last = self.db.execute("SELECT ref,sent FROM care_messages WHERE channel=? AND sent IS NOT NULL ORDER BY sent DESC LIMIT 1",
                               (channel,)).fetchone()
        failed = self.db.execute("""
            SELECT problem FROM care_messages WHERE channel=? AND sent IS NULL AND withdrawn IS NULL AND problem IS NOT NULL
            ORDER BY due DESC LIMIT 1
        """, (channel,)).fetchone()
        problem = queue_problem or (target.credential + "_credential_missing" if not self._read_token(target)
                                    else (failed[0] if failed else None))
        return dict(state="waiting" if problem else "enabled", problem=problem, pending=queued[0],
                    uncertain=queued[1], transport=target.kind, running=any(not task.done() for task in self.tasks),
                    last_sent=last["sent"] if last else None)
