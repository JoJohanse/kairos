"""Outbound QQ Bot REST API (api.sgroup.qq.com), with 4000-character chunking."""
from __future__ import annotations

import hashlib
import logging
import os
import time
import urllib.parse
import uuid
from typing import Any, List, Optional

import httpx

from chunking import MAX_MESSAGE_LENGTH, split_message
from config import BridgeConfig, MSG_TYPE_MARKDOWN, MSG_TYPE_TEXT, USER_AGENT
from qq_token import TokenManager

logger = logging.getLogger("alma-qq-bridge.qq_api")

MSG_TYPE_MEDIA = 7
MEDIA_TYPE_VOICE = 3
FILE_UPLOAD_TIMEOUT = 120.0
MD5_10M_SIZE = 10_002_432
INBOUND_MEDIA_TIMEOUT = 15.0
INBOUND_MEDIA_MAX_BYTES = 20 * 1024 * 1024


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
            detail = str(data.get("message", ""))[:200]
            raise QQApiError(f"QQ API business error code={code} on {path}: {detail}")
        return data

    async def download_inbound_media(
        self,
        url: str,
        *,
        timeout: float = INBOUND_MEDIA_TIMEOUT,
        max_bytes: int = INBOUND_MEDIA_MAX_BYTES,
    ) -> bytes:
        """GET a QQ CDN inbound attachment using the existing QQBot token auth.

        QQ media CDN requires ``Authorization: QQBot <token>`` (same token
        manager as REST API calls). Never logs the signed URL or token.
        """
        if not isinstance(url, str) or not url.strip():
            raise QQApiError("inbound media URL is empty")
        clean = url.strip()
        if clean.startswith("//"):
            clean = "https:" + clean
        parts = urllib.parse.urlsplit(clean)
        if parts.scheme != "https" or not parts.netloc:
            raise QQApiError("inbound media URL is not https")
        headers = await self.tokens.auth_header()
        headers.pop("Content-Type", None)
        headers["User-Agent"] = USER_AGENT
        try:
            resp = await self._http().get(clean, headers=headers, timeout=timeout)
        except Exception as exc:
            raise QQApiError(f"inbound media transport error: {type(exc).__name__}") from exc
        if resp.status_code == 401:
            self.tokens.invalidate()
            raise QQApiError("inbound media HTTP 401 (token invalidated)")
        if resp.status_code >= 400:
            raise QQApiError(f"inbound media HTTP {resp.status_code}")
        declared = resp.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            await resp.aclose()
            raise QQApiError(f"inbound media Content-Length={declared} exceeds {max_bytes}")
        chunks: List[bytes] = []
        total = 0
        try:
            async for chunk in resp.aiter_bytes(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise QQApiError(f"inbound media exceeds {max_bytes} bytes")
                chunks.append(chunk)
        finally:
            await resp.aclose()
        return b"".join(chunks)

    @staticmethod
    def messages_path(kind: str, target_id: str) -> str:
        if kind not in ("c2c", "group"):
            raise ValueError(f"unsupported target kind: {kind}")
        collection = "users" if kind == "c2c" else "groups"
        return f"/v2/{collection}/{target_id}/messages"

    @staticmethod
    def _collection(kind: str) -> str:
        if kind not in ("c2c", "group"):
            raise ValueError(f"unsupported target kind: {kind}")
        return "users" if kind == "c2c" else "groups"

    @staticmethod
    def _file_hashes(path: str, file_size: int) -> dict[str, str]:
        """Compute md5, sha1 and md5_10m in one pass (matches Hermes qqbot upload)."""
        md5, sha1, md5_10m = hashlib.md5(), hashlib.sha1(), hashlib.md5()
        need_10m = file_size > MD5_10M_SIZE
        bytes_read = 0
        with open(path, "rb") as fh:
            while chunk := fh.read(65536):
                md5.update(chunk)
                sha1.update(chunk)
                if need_10m and (remaining := MD5_10M_SIZE - bytes_read) > 0:
                    md5_10m.update(chunk[:remaining])
                bytes_read += len(chunk)
        full_md5 = md5.hexdigest()
        return {
            "md5": full_md5,
            "sha1": sha1.hexdigest(),
            "md5_10m": md5_10m.hexdigest() if need_10m else full_md5,
        }

    async def _put_presigned(self, url: str, data: bytes) -> int:
        """PUT one part directly to the COS pre-signed URL (no bot auth headers)."""
        try:
            resp = await self._http().put(
                url, content=data, headers={"Content-Length": str(len(data))},
                timeout=FILE_UPLOAD_TIMEOUT,
            )
        except Exception as exc:
            raise QQApiError(f"COS PUT transport error: {type(exc).__name__}") from exc
        if not (200 <= resp.status_code < 300):
            raise QQApiError(f"COS PUT HTTP {resp.status_code}")
        return resp.status_code

    async def _upload_media(
        self, kind: str, target_id: str, path: str, file_type: int = MEDIA_TYPE_VOICE,
    ) -> str:
        """Chunked QQ media upload (prepare -> COS PUT + part_finish -> files complete).

        Mirrors Hermes qqbot ChunkedUploader; returns ``file_info`` for a msg_type=7
        RichMedia message. Active/passive media messages are kept separate from text.
        """
        if not os.path.isabs(path) or not os.path.isfile(path):
            raise QQApiError(f"media file not found or not absolute: {path}")
        file_size = os.path.getsize(path)
        if file_size <= 0:
            raise QQApiError(f"media file is empty: {path}")
        base = f"/v2/{self._collection(kind)}/{target_id}"
        file_name = os.path.basename(path)
        hashes = self._file_hashes(path, file_size)
        prepare = await self._request("POST", base + "/upload_prepare", {
            "file_type": file_type,
            "file_name": file_name,
            "file_size": file_size,
            "md5": hashes["md5"],
            "sha1": hashes["sha1"],
            "md5_10m": hashes["md5_10m"],
        })
        src = prepare.get("data") if isinstance(prepare.get("data"), dict) else prepare
        upload_id = str(src.get("upload_id", ""))
        block_size = int(src.get("block_size", 0))
        parts = src.get("parts") or src.get("part_list") or []
        if not upload_id or not parts or block_size <= 0:
            raise QQApiError("upload_prepare missing upload_id/parts/block_size")
        logger.info(
            "QQ upload_prepare ok: file=%s size=%d parts=%d block_size=%d",
            file_name, file_size, len(parts), block_size,
        )
        for raw_part in parts:
            if not isinstance(raw_part, dict):
                continue
            part_index = int(raw_part.get("part_index") or raw_part.get("index") or 0)
            presigned_url = str(raw_part.get("presigned_url") or raw_part.get("url") or "")
            part_block = int(raw_part.get("block_size", 0)) or block_size
            if part_index < 1 or not presigned_url:
                raise QQApiError(f"invalid part descriptor: index={part_index}")
            offset = (part_index - 1) * block_size
            length = min(part_block, file_size - offset)
            if length <= 0:
                continue
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(length)
            if len(chunk) != length:
                raise QQApiError(f"short read on media part {part_index}")
            part_md5 = hashlib.md5(chunk).hexdigest()
            put_status = await self._put_presigned(presigned_url, chunk)
            finish = await self._request("POST", base + "/upload_part_finish", {
                "upload_id": upload_id,
                "part_index": part_index,
                "block_size": length,
                "md5": part_md5,
            })
            logger.info(
                "QQ upload part %d/%d: cos_put=%d part_finish=%s",
                part_index, len(parts), put_status, finish.get("code", 0),
            )
        complete = await self._request("POST", base + "/files", {
            "upload_id": upload_id,
            "srv_send_msg": False,
        })
        complete_data = complete.get("data") if isinstance(complete.get("data"), dict) else complete
        file_info = complete.get("file_info") or complete_data.get("file_info")
        if not file_info:
            raise QQApiError("QQ upload complete returned no file_info")
        logger.info("QQ upload complete ok: file=%s upload_id=%s", file_name, upload_id)
        return str(file_info)

    async def send_voice(
        self,
        kind: str,
        target_id: str,
        path: str,
        msg_id: Optional[str] = None,
    ) -> List[str]:
        """Upload a local audio file and send it as native QQ voice (msg_type=7)."""
        file_info = await self._upload_media(kind, target_id, path, MEDIA_TYPE_VOICE)
        body: dict[str, Any] = {
            "msg_type": MSG_TYPE_MEDIA,
            "media": {"file_info": file_info},
            "msg_seq": next_msg_seq(),
        }
        if msg_id:
            body["msg_id"] = msg_id
        data = await self._request("POST", self.messages_path(kind, target_id), body)
        logger.info("Sent voice to %s %s (msg_type=%d)", kind, target_id, MSG_TYPE_MEDIA)
        return [str(data.get("id", ""))]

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
