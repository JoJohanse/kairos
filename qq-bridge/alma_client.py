"""Minimal REST client for the local Alma daemon (default 127.0.0.1:23001)."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Iterable, Mapping, Optional

import httpx

logger = logging.getLogger("alma-qq-bridge.alma")

# MCP tool keys attached to each newly created QQ thread via PUT /api/threads/:id.
# POST /api/threads ignores body.tools, so the explicit PUT is required.
DEFAULT_TOOLS: tuple[str, ...] = (
    "mcp-search-proxy__web-search-prime_web_search_prime",
    "mcp-search-proxy__web-reader_webReader",
)
TOOLS_ENV_VAR = "ALMA_QQ_BRIDGE_TOOLS"

TERMINAL_STATUSES = frozenset({"completed", "done", "finished", "success", "ok", "failed", "error", "cancelled"})
# Go alma-server has no message-level `status`; in-flight parts carry these states.
# The server's own "generating" SQL checks input-available / input-streaming / streaming.
NON_TERMINAL_PART_STATES = frozenset(
    {
        "streaming",
        "input-streaming",
        "input-available",
        "output-streaming",
        "partial",
        "pending",
        "running",
    }
)
# An assistant turn is only final once its parts have stopped changing for this long.
# Override via ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS or wait_for_assistant_reply(stable_seconds=...).
REPLY_STABLE_SECONDS = 4.0
REPLY_STABLE_ENV_VAR = "ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS"


def resolve_stable_seconds(env: Optional[Mapping[str, str]] = None) -> float:
    """How long the new assistant message must stay unchanged before being sent."""
    source = os.environ if env is None else env
    raw = source.get(REPLY_STABLE_ENV_VAR)
    if raw is None or not str(raw).strip():
        return REPLY_STABLE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %.1fs", REPLY_STABLE_ENV_VAR, raw, REPLY_STABLE_SECONDS)
        return REPLY_STABLE_SECONDS
    return max(0.0, value)


def _is_non_terminal_state(state: Any) -> bool:
    return bool(state) and str(state).lower() in NON_TERMINAL_PART_STATES


def _is_text_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    item_type = part.get("type")
    return item_type is None or str(item_type).lower() == "text"


def _unwrap_message(row: dict) -> dict:
    """Go alma-server wraps each message row as {"id": ..., "message": {...}}.

    Legacy/typed responses may already be flat message dicts; support both.
    """
    if isinstance(row, dict):
        nested = row.get("message")
        if isinstance(nested, dict):
            return nested
    return row


def _extract_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if _is_non_terminal_state(item.get("state")):
                    continue
                item_type = item.get("type")
                if item_type is not None:
                    if str(item_type).lower() != "text":
                        continue
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                    continue
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts).strip()
    return ""


def _is_complete_message(row: dict, msg: dict) -> bool:
    """True only when the assistant turn is really finished, not just an opening line.

    Go alma-server emits an opening `text` part with state=done, then tool parts
    (state=output-available/output-error), then the final `text` part. So checking
    for "any non-terminal part" alone is not enough: the LAST part must be a
    terminal text part and no part anywhere may still be in flight.
    """
    status = msg.get("status")
    if status is None:
        status = row.get("status")
    if status and str(status).lower() not in TERMINAL_STATUSES:
        return False
    parts = msg.get("parts")
    if isinstance(parts, list):
        if not parts:
            return False
        for part in parts:
            if isinstance(part, dict) and _is_non_terminal_state(part.get("state")):
                return False
        last = parts[-1]
        return (
            _is_text_part(last)
            and not _is_non_terminal_state(last.get("state"))
            and isinstance(last.get("text"), str)
        )
    return True


def _extract_last_text_part(parts: list) -> str:
    """Return only the last terminal text part; earlier text is transitional."""
    for part in reversed(parts):
        if not isinstance(part, dict):
            continue
        if _is_non_terminal_state(part.get("state")):
            continue
        if _is_text_part(part) and isinstance(part.get("text"), str):
            return part["text"].strip()
    return ""


def extract_text(message: dict) -> str:
    """Pull the final answer from an Alma message object (parts or content).

    For Go parts-based messages, earlier text parts are opening/transitional lines
    and are discarded in favour of the last completed text part.
    """
    if not isinstance(message, dict):
        return ""
    body = _unwrap_message(message)
    parts = body.get("parts")
    if isinstance(parts, list):
        return _extract_last_text_part(parts)
    return _extract_from_content(body.get("content"))


def _message_signature(row: dict, msg: dict) -> tuple:
    """Fingerprint the parts array shape plus the last part's content."""
    row_id = str(row.get("id", ""))
    parts = msg.get("parts")
    if isinstance(parts, list):
        shape = tuple(
            (
                str(p.get("type")),
                str(p.get("state")),
                len(p["text"]) if isinstance(p.get("text"), str) else None,
            )
            if isinstance(p, dict)
            else repr(p)
            for p in parts
        )
        last = parts[-1] if parts else None
        last_text = last.get("text") if isinstance(last, dict) else None
        return (row_id, shape, last_text)
    return (row_id, repr(msg.get("content")))


