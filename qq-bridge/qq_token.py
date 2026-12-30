"""Single-flight QQ Bot access-token refresh."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

import httpx

from config import TOKEN_URL

logger = logging.getLogger("alma-qq-bridge.token")


class TokenError(RuntimeError):
    """Token acquisition failed; message never contains credentials."""


class TokenManager:
    """Fetch and cache the QQ Bot access token with one in-flight refresh."""

    def __init__(
        self,
        app_id: str,
        client_secret: str,
        token_url: str = TOKEN_URL,
        client: Optional[httpx.AsyncClient] = None,
        refresh_margin: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._client_secret = client_secret
        self._token_url = token_url
        self._client = client
        self._owns_client = client is None
        self._refresh_margin = refresh_margin
        self._clock = clock
        self._lock = asyncio.Lock()
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self.refresh_count = 0

    def _is_fresh(self) -> bool:
        return bool(self._token) and self._clock() < self._expires_at - self._refresh_margin

    def invalidate(self) -> None:
        """Drop the cached token (e.g. after WS close 4004 or HTTP 401)."""
        self._token = None
        self._expires_at = 0.0

    async def get(self) -> str:
        if self._is_fresh():
            return self._token  # type: ignore[return-value]
        async with self._lock:
            if self._is_fresh():  # double-check after acquiring the lock
                return self._token  # type: ignore[return-value]
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=30.0)
            try:
                resp = await self._client.post(
                    self._token_url,
                    json={"appId": self._app_id, "clientSecret": self._client_secret},
                )
            except Exception as exc:
                raise TokenError(f"token request transport error: {type(exc).__name__}") from exc
            if resp.status_code >= 400:
                raise TokenError(f"token request HTTP {resp.status_code}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise TokenError("token response is not JSON") from exc
            if not isinstance(data, dict):
                raise TokenError("token response is not an object")
            # QQ returns business errors with HTTP 200 in the `code` field.
            code = data.get("code")
            if code not in (None, 0, "0"):
                raise TokenError(f"token business error code={code}")
            token = data.get("access_token")
            if not token or not isinstance(token, str):
                raise TokenError("token response missing access_token")
            expires_in = int(data.get("expires_in", 7200))
            self._token = token
            self._expires_at = self._clock() + expires_in
            self.refresh_count += 1
            logger.info("QQ access token refreshed, expires_in=%ds", expires_in)
            return token

    async def auth_header(self) -> dict[str, str]:
        return {
            "Authorization": f"QQBot {await self.get()}",
            "Content-Type": "application/json",
        }

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
