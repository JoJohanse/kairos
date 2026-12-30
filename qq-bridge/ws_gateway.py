"""QQ Bot WebSocket gateway: Hello / Identify / Resume / heartbeat / reconnect."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import aiohttp
import httpx

from config import BridgeConfig, GATEWAY_PATH, USER_AGENT
from qq_token import TokenManager

logger = logging.getLogger("alma-qq-bridge.gateway")

INBOUND_EVENTS = frozenset(
    {"C2C_MESSAGE_CREATE", "C2C_SINGLE_MESSAGE", "GROUP_AT_MESSAGE_CREATE"}
)

# Fatal: stop reconnecting until operator intervenes.
FATAL_CLOSE_CODES = {
    4001: "invalid opcode",
    4002: "invalid payload",
    4010: "invalid shard",
    4011: "sharding required",
    4012: "invalid API version",
    4013: "invalid intent",
    4014: "intent not authorized",
    4914: "offline/sandbox-only",
    4915: "banned",
}
# Session is gone; clear session_id/last_seq and Identify on next Hello.
# 4009 is not here: it is resumable per the QQ protocol.
SESSION_INVALID_CLOSE_CODES = {4006, 4007} | set(range(4900, 4914))
RECONNECT_BACKOFF = [2, 5, 10, 30, 60]
RATE_LIMIT_DELAY = 60
QUICK_DISCONNECT_THRESHOLD = 5.0
MAX_QUICK_DISCONNECT_COUNT = 3
MAX_RECONNECT_ATTEMPTS = 100


@dataclass(frozen=True)
class CloseAction:
    kind: str  # fatal | rate_limit | refresh_token | clear_session | resume | reconnect
    reason: str


def classify_close(code: Optional[int]) -> CloseAction:
    """Map a QQ WS close code to the recovery action."""
    if code in FATAL_CLOSE_CODES:
        return CloseAction("fatal", FATAL_CLOSE_CODES[code])
    if code == 4008:
        return CloseAction("rate_limit", "send rate limited")
    if code == 4004:
        return CloseAction("refresh_token", "invalid token")
    if code in SESSION_INVALID_CLOSE_CODES:
        return CloseAction("clear_session", "invalid session")
    if code == 4009:
        return CloseAction("resume", "connection timeout (resumable)")
    return CloseAction("reconnect", "transport closed")


class QQGateway:
    """Single WebSocket connection with automatic Resume/Identify recovery.

    For tests, *ws_factory*, *sleep* and *clock* can be injected; no real QQ
    connection is opened unless run() is called with the defaults.
    """

    def __init__(
        self,
        config: BridgeConfig,
        tokens: TokenManager,
        on_event: Callable[[str, dict], Awaitable[Any]],
        http_client: Optional[httpx.AsyncClient] = None,
        ws_factory: Optional[Callable[[str], Awaitable[Any]]] = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.tokens = tokens
        self.on_event = on_event
        self._http_client = http_client
        self._owns_client = http_client is None
        self._ws_factory = ws_factory
        self._sleep = sleep
        self._clock = clock
        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Any = None
        self._running = False
        self._session_id: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._heartbeat_interval = 30.0
        self.fatal_reason: Optional[str] = None

    @property
    def is_connected(self) -> bool:
        return bool(self._ws is not None and not getattr(self._ws, "closed", True))

    async def _close_ws(self) -> None:
        if self._ws is not None and not getattr(self._ws, "closed", True):
            try:
                await self._ws.close()
            except Exception:
                pass
        self._ws = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _get_gateway_url(self) -> str:
        token = await self.tokens.get()
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self.config.api_timeout)
        resp = await self._http_client.get(
            f"{self.config.api_base}{self.config.gateway_path}",
            headers={"Authorization": f"QQBot {token}", "User-Agent": USER_AGENT},
        )
        if resp.status_code >= 400:
            if resp.status_code == 401:
                self.tokens.invalidate()
            raise RuntimeError(f"gateway URL HTTP {resp.status_code}")
        data = resp.json()
        url = data.get("url") if isinstance(data, dict) else None
        if not url:
            raise RuntimeError("gateway response missing url")
        return str(url)

    async def _open_ws(self) -> None:
        await self._close_ws()
        url = await self._get_gateway_url()
        if self._ws_factory is not None:
            self._ws = await self._ws_factory(url)
        else:
            proxy_vars = ("WSS_PROXY", "wss_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
            proxy = next((v for v in map(os.getenv, proxy_vars) if v), None)
            self._session = aiohttp.ClientSession(trust_env=True)
            self._ws = await self._session.ws_connect(
                url, headers={"User-Agent": USER_AGENT}, timeout=20.0, proxy=proxy
            )
        logger.info("WebSocket connected (session_id=%s)", self._session_id)

    @staticmethod
    def _spawn(coro: Awaitable[Any]) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            if hasattr(coro, "close"):
                coro.close()

    async def _send(self, payload: dict) -> None:
        if self._ws is None or getattr(self._ws, "closed", True):
            return
        await self._ws.send_json(payload)

    async def send_identify(self) -> None:
        token = await self.tokens.get()
        await self._send(
            {
                "op": 2,
                "d": {
                    "token": f"QQBot {token}",
                    "intents": self.config.intents,
                    "shard": [0, 1],
                    "properties": {
                        "$os": "Linux",
                        "$browser": "alma-qq-bridge",
                        "$device": "alma-qq-bridge",
                    },
                },
            }
        )
        logger.info("Identify sent")

    async def send_resume(self) -> None:
        token = await self.tokens.get()
        await self._send(
            {
                "op": 6,
                "d": {
                    "token": f"QQBot {token}",
                    "session_id": self._session_id,
                    "seq": self._last_seq,
                },
            }
        )
        logger.info("Resume sent (session_id=%s, seq=%s)", self._session_id, self._last_seq)

    async def send_heartbeat(self) -> None:
        await self._send({"op": 1, "d": self._last_seq})

    def dispatch_payload(self, payload: dict) -> None:
        """Handle one parsed WS frame synchronously; spawn async work as tasks."""
        if not isinstance(payload, dict):
            return
        op = payload.get("op")
        t = payload.get("t")
        s = payload.get("s")
        d = payload.get("d")
        if isinstance(s, int) and (self._last_seq is None or s > self._last_seq):
            self._last_seq = s

        if op == 10:  # Hello
            interval_ms = (d or {}).get("heartbeat_interval", 30000) if isinstance(d, dict) else 30000
            self._heartbeat_interval = max(1.0, float(interval_ms) / 1000.0 * 0.8)
            if self._session_id and self._last_seq is not None:
                self._spawn(self.send_resume())
            else:
                self._spawn(self.send_identify())
        elif op == 0 and t:
            if t == "READY" and isinstance(d, dict):
                self._session_id = d.get("session_id")
                logger.info("Ready (session_id=%s)", self._session_id)
            elif t == "RESUMED":
                logger.info("Session resumed")
            elif t in INBOUND_EVENTS:
                self._spawn(self.on_event(t, d if isinstance(d, dict) else {}))
        elif op == 7:  # Server Reconnect
            self._spawn(self._close_ws())
        elif op == 9:  # Invalid Session: d=True resumable, d=False re-identify
            if not d:
                self._session_id = None
                self._last_seq = None
            self._spawn(self._close_ws())
        elif op == 11:  # Heartbeat ACK
            pass

    @staticmethod
    def _parse_frame(msg: Any) -> Optional[tuple[str, Any, Any]]:
        """Normalize an aiohttp WSMessage (or a test double) to (kind, data, extra)."""
        msg_type = getattr(msg, "type", None)
        name = getattr(msg_type, "name", None)
        if name is None:
            # Test double returning a parsed dict directly.
            if isinstance(msg, dict):
                return ("text", msg, None)
            return None
        if name == "TEXT":
            return ("text", getattr(msg, "data", None), None)
        if name == "CLOSE":
            return ("close", getattr(msg, "data", None), getattr(msg, "extra", ""))
        if name in ("CLOSED", "ERROR"):
            return ("error", None, name)
        return None

    async def _read_events(self) -> None:
        if self._ws is None or getattr(self._ws, "closed", True):
            raise RuntimeError("WebSocket not connected")
        while self._running and self._ws is not None and not getattr(self._ws, "closed", True):
            msg = await self._ws.receive()
            frame = self._parse_frame(msg)
            if frame is None:
                continue
            kind, data, extra = frame
            if kind == "text":
                try:
                    payload = json.loads(data)
                except (ValueError, TypeError):
                    logger.warning("Ignoring non-JSON WS frame")
                    continue
                self.dispatch_payload(payload)
            elif kind == "close":
                raise WSClose(int(data or 0), str(extra or ""))
            else:
                raise RuntimeError(f"WebSocket {extra}")

    async def _heartbeat_loop(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            while self._running:
                await self._sleep(self._heartbeat_interval)
                if self.is_connected:
                    try:
                        await self.send_heartbeat()
                    except Exception as exc:
                        logger.debug("Heartbeat failed: %s", exc)

    async def stop(self) -> None:
        self._running = False
        await self._close_ws()

    async def run(self) -> None:
        """Maintain the gateway connection until a fatal close code or stop()."""
        self._running = True
        backoff_idx = 0
        quick_disconnects = 0
        attempts = 0
        heart_task: Optional[asyncio.Task] = None
        try:
            while self._running:
                connect_time = self._clock()
                try:
                    await self._open_ws()
                    backoff_idx = quick_disconnects = attempts = 0
                    heart_task = asyncio.create_task(self._heartbeat_loop())
                    await self._read_events()
                    backoff_idx = quick_disconnects = 0
                except asyncio.CancelledError:
                    raise
                except WSClose as exc:
                    action = classify_close(exc.code)
                    logger.warning("WS close code=%s reason=%s action=%s", exc.code, exc.reason, action.kind)
                    if action.kind == "fatal":
                        self.fatal_reason = action.reason
                        logger.error("Fatal QQ close code %s: %s", exc.code, action.reason)
                        break
                    if self._clock() - connect_time < QUICK_DISCONNECT_THRESHOLD and connect_time > 0:
                        quick_disconnects += 1
                        if quick_disconnects >= MAX_QUICK_DISCONNECT_COUNT:
                            logger.warning("Too many quick disconnects; using max backoff")
                            backoff_idx = len(RECONNECT_BACKOFF) - 1
                    else:
                        quick_disconnects = 0
                    if action.kind == "refresh_token":
                        self.tokens.invalidate()
                    elif action.kind == "clear_session":
                        self._session_id = None
                        self._last_seq = None
                    delay = RATE_LIMIT_DELAY if action.kind == "rate_limit" else RECONNECT_BACKOFF[
                        min(backoff_idx, len(RECONNECT_BACKOFF) - 1)
                    ]
                    backoff_idx += 1
                    attempts += 1
                    if attempts > MAX_RECONNECT_ATTEMPTS:
                        logger.error("Max reconnect attempts reached")
                        break
                    logger.info("Reconnecting in %ds (attempt %d)", delay, attempts)
                    await self._sleep(delay)
                except Exception as exc:
                    if not self._running:
                        break
                    logger.warning("WS error: %s", exc)
                    backoff_idx += 1
                    attempts += 1
                    if attempts > MAX_RECONNECT_ATTEMPTS:
                        break
                    await self._sleep(RECONNECT_BACKOFF[min(backoff_idx, len(RECONNECT_BACKOFF) - 1)])
                finally:
                    if heart_task is not None:
                        heart_task.cancel()
                        heart_task = None
                    await self._close_ws()
        finally:
            self._running = False
            if heart_task is not None:
                heart_task.cancel()
            await self._close_ws()
            if self._owns_client and self._http_client is not None:
                await self._http_client.aclose()
                self._http_client = None


class WSClose(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"WebSocket closed (code={code}, reason={reason})")
