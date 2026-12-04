from __future__ import annotations
"""WebSocket client — background thread with its own asyncio loop.

Records the moment each DRAW signal arrives and automatically injects
client_time_ms into fire messages so the server can compare true reaction
times rather than packet-arrival order.
"""
import asyncio
import json
import os
import queue
import socket
import ssl
import threading
import time
import traceback

import certifi
import websockets
from dotenv import load_dotenv
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from paths import user_data_dir
from version import DEFAULT_RELAY_URL

load_dotenv()
_SERVER_URL = os.environ.get("SERVER_URL", DEFAULT_RELAY_URL)


_LOG_MAX_BYTES = 512 * 1024


def friendly_error(exc: BaseException, was_connected: bool = False) -> str:
    """Map a connection exception to a short message that fits the error line.

    Raw exception text (e.g. "[SSL: CERTIFICATE_VERIFY_FAILED] certificate
    verify failed: unable to get local issuer certificate (_ssl.c:1006)")
    overflows the screen and means nothing to players. The full detail
    goes to network.log instead.
    """
    if isinstance(exc, ConnectionClosed):
        rcvd = exc.rcvd
        if rcvd is not None and rcvd.code == 1013:
            return "SERVER FULL - TRY AGAIN LATER"
        return "CONNECTION LOST"
    if was_connected:
        return "CONNECTION LOST"
    # Order matters: SSL errors and timeouts are OSError subclasses.
    if isinstance(exc, ssl.SSLError):
        return "SECURE CONNECTION FAILED"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "SERVER NOT RESPONDING"
    if isinstance(exc, socket.gaierror):
        return "NO INTERNET CONNECTION"
    if isinstance(exc, (ConnectionRefusedError, InvalidHandshake)):
        return "SERVER UNAVAILABLE"
    if isinstance(exc, OSError):
        return "CAN'T REACH SERVER"
    return "CONNECTION FAILED"


def _log_network_error(exc: BaseException, url: str) -> None:
    """Append the full traceback to network.log for bug reports.

    Frozen builds have no console, so this is the only record of what
    actually went wrong. Capped so a flaky connection can't grow it forever.
    """
    path = os.path.join(user_data_dir(), "network.log")
    try:
        mode = "w" if os.path.exists(path) and os.path.getsize(path) > _LOG_MAX_BYTES else "a"
        with open(path, mode) as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  {url} ---\n")
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=f)
    except OSError:
        pass


class NetworkClient:
    def __init__(self):
        self.incoming: queue.Queue = queue.Queue()
        self.connected = False
        self.error: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self._out_queue: asyncio.Queue | None = None
        self._draw_receive_time: float | None = None
        self._closing = False  # True once *we* asked to close the socket

    def connect(self, url: str = None):
        """Connect to relay server. Accepts full ws:// URL or bare host string."""
        url = url or _SERVER_URL
        if not url.startswith("ws://") and not url.startswith("wss://"):
            url = f"ws://{url}:8765"
        self._url = url
        self.connected = False
        self.error = None
        self._closing = False
        self._draw_receive_time = None
        self._loop = asyncio.new_event_loop()
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def _run(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    async def _main(self):
        try:
            # Use certifi's CA bundle: frozen builds (PyInstaller, esp. macOS)
            # can't find the system CA store, so TLS verification fails with
            # "unable to get local issuer certificate" without this.
            ssl_ctx = None
            if self._url.startswith("wss://"):
                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            async with websockets.connect(self._url, open_timeout=5, ssl=ssl_ctx) as ws:
                self._ws = ws
                self._out_queue = asyncio.Queue()
                self.connected = True
                send_task = asyncio.ensure_future(self._send_loop())
                try:
                    await self._recv_loop()
                finally:
                    send_task.cancel()
                if not self._closing:
                    # The server closed cleanly (e.g. relay restart sends
                    # 1001 "going away"). `async for` swallows that, so
                    # surface it or the player sits waiting forever.
                    raise ConnectionError("server closed the connection")
        except Exception as e:
            _log_network_error(e, self._url)
            self.error = friendly_error(e, was_connected=self.connected)
            self.connected = False
            self.incoming.put({"type": "connect_error", "msg": self.error})

    async def _recv_loop(self):
        async for raw in self._ws:
            msg = json.loads(raw)
            if msg.get("type") == "draw":
                self._draw_receive_time = time.perf_counter()
            elif msg.get("type") == "ping":
                await self._ws.send(json.dumps({"type": "pong", "t": msg["t"]}))
                continue
            self.incoming.put(msg)

    async def _send_loop(self):
        while True:
            msg = await self._out_queue.get()
            if msg is None:
                break
            await self._ws.send(json.dumps(msg))

    def send(self, msg: dict):
        # Automatically stamp fire events with the local reaction time so
        # the server can pick the winner by true reaction speed.
        if msg.get("type") == "fire" and self._draw_receive_time is not None:
            msg = {**msg, "client_time_ms": round(
                (time.perf_counter() - self._draw_receive_time) * 1000
            )}
        if self._loop and self._out_queue is not None:
            asyncio.run_coroutine_threadsafe(self._out_queue.put(msg), self._loop)

    def poll(self) -> dict | None:
        try:
            return self.incoming.get_nowait()
        except queue.Empty:
            return None

    def close(self):
        self._closing = True
        # Loop stops once the connection has already died; scheduling on it
        # then would just leak an un-awaited coroutine.
        if self._loop and self._ws and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
        self.connected = False
