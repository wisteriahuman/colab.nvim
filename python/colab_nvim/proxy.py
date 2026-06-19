"""Local HTTP+WS proxy that fronts a Colab runtime as a vanilla Jupyter server.

Molten-nvim (or any Jupyter client) talks to http://127.0.0.1:<port>. We forward
to the runtime's proxy URL, injecting the X-Colab-Runtime-Proxy-Token header on
every request and WebSocket upgrade.

Token-refresh strategy (per Codex review):
  - single async-lock around refresh
  - refresh ~30s before expiry with +/- jitter
  - on 401/403 from upstream, refresh once and retry the request
  - WebSockets: if upstream closes, the client (molten) reconnects; we just need
    a fresh token at upgrade time
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import random
import struct
import time
import uuid
from dataclasses import dataclass
import aiohttp
from aiohttp import web

from .official import ConnectionInfo, OfficialColab

LOG = logging.getLogger("colab_nvim.proxy")

HOP_BY_HOP = frozenset({
    "authorization",
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})

REFRESH_LEAD_SECONDS = 30.0
REFRESH_JITTER = 10.0
V1_WS_PROTOCOL = "v1.kernel.websocket.jupyter.org"


@dataclass
class ProxyState:
    connection: ConnectionInfo

    @property
    def token(self) -> str:
        return self.connection.token

    @property
    def url(self) -> str:
        return self.connection.url

    @property
    def expires_in_seconds(self) -> int:
        return self.connection.expires_in_seconds


class TokenManager:
    """Owns the runtime proxy token and refreshes it ahead of expiry."""

    def __init__(self, provider: OfficialColab, state: ProxyState):
        self.provider = provider
        self.state = state
        self._lock = asyncio.Lock()
        self._refresher: asyncio.Task | None = None
        self._last_refresh_at = 0.0

    async def current_token(self) -> str:
        return self.state.token

    async def force_refresh(self) -> None:
        # Dedup concurrent callers: if a refresh completed after we requested one,
        # the in-flight token is already as new as we'd produce.
        requested_at = time.monotonic()
        async with self._lock:
            if self._last_refresh_at > requested_at:
                return
            info = await self.provider.refresh_connection(
                self.state.connection.endpoint
            )
            self.state.connection = info
            self._last_refresh_at = time.monotonic()
            LOG.info("refreshed runtime proxy token (ttl=%ss)", info.expires_in_seconds)

    def start_background_refresh(self) -> None:
        if self._refresher is None:
            self._refresher = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._refresher is not None:
            self._refresher.cancel()
            try:
                await self._refresher
            except asyncio.CancelledError:
                pass
            self._refresher = None

    async def _loop(self) -> None:
        try:
            while True:
                ttl = self.state.expires_in_seconds
                # Refresh ~REFRESH_LEAD_SECONDS before expiry with jitter to avoid
                # stampedes. If ttl is already within the lead window, refresh now;
                # a tiny floor keeps us from busy-looping on persistent failure.
                sleep_for = max(1.0, ttl - REFRESH_LEAD_SECONDS - random.uniform(0, REFRESH_JITTER))
                await asyncio.sleep(sleep_for)
                while True:
                    try:
                        await self.force_refresh()
                        break
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("background token refresh failed: %s", exc)
                        await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            raise


def _filter_headers(headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP}


def _binary_message_to_text(data: bytes) -> str:
    """Convert Jupyter's default binary websocket envelope to JSON text."""
    if len(data) < 8:
        raise ValueError("Jupyter websocket frame is too short")

    nbufs = struct.unpack("!I", data[:4])[0]
    header_size = 4 * (nbufs + 1)
    if nbufs < 1 or len(data) < header_size:
        raise ValueError("invalid Jupyter websocket buffer count")

    offsets = list(struct.unpack(f"!{nbufs}I", data[4:header_size]))
    offsets.append(len(data))
    if offsets[0] != header_size or any(
        start > stop or stop > len(data)
        for start, stop in zip(offsets[:-1], offsets[1:])
    ):
        raise ValueError("invalid Jupyter websocket buffer offsets")

    message = json.loads(data[offsets[0]:offsets[1]].decode("utf-8"))
    if nbufs > 1:
        message["buffers"] = [
            base64.b64encode(data[start:stop]).decode("ascii")
            for start, stop in zip(offsets[1:-1], offsets[2:])
        ]
    return json.dumps(message)


