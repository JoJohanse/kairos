"""Inbound QQ image attachment download and path attachment tests."""
import asyncio
import json
import logging

import httpx
import pytest

import bridge as bridge_mod
from alma_client import AlmaClient
from bridge import QQAlmaBridge, parse_inbound_images_enabled
from config import BridgeConfig
from qq_api import QQRestClient
from thread_store import ThreadMappingStore
from qq_token import TokenManager

ALLOWED_QQ = "OPENID_ALLOWED_0000000000000000001"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


@pytest.fixture(autouse=True)
def fast_reply_stability(monkeypatch):
    monkeypatch.setenv("ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS", "0.05")


def make_bridge(tmp_path, *, media=None, reply_text="收到", enabled=None):
    media = media if media is not None else {}
    state = {
        "qq_requests": [],
        "alma_sends": [],
        "created": 0,
        "messages": [],
        "reply": reply_text,
        "media_requests": [],
        "max_inflight": 0,
        "inflight": 0,
    }

    def handler(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        if request.url.host == "api.sgroup.qq.com":
            body = json.loads(request.content)
            state["qq_requests"].append((request.url.path, body))
            return httpx.Response(200, json={"id": f"sent-{len(state['qq_requests'])}"})
        if request.url.host == "127.0.0.1":
            path = request.url.path
            if request.method == "POST" and path == "/api/threads":
                state["created"] += 1
                return httpx.Response(200, json={"id": f"thread-{state['created']}"})
            if request.method == "PUT" and path.startswith("/api/threads/"):
                return httpx.Response(200, json={"ok": True})
            if request.method == "POST" and path.endswith("/send"):
                body = json.loads(request.content)
                state["alma_sends"].append(body["text"])
                state["messages"].append(
                    {"id": f"u-{len(state['messages'])}", "role": "user", "content": body["text"]}
                )
                if state["reply"]:
                    state["messages"].append(
                        {
                            "id": f"a-{len(state['messages'])}",
                            "role": "assistant",
                            "content": state["reply"],
                            "status": "completed",
                        }
                    )
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and path.endswith("/messages"):
                return httpx.Response(200, json=state["messages"])
        if request.url.host == "cdn.example.com":
            state["media_requests"].append((request.url.path, dict(request.headers)))
            entry = media.get(request.url.path)
            if entry is None:
                return httpx.Response(404)
            if isinstance(entry, dict):
                return httpx.Response(
                    entry.get("status", 200),
                    content=entry.get("body", b""),
                    headers=entry.get("headers", {}),
                )
            return httpx.Response(200, content=entry)

        return httpx.Response(404)

    async def delayed_handler(request):
        state["inflight"] += 1
        state["max_inflight"] = max(state["max_inflight"], state["inflight"])
        try:
            await asyncio.sleep(0.01)
            return handler(request)
        finally:
            state["inflight"] -= 1

    client = httpx.AsyncClient(transport=httpx.MockTransport(delayed_handler))
    config = BridgeConfig(
        app_id="900000001",
        client_secret="client-secret-not-logged",
        allowed_users=frozenset({ALLOWED_QQ}),
        alma_base_url="http://127.0.0.1:23001",
    )
    tokens = TokenManager(config.app_id, config.client_secret, client=client)
    alma = AlmaClient(config.alma_base_url, client=client, poll_interval=0.001)
    qq_api = QQRestClient(config, tokens, client=client)
    store = ThreadMappingStore(str(tmp_path / "threads.json"), create_thread=alma.create_thread)
    old_dir = bridge_mod.INBOUND_IMAGE_DIR
    bridge_mod.INBOUND_IMAGE_DIR = str(tmp_path / "images")
    bridge = QQAlmaBridge(
        config, tokens, qq_api, alma, store,
        inbound_images_enabled=enabled,
    )
    return bridge, state, client, old_dir


def event(msg_id, content="", attachments=None):
    d = {"id": msg_id, "author": {"user_openid": ALLOWED_QQ}, "content": content}
    if attachments is not None:
        d["attachments"] = attachments
    return d


def test_pure_image_downloaded_and_sent(tmp_path, caplog):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/a.png": PNG}
        )
        try:
            with caplog.at_level(logging.INFO, logger="alma-qq-bridge.bridge"):
                sent = await bridge.handle_event(
                    "C2C_MESSAGE_CREATE",
                    event(
                        "msg-pure-1",
                        attachments=[{"content_type": "image/png", "filename": "a.png", "url": "https://cdn.example.com/a.png", "size": len(PNG)}],
                    ),
                )
            assert sent == ["sent-1"]
            assert len(state["alma_sends"]) == 1
            text = state["alma_sends"][0]
            assert text.startswith("[图片: ") and ".png]" in text
            assert "无文字）" in text
            path = text.split("[图片: ", 1)[1].split("]", 1)[0]
            assert path.startswith(str(tmp_path / "images"))
            with open(path, "rb") as fh:
                assert fh.read() == PNG
            headers = {k.lower(): v for k, v in state["media_requests"][0][1].items()}
            assert headers["authorization"] == "QQBot test-token"
            assert f"ok={path} size={len(PNG)}" in caplog.text
            parsed = bridge.parse_inbound("C2C_MESSAGE_CREATE", event("x", attachments=[{"url": "https://cdn.example.com/a.png"}]))
            assert parsed["attachments"] == [{"url": "https://cdn.example.com/a.png"}]
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_text_plus_multiple_images(tmp_path):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/a.png": PNG, "/b.jpg": JPG}
        )
        try:
            await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                event(
                    "msg-mix",
                    "看看这两张",
                    attachments=[
                        {"content_type": "image/png", "url": "https://cdn.example.com/a.png"},
                        {"content_type": "image/jpeg", "url": "https://cdn.example.com/b.jpg"},
                    ],
                ),
            )
            text = state["alma_sends"][0]
            assert text.startswith("看看这两张\n\n[图片: ")
            assert ".png, " in text and ".jpg]" in text
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_one_404_skipped_other_kept(tmp_path, caplog):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/ok.png": PNG}
        )
        try:
            with caplog.at_level(logging.INFO, logger="alma-qq-bridge.bridge"):
                await bridge.handle_event(
                    "C2C_MESSAGE_CREATE",
                    event(
                        "msg-partial",
                        "hi",
                        attachments=[
                            {"content_type": "image/png", "url": "https://cdn.example.com/missing.png"},
                            {"content_type": "image/png", "url": "https://cdn.example.com/ok.png"},
                        ],
                    ),
                )
            assert "hi\n\n[图片: " in state["alma_sends"][0]
            assert "msg-partial_1.png" in state["alma_sends"][0]
            assert "msg-partial_0.png" not in state["alma_sends"][0]
            assert "fail reason=inbound media HTTP 404" in caplog.text
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_file_info_formats_and_empty_body(tmp_path, caplog):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/fi.png": PNG, "/empty.png": b""}
        )
        try:
            with caplog.at_level(logging.INFO, logger="alma-qq-bridge.bridge"):
                await bridge.handle_event(
                    "C2C_MESSAGE_CREATE",
                    event(
                        "msg-fi",
                        attachments=[
                            {"content_type": "image/png", "file_info": {"url": "https://cdn.example.com/fi.png"}},
                            {"content_type": "image/png", "file_info": "https://cdn.example.com/empty.png"},
                            {"content_type": "image/png", "file_info": "opaque-token"},
                        ],
                    ),
                )
            text = state["alma_sends"][0]
            assert "msg-fi_0.png" in text and "msg-fi_1.png" not in text
            assert "fail reason=empty_body" in caplog.text
            assert "fail reason=file_info_no_url" in caplog.text
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_content_type_file_with_image_filename(tmp_path):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/design.png": PNG}
        )
        try:
            await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                event(
                    "msg-ct-file",
                    "设计图",
                    attachments=[
                        {"content_type": "file", "filename": "design.png", "url": "https://cdn.example.com/design.png"}
                    ],
                ),
            )
            assert ".png]" in state["alma_sends"][0]
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_disabled_switch_keeps_old_behavior(tmp_path):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={"/a.png": PNG}, enabled=False
        )
        try:
            assert await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                event("msg-off", attachments=[{"content_type": "image/png", "url": "https://cdn.example.com/a.png"}]),
            ) is None
            assert state["alma_sends"] == [] and state["media_requests"] == []
            assert await bridge.handle_event(
                "C2C_MESSAGE_CREATE", event("msg-text", "plain")
            ) == ["sent-1"]
            assert state["alma_sends"] == ["plain"]
            assert parse_inbound_images_enabled("0") is False
            assert parse_inbound_images_enabled("off") is False
            assert parse_inbound_images_enabled(None) is True
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_non_image_attachment_and_oversize(tmp_path, caplog):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path,
            media={
                "/clip.mp4": b"\x00\x00\x00\x18ftypmp42",
                "/big.png": {"status": 200, "content": PNG, "headers": {"Content-Length": str(21 * 1024 * 1024)}},
            },
        )
        try:
            with caplog.at_level(logging.INFO, logger="alma-qq-bridge.bridge"):
                assert await bridge.handle_event(
                    "C2C_MESSAGE_CREATE",
                    event(
                        "msg-skip",
                        attachments=[
                            {"content_type": "video/mp4", "url": "https://cdn.example.com/clip.mp4"},
                            {"content_type": "image/png", "url": "https://cdn.example.com/big.png"},
                        ],
                    ),
                ) is None
            assert state["alma_sends"] == []
            assert "non_image" in caplog.text
            assert "exceeds" in caplog.text
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())


def test_concurrency_cap_two(tmp_path):
    async def run():
        bridge, state, client, old_dir = make_bridge(
            tmp_path, media={f"/{i}.png": PNG for i in range(4)}
        )
        try:
            await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                event(
                    "msg-four",
                    "四张",
                    attachments=[
                        {"content_type": "image/png", "url": f"https://cdn.example.com/{i}.png"}
                        for i in range(4)
                    ],
                ),
            )
            assert state["max_inflight"] <= 2
            assert state["alma_sends"][0].count(".png") == 4
        finally:
            bridge_mod.INBOUND_IMAGE_DIR = old_dir
            await client.aclose()

    asyncio.run(run())
