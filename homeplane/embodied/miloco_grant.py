"""Miloco 持有续期权。每次新建连接都从同一次只读快照取当前访问凭据。"""
from contextlib import closing
import math
import os
from pathlib import Path
import sqlite3
import stat


def access(binding, now):
    path = Path(os.environ.get("MILOCO_HOME") or Path.home() / ".hermes/miloco") / "miloco.db"
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or path.resolve() != path):
            raise ValueError("mijia_connection_unavailable")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.75)) as db:
            # 不将刷新凭据、个人资料和云端错误详情取入进程。
            rows = db.execute("""
                SELECT d.value, json_extract(t.value, '$.user_info.uid'),
                       json_extract(s.value, '$.state'), json_extract(t.value, '$.expires_ts'),
                       json_extract(t.value, '$.access_token')
                FROM kv d, kv t, kv s WHERE d.key='DEVICE_UUID_KEY'
                    AND t.key='MIOT_TOKEN_INFO_KEY' AND s.key='MIOT_AUTH_STATE_KEY'
                LIMIT 2
            """).fetchall()
    except (OSError, sqlite3.Error, RuntimeError):
        raise ValueError("mijia_connection_unavailable") from None
    if len(rows) != 1:
        raise ValueError("mijia_authorization_required")
    uuid, uid, state, expiry, token = rows[0]
    if (not uuid or uuid != binding.get("oauth_uuid") or not uid
            or str(uid) != str(binding.get("user_info", {}).get("uid"))
            or not isinstance(expiry, (float, int)) or not math.isfinite(expiry)
            or expiry <= now or not isinstance(token, str) or not token
            or binding.get("cloud_server") != "cn" or state not in ("ok", "degraded")):
        raise ValueError("mijia_authorization_required")
    return dict(access_token=token, expires_ts=expiry, cloud_server=binding["cloud_server"])