def _normalize_text_message(data: str, *, session_id: str | None = None) -> str:
    """Normalize Molten's minimal JSON into a complete Jupyter request."""
    message = json.loads(data)
    original_header = message.get("header", {})
    message["header"] = {
        "msg_id": original_header.get("msg_id", uuid.uuid4().hex),
        "username": original_header.get("username", "molten"),
        "session": session_id or original_header.get("session", uuid.uuid4().hex),
        "date": str(datetime.now(timezone.utc)),
        "msg_type": original_header["msg_type"],
        "version": "5.4",
    }
    message["parent_header"] = {}
    if message["header"]["msg_type"] == "execute_request":
        content = message.setdefault("content", {})
        content.setdefault("silent", False)
        content.setdefault("store_history", not content["silent"])
        content.setdefault("user_expressions", {})
        content.setdefault("allow_stdin", False)
        content.setdefault("stop_on_error", True)
    message.setdefault("channel", "shell")
    message.setdefault("buffers", [])
    return json.dumps(message)


def _raw_text_message_to_v1(data: str) -> bytes:
    """Encode an already normalized Jupyter JSON message as v1."""
    message = json.loads(data)
    channel = message.get("channel", "shell").encode("utf-8")
    parts = [
        json.dumps(message.get(name, {})).encode("utf-8")
        for name in ("header", "parent_header", "metadata", "content")
    ]
    for buffer in message.get("buffers", []):
        parts.append(base64.b64decode(buffer))

    offsets = [8 * (len(parts) + 3)]
    offsets.append(offsets[-1] + len(channel))
    for part in parts:
        offsets.append(offsets[-1] + len(part))
    return b"".join(
        [
            len(offsets).to_bytes(8, byteorder="little"),
            *(offset.to_bytes(8, byteorder="little") for offset in offsets),
            channel,
            *parts,
        ]
    )


def _text_message_to_v1(data: str, *, session_id: str | None = None) -> bytes:
    """Convert Molten's legacy JSON message to Jupyter's v1 websocket format."""
    return _raw_text_message_to_v1(
        _normalize_text_message(data, session_id=session_id)
    )


def _v1_message_to_text(data: bytes) -> str:
    """Convert Jupyter's v1 websocket format to Molten's legacy JSON."""
    if len(data) < 24:
        raise ValueError("Jupyter v1 websocket frame is too short")
    offset_count = int.from_bytes(data[:8], byteorder="little")
    header_size = 8 * (offset_count + 1)
    if offset_count < 6 or len(data) < header_size:
        raise ValueError("invalid Jupyter v1 websocket offset count")

    offsets = [
        int.from_bytes(data[8 * (i + 1):8 * (i + 2)], byteorder="little")
        for i in range(offset_count)
    ]
    if offsets[0] != header_size or any(
        start > stop or stop > len(data)
        for start, stop in zip(offsets[:-1], offsets[1:])
    ):
        raise ValueError("invalid Jupyter v1 websocket offsets")

    channel = data[offsets[0]:offsets[1]].decode("utf-8")
    parts = [
        data[offsets[i]:offsets[i + 1]]
        for i in range(1, offset_count - 1)
    ]
    if len(parts) < 4:
        raise ValueError("Jupyter v1 websocket message has too few parts")

    message = {
        "header": json.loads(parts[0]),
        "parent_header": json.loads(parts[1]),
        "metadata": json.loads(parts[2]),
        "content": json.loads(parts[3]),
        "channel": channel,
    }
    message["msg_type"] = message["header"].get("msg_type")
    if len(parts) > 4:
        message["buffers"] = [
            base64.b64encode(buffer).decode("ascii")
            for buffer in parts[4:]
        ]
    return json.dumps(message)


