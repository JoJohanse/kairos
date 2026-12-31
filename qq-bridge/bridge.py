"""Core QQ <-> Alma bridge logic and the loopback POST /push endpoint."""
from __future__ import annotations

import asyncio
import logging
import os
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
MEDIA_ALLOWED_ROOTS = ("/root/alma-shared/cache", "/root/alma-cron-dispatch")
VOICE_TRIGGER_ENV = "ALMA_QQ_BRIDGE_VOICE_TRIGGER"
DEFAULT_VOICE_TRIGGERS = ("语音",)
VOICE_TRIGGER_DISABLED = frozenset({"0", "off", "false", "no", "none", "disabled"})
VOICE_CACHE_DIR = "/root/alma-shared/cache/audio"
DAILY_VOICE_NAME = "daily_finance_{date}.mp3"
VOICE_MISSING_TEXT = "今天的语音还没生成"


def parse_voice_triggers(raw: Optional[str]) -> Tuple[str, ...]:
    """Parse ALMA_QQ_BRIDGE_VOICE_TRIGGER (default '语音'; empty/'0'/'off' disables)."""
    if raw is None:
        return DEFAULT_VOICE_TRIGGERS
    stripped = raw.strip()
    if not stripped or stripped.lower() in VOICE_TRIGGER_DISABLED:
        return ()
    return tuple(p.strip() for p in stripped.replace("，", ",").split(",") if p.strip())


class MediaPathError(ValueError):
    """Invalid or disallowed media_path in /push."""


class MediaPathNotFound(MediaPathError):
    """media_path does not point to an existing file."""


class MediaPathForbidden(MediaPathError):
    """media_path escapes the allowed media directories."""


def resolve_media_path(raw: Any) -> Optional[str]:
    """Validate a /push media_path: absolute, real-path inside allowed roots, existing file."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise MediaPathError("media_path must be a string")
    candidate = raw.strip()
    if not candidate:
        return None
    if not os.path.isabs(candidate):
        raise MediaPathError("media_path must be an absolute path")
    resolved = os.path.realpath(candidate)
    for root in MEDIA_ALLOWED_ROOTS:
        real_root = os.path.realpath(root)
        if resolved == real_root or resolved.startswith(real_root + os.sep):
            if os.path.isfile(resolved):
                return resolved
            raise MediaPathNotFound("media_path file does not exist")
    raise MediaPathForbidden("media_path outside allowed directories")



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
        voice_triggers: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self.config = config
        self.tokens = tokens
        self.qq_api = qq_api
        self.alma = alma
        self.store = store
        if voice_triggers is None:
            self.voice_triggers = parse_voice_triggers(os.getenv(VOICE_TRIGGER_ENV))
        elif isinstance(voice_triggers, str):
            self.voice_triggers = parse_voice_triggers(voice_triggers)
        else:
            self.voice_triggers = tuple(voice_triggers)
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
            if self._is_voice_trigger(text):
                return await self._handle_voice_trigger(parsed, msg_id=msg_id or None)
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

    def _is_voice_trigger(self, text: str) -> bool:
        return bool(self.voice_triggers) and text.strip() in self.voice_triggers

    async def _handle_voice_trigger(
        self, parsed: dict, msg_id: Optional[str] = None,
    ) -> Optional[List[str]]:
        """Shortcut: replay today's daily audio without creating an Alma turn/LLM call."""
        candidate = os.path.join(
            VOICE_CACHE_DIR, DAILY_VOICE_NAME.format(date=time.strftime("%Y-%m-%d"))
        )
        try:
            media = resolve_media_path(candidate)
        except MediaPathError:
            media = None
        qq = parsed["qq"]
        if media:
            logger.info("Voice trigger matched: replaying today's daily audio")
            return await self.push(
                qq, media_path=media,
                kind=parsed["kind"], target_id=parsed["target_id"],
            )
        logger.info("Voice trigger matched but today's audio is missing: %s", candidate)
        return await self.push(
            qq, VOICE_MISSING_TEXT,
            kind=parsed["kind"], target_id=parsed["target_id"], msg_id=msg_id,
        )

    async def push(
        self, qq: str, text: str = "", media_path: Optional[str] = None, *,
        kind: str = "c2c", target_id: Optional[str] = None,
        msg_id: Optional[str] = None,
    ) -> Optional[List[str]]:
        """Deliver a proactive message to an allowlisted QQ user (for cron and voice trigger).

        When media_path is given, send text first (if any), then native voice.
        A voice failure is logged but never drops an already-sent text message.
        """
        if not self.is_allowed(qq):
            logger.info("Push rejected: QQ user not in allowlist")
            return None
        dest = target_id or qq
        content = str(text or "").strip()
        media = resolve_media_path(media_path)
        if not content and not media:
            return None
        ids: List[str] = []
        if content:
            try:
                ids.extend(await self.qq_api.send_text(kind, dest, content, msg_id=msg_id))
            except Exception as exc:
                logger.error("Push text failed: %s", exc)
                if not media:
                    return None
        if media:
            try:
                ids.extend(await self.qq_api.send_voice(kind, dest, media))
            except Exception as exc:
                logger.error("Push voice failed: %s", exc)
                if not ids:
                    return None
        return ids or None


def create_push_app(bridge: QQAlmaBridge) -> web.Application:
    """Loopback-only aiohttp app exposing POST /push {qq, text, media_path?} and GET /healthz."""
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
        raw_media = body.get("media_path")
        if not qq or (text is None and not raw_media) or (
            not raw_media and not str(text or "").strip()
        ):
            return web.json_response(
                {"ok": False, "error": "qq and text or media_path are required"}, status=400
            )
        if not bridge.is_allowed(qq):
            return web.json_response({"ok": False, "error": "qq not allowed"}, status=403)
        try:
            media_path = resolve_media_path(raw_media)
        except MediaPathNotFound as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except MediaPathForbidden as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=403)
        except MediaPathError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        ids = await bridge.push(qq, text or "", media_path=media_path)
        if ids is None:
            return web.json_response({"ok": False, "error": "delivery failed"}, status=502)
        return web.json_response({"ok": True, "message_ids": ids})

    app.router.add_get("/healthz", healthz)
    app.router.add_post("/push", push)
    return app
