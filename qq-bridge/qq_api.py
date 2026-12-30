"""Outbound QQ Bot REST API (api.sgroup.qq.com), with 4000-character chunking."""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any, List, Optional

import httpx

from chunking import MAX_MESSAGE_LENGTH, split_message
from config import BridgeConfig, MSG_TYPE_MARKDOWN, MSG_TYPE_TEXT, USER_AGENT
from qq_token import TokenManager

logger = logging.getLogger("alma-qq-bridge.qq_api")


class QQApiError(RuntimeError):
    pass


def next_msg_seq() -> int:
    """Unique-ish 0..65535 msg_seq for QQ passive/active replies."""
    return (int(time.time()) % 100000000 ^ int(uuid.uuid4().hex[:4], 16)) % 65536


class QQRestClient:
    def __init__(
        self,
        config: BridgeConfig,
        tokens: TokenManager,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config
        self.tokens = tokens
        self._client = client
        self._owns_client = client is None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.api_timeout)
        return self._client

    async def _request(self, method: str, path: str, body: dict) -> dict:
        headers = await self.tokens.auth_header()
        headers["User-Agent"] = USER_AGENT
        url = f"{self.config.api_base}{path}"
        try:
            resp = await self._http().request(method, url, headers=headers, json=body)
        except Exception as exc:
            raise QQApiError(f"QQ API transport error on {path}: {type(exc).__name__}") from exc
        if resp.status_code == 401:
            self.tokens.invalidate()
            raise QQApiError(f"QQ API 401 on {path} (token invalidated)")
        if resp.status_code >= 400:
            raise QQApiError(f"QQ API HTTP {resp.status_code} on {path}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise QQApiError(f"QQ API non-JSON response on {path}") from exc
        if not isinstance(data, dict):
            raise QQApiError(f"QQ API non-object response on {path}")
        code = data.get("code")
        if code not in (None, 0, "0"):
            raise QQApiError(f"QQ API business error code={code} on {path}")
        return data

    @staticmethod
    def messages_path(kind: str, target_id: str) -> str:
        if kind not in ("c2c", "group"):
            raise ValueError(f"unsupported target kind: {kind}")
        collection = "users" if kind == "c2c" else "groups"
        return f"/v2/{collection}/{target_id}/messages"

    async def send_text(
        self,
        kind: str,
        target_id: str,
        text: str,
        msg_id: Optional[str] = None,
        max_length: int = MAX_MESSAGE_LENGTH,
    ) -> List[str]:
        """Send markdown/text in <=max_length chunks; msg_id is included only on chunk 1.

        Markdown mode matches the Hermes QQ adapter: msg_type=2 with
        {"markdown": {"content": ...}} (content field must be absent). If QQ
        rejects a markdown chunk, retry that same chunk as msg_type=0 text.
        """
        chunks = split_message(text, max_length)
        if not chunks:
            return []
        path = self.messages_path(kind, target_id)
        base_seq = next_msg_seq()
        use_markdown = self.config.msg_type == "markdown"
        sent: List[str] = []
        for index, chunk in enumerate(chunks):
            msg_seq = (base_seq + index) % 65536
            markdown_body: dict[str, Any] = {
                "msg_type": MSG_TYPE_MARKDOWN,
                "markdown": {"content": chunk},
                "msg_seq": msg_seq,
            }
            text_body: dict[str, Any] = {
                "msg_type": MSG_TYPE_TEXT,
                "content": chunk,
                "msg_seq": msg_seq,
            }
            if index == 0 and msg_id:
                markdown_body["msg_id"] = msg_id
                text_body["msg_id"] = msg_id
            if use_markdown:
                try:
                    data = await self._request("POST", path, markdown_body)
                except QQApiError as exc:
                    logger.warning(
                        "Markdown send failed (%s), falling back to plain text "
                        "for chunk %d/%d to %s %s",
                        exc, index + 1, len(chunks), kind, target_id,
                    )
                    data = await self._request("POST", path, text_body)
            else:
                data = await self._request("POST", path, text_body)
            sent.append(str(data.get("id", "")))
        logger.info(
            "Sent %d chunk(s) to %s %s (msg_type=%s)",
            len(sent), kind, target_id, "markdown" if use_markdown else "text",
        )
        return sent

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
