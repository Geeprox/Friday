"""从指定微信群读取额外感知信息，供本机功能使用。"""

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing, suppress
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator


LOCAL_QUERY = Path.home() / ".codex/skills/yichen-wechat-local-vault-query/bin/query"
PAGE_SIZE = 200
SYNC_SECONDS = 120
OVERLAP_SECONDS = 120
GROUP_ID = re.compile(r"[a-zA-Z0-9_-]+@chatroom\Z")


class WeChatSensingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    groups: list[str] = Field(default_factory=list)

    @field_validator("groups")
    @classmethod
    def names(cls, values):
        names = dict.fromkeys(name.strip() for name in values if name.strip())
        if any("\r" in name or "\n" in name or "\0" in name for name in names):
            raise ValueError("wechat_group_name_invalid")
        return list(names)


class WeChatUnavailable(RuntimeError):
    pass


async def local_query(*args):
    try:
        process = await asyncio.create_subprocess_exec(
            str(LOCAL_QUERY), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except (FileNotFoundError, PermissionError):
        raise WeChatUnavailable("wechat_query_unavailable") from None
    try:
        async with asyncio.timeout(30):
            output, _ = await process.communicate()
    except TimeoutError:
        raise WeChatUnavailable("wechat_query_timeout") from None
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        raise WeChatUnavailable("wechat_query_unavailable")
    try:
        data = json.loads(output)
    except (UnicodeError, ValueError):
        raise WeChatUnavailable("wechat_reply_invalid") from None
    if not isinstance(data, dict):
        raise WeChatUnavailable("wechat_reply_invalid")
    return data


def wall_time(stamp):
    # 技能以 Mac 本地时区解析参数；导出的 Unix 时间由 Friday 按家庭时区显示。
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


class WeChatSensing:
    def __init__(self, directory, *, extract, query=local_query, clock=time.time):
        self.path = directory / "wechat-sensing.sqlite"
        self.extract, self.query, self.clock = extract, query, clock
        self.task = None
        self.changed = asyncio.Event()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=.5)
        db.row_factory = sqlite3.Row
        return db

    def _initialize(self, db):
        self.path.chmod(0o600)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS wechat_sources (
                name TEXT PRIMARY KEY, active INTEGER NOT NULL, start INTEGER NOT NULL, cursor INTEGER NOT NULL,
                username TEXT, gap INTEGER, state TEXT NOT NULL, problem TEXT, good INTEGER, readable INTEGER, missing INTEGER,
                revision INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS wechat_messages (
                username TEXT NOT NULL, id TEXT NOT NULL, group_name TEXT NOT NULL, at INTEGER NOT NULL,
                ordinal INTEGER NOT NULL, sender TEXT NOT NULL, observation TEXT NOT NULL,
                PRIMARY KEY (username,id,ordinal)
            );
            CREATE INDEX IF NOT EXISTS wechat_message_time ON wechat_messages(at);
        """)

    def configure(self, selection):
        now = int(self.clock())
        start = int(datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        with closing(self._connect()) as db:
            self._initialize(db)
            with db:
                names = set(selection.groups)
                db.execute("BEGIN IMMEDIATE")
                for row in db.execute("SELECT name FROM wechat_sources WHERE active=1").fetchall():
                    if row["name"] not in names:
                        db.execute("UPDATE wechat_sources SET active=0,revision=revision+1 WHERE name=?", (row["name"],))
                db.executemany("""
                    INSERT INTO wechat_sources(name,active,start,cursor,state) VALUES (?,1,?,?,'pending')
                    ON CONFLICT(name) DO UPDATE SET active=1
                """, [(name, start, start) for name in selection.groups])
        self.changed.set()
        return self.settings()

    def _groups(self):
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            return db.execute("SELECT * FROM wechat_sources WHERE active=1 ORDER BY name").fetchall()

    def settings(self):
        return {"groups": [row["name"] for row in self._groups()]}

    def snapshot(self, start, end):
        groups = self._groups()
        sources = [{key: group[key] for key in ("name", "state", "problem", "good", "readable", "missing")}
                   for group in groups]
        if not self.path.is_file():
            return {"sources": [], "messages": []}
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT group_name AS source,at,sender,observation
                FROM wechat_messages WHERE at>=? AND at<? ORDER BY at,id,ordinal
            """, (start, end))
            return {"sources": sources, "messages": [
                dict(source=row["source"], at=row["at"], sender=row["sender"], **json.loads(row["observation"]))
                for row in rows
            ]}

    def start(self, admitted):
        if self.task is None:
            self.task = asyncio.create_task(self._loop(admitted), name="friday-wechat-sensing")

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _loop(self, admitted):
        while True:
            self.changed.clear()
            if admitted():
                try:
                    await self.collect()
                except (OSError, sqlite3.Error):
                    # 本机关联或存储恢复后从原有游标补读。
                    pass
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), SYNC_SECONDS)

    async def _group_id(self, group):
        name = group["name"]
        if group["username"]:
            return group["username"]
        if GROUP_ID.fullmatch(name):
            return name
        data = await self.query("--include-identifiers", "contacts", "--format", "json", "--query=" + name)
        contacts = data.get("contacts")
        if not isinstance(contacts, list):
            raise WeChatUnavailable("wechat_reply_invalid")
        matches = {item.get("username") for item in contacts if isinstance(item, dict)
                   and item.get("is_group") is True and item.get("display_name") == name
                   and isinstance(item.get("username"), str) and GROUP_ID.fullmatch(item["username"])}
        if len(matches) != 1:
            raise WeChatUnavailable("wechat_group_ambiguous" if matches else "wechat_group_not_found")
        return matches.pop()

    def _update(self, group, *, latest=None, problem=None, sizes=(None, None)):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""
                SELECT active,revision,start,cursor,username FROM wechat_sources WHERE name=?
            """, (group["name"],)).fetchone()
            if (current is None or not current["active"] or current["revision"] != group["revision"]
                    or current["start"] != group["start"]
                    or current["cursor"] != group["cursor"] or current["username"] != group["username"]):
                return
            if latest is None:
                db.execute("""
                    UPDATE wechat_sources SET state='unavailable', problem=?, readable=?, missing=? WHERE name=?
                """, (problem, *sizes, group["name"]))
                return
            username, begin, cutoff, messages = latest
            gap = (group["gap"] if group["gap"] is not None else begin) if sizes[1] else None
            db.executemany("INSERT OR IGNORE INTO wechat_messages VALUES (?,?,?,?,?,?,?)", messages)
            db.execute("""
                UPDATE wechat_sources SET cursor=?,username=?,gap=?,state=?,problem=NULL,good=?,readable=?,missing=?
                WHERE name=?
            """, (cutoff, username, gap, "partial" if sizes[1] else "ready", cutoff, *sizes, group["name"]))

    async def collect(self):
        groups = self._groups()
        cutoff = int(self.clock())
        if not groups:
            return
        try:
            coverage = await self.query("status", "--format", "json")
            parts = [coverage.get(key) for key in ("readable_shards", "missing_keys", "rejected_keys")]
            if not all(isinstance(part, list) for part in parts):
                raise WeChatUnavailable("wechat_reply_invalid")
            sizes = len(parts[0]), len(parts[1]) + len(parts[2])
            if not sizes[0]:
                raise WeChatUnavailable("wechat_no_readable_messages")
        except WeChatUnavailable as error:
            for group in groups:
                self._update(group, problem=str(error))
            return
        for group in groups:
            try:
                await self._collect_group(group, cutoff, sizes)
            except WeChatUnavailable as error:
                self._update(group, problem=str(error), sizes=sizes)

    async def _collect_group(self, group, cutoff, sizes):
        if cutoff <= group["cursor"]:
            return
        username = await self._group_id(group)
        begin = max(group["start"], group["cursor"] - OVERLAP_SECONDS)
        if not sizes[1] and group["gap"] is not None:
            begin = min(begin, group["gap"])
        cursor = 0
        messages = []
        while True:
            history = await self.query("--include-identifiers", "history", username, "--format", "json",
                                       "--start-time", wall_time(begin), "--end-time", wall_time(cutoff - 1),
                                       "--type", "text", "--limit", str(PAGE_SIZE), "--offset", str(cursor))
            rows = history.get("messages")
            if history.get("username") != username or not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                raise WeChatUnavailable("wechat_reply_invalid")
            label = history.get("chat") or group["name"]
            if not isinstance(label, str):
                raise WeChatUnavailable("wechat_reply_invalid")
            for row in rows:
                messages.extend(self._messages(username, label, row, begin, cutoff))
            if len(rows) < PAGE_SIZE:
                break
            cursor += PAGE_SIZE
        self._update(group, latest=(username, begin, cutoff, messages), sizes=sizes)

    def _messages(self, username, label, row, start, end):
        if not isinstance(row, dict):
            raise WeChatUnavailable("wechat_reply_invalid")
        stamp, body, sender = (row.get(key) for key in ("timestamp", "content", "sender"))
        if (type(stamp) is not int or not isinstance(body, str) or not isinstance(sender, str)):
            raise WeChatUnavailable("wechat_reply_invalid")
        if not start <= stamp < end or not body.strip():
            return
        server = row.get("server_id")
        stable = ["server", str(server)] if server and str(server) != "0" else [
            "local", row.get("db"), row.get("table"), row.get("local_id"), stamp, sender, body,
        ]
        digest = hashlib.sha256(json.dumps(stable, ensure_ascii=False).encode()).hexdigest()
        display = sender if sender != row.get("sender_username") else ""
        for index, observation in enumerate(self.extract(body)):
            yield username, digest, label, stamp, index, display, json.dumps(observation, ensure_ascii=False)
