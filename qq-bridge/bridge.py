"""Core QQ <-> Alma bridge logic and the loopback POST /push endpoint."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import ContentTypeError, web

from alma_client import AlmaClient
from chunking import strip_at_mention
from config import BridgeConfig
from qq_api import QQRestClient
from thread_store import ThreadMappingStore
from qq_token import TokenManager

logger = logging.getLogger("alma-qq-bridge.bridge")

DEDUP_WINDOW_SECONDS = 300.0
DEDUP_MAX_SIZE = 1000


class MessageDeduplicator:
    """Bounded TTL set of (msg_id, msg_seq) keys."""

    def __init__(self, ttl: float = DEDUP_WINDOW_SECONDS, max_size: int = DEDUP_MAX_SIZE) -> None:
        self._ttl = ttl
        self._max_size = max_size
        self._items: Dict[Tuple[str, str], float] = {}

    def is_duplicate(self, key: Tuple[str, str], now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        self._prune(now)
        if key in self._items:
            return True
        self._items[key] = now
        return False

    def _prune(self, now: float) -> None:
        if len(self._items) < self._max_size:
            return
        for k, ts in list(self._items.items()):
            if now - ts > self._ttl:
                del self._items[k]
        while len(self._items) >= self._max_size:
            self._items.pop(next(iter(self._items)))


class QQAlmaBridge:
    def __init__(
        self,
        config: BridgeConfig,
        tokens: TokenManager,
        qq_api: QQRestClient,
        alma: AlmaClient,
        store: ThreadMappingStore,
    ) -> None:
        self.config = config
        self.tokens = tokens
        self.qq_api = qq_api
        self.alma = alma
        self.store = store
        self._dedup = MessageDeduplicator()
        self._user_locks: Dict[str, asyncio.Lock] = {}

    def is_allowed(self, qq: Optional[str]) -> bool:
        return self.config.is_allowed(qq)

    def _lock_for(self, qq: str) -> asyncio.Lock:
        lock = self._user_locks.get(qq)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[qq] = lock
        return lock

    @staticmethod
    def parse_inbound(event_type: str, d: dict) -> Optional[dict]:
        """Extract qq, target kind/id, text and inbound msg_id from a QQ event."""
        if not isinstance(d, dict):
            return None
        author = d.get("author") if isinstance(d.get("author"), dict) else {}
        msg_id = str(d.get("id", ""))
        if event_type in ("C2C_MESSAGE_CREATE", "C2C_SINGLE_MESSAGE"):
            qq = str(author.get("user_openid", ""))
            kind, target_id = "c2c", qq
            text = str(d.get("content", ""))
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            qq = str(author.get("member_openid", ""))
            kind, target_id = "group", str(d.get("group_openid", ""))
            text = strip_at_mention(str(d.get("content", "")))
        else:
            return None
        if not qq or not target_id:
            return None
        return {
            "qq": qq,
            "kind": kind,
            "target_id": target_id,
            "text": text.strip(),
            "msg_id": msg_id,
        }

    async def handle_event(self, event_type: str, d: dict) -> Optional[List[str]]:
        """Process one inbound WS dispatch; returns sent QQ message ids (or None)."""
        parsed = self.parse_inbound(event_type, d)
        if parsed is None:
            return None
        msg_id = parsed["msg_id"]
        seq = d.get("msg_seq", d.get("seq", 0)) if isinstance(d, dict) else 0
        if msg_id and self._dedup.is_duplicate((msg_id, str(seq))):
            logger.debug("Duplicate event msg_id=%s seq=%s ignored", msg_id, seq)
            return None
        qq = parsed["qq"]
        if not self.is_allowed(qq):
            logger.info("Ignored message from non-allowlisted QQ user")
            return None
        text = parsed["text"]
        if not text:
            return None

        async with self._lock_for(qq):
            rec = await self.store.get_or_create(
                qq,
                kind=parsed["kind"],
                group_openid=parsed["target_id"] if parsed["kind"] == "group" else None,
            )
            thread_id = rec["thread_id"]
            try:
                before = await self.alma.list_messages(thread_id, limit=50)
                exclude = {str(m.get("id", "")) for m in before if m.get("id")}
                await self.alma.send_user_message(thread_id, text)
                reply = await self.alma.wait_for_assistant_reply(
                    thread_id,
                    exclude_ids=exclude,
                    timeout=self.config.reply_timeout,
                    poll_interval=self.config.reply_poll_interval,
                )
                if not reply:
                    logger.warning("No Alma reply for thread %s within %.0fs", thread_id, self.config.reply_timeout)
                    return None
                return await self.qq_api.send_text(
                    parsed["kind"], parsed["target_id"], reply, msg_id=msg_id or None
                )
            except Exception as exc:
                logger.error("Failed to bridge message for QQ user: %s", exc)
                return None

    async def push(self, qq: str, text: str) -> Optional[List[str]]:
        """Deliver a proactive message to an allowlisted QQ user (for cron)."""
        if not self.is_allowed(qq):
            logger.info("Push rejected: QQ user not in allowlist")
            return None
        content = str(text).strip()
        if not content:
            return None
        try:
            return await self.qq_api.send_text("c2c", qq, content, msg_id=None)
        except Exception as exc:
            logger.error("Push failed: %s", exc)
            return None


def create_push_app(bridge: QQAlmaBridge) -> web.Application:
    """Loopback-only aiohttp app exposing POST /push {qq, text} and GET /healthz."""
    app = web.Application()

    async def healthz(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def push(request: web.Request) -> web.Response:
        try:
            body: Any = await request.json()
        except (ValueError, ContentTypeError):
            body = await request.post()
        if not isinstance(body, dict):
            body = dict(body)
        qq = str(body.get("qq", "")).strip()
        text = body.get("text", "")
        if not qq or text is None or not str(text).strip():
            return web.json_response({"ok": False, "error": "qq and text are required"}, status=400)
        if not bridge.is_allowed(qq):
            return web.json_response({"ok": False, "error": "qq not allowed"}, status=403)
        ids = await bridge.push(qq, text)
        if ids is None:
            return web.json_response({"ok": False, "error": "delivery failed"}, status=502)
        return web.json_response({"ok": True, "message_ids": ids})

    app.router.add_get("/healthz", healthz)
    app.router.add_post("/push", push)
    return app
