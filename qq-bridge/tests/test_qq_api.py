"""Tests for QQ outbound message format (markdown with plain-text fallback)."""
import asyncio
import json

import httpx
import pytest

from config import BridgeConfig, normalize_msg_type
from qq_api import QQApiError, QQRestClient
from qq_token import TokenManager

USER_OPENID = "OPENID_ALLOWED_0000000000000000001"


def make_api(handler, **config_overrides):
    requests = []

    def transport_handler(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        return handler(body, len(requests))

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    config = BridgeConfig(
        app_id="900000001",
        client_secret="not-logged",
        allowed_users=frozenset({USER_OPENID}),
        **config_overrides,
    )
    tokens = TokenManager(config.app_id, config.client_secret, client=client)
    return QQRestClient(config, tokens, client=client), requests, client


def test_send_text_uses_markdown_body():
    async def run():
        text = "### 国际现货金（XAU/USD）\n**3542.71 美元/盎司**\n|---|---|\n| 项 | 值 |"
        api, requests, client = make_api(
            lambda body, n: httpx.Response(200, json={"id": f"id-{n}"})
        )
        try:
            ids = await api.send_text("c2c", USER_OPENID, text, msg_id="in-1")
            assert ids == ["id-1"]
            assert len(requests) == 1
            path, body = requests[0]
            assert path == f"/v2/users/{USER_OPENID}/messages"
            assert body["msg_type"] == 2
            assert body["markdown"] == {"content": text}
            assert "content" not in body
            assert body["msg_id"] == "in-1"
            assert isinstance(body["msg_seq"], int)
        finally:
            await client.aclose()

    asyncio.run(run())


def test_markdown_failure_falls_back_to_plain_text(caplog):
    async def run():
        text = "### 标题\n**加粗**"

        def handler(body, n):
            if body["msg_type"] == 2:
                return httpx.Response(400, json={"code": 40001, "message": "markdown rejected"})
            return httpx.Response(200, json={"id": f"id-{n}"})

        api, requests, client = make_api(handler)
        try:
            with caplog.at_level("WARNING", logger="alma-qq-bridge.qq_api"):
                ids = await api.send_text("c2c", USER_OPENID, text, msg_id="in-2")
            assert ids == ["id-2"]
            assert [b["msg_type"] for _, b in requests] == [2, 0]
            md, plain = requests[0][1], requests[1][1]
            assert md["markdown"] == {"content": text}
            assert "content" not in md
            assert plain["content"] == text
            assert "markdown" not in plain
            assert md["msg_seq"] == plain["msg_seq"]
            assert md["msg_id"] == plain["msg_id"] == "in-2"
            assert "falling back to plain text" in caplog.text
        finally:
            await client.aclose()

    asyncio.run(run())


def test_every_chunk_uses_markdown():
    async def run():
        text = "长" * 9500
        api, requests, client = make_api(
            lambda body, n: httpx.Response(200, json={"id": f"id-{n}"})
        )
        try:
            ids = await api.send_text("c2c", USER_OPENID, text, msg_id="in-3")
            assert ids == ["id-1", "id-2", "id-3"]
            assert len(requests) == 3
            bodies = [b for _, b in requests]
            assert all(b["msg_type"] == 2 and "content" not in b for b in bodies)
            assert [len(b["markdown"]["content"]) for b in bodies] == [4000, 4000, 1500]
            assert "".join(b["markdown"]["content"] for b in bodies) == text
            assert "msg_id" in bodies[0] and "msg_id" not in bodies[1] and "msg_id" not in bodies[2]
            assert len({b["msg_seq"] for b in bodies}) == 3
        finally:
            await client.aclose()

    asyncio.run(run())


def test_chunked_markdown_fallback_is_per_chunk():
    async def run():
        text = "x" * 9500

        def handler(body, n):
            if body["msg_type"] == 2:
                return httpx.Response(400, json={"code": 40001, "message": "markdown rejected"})
            return httpx.Response(200, json={"id": f"id-{n}"})

        api, requests, client = make_api(handler)
        try:
            ids = await api.send_text("c2c", USER_OPENID, text, msg_id="in-4")
            assert ids == ["id-2", "id-4", "id-6"]
            assert [b["msg_type"] for _, b in requests] == [2, 0, 2, 0, 2, 0]
            pairs = [(requests[i][1], requests[i + 1][1]) for i in (0, 2, 4)]
            for md, plain in pairs:
                assert md["markdown"]["content"] == plain["content"]
                assert md["msg_seq"] == plain["msg_seq"]
            assert "msg_id" in pairs[0][0] and "msg_id" in pairs[0][1]
            assert all("msg_id" not in b for _, b in requests[2:])
        finally:
            await client.aclose()

    asyncio.run(run())


def test_text_mode_sends_plain_text_without_markdown():
    async def run():
        api, requests, client = make_api(
            lambda body, n: httpx.Response(200, json={"id": f"id-{n}"}),
            msg_type="text",
        )
        try:
            ids = await api.send_text("c2c", USER_OPENID, "### 标题\n**加粗**")
            assert ids == ["id-1"]
            assert len(requests) == 1
            body = requests[0][1]
            assert body["msg_type"] == 0
            assert body["content"] == "### 标题\n**加粗**"
            assert "markdown" not in body
        finally:
            await client.aclose()

    asyncio.run(run())


def test_fallback_failure_propagates():
    async def run():
        api, requests, client = make_api(
            lambda body, n: httpx.Response(400, json={"code": 40001, "message": "rejected"})
        )
        try:
            with pytest.raises(QQApiError):
                await api.send_text("c2c", USER_OPENID, "hello")
            assert [b["msg_type"] for _, b in requests] == [2, 0]
        finally:
            await client.aclose()

    asyncio.run(run())


def test_msg_type_config_normalization(tmp_path):
    secret_key = "QQ_CLIENT_" + "SECRET"
    creds = {"QQ_APP_ID": "123456789", secret_key: "dummy", "QQ_ALLOWED_USERS": "u1"}
    missing_env = str(tmp_path / "missing.env")

    def cfg_for(val=None):
        env = dict(creds)
        if val is not None:
            env["ALMA_QQ_BRIDGE_MSG_TYPE"] = val
        return BridgeConfig.from_env(env=env, env_file=missing_env)

    assert cfg_for().msg_type == "markdown"
    for val in ("markdown", "md", "2", " MARKDOWN "):
        cfg = cfg_for(val)
        assert cfg.msg_type == "markdown"
        assert cfg.redacted_summary()["msg_type"] == "markdown"
    for val in ("text", "plain", "0", " TEXT "):
        cfg = cfg_for(val)
        assert cfg.msg_type == "text"
        assert cfg.redacted_summary()["msg_type"] == "text"
    with pytest.raises(ValueError):
        cfg_for("bogus")
    with pytest.raises(ValueError):
        normalize_msg_type("bogus")
