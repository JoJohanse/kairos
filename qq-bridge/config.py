"""Configuration loading for the QQ -> Alma bridge.

Credentials are read from the environment and (by default) /root/alma-shared/.env
without modifying that file. Secret values are never logged or echoed.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional

# Verified combination for the existing bot: bots.qq.com issues tokens that work
# on api.sgroup.qq.com. api.bot.qq.com tokens return HTTP 400 on /gateway.
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_BASE = "https://api.sgroup.qq.com"
GATEWAY_PATH = "/gateway"
DEFAULT_ENV_FILE = "/root/alma-shared/.env"

INTENTS = (1 << 25) | (1 << 30) | (1 << 12) | (1 << 26)
USER_AGENT = "alma-qq-bridge/1.0"
MAX_MESSAGE_LENGTH = 4000
MSG_TYPE_TEXT = 0
MSG_TYPE_MARKDOWN = 2
DEFAULT_MSG_TYPE = "markdown"


def normalize_msg_type(value: str) -> str:
    """Map ALMA_QQ_BRIDGE_MSG_TYPE to 'markdown' or 'text' (fail closed on typos)."""
    normalized = (value or "").strip().lower()
    if normalized in ("markdown", "md", "2"):
        return "markdown"
    if normalized in ("text", "plain", "0"):
        return "text"
    raise ValueError(
        "ALMA_QQ_BRIDGE_MSG_TYPE must be 'markdown' or 'text' (or 2 / 0); "
        f"got {value!r}"
    )


def parse_list(value: str) -> list[str]:
    """Split a comma/whitespace separated env value into unique non-empty items."""
    if not value:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in re.split(r"[,\s]+", value):
        item = item.strip().strip('"').strip("'")
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def load_env_file(path: str | Path) -> Dict[str, str]:
    """Read KEY=VALUE pairs from a dotenv-style file (read-only)."""
    result: Dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return result
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        result[key] = value
    return result


@dataclass(frozen=True)
class BridgeConfig:
    app_id: str
    client_secret: str
    allowed_users: frozenset[str]
    home_channel: str = ""
    alma_base_url: str = "http://127.0.0.1:23001"
    push_host: str = "127.0.0.1"
    push_port: int = 23102
    mapping_file: str = "/root/alma-qq-bridge/threads.json"
    token_url: str = TOKEN_URL
    api_base: str = API_BASE
    gateway_path: str = GATEWAY_PATH
    intents: int = INTENTS
    token_refresh_margin: float = 60.0
    api_timeout: float = 30.0
    reply_timeout: float = 180.0
    reply_poll_interval: float = 1.0
    log_level: str = "INFO"
    msg_type: str = DEFAULT_MSG_TYPE

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        env_file: Optional[str] = None,
        require_credentials: bool = True,
    ) -> "BridgeConfig":
        path = env_file if env_file is not None else os.getenv(
            "ALMA_QQ_BRIDGE_ENV_FILE", DEFAULT_ENV_FILE
        )
        merged = load_env_file(path) if path else {}
        merged.update(os.environ if env is None else dict(env))

        app_id = merged.get("QQ_APP_ID", "").strip()
        secret = merged.get("QQ_CLIENT_SECRET", "").strip()
        if require_credentials and (not app_id or not secret):
            raise RuntimeError(
                "QQ_APP_ID and QQ_CLIENT_SECRET are required "
                f"(env or {path}); values are not echoed"
            )
        allowed = frozenset(parse_list(merged.get("QQ_ALLOWED_USERS", "")))
        if require_credentials and not allowed:
            raise RuntimeError("QQ_ALLOWED_USERS is empty; refusing to start with an open bridge")
        return cls(
            app_id=app_id,
            client_secret=secret,
            allowed_users=allowed,
            home_channel=merged.get("QQBOT_HOME_CHANNEL", "").strip(),
            alma_base_url=merged.get("ALMA_BASE_URL", "http://127.0.0.1:23001").rstrip("/"),
            push_host=merged.get("PUSH_HOST", "127.0.0.1").strip(),
            push_port=int(merged.get("PUSH_PORT", "23102")),
            mapping_file=merged.get("MAPPING_FILE", "/root/alma-qq-bridge/threads.json"),
            token_url=merged.get("QQ_TOKEN_URL", TOKEN_URL),
            api_base=merged.get("QQ_API_BASE", API_BASE),
            log_level=merged.get("LOG_LEVEL", "INFO").upper(),
            msg_type=normalize_msg_type(
                merged.get("ALMA_QQ_BRIDGE_MSG_TYPE", DEFAULT_MSG_TYPE)
            ),
        )

    def is_allowed(self, qq: Optional[str]) -> bool:
        """Fail closed: only exact matches in QQ_ALLOWED_USERS pass."""
        return bool(qq) and qq in self.allowed_users

    def redacted_summary(self) -> Dict[str, object]:
        """Safe-to-log configuration summary; never includes secret values."""
        return {
            "app_id_len": len(self.app_id),
            "client_secret_len": len(self.client_secret),
            "allowed_users_count": len(self.allowed_users),
            "home_channel_set": bool(self.home_channel),
            "alma_base_url": self.alma_base_url,
            "token_url": self.token_url,
            "api_base": self.api_base,
            "push_listen": f"{self.push_host}:{self.push_port}",
            "mapping_file": self.mapping_file,
            "msg_type": self.msg_type,
        }
