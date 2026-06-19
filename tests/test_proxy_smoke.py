"""Smoke test for the local proxy without hitting real Colab.

Spins up a fake 'runtime' (aiohttp server that echoes back the
X-Colab-Runtime-Proxy-Token header value), points the Proxy at it,
and verifies that requests through 127.0.0.1:<proxy_port> arrive
upstream with the injected header.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Allow running directly: `uv run python tests/test_proxy_smoke.py`
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

import aiohttp
from aiohttp import web

from colab_nvim.official import ConnectionInfo
from colab_nvim.proxy import Proxy, ProxyState


class FakeRuntime:
    """Pretends to be a Colab-proxied Jupyter server."""

    def __init__(self):
        self.received_tokens: list[str] = []
        self.received_ws_tokens: list[str] = []
        self._runner: web.AppRunner | None = None
        self.base: str = ""

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/api/kernels", self._kernels)
        app.router.add_get("/api/kernels/abc/channels", self._channels)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="127.0.0.1", port=0)
        await site.start()
        host, port = site._server.sockets[0].getsockname()[:2]
        self.base = f"http://{host}:{port}"
        return self.base

    async def stop(self):
        assert self._runner is not None
        await self._runner.cleanup()

    async def _kernels(self, request: web.Request) -> web.Response:
        self.received_tokens.append(request.headers.get("X-Colab-Runtime-Proxy-Token", ""))
        return web.json_response([{"id": "abc", "name": "python3"}])

    async def _channels(self, request: web.Request) -> web.WebSocketResponse:
        self.received_ws_tokens.append(request.headers.get("X-Colab-Runtime-Proxy-Token", ""))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await ws.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                await ws.send_bytes(msg.data)
            else:
                break
        return ws


class StubColabProvider:
    def __init__(self):
        self.refresh_calls = 0

    async def refresh_connection(self, endpoint: str) -> ConnectionInfo:
        self.refresh_calls += 1
        return ConnectionInfo(
            name="fake",
            endpoint=endpoint,
            url=self._upstream_base,
            token=f"refreshed-{self.refresh_calls}",
            expires_in_seconds=3600,
        )


async def run() -> int:
    runtime = FakeRuntime()
    upstream = await runtime.start()
    print(f"[fake runtime] {upstream}")

    connection = ConnectionInfo(
        name="fake",
        endpoint="fake-endpoint",
        url=upstream,
        token="initial-token",
        expires_in_seconds=3600,
        variant="CPU",
        accelerator="NONE",
    )
    state = ProxyState(connection=connection)
    stub = StubColabProvider()
    stub._upstream_base = upstream  # type: ignore[attr-defined]
    proxy = Proxy(stub, state, port=0)
    proxy_url = await proxy.start()
    print(f"[proxy] {proxy_url}")

    failures = 0

    async with aiohttp.ClientSession() as client:
        # 1) HTTP through proxy
        async with client.get(f"{proxy_url}/api/kernels") as resp:
            body = await resp.json()
        assert resp.status == 200, f"unexpected status: {resp.status}"
        assert body[0]["id"] == "abc", body
        assert runtime.received_tokens[-1] == "initial-token", runtime.received_tokens
        print(f"[ok] HTTP forwarded with token={runtime.received_tokens[-1]}")

        # 2) WS through proxy
        async with client.ws_connect(f"{proxy_url}/api/kernels/abc/channels") as ws:
            request = {
                "header": {"msg_type": "kernel_info_request"},
                "parent_header": {},
                "metadata": {},
                "content": {},
                "channel": "shell",
            }
            await ws.send_json(request)
            msg = await ws.receive()
            assert msg.type == aiohttp.WSMsgType.TEXT, msg
            assert msg.json()["header"]["msg_type"] == "kernel_info_request"
        assert runtime.received_ws_tokens[-1] == "initial-token", runtime.received_ws_tokens
        print(f"[ok] WS forwarded with token={runtime.received_ws_tokens[-1]}")

        # 3) Force refresh and confirm the next HTTP carries the new token
        await proxy.tokens.force_refresh()
        async with client.get(f"{proxy_url}/api/kernels") as resp:
            await resp.read()
        assert runtime.received_tokens[-1] == "refreshed-1", runtime.received_tokens
        print(f"[ok] token refresh propagated: {runtime.received_tokens[-1]}")

    await proxy.stop()
    await runtime.stop()
    print(f"[done] failures={failures}")
    return failures


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
