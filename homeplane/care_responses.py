"""让 Codex 的结构化视觉复核兼容 llama.cpp 的本机 Responses 接口。"""

import asyncio
import socket
from contextlib import asynccontextmanager, nullcontext

import httpx
import uvicorn
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, Router

from .intelligence.budget import EnhancementUnavailable


class LocalReviewServer(uvicorn.Server):
    def capture_signals(self):
        # 此监听仅与一次复核同生共死，宿主负责进程信号。
        return nullcontext()


@asynccontextmanager
async def llama_cpp_review_endpoint(port):
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                timeout=httpx.Timeout(45, connect=3)) as model:
        async def forward(request):
            payload = None
            if request.method == "POST":
                payload = await request.json()
                # Codex 会附带交互提问工具。此复核只需原有图像和 JSON 结构。
                for name in ("tools", "tool_choice", "parallel_tool_calls"):
                    payload.pop(name, None)
            outgoing = model.build_request(request.method, request.url.path, params=request.query_params, json=payload)
            try:
                upstream = await model.send(outgoing, stream=True)
            except httpx.HTTPError:
                return Response(status_code=502)
            return StreamingResponse(
                upstream.aiter_bytes(), status_code=upstream.status_code,
                headers={"content-type": upstream.headers.get("content-type", "application/json")},
                background=BackgroundTask(upstream.aclose),
            )

        router = Router(routes=[
            Route("/v1/models", forward, methods=["GET"]),
            Route("/v1/responses", forward, methods=["POST"]),
        ])
        server = LocalReviewServer(uvicorn.Config(
            router, access_log=False, log_config=None, lifespan="off", ws="none", proxy_headers=False,
            timeout_graceful_shutdown=1,
        ))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            relay_port = listener.getsockname()[1]
            running = asyncio.create_task(server.serve(sockets=[listener]), name="friday-care-local-responses")
            try:
                try:
                    async with asyncio.timeout(2):
                        while not server.started:
                            if running.done():
                                raise EnhancementUnavailable("codex_local_unavailable")
                            await asyncio.sleep(.01)
                except TimeoutError:
                    raise EnhancementUnavailable("codex_local_unavailable") from None
                yield relay_port
            finally:
                server.should_exit = True
                await asyncio.gather(running, return_exceptions=True)
