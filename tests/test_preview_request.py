"""A disconnected local viewer must release its synthetic render operation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeplane.preview_request import prepare_for_viewer


@pytest.mark.asyncio
async def test_disconnect_cancels_and_waits_for_renderer_cleanup():
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def render():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    request = SimpleNamespace(receive=AsyncMock(return_value={"type": "http.disconnect"}))
    with pytest.raises(ValueError, match="archive_preview_cancelled"):
        await prepare_for_viewer(request, render)
    assert entered.is_set() and cleaned.is_set()


@pytest.mark.asyncio
async def test_timeout_and_caller_cancellation_both_release_renderer():
    for cancel_caller in (False, True):
        entered, cleaned = asyncio.Event(), asyncio.Event()

        async def render():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        request = SimpleNamespace(receive=asyncio.Queue().get)
        task = asyncio.create_task(prepare_for_viewer(request, render, timeout=0.05))
        await entered.wait()
        if cancel_caller:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel_caller else TimeoutError):
            await task
        assert cleaned.is_set()


@pytest.mark.asyncio
async def test_completed_preview_and_domain_failure_are_preserved():
    request = SimpleNamespace(receive=asyncio.Queue().get)

    async def render():
        return {"fixture": "SIMULATED", "privacy_protected": True}

    assert await prepare_for_viewer(request, render) == {
        "fixture": "SIMULATED", "privacy_protected": True,
    }

    async def failed():
        raise ValueError("archive_privacy_budget")

    with pytest.raises(ValueError, match="archive_privacy_budget"):
        await prepare_for_viewer(request, failed)


@pytest.mark.asyncio
async def test_completed_but_undelivered_preview_is_revoked():
    for cancel_caller in (False, True):
        checking = asyncio.Event()
        discarded = AsyncMock()

        async def disconnect():
            checking.set()
            if cancel_caller:
                await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        async def render():
            return {"token": "SIMULATED-finished-preview"}

        task = asyncio.create_task(prepare_for_viewer(
            SimpleNamespace(receive=disconnect), render, discard=discarded,
        ))
        await checking.wait()
        if cancel_caller:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel_caller else ValueError):
            await task
        discarded.assert_awaited_once_with({"token": "SIMULATED-finished-preview"})


@pytest.mark.asyncio
async def test_disconnect_across_http_middleware_stops_work_before_request_timeout():
    from fastapi import FastAPI, Request
    from fastapi.responses import Response

    app = FastAPI()
    started, stopped = asyncio.Event(), asyncio.Event()
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    outcome = []

    @app.middleware("http")
    async def outer(request, call_next):
        return await call_next(request)

    @app.middleware("http")
    async def inner(request, call_next):
        return await call_next(request)

    async def listing():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    @app.get("/")
    async def browse(request: Request):
        try:
            await prepare_for_viewer(request, listing, timeout=1.5)
        except (TimeoutError, ValueError) as exc:
            outcome.append(str(exc))
        return Response(status_code=204)

    async def receive():
        await asyncio.sleep(0)
        return await messages.get()

    scope = dict(type="http", http_version="1.1", method="GET", scheme="http", path="/",
                 query_string=b"", headers=[], server=("testserver", 80), client=("127.0.0.1", 1))
    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as group:
            group.create_task(app(scope, receive, AsyncMock()))
            await started.wait()
            messages.put_nowait({"type": "http.disconnect"})
    assert stopped.is_set()
    assert outcome == ["archive_preview_cancelled"]
