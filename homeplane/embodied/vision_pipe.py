"""限制原生识别交换，并独立于摄像头采集管理识别子进程。"""

import asyncio
import json
import math
import time
import threading

from pydantic_core import to_json

from .local_child import LocalChild


PIPE_LIMIT = 6_000_000
WARM_TIMEOUT = 3


def _nonfinite(_):
    raise ValueError('invalid_vision_reply')


def _vision_field(key, value):
    if type(key) is not str:
        return False
    if key != "person_rois":
        return type(value) in (str, bool, int, type(None))
    return type(value) is list and all(
        type(box) is dict and all(type(k) is str and
            (type(v) is int or type(v) is float and math.isfinite(v)) for k, v in box.items())
        for box in value)


async def request_vision(process, payload, *, timeout=12):
    if not isinstance(payload, dict) or type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('invalid_vision_request')
    try:
        # 主路即使无人也有空的区域列表。只为数值有限的人体框启用快速序列化。
        if type(payload.get("jpeg")) is str and all(_vision_field(k, v) for k, v in payload.items()):
            encoded = to_json(payload) + b"\n"
        else:
            encoded = (json.dumps(payload, allow_nan=False, separators=(',', ':'))+'\n').encode()
    except (ValueError, TypeError):
        raise ValueError('invalid_vision_request') from None
    if len(encoded) > PIPE_LIMIT:
        raise ValueError('vision_request_too_large')
    # drain() also waits when the child stops reading. Giving only readline()
    # a deadline leaves an unbounded request before that timeout ever starts.
    async with asyncio.timeout(timeout):
        process.stdin.write(encoded)
        await process.stdin.drain()
        line = await process.stdout.readline()
    if not line:
        raise RuntimeError('vision_stream_closed')
    if len(line) > PIPE_LIMIT or not line.endswith(b'\n'):
        raise ValueError('invalid_vision_reply')
    try:
        reply = json.loads(line, parse_constant=_nonfinite)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('invalid_vision_reply') from None
    if not isinstance(reply, dict):
        raise ValueError('invalid_vision_reply')
    if reply.get('error'):
        raise RuntimeError('vision_request_failed')
    if any(not isinstance(reply.get(key), list) for key in ('boxes', 'poses')) or any(
            key in reply and not isinstance(reply[key], list) for key in ('hands', 'faces')):
        raise ValueError('invalid_vision_reply')
    return reply


class VisionProcess(LocalChild):
    """每路识别串行处理。出错的管道确认退出后才允许替换。"""

    def __init__(self, executable):
        super().__init__((str(executable),), threading.BoundedSemaphore(1), limit=PIPE_LIMIT)
        self.failures = 0
        self.retry_at = 0.0
        self.warmed = self.busy = False

    async def detect(self, payload, *, on_failure):
        if self.closed or self.busy or time.monotonic() < self.retry_at:
            return None
        self.busy = True
        try:
            if self.failures and not await self.wait_retired():
                self.retry_at = time.monotonic() + 1
                return None
            if self.process is None:
                async with asyncio.timeout(12):
                    await self.start()
            if self.closed:
                return None
            # 首帧保留模型初始化时间。热进程错过两个新鲜窗口就单独恢复。
            if self.warmed:
                reply = await request_vision(self.process, payload, timeout=WARM_TIMEOUT)
            else:
                reply = await request_vision(self.process, payload)
            if self.closed:
                return None
            self.warmed = True
            self.failures = 0
            return reply
        except asyncio.CancelledError:
            # 半个请求可能已有回包，后续请求不能继承这条管道。
            self.warmed = False
            self.failures += 1
            self.retire()
            raise
        except (OSError, RuntimeError, ValueError) as error:
            self.warmed = False
            self.failures += 1
            self.retry_at = time.monotonic() + 2 ** min(self.failures - 1, 3)
            try:
                if not self.closed:
                    on_failure(type(error).__name__)
            finally:
                await self.wait_retired()
            return None
        finally:
            self.busy = False
