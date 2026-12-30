"""Persistent one-to-one mapping: QQ user openid -> Alma thread id (JSON)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable, Dict, Optional

logger = logging.getLogger("alma-qq-bridge.threads")

CreateThread = Callable[[str], Awaitable[str]]


class ThreadMappingStore:
    """Atomic JSON store; one Alma thread per QQ user openid."""

    def __init__(self, path: str, create_thread: Optional[CreateThread] = None) -> None:
        self.path = Path(path)
        self._create_thread = create_thread
        self._file_lock = threading.RLock()
        self._async_lock = asyncio.Lock()
        self._records: Dict[str, dict] = self._read()

    def _read(self) -> Dict[str, dict]:
        with self._file_lock:
            if not self.path.is_file():
                return {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                logger.warning("Could not read mapping file %s: %s; starting empty", self.path, exc)
                return {}
            if not isinstance(data, dict):
                return {}
            return {str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("thread_id")}

    def _write(self) -> None:
        with self._file_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".threads-", suffix=".json", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._records, fh, ensure_ascii=False, indent=2, sort_keys=True)
                    fh.write("\n")
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    def get(self, qq: str) -> Optional[dict]:
        with self._file_lock:
            rec = self._records.get(qq)
            return dict(rec) if rec else None

    def get_thread_id(self, qq: str) -> Optional[str]:
        rec = self.get(qq)
        return str(rec["thread_id"]) if rec else None

    def all(self) -> Dict[str, dict]:
        with self._file_lock:
            return {k: dict(v) for k, v in self._records.items()}

    def bind(
        self,
        qq: str,
        thread_id: str,
        kind: str = "c2c",
        group_openid: Optional[str] = None,
    ) -> dict:
        with self._file_lock:
            now = time.time()
            existing = self._records.get(qq, {})
            rec = {
                "qq": qq,
                "thread_id": str(thread_id),
                "kind": kind,
                "group_openid": group_openid or existing.get("group_openid"),
                "created_at": existing.get("created_at", now),
                "updated_at": now,
            }
            self._records[qq] = rec
            self._write()
            return dict(rec)

    async def get_or_create(
        self,
        qq: str,
        *,
        kind: str = "c2c",
        group_openid: Optional[str] = None,
        title: Optional[str] = None,
    ) -> dict:
        """Return the existing mapping for *qq*, or create an Alma thread once."""
        async with self._async_lock:
            rec = self.get(qq)
            if rec:
                if group_openid and rec.get("group_openid") != group_openid:
                    rec = self.bind(qq, rec["thread_id"], rec.get("kind", kind), group_openid)
                return rec
            if self._create_thread is None:
                raise RuntimeError("create_thread callback is required to map a new QQ user")
            thread_id = await self._create_thread(title or f"QQ {qq}")
            return self.bind(qq, thread_id, kind, group_openid)
