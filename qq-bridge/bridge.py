"""Core QQ <-> Alma bridge logic and the loopback POST /push endpoint."""
from __future__ import annotations

import asyncio
import logging
import os
import re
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
INBOUND_IMAGE_DIR = "/root/alma-shared/cache/images"
INBOUND_IMAGE_MAX_BYTES = 20 * 1024 * 1024
INBOUND_IMAGE_DOWNLOAD_TIMEOUT = 15.0
INBOUND_IMAGE_MAX_CONCURRENCY = 2
INBOUND_IMAGE_MAX_ATTACHMENTS = 4
INBOUND_IMAGE_ENABLED_ENV = "ALMA_QQ_BRIDGE_INBOUND_IMAGE"
INBOUND_IMAGE_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/heic": ".heic",
    "image/avif": ".avif",
}
IMAGE_FILENAME_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".heic", ".avif"}
)


def parse_inbound_images_enabled(raw: Optional[str]) -> bool:
    """Parse ALMA_QQ_BRIDGE_INBOUND_IMAGE (default enabled; 0/off/false disables)."""
    if raw is None:
        return True
    stripped = raw.strip().lower()
    return stripped not in VOICE_TRIGGER_DISABLED


def _sniff_image_ext(data: bytes) -> Optional[str]:
    """Detect common image formats from magic bytes (QQ often reports content_type=file)."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    return None


def _attachment_image_ext(att: dict) -> Optional[str]:
    ct = str(att.get("content_type") or "").strip().lower().split(";", 1)[0]
    ext = INBOUND_IMAGE_CONTENT_TYPES.get(ct)
    if ext:
        return ext
    fn_ext = os.path.splitext(str(att.get("filename") or "").strip())[1].lower()
    if fn_ext in IMAGE_FILENAME_EXTS:
        return ".jpg" if fn_ext == ".jpeg" else fn_ext
    return None


def _attachment_url(att: dict) -> Optional[str]:
    """Prefer official `url`; tolerate protocol-relative URLs and URL-bearing file_info."""
    raw = att.get("url")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    fi = att.get("file_info")
    if isinstance(fi, dict):
        for key in ("url", "download_url", "file_url"):
            value = fi.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    elif isinstance(fi, str) and fi.strip().startswith(("https://", "http://", "//")):
        return fi.strip()
    return None


def _safe_msgid_token(msg_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(msg_id or "msg"))[:80] or "msg"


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
        inbound_images_enabled: Optional[bool] = None,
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
        self.inbound_images_enabled = (
            parse_inbound_images_enabled(os.getenv(INBOUND_IMAGE_ENABLED_ENV))
            if inbound_images_enabled is None
            else bool(inbound_images_enabled)
        )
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
        """Extract qq, target kind/id, text, attachments and msg_id from a QQ event."""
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
        raw_attachments = d.get("attachments")
        attachments = (
            [a for a in raw_attachments if isinstance(a, dict)]
            if isinstance(raw_attachments, list)
            else []
        )
        return {
            "qq": qq,
            "kind": kind,
            "target_id": target_id,
            "text": text.strip(),
            "attachments": attachments,
            "msg_id": msg_id,
        }

    async def download_inbound_images(
        self, attachments: List[dict], msg_id: str
    ) -> List[str]:
        """Download QQ inbound image attachments to /root/alma-shared/cache/images/<date>/.

        Concurrency is capped at 2; a single failure is logged and skipped without
        aborting the other attachments or the message itself.
        """
        if not self.inbound_images_enabled:
            return []
        candidates = [a for a in attachments if isinstance(a, dict)][:INBOUND_IMAGE_MAX_ATTACHMENTS]
        if not candidates:
            return []
        sem = asyncio.Semaphore(INBOUND_IMAGE_MAX_CONCURRENCY)
        token = _safe_msgid_token(msg_id)
        day = time.strftime("%Y-%m-%d")
        out_dir = os.path.join(INBOUND_IMAGE_DIR, day)

        async def one(idx: int, att: dict) -> Optional[str]:
            async with sem:
                url = _attachment_url(att)
                if not url:
                    reason = "file_info_no_url" if att.get("file_info") else "no_url"
                    logger.info("[inbound-image] msg=%s fail reason=%s", msg_id, reason)
                    return None
                ext = _attachment_image_ext(att)
                try:
                    data = await self.qq_api.download_inbound_media(
                        url,
                        timeout=INBOUND_IMAGE_DOWNLOAD_TIMEOUT,
                        max_bytes=INBOUND_IMAGE_MAX_BYTES,
                    )
                except Exception as exc:
                    logger.info("[inbound-image] msg=%s fail reason=%s", msg_id, str(exc)[:120])
                    return None
                if not data:
                    logger.info("[inbound-image] msg=%s fail reason=empty_body", msg_id)
                    return None
                if len(data) > INBOUND_IMAGE_MAX_BYTES:
                    logger.info("[inbound-image] msg=%s fail reason=too_large", msg_id)
                    return None
                sniffed = _sniff_image_ext(data)
                final_ext = sniffed or ext
                if final_ext is None:
                    logger.info("[inbound-image] msg=%s fail reason=non_image", msg_id)
                    return None
                try:
                    os.makedirs(out_dir, exist_ok=True)
                    path = os.path.join(out_dir, f"{token}_{idx}{final_ext}")
                    with open(path, "wb") as fh:
                        fh.write(data)
                except OSError as exc:
                    logger.info("[inbound-image] msg=%s fail reason=write_%s", msg_id, type(exc).__name__)
                    return None
                logger.info("[inbound-image] msg=%s ok=%s size=%d", msg_id, path, len(data))
                return path

        results = await asyncio.gather(*(one(i, a) for i, a in enumerate(candidates)))
        return [p for p in results if p]

    @staticmethod
    def _append_image_paths(text: str, paths: List[str]) -> str:
        if not paths:
            return text
        tag = "[图片: " + ", ".join(paths) + "]"
        if not text.strip():
            suffix = "一张图" if len(paths) == 1 else f"{len(paths)} 张图"
            return f"{tag}（用户发了{suffix}，无文字）"
        return f"{text}\n\n{tag}"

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
        original_text = parsed["text"]
        text = original_text
        attachments = parsed.get("attachments") or []
        if attachments and self.inbound_images_enabled:
            paths = await self.download_inbound_images(attachments, msg_id)
            text = self._append_image_paths(text, paths)
        if not text:
            return None

        async with self._lock_for(qq):
            if self._is_voice_trigger(original_text):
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
