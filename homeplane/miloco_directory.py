"""在米家推送恢复后核对缓存的离线标记。只读设备目录，不读写单个设备。"""
import asyncio

from .miloco_protocol import MilocoError


# SDK 在云端重连时也会同步目录。先合并短时间内的上下线事件，给迟到的推送留出时间。
SETTLE = 2
MIN_INTERVAL = 15
RECHECK = (20, 120, 600)


class DirectoryRecovery:
    def __init__(self, service, display):
        self.service = service
        self.display = display
        self.wake = asyncio.Event()
        self.pending = set()
        self.task = None
        self.retiring = set()
        self.earliest = 0

    def disconnect(self):
        if self.task is not None:
            self.task.cancel()
            self.retiring.add(self.task)
            self.task.add_done_callback(self.retiring.discard)
            self.task = None
        self.pending.clear()
        self.wake.clear()

    async def close(self):
        self.disconnect()
        await asyncio.gather(*self.retiring, return_exceptions=True)

    def connected(self, catalog):
        self.disconnect()
        if not catalog or not hasattr(self.service, "refresh_directory"):
            return
        self.pending = {d["did"] for d in catalog["devices"] if d.get("online") is False}
        if self.pending:
            self.wake.set()
        self.task = asyncio.create_task(self._run(catalog["scope"]), name="miloco-directory-recovery")

    def availability(self, did, online):
        if self.task is None:
            return
        if online:
            if did not in self.pending:
                return
            self.pending.remove(did)
        else:
            self.pending.add(did)
        # 无论是新一批离线还是查询期间的迟到通知，都优先采用事件流。
        self.wake.set()

    async def _run(self, scope):
        loop = asyncio.get_running_loop()
        while self.task is asyncio.current_task():
            await self.wake.wait()
            self.wake.clear()
            if not self.pending:
                continue
            await asyncio.sleep(max(SETTLE, self.earliest - loop.time()))
            attempt = 0
            while self.pending and self.task is asyncio.current_task():
                self.wake.clear()
                self.earliest = loop.time() + MIN_INTERVAL
                try:
                    online = await self.service.refresh_directory(scope)
                except (MilocoError, OSError, TimeoutError):
                    pass
                else:
                    if self.task is not asyncio.current_task():
                        return
                    if not self.wake.is_set():
                        offline = {did for did, state in online.items() if not state}
                        if self.pending != offline:
                            # 只解开明确恢复的阻断。设备状态仍要重新读，消失的设备不能算上线。
                            self.display.reconcile_availability(self.pending, online)
                            self.pending = offline
                if not self.pending or self.wake.is_set():
                    break
                # 新事件可打断长退避。相同的长期离线设备逐步减少复核次数。
                try:
                    await asyncio.wait_for(self.wake.wait(), RECHECK[min(attempt, len(RECHECK) - 1)])
                    break
                except TimeoutError:
                    attempt += 1