class Proxy:
    def __init__(self, provider: OfficialColab, state: ProxyState, *, host: str = "127.0.0.1", port: int = 0):
        self.provider = provider
        self.state = state
        self.host = host
        self.port = port
        self.tokens = TokenManager(provider, state)
        self._session: aiohttp.ClientSession | None = None
        self._site: web.TCPSite | None = None
        self._runner: web.AppRunner | None = None

    def upstream_base(self) -> str:
        return self.state.url.rstrip("/")

    async def _upstream_session(self) -> aiohttp.ClientSession:
        assert self._session is not None
        return self._session

    async def _request_headers(self, incoming: dict[str, str]) -> dict[str, str]:
        token = await self.tokens.current_token()
        out = _filter_headers(incoming)
        out["X-Colab-Runtime-Proxy-Token"] = token
        out["X-Colab-Client-Agent"] = "colab-cli"
        return out

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        target = f"{self.upstream_base()}{request.rel_url}"
        body = await request.read()

        for attempt in range(2):
            headers = await self._request_headers(dict(request.headers))
            session = await self._upstream_session()
            try:
                async with session.request(
                    request.method,
                    target,
                    headers=headers,
                    data=body,
                    allow_redirects=False,
                ) as upstream:
                    if upstream.status in (401, 403) and attempt == 0:
                        LOG.info("upstream %s; refreshing token and retrying", upstream.status)
                        await self.tokens.force_refresh()
                        continue

                    resp = web.StreamResponse(
                        status=upstream.status,
                        headers=_filter_headers(upstream.headers),
                    )
                    await resp.prepare(request)
                    async for chunk in upstream.content.iter_any():
                        await resp.write(chunk)
                    await resp.write_eof()
                    return resp
            except aiohttp.ClientError as exc:
                if attempt == 0:
                    LOG.warning("upstream error %s; retrying once", exc)
                    continue
                raise

        return web.Response(status=502, text="colab.nvim proxy: upstream failed")

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        token = await self.tokens.current_token()
        target = self.upstream_base().replace("https://", "wss://").replace("http://", "ws://")
        query = request.rel_url.query.copy()
        upstream_session_id = query.get("session_id") or uuid.uuid4().hex
        if "session_id" not in query:
            query["session_id"] = upstream_session_id
        target = f"{target}{request.rel_url.with_query(query)}"

        # Sec-WebSocket-Protocol values may be comma-joined within one header line
        # or split across multiple. Normalize to a flat list of candidates.
        requested_protocols: list[str] = []
        for value in request.headers.getall("Sec-WebSocket-Protocol", []):
            requested_protocols.extend(p.strip() for p in value.split(",") if p.strip())

        legacy_client = not requested_protocols
        # Colab currently uses the default text protocol even when a v1
        # subprotocol is requested, and does not echo the protocol header.
        upstream_protocols: list[str] = []
        session = await self._upstream_session()
        ws_headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        }

        # Connect upstream FIRST so we can echo the negotiated subprotocol back to
        # the client. If we prepared client_ws before knowing which protocol the
        # upstream picked, molten could end up with a different one than the kernel.
        try:
            upstream_ws = await session.ws_connect(
                target,
                headers=ws_headers,
                protocols=upstream_protocols,
                max_msg_size=0,
            )
        except aiohttp.WSServerHandshakeError as exc:
            LOG.error("WS handshake to upstream failed: %s", exc)
            # Best-effort response to the client.
            client_ws = web.WebSocketResponse()
            await client_ws.prepare(request)
            await client_ws.close(code=1011, message=b"upstream handshake failed")
            return client_ws

        # Colab accepts the v1 protocol and uses its binary framing, but does
        # not echo Sec-WebSocket-Protocol in the handshake. Echo the client's
        # requested protocol locally so strict websocket clients stay open.
        negotiated = requested_protocols
        client_ws = web.WebSocketResponse(protocols=negotiated)
        await client_ws.prepare(request)

        try:
            await asyncio.gather(
                _pump_ws(
                    client_ws,
                    upstream_ws,
                    text_transform=(
                        lambda data: _normalize_text_message(
                            data,
                            session_id=upstream_session_id,
                        )
                    )
                    if legacy_client
                    else None,
                    binary_transform=_v1_message_to_text
                    if not legacy_client
                    else None,
                ),
                _pump_ws(
                    upstream_ws,
                    client_ws,
                    text_transform=_raw_text_message_to_v1
                    if not legacy_client
                    else None,
                    binary_transform=_binary_message_to_text
                    if legacy_client
                    else None,
                ),
                return_exceptions=True,
            )
        finally:
            if not upstream_ws.closed:
                await upstream_ws.close()
            if not client_ws.closed:
                await client_ws.close()
        return client_ws

    async def _router(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._handle_ws(request)
        return await self._handle_http(request)

    async def start(self) -> str:
        # Connector with explicit limits so we don't deadlock under bursty traffic.
        connector = aiohttp.TCPConnector(limit=100, force_close=False)
        self._session = aiohttp.ClientSession(connector=connector)

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._router)
        self._runner = web.AppRunner(app, handle_signals=False)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self.host, port=self.port)
        await self._site.start()

        # Resolve the actual port if we asked for 0.
        actual = self._site._server.sockets[0].getsockname()[:2]  # type: ignore[union-attr]
        self.host, self.port = actual
        self.tokens.start_background_refresh()
        return f"http://{self.host}:{self.port}"

    async def stop(self) -> None:
        await self.tokens.stop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None


async def _pump_ws(
    src,
    dst,
    *,
    text_transform=None,
    binary_transform=None,
) -> None:
    try:
        async for msg in src:
            if msg.type == aiohttp.WSMsgType.TEXT:
                transformed = text_transform(msg.data) if text_transform else msg.data
                if isinstance(transformed, bytes):
                    await dst.send_bytes(transformed)
                else:
                    await dst.send_str(transformed)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                if binary_transform:
                    transformed = binary_transform(msg.data)
                    if isinstance(transformed, bytes):
                        await dst.send_bytes(transformed)
                    else:
                        await dst.send_str(transformed)
                else:
                    await dst.send_bytes(msg.data)
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                LOG.warning("ws error: %s", src.exception())
                break
    except Exception as exc:  # noqa: BLE001
        LOG.warning("ws pump terminated: %s", exc)
    finally:
        if not dst.closed:
            await dst.close()
