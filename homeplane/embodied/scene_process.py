"""Lazy scene subprocess with source leases, deadlines and owned child reaping.

Construction/status never import or start a model. Camera bytes stay in bounded
anonymous pipes. A timed-out child holds the sole slot until it is truly reaped.
"""

import asyncio
import json
import secrets
import sys
import threading
import time
from pathlib import Path

from .local_child import LocalChild, owned
from .media_packet import write_picture
from .scene_protocol import MAX_JPEG, MAX_REPLY, MAX_REQUEST, REASONS, scene_result, source_context

_SLOT = threading.BoundedSemaphore(1)


class SceneProcess(LocalChild):
    def __init__(self, model, *, startup_timeout=12, frame_timeout=.8,
                 retry_delay=2, reap_timeout=1, command=None, cwd=None):
        command = command or (sys.executable, '-B', '-m', 'homeplane.embodied.scene_worker', str(Path(model)))
        super().__init__(command, _SLOT, limit=MAX_REPLY, reap_timeout=reap_timeout, cwd=cwd)
        self.startup_timeout, self.frame_timeout = startup_timeout, frame_timeout
        self.retry_delay = retry_delay
        self.operation, self.ready = None, False
        self.lock = asyncio.Lock()
        self.nonce, self.sequence = secrets.token_hex(16), 0
        self.retry_at = 0
        self.failures = 0
        self.state, self.reason = 'idle', None

    def status(self):
        return dict(state=self.state, reason=self.reason,
                    cleanup_pending=self.slot and not self.ready and self.reaper is not None)

    async def _exchange(self, action, value, context=None, picture=b""):
        self.sequence += 1
        packet = dict(v=2, nonce=self.nonce, sequence=self.sequence,
                      action=action, value=value, context=context)
        header = (json.dumps(packet, separators=(',', ':'), allow_nan=False) + '\n').encode()
        await write_picture(self.process.stdin, header, picture, MAX_REQUEST)
        try:
            raw = await self.process.stdout.readline()
        except ValueError:
            raise ValueError('scene_protocol_invalid') from None
        if not raw or len(raw) > MAX_REPLY or not raw.endswith(b'\n'):
            raise ValueError('scene_protocol_invalid')
        try:
            reply = json.loads(raw)
        except ValueError:
            raise ValueError('scene_protocol_invalid') from None
        if (not isinstance(reply, dict)
                or set(reply) != {'v', 'nonce', 'sequence', 'action', 'context', 'ok', 'result', 'reason'}
                or type(reply['v']) is not int or reply['v'] != 2
                or type(reply['sequence']) is not int or reply['sequence'] != self.sequence
                or reply['nonce'] != self.nonce or reply['action'] != action
                or reply['context'] != context or type(reply['ok']) is not bool):
            raise ValueError('scene_protocol_invalid')
        if context is not None:
            source_context(reply['context'])
        if not reply['ok']:
            raise ValueError(reply['reason'] if reply['reason'] in REASONS else 'scene_protocol_invalid')
        if reply['reason'] is not None:
            raise ValueError('scene_protocol_invalid')
        if action == 'init':
            if reply['result'] != {}:
                raise ValueError('scene_protocol_invalid')
            return None
        return scene_result(reply['result'])

    async def _perform(self, jpeg, context, current, active):
        if self.process is None:
            self.nonce, self.sequence = secrets.token_hex(16), 0
            self.state, self.reason = 'starting', None
            async with asyncio.timeout(self.startup_timeout):
                try:
                    await self.start()
                except ValueError as error:
                    if str(error) == 'child_busy':
                        raise ValueError('scene_model_busy') from None
                    raise
                await self._exchange('init', {})
            self.ready = True
            self.state = 'ready'
        if not active() or self.closed:
            raise ValueError('scene_source_retired')
        # Model startup may outlive the triggering frame. Keep the warmed model
        # for the next fresh frame while the same live source still owns it.
        if not current():
            return None
        self.state = 'detecting'
        async with asyncio.timeout(self.frame_timeout):
            return await self._exchange('frame', dict(jpeg_bytes=len(jpeg)), context, jpeg)

    def _retire(self, reason):
        self.ready = False
        self.reason = reason
        if reason not in {'scene_closed', 'scene_cancelled', 'scene_source_retired', 'scene_model_busy'}:
            self.failures = min(5, self.failures + 1)
        delay = min(30, self.retry_delay * 2**max(0, self.failures - 1))
        self.retry_at = time.monotonic() + delay
        if self.reaper is not None and not self.reaper.done():
            return
        if not self.slot:
            self.state = 'closed' if self.closed else 'backoff'
            return
        self.state = 'cleanup_pending'
        self.retire()

    def reaped(self):
        self.state = 'closed' if self.closed else 'backoff'

    async def analyze(self, jpeg, *, context, current=lambda: True, active=None):
        active = active or current
        if (self.closed or self.lock.locked() or time.monotonic() < self.retry_at
                or self.slot and not self.ready
                or self.reaper is not None and not self.reaper.done() or not current()):
            return None
        try:
            context = source_context(context)
            if not isinstance(jpeg, bytes) or not 0 < len(jpeg) <= MAX_JPEG:
                raise ValueError('scene_frame_invalid')
        except ValueError:
            self.reason = 'scene_frame_invalid'
            return None
        async with self.lock:
            operation = self.operation = owned(asyncio.create_task(self._perform(jpeg, context, current, active)))
            try:
                expired = False
                while not operation.done():
                    await asyncio.wait({operation}, timeout=.04)
                    if not active() or self.closed:
                        raise ValueError('scene_source_retired')
                    # 场景推理无跨帧状态。同源迟到结果仅作协议校验，保留已预热的模型。
                    expired = expired or not current()
                result = await operation
                if not active() or self.closed:
                    raise ValueError('scene_source_retired')
                self.state, self.reason = 'ready', None
                self.failures = 0
                return result if not expired and current() else None
            except asyncio.CancelledError:
                operation.cancel()
                self._retire('scene_cancelled')
                raise
            except Exception as error:
                reason = str(error) if isinstance(error, ValueError) else 'scene_worker_unavailable'
                known = REASONS | {'scene_model_busy', 'scene_source_retired'}
                if isinstance(error, TimeoutError):
                    reason = 'scene_timeout'
                elif reason not in known:
                    reason = 'scene_worker_unavailable'
                operation.cancel()
                self._retire(reason)
                return None
            finally:
                self.operation = None

    async def close(self):
        self.closed = True
        if self.operation is not None:
            self.operation.cancel()
        self._retire('scene_closed')
        if self.reaper is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.reaper), self.reap_timeout)
            except TimeoutError:
                return False
            except Exception:
                self.reason = 'scene_cleanup_unavailable'
                return False
        return not self.slot
