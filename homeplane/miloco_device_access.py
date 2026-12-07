"""将本机住户授予的设备能力和每次派发的结果保存在同一事务库中。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from .miloco_protocol import MilocoError

UNKNOWN_CODES = {-10004, -10006, -10040, -10041, -704083036, -702022036}
OK_CODES = {-702000000, -702010000}


@dataclass(frozen=True)
class ControlScope:
    home: str
    domain: Literal["scene", "native"]

    @property
    def key(self):
        return self.domain + ":" + self.home


def scope_keys(scope):
    if isinstance(scope, ControlScope):
        return scope.home, scope.key
    domain, separator, home = scope.partition(":")
    if separator and domain in {"scene", "native"}:
        return home, scope
    return scope, scope


class MilocoAccess:
    def __init__(self, settings_directory):
        self.path = settings_directory / "credentials" / "miloco-controls.sqlite3"

    def revisions(self, scope):
        return self.state(scope)[1]

    def state(self, scope, *, include_paused=False):
        epoch, _, _, grants = self.permissions(scope, include_paused=include_paused)
        return epoch, grants

    def permissions(self, scope, *, include_paused=False, include_domains=False):
        home, scope = scope_keys(scope)
        if any(p.is_symlink() for p in self.path.parents) or self.path.is_symlink():
            raise MilocoError("miloco_invalid_authority")
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return 0, 0, False, {}
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise MilocoError("miloco_invalid_authority")
        try:
            db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                db.execute("BEGIN")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "grants" not in tables:
                    return 0, 0, False, {}
                epoch = 0
                if "grant_epochs" in tables:
                    epoch = self._household_epoch(db, home) if include_domains else self._epoch(db, scope)
                paused = "grant_pauses" in tables and self._paused(db, home)
                generation = self._epoch(db, "pause:" + home) if "grant_epochs" in tables else 0
                if paused and not include_paused:
                    return epoch, generation, True, {}
                if include_domains:
                    keys = self._household_keys(home)
                    rows = db.execute("SELECT scope,did,iid,revision FROM grants WHERE scope IN (?,?,?)", keys)
                    return epoch, generation, paused, {(domain,did,iid): revision for domain,did,iid,revision in rows}
                return epoch, generation, paused, {(did, iid): revision for did, iid, revision in db.execute(
                    "SELECT did,iid,revision FROM grants WHERE scope=?", (scope,))}
            finally:
                db.close()
        except sqlite3.Error:
            raise MilocoError("miloco_invalid_authority") from None

    @staticmethod
    def _epoch(db, scope):
        row = db.execute("SELECT epoch FROM grant_epochs WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else 0

    @staticmethod
    def _household_keys(home):
        return (home, ControlScope(home, "scene").key, ControlScope(home, "native").key)

    @classmethod
    def _household_epoch(cls, db, home):
        row = db.execute("SELECT COALESCE(SUM(epoch),0) FROM grant_epochs WHERE scope IN (?,?,?)",
                         cls._household_keys(home)).fetchone()
        return row[0]

    @staticmethod
    def _paused(db, scope):
        return bool(db.execute("SELECT 1 FROM grant_pauses WHERE scope=?", (scope,)).fetchone())

    @staticmethod
    def _changed(db, scope):
        db.execute("INSERT INTO grant_epochs VALUES (?,1) ON CONFLICT(scope) DO UPDATE SET epoch=epoch+1", (scope,))

    def set_paused(self, scope, paused, *, expected_epoch=None):
        with self._db() as db:
            if expected_epoch is not None and self._household_epoch(db,scope) != expected_epoch:
                raise MilocoError("miloco_authority_changed")
            if self._paused(db,scope) == paused:
                return
            if paused:
                db.execute("INSERT INTO grant_pauses VALUES (?)", (scope,))
                db.execute("DELETE FROM grants WHERE scope=?", (ControlScope(scope, "native").key,))
            else:
                db.execute("DELETE FROM grant_pauses WHERE scope=?", (scope,))
            self._changed(db,scope)
            self._changed(db, "pause:" + scope)

    @contextmanager
    def _db(self):
        if any(p.is_symlink() for p in self.path.parents):
            raise MilocoError("miloco_invalid_authority")
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise MilocoError("miloco_invalid_authority")
            db = sqlite3.connect(self.path, timeout=3)
            try:
                with db:
                    db.execute("""CREATE TABLE IF NOT EXISTS grants (
                        scope TEXT, did TEXT, iid TEXT, revision TEXT NOT NULL, PRIMARY KEY(scope,did,iid))""")
                    db.execute("CREATE TABLE IF NOT EXISTS grant_pauses (scope TEXT PRIMARY KEY)")
                    db.execute("CREATE TABLE IF NOT EXISTS grant_epochs (scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
                    db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                        request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT)""")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
            finally:
                db.close()
        finally:
            os.close(fd)

    def grant(self, scope, did, iid, revision, enabled, *, pause_generation=None):
        home, scope = scope_keys(scope)
        if type(enabled) is not bool:
            raise MilocoError("miloco_invalid_authority")
        with self._db() as db:
            if enabled and home != scope:
                if self._paused(db, home):
                    raise MilocoError("miloco_authority_required")
                if pause_generation is not None and pause_generation != self._epoch(db, "pause:" + home):
                    raise MilocoError("miloco_authority_changed")
            before = db.total_changes
            if enabled:
                db.execute("INSERT INTO grants VALUES (?,?,?,?) ON CONFLICT(scope,did,iid) DO UPDATE SET "
                           "revision=excluded.revision WHERE grants.revision != excluded.revision", (scope, did, iid, revision))
            elif revision is None:
                db.execute("DELETE FROM grants WHERE scope=? AND did=? AND iid=?", (scope, did, iid))
            else:
                db.execute("DELETE FROM grants WHERE scope=? AND did=? AND iid=? AND revision=?",
                           (scope, did, iid, revision))
            if db.total_changes != before:
                self._changed(db,scope)

    @staticmethod
    def _recorded(db, request_id, fingerprint):
        row = db.execute("SELECT fingerprint,result FROM receipts WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise MilocoError("miloco_request_changed")
        return json.loads(row[1]) if row[1] else {"status": "unknown"}

    def receipt(self, request_id, fingerprint):
        if not self.path.exists():
            return None
        with self._db() as db:
            return self._recorded(db, str(UUID(request_id)), fingerprint)

    def claim(self, request_id, fingerprint, scope, did, revisions, *, expected_epoch=None, pause_generation=None, consume=False):
        home, scope = scope_keys(scope)
        try:
            request_id = str(UUID(request_id))
        except (TypeError, ValueError, AttributeError):
            raise MilocoError("miloco_invalid_request_id") from None
        with self._db() as db:
            if self._paused(db,home):
                raise MilocoError('miloco_authority_required')
            if pause_generation is not None and self._epoch(db, "pause:" + home) != pause_generation:
                raise MilocoError("miloco_authority_changed")
            if expected_epoch is not None and self._epoch(db, scope) != expected_epoch:
                raise MilocoError('miloco_authority_changed')
            if consume:
                previous = self._recorded(db, request_id, fingerprint)
                if previous is not None:
                    return previous
            for iid, revision in revisions.items():
                row = db.execute("SELECT revision FROM grants WHERE scope=? AND did=? AND iid=?",
                                 (scope, did, iid)).fetchone()
                if row != (revision,):
                    raise MilocoError("miloco_authority_required")
            previous = self._recorded(db, request_id, fingerprint)
            if previous is not None:
                return previous
            db.execute("INSERT INTO receipts(request_id,fingerprint) VALUES (?,?)", (request_id, fingerprint))
            if consume:
                for iid in revisions:
                    db.execute("DELETE FROM grants WHERE scope=? AND did=? AND iid=?", (scope,did,iid))
                self._changed(db,scope)
        return None

    def finish(self, request_id, result):
        with self._db() as db:
            db.execute("UPDATE receipts SET result=? WHERE request_id=? AND result IS NULL",
                       (json.dumps(result, allow_nan=False), str(UUID(request_id))))


def _status(code):
    if type(code) is not int or code in UNKNOWN_CODES:
        return "unknown"
    return "accepted" if code >= 0 or code in OK_CODES else "rejected"


def control_result(reply, *, did, action, iids):
    """接受仅代表网关回报，实物效果仍需独立读回。"""
    if not isinstance(reply, dict):
        return {"status": "unknown"}
    if action:
        result = reply.get("result")
        _, siid, aiid = action.split(".")
        if (not isinstance(result, dict) or result.get("did") != did
                or any(type(result.get(k)) is not int for k in ("siid", "aiid"))
                or (result["siid"], result["aiid"]) != (int(siid), int(aiid))):
            return {"status": "unknown"}
        receipt = {"status": _status(result.get("code")), "iid": action,
                   "code": result.get("code"), "out": result.get("out")}
        source, latency = result.get("source"), result.get("latency")
        if source in ("cloud", "local_central"):
            receipt["source"] = source
            # SDK 在未发出请求的失败分支也会设置 source，此时没有实际往返记录。
            if type(latency) is int and latency >= 0:
                receipt.update(request_route=source, round_trip_ms=latency)
        return receipt

    indexed = {}
    rows = reply.get("results")
    if not isinstance(rows, list):
        return {"status": "unknown"}
    for row in rows:
        if (not isinstance(row, dict) or row.get("did") != did or type(row.get("siid")) is not int
                or type(row.get("piid")) is not int):
            return {"status": "unknown"}
        iid = f"prop.{row['siid']}.{row['piid']}"
        if iid in indexed or iid not in iids:
            return {"status": "unknown"}
        indexed[iid] = row.get("code")
    results = [{"iid": iid, "code": indexed.get(iid), "status": _status(indexed.get(iid))} for iid in iids]
    statuses = {row["status"] for row in results}
    return {"status": next(iter(statuses)) if len(statuses) == 1 else "partial", "results": results}
