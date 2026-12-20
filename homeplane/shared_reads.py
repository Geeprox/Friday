"""同一服务实例内合并在途只读请求，不缓存完成结果。"""
import asyncio


class SharedReads:
    def __init__(self):
        self._open = {}
        self._readers = {}

    def seal(self, key=None):
        """需要严格时序的读回在首次采样前停止接受新读者。"""
        if self._open.get(key) is asyncio.current_task():
            del self._open[key]

    async def run(self, operation, *, key=None):
        task = self._open.get(key)
        if task is None or task.done() or task.cancelling():
            task = self._open[key] = asyncio.create_task(operation())
            self._readers[task] = 0
        self._readers[task] += 1
        try:
            return await asyncio.shield(task)
        finally:
            self._readers[task] -= 1
            if not self._readers[task]:
                del self._readers[task]
                if self._open.get(key) is task:
                    del self._open[key]
                if not task.done():
                    if not task.cancelling():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        pending = list(self._readers)
        for task in pending:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
