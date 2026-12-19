"""在请求方断开时及时收回操作及其派生资源。"""

import asyncio
import inspect


async def prepare_for_viewer(request, operation, *, timeout=195, discard=None, invalidate=None):
    """请求参数已解析。只等待断开事件，不记录或保留消息内容。"""
    async def disconnected():
        # 中间件可能先切换任务才能交付断开事件。即时轮询会在事件到达前自行取消。
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.create_task(operation(), name="private-preview-request")
    listener = asyncio.create_task(disconnected(), name="viewer-disconnect")
    delivered = False
    try:
        async with asyncio.timeout(timeout):
            await asyncio.wait((task, listener), return_when=asyncio.FIRST_COMPLETED)
            if listener.done():
                listener.result()
                raise ValueError("archive_preview_cancelled")
            result = task.result()
            delivered = True
            return result
    finally:
        # Revoke authority synchronously before cancellation reaches work which
        # may catch CancelledError and finish later. Existing callers need no fence.
        try:
            if not delivered and invalidate:
                invalidate()
        finally:
            async def cleanup():
                listener.cancel()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, listener, return_exceptions=True)
                # Completion may race the disconnect. Revoke a finished preview
                # which was never transferred to the caller, as well as cancelling
                # an unfinished render. A later transport failure is bounded by TTL.
                if not delivered and discard and not task.cancelled() and task.exception() is None:
                    value = discard(task.result())
                    if inspect.isawaitable(value):
                        await value

            cleanup_task = asyncio.create_task(cleanup(), name="private-preview-request-cleanup")
            await asyncio.shield(cleanup_task)