def parse_tools(value: Optional[str]) -> list[str]:
    """Parse a comma/whitespace separated tool key list, deduplicated in order."""
    if not value:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in value.replace(",", " ").split():
        item = item.strip().strip('"').strip("'")
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def resolve_tools(env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Tool keys for new threads; ALMA_QQ_BRIDGE_TOOLS overrides DEFAULT_TOOLS.

    An explicitly empty env var disables tool assignment.
    """
    source = os.environ if env is None else env
    raw = source.get(TOOLS_ENV_VAR)
    if raw is None:
        return list(DEFAULT_TOOLS)
    return parse_tools(raw)


class AlmaClient:
    """Async client for POST/PUT /api/threads, /send and GET /messages."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:23001",
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 120.0,
        retry_409_delay: float = 2.0,
        retry_409_count: int = 5,
        poll_interval: float = 1.0,
        tools: Optional[Iterable[str]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._owns_client = client is None
        self._timeout = timeout
        self._retry_409_delay = retry_409_delay
        self._retry_409_count = retry_409_count
        self.poll_interval = poll_interval
        self.tools = list(tools) if tools is not None else resolve_tools()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _apply_thread_tools(self, thread_id: str) -> None:
        """Attach MCP tools to a freshly created thread; never block the chat on failure."""
        if not self.tools:
            logger.debug("No tools configured; skipping PUT /api/threads/%s", thread_id)
            return
        try:
            resp = await self._http().put(
                f"{self.base_url}/api/threads/{thread_id}",
                json={"tools": list(self.tools)},
                timeout=self._timeout,
            )
            resp.raise_for_status()
            logger.info("Set tools for new thread %s: %s", thread_id, ", ".join(self.tools))
        except Exception as exc:
            logger.warning(
                "Failed to set tools for new thread %s (thread still usable): %s", thread_id, exc
            )

    async def create_thread(self, title: str = "QQ chat") -> str:
        resp = await self._http().post(f"{self.base_url}/api/threads", json={"title": title})
        resp.raise_for_status()
        data = resp.json()
        thread_id = data.get("id") or data.get("threadId")
        if not thread_id:
            raise RuntimeError("Alma create_thread response missing id")
        thread_id = str(thread_id)
        await self._apply_thread_tools(thread_id)
        return thread_id

    async def send_user_message(self, thread_id: str, text: str) -> dict:
        """Send one user message; retry 409 (thread busy) with short backoff."""
        url = f"{self.base_url}/api/threads/{thread_id}/send"
        for attempt in range(self._retry_409_count + 1):
            resp = await self._http().post(url, json={"text": text})
            if resp.status_code == 409 and attempt < self._retry_409_count:
                await asyncio.sleep(self._retry_409_delay)
                continue
            resp.raise_for_status()
            return resp.json() if resp.content else {}
        raise RuntimeError("Alma send still busy after 409 retries")

    async def list_messages(self, thread_id: str, limit: int = 50) -> list[dict]:
        resp = await self._http().get(
            f"{self.base_url}/api/threads/{thread_id}/messages", params={"limit": limit}
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            return [m for m in data["messages"] if isinstance(m, dict)]
        return []

    async def wait_for_assistant_reply(
        self,
        thread_id: str,
        exclude_ids: Iterable[str] = (),
        timeout: float = 180.0,
        poll_interval: Optional[float] = None,
        stable_seconds: Optional[float] = None,
    ) -> Optional[str]:
        """Poll until a new assistant turn has been stable for stable_seconds.

        Returns the last terminal text part once the turn is complete (last part
        is terminal text, nothing in flight) and the parts array has not changed
        for stable_seconds (default 4s). On timeout, returns any text already
        produced with a warning instead of leaving the user with no reply.
        """
        poll_interval = self.poll_interval if poll_interval is None else poll_interval
        stable_seconds = resolve_stable_seconds() if stable_seconds is None else stable_seconds
        excluded = {str(x) for x in exclude_ids if x is not None}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        stable_signature: Optional[tuple] = None
        stable_since: Optional[float] = None
        fallback_text: Optional[str] = None
        while True:
            messages = await self.list_messages(thread_id)
            candidate: Optional[str] = None
            candidate_signature: Optional[tuple] = None
            latest_text: Optional[str] = None
            for row in messages:
                # Exclusion is based on the top-level row id so it matches the
                # before-snapshot in bridge.py, regardless of nesting.
                if str(row.get("id", "")) in excluded:
                    continue
                msg = _unwrap_message(row)
                role = msg.get("role")
                if role is None:
                    role = row.get("role")
                if str(role or "").lower() != "assistant":
                    continue
                status = msg.get("status")
                if status is None:
                    status = row.get("status")
                if status and str(status).lower() not in TERMINAL_STATUSES:
                    continue
                text = extract_text(msg)
                if text:
                    latest_text = text
                if _is_complete_message(row, msg) and text:
                    candidate = text
                    candidate_signature = _message_signature(row, msg)
            if latest_text:
                fallback_text = latest_text
            now = loop.time()
            if candidate is None or candidate_signature != stable_signature:
                stable_signature = candidate_signature
                stable_since = now
            if candidate is not None and stable_since is not None and (now - stable_since) >= stable_seconds:
                return candidate
            if now >= deadline:
                if fallback_text:
                    logger.warning(
                        "Alma reply for thread %s timed out after %.0fs; "
                        "sending last available text (possibly truncated)",
                        thread_id,
                        timeout,
                    )
                    return fallback_text
                return None
            await asyncio.sleep(poll_interval)

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
