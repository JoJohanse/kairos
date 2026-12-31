import asyncio
import json
from pathlib import Path

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from alma_client import DEFAULT_TOOLS, AlmaClient
from bridge import MessageDeduplicator, QQAlmaBridge, create_push_app
from config import BridgeConfig
from qq_api import QQRestClient
from thread_store import ThreadMappingStore
from qq_token import TokenManager
from ws_gateway import QQGateway, classify_close

ALLOWED_QQ = "OPENID_ALLOWED_0000000000000000001"
GROUP_OPENID = "GROUP_OPENID_00000000000000000000001"


def make_config(**overrides):
    base = dict(
        app_id="900000001",
        client_secret="client-secret-not-logged",
        allowed_users=frozenset({ALLOWED_QQ}),
        alma_base_url="http://127.0.0.1:23001",
    )
    base.update(overrides)
    return BridgeConfig(**base)


def make_bridge(tmp_path, reply_text="你好，来自 Alma"):
    state = {
        "qq_requests": [],
        "alma_sends": [],
        "created": 0,
        "tool_puts": [],
        "messages": [],
        "reply": reply_text,
    }

    def handler(request):
        host = request.url.host
        if host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        if host == "api.sgroup.qq.com":
            body = json.loads(request.content)
            state["qq_requests"].append((request.url.path, body))
            return httpx.Response(200, json={"id": f"sent-{len(state['qq_requests'])}"})
        if host == "127.0.0.1":
            path = request.url.path
            if request.method == "POST" and path == "/api/threads":
                state["created"] += 1
                return httpx.Response(200, json={"id": f"thread-{state['created']}"})
            if request.method == "PUT" and path.startswith("/api/threads/"):
                state["tool_puts"].append((path, json.loads(request.content)))
                return httpx.Response(200, json={"ok": True})
            if request.method == "POST" and path.endswith("/send"):
                body = json.loads(request.content)
                state["alma_sends"].append(body["text"])
                state["messages"].append({"id": f"u-{len(state['messages'])}", "role": "user", "content": body["text"]})
                if state["reply"]:
                    state["messages"].append(
                        {"id": f"a-{len(state['messages'])}", "role": "assistant", "content": state["reply"], "status": "completed"}
                    )
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and path.endswith("/messages"):
                return httpx.Response(200, json=state["messages"])
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = make_config()
    tokens = TokenManager(config.app_id, config.client_secret, client=client)
    alma = AlmaClient(config.alma_base_url, client=client, poll_interval=0.001)
    qq_api = QQRestClient(config, tokens, client=client)
    store = ThreadMappingStore(str(tmp_path / "threads.json"), create_thread=alma.create_thread)
    bridge = QQAlmaBridge(config, tokens, qq_api, alma, store)
    return bridge, state, client


def test_c2c_single_message_roundtrip(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path)
        try:
            event = {
                "id": "msg-1",
                "msg_seq": 1,
                "author": {"user_openid": ALLOWED_QQ},
                "content": "ping",
            }
            sent = await bridge.handle_event("C2C_SINGLE_MESSAGE", event)
            assert sent == ["sent-1"]
            assert state["alma_sends"] == ["ping"]
            assert state["created"] == 1
            path, body = state["qq_requests"][0]
            assert path == f"/v2/users/{ALLOWED_QQ}/messages"
            assert body["markdown"]["content"] == "你好，来自 Alma"
            assert body["msg_type"] == 2
            assert "content" not in body
            assert body["msg_id"] == "msg-1"
            assert isinstance(body["msg_seq"], int)
            assert state["tool_puts"] == [("/api/threads/thread-1", {"tools": list(DEFAULT_TOOLS)})]
        finally:
            await client.aclose()

    asyncio.run(run())


def test_second_message_does_not_repeat_tool_put(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path)
        try:
            for msg_id in ("msg-1", "msg-2"):
                await bridge.handle_event(
                    "C2C_SINGLE_MESSAGE",
                    {"id": msg_id, "author": {"user_openid": ALLOWED_QQ}, "content": "ping"},
                )
            assert state["created"] == 1
            assert len(state["tool_puts"]) == 1
            assert state["tool_puts"][0][1]["tools"] == list(DEFAULT_TOOLS)
        finally:
            await client.aclose()

    asyncio.run(run())


def test_c2c_message_create_and_group_at_mention(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path, reply_text="群回复")
        try:
            await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                {"id": "c2c-1", "author": {"user_openid": ALLOWED_QQ}, "content": "hi"},
            )
            await bridge.handle_event(
                "GROUP_AT_MESSAGE_CREATE",
                {
                    "id": "grp-1",
                    "group_openid": GROUP_OPENID,
                    "author": {"member_openid": ALLOWED_QQ},
                    "content": "@机器人 在吗",
                },
            )
            assert state["alma_sends"] == ["hi", "在吗"]
            assert state["created"] == 1  # same QQ user -> same thread
            assert state["qq_requests"][1][0] == f"/v2/groups/{GROUP_OPENID}/messages"
            assert state["qq_requests"][1][1]["markdown"]["content"] == "群回复"
            assert state["qq_requests"][1][1]["msg_type"] == 2
            assert state["qq_requests"][1][1]["msg_id"] == "grp-1"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_allowlist_and_dedup(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path)
        try:
            outsider = {"id": "bad-1", "author": {"user_openid": "STRANGER"}, "content": "hello"}
            assert await bridge.handle_event("C2C_MESSAGE_CREATE", outsider) is None
            assert state["alma_sends"] == [] and state["qq_requests"] == []

            event = {"id": "msg-dup", "author": {"user_openid": ALLOWED_QQ}, "content": "once"}
            first = await bridge.handle_event("C2C_MESSAGE_CREATE", event)
            second = await bridge.handle_event("C2C_MESSAGE_CREATE", event)
            assert first == ["sent-1"] and second is None
            assert state["alma_sends"] == ["once"]
        finally:
            await client.aclose()

    asyncio.run(run())


def test_reply_over_4000_is_chunked(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path, reply_text="长" * 9500)
        try:
            sent = await bridge.handle_event(
                "C2C_MESSAGE_CREATE",
                {"id": "big-1", "author": {"user_openid": ALLOWED_QQ}, "content": "来一段长的"},
            )
            assert len(sent) == 3
            assert len(state["qq_requests"]) == 3
            bodies = [b for _, b in state["qq_requests"]]
            assert all(b["msg_type"] == 2 and "content" not in b for b in bodies)
            assert [len(b["markdown"]["content"]) for b in bodies] == [4000, 4000, 1500]
            assert "".join(b["markdown"]["content"] for b in bodies) == "长" * 9500
            assert "msg_id" in bodies[0] and "msg_id" not in bodies[1] and "msg_id" not in bodies[2]
            assert len({b["msg_seq"] for b in bodies}) == 3
        finally:
            await client.aclose()

    asyncio.run(run())


def test_push_endpoint(tmp_path):
    async def run():
        bridge, state, client = make_bridge(tmp_path)
        try:
            app = create_push_app(bridge)
            async with TestClient(TestServer(app)) as http:
                resp = await http.post("/push", json={"qq": ALLOWED_QQ, "text": "每日播报"})
                assert resp.status == 200
                assert (await resp.json())["ok"] is True
                path, body = state["qq_requests"][0]
                assert path == f"/v2/users/{ALLOWED_QQ}/messages"
                assert body["markdown"]["content"] == "每日播报"
                assert body["msg_type"] == 2
                assert "msg_id" not in body

                resp = await http.post("/push", data={"qq": ALLOWED_QQ, "text": "form push"})
                assert resp.status == 200

                resp = await http.post("/push", json={"qq": "STRANGER", "text": "no"})
                assert resp.status == 403
                resp = await http.post("/push", json={"qq": ALLOWED_QQ})
                assert resp.status == 400
                resp = await http.get("/healthz")
                assert resp.status == 200
        finally:
            await client.aclose()

    asyncio.run(run())


def test_close_code_classification():
    assert classify_close(4004).kind == "refresh_token"
    assert classify_close(4008).kind == "rate_limit"
    assert classify_close(4009).kind == "resume"
    assert classify_close(4006).kind == "clear_session"
    assert classify_close(4901).kind == "clear_session"
    assert classify_close(4014).kind == "fatal"
    assert classify_close(4914).kind == "fatal"
    assert classify_close(4915).kind == "fatal"
    assert classify_close(1000).kind == "reconnect"


class FakeFrame:
    def __init__(self, name, data=None, extra=""):
        self.type = type("MsgType", (), {"name": name})()
        self.data = data
        self.extra = extra


class FakeWS:
    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []
        self.closed = False

    async def receive(self):
        if self._frames:
            return self._frames.pop(0)
        await asyncio.sleep(0.05)
        return FakeFrame("CLOSE", 4004, "token expired")

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self):
        self.closed = True


def test_gateway_hello_identify_and_resume():
    async def run():
        frames = [
            FakeFrame("TEXT", json.dumps({"op": 10, "d": {"heartbeat_interval": 10000}})),
            FakeFrame("TEXT", json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-1"}})),
            FakeFrame("TEXT", json.dumps({"op": 0, "t": "C2C_SINGLE_MESSAGE", "s": 2, "d": {"id": "x"}})),
        ]
        ws = FakeWS(frames)
        events = []
        config = make_config()
        sleeps = []

        async def http_handler(request):
            if request.url.host == "bots.qq.com":
                return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
            return httpx.Response(200, json={"url": "wss://fake.test/ws"})

        async def fake_sleep(delay):
            sleeps.append(delay)
            # Yield control so the heartbeat loop cannot starve the test coroutine.
            await asyncio.sleep(0)

        async def ws_factory(url):
            return ws

        async def on_event(t, d):
            events.append((t, d))

        async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
            tokens = TokenManager(config.app_id, config.client_secret, client=client)
            gw = QQGateway(config, tokens, on_event, http_client=client, ws_factory=ws_factory, sleep=fake_sleep)
            task = asyncio.create_task(gw.run())
            await asyncio.sleep(0.12)
            await gw.stop()
            await task
            assert ws.sent[0]["op"] == 2
            assert ws.sent[0]["d"]["token"] == "QQBot test-token"
            assert ws.sent[0]["d"]["intents"] == config.intents
            assert abs(gw._heartbeat_interval - 8.0) < 1e-6
            assert gw._session_id == "sess-1" and gw._last_seq == 2
            assert events == [("C2C_SINGLE_MESSAGE", {"id": "x"})]
            assert 4004 in sleeps or gw.fatal_reason is None  # 4004 triggers fast reconnect sleep
            # 4004 invalidates the cached token; the immediate reconnect refreshes it,
            # so assert the forced refresh rather than a transient None value.
            assert tokens.refresh_count >= 2

            # Second connection with a session -> Resume instead of Identify.
            ws2 = FakeWS([FakeFrame("TEXT", json.dumps({"op": 10, "d": {"heartbeat_interval": 30000}}))])
            gw2 = QQGateway(
                config, tokens, on_event, http_client=client,
                ws_factory=lambda url: _ready(ws2), sleep=fake_sleep,
            )
            gw2._session_id = "sess-1"
            gw2._last_seq = 2
            task2 = asyncio.create_task(gw2.run())
            await asyncio.sleep(0.08)
            await gw2.stop()
            await task2
            assert ws2.sent[0]["op"] == 6
            assert ws2.sent[0]["d"]["session_id"] == "sess-1"
            assert ws2.sent[0]["d"]["seq"] == 2

    async def _ready(ws2):
        return ws2

    asyncio.run(run())


def test_config_loading_and_redaction(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"QQ_APP_ID=123456789\nQQ_CLIENT_SECRET=SUPERSECRETVALUE\n"
        f"QQ_ALLOWED_USERS={ALLOWED_QQ},  second-user \n",
        encoding="utf-8",
    )
    cfg = BridgeConfig.from_env(env={}, env_file=str(env_file))
    assert cfg.allowed_users == frozenset({ALLOWED_QQ, "second-user"})
    assert cfg.is_allowed(ALLOWED_QQ) and not cfg.is_allowed("other")
    summary = cfg.redacted_summary()
    assert "SUPERSECRETVALUE" not in json.dumps(summary)
    assert summary["client_secret_len"] == len("SUPERSECRETVALUE")


def test_go_streaming_assistant_reply_is_not_truncated(tmp_path, monkeypatch):
    """End-to-end regression for Go alma-server streaming rows (no message status)."""
    monkeypatch.setenv("ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS", "0.005")
    partial = "切换成功，我这边确认到了 ✅\n坦白说「感觉」这事儿"
    full = partial + "我没有主观体验，但从可观察到的能力变化来看，差别还挺明显的：\n整体状态：在线、记忆没丢、手脚利索。"
    state = {"polls": 0, "qq_requests": [], "alma_sends": [], "created": 0}

    def handler(request):
        host = request.url.host
        if host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        if host == "api.sgroup.qq.com":
            body = json.loads(request.content)
            state["qq_requests"].append((request.url.path, body))
            return httpx.Response(200, json={"id": f"sent-{len(state['qq_requests'])}"})
        if host == "127.0.0.1":
            path = request.url.path
            if request.method == "POST" and path == "/api/threads":
                state["created"] += 1
                return httpx.Response(200, json={"id": "thread-1"})
            if request.method == "POST" and path.endswith("/send"):
                body = json.loads(request.content)
                state["alma_sends"].append(body["text"])
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and path.endswith("/messages"):
                state["polls"] += 1
                user_row = {
                    "id": "row-user-1",
                    "message": {"role": "user", "parts": [{"type": "text", "text": "你感觉如何"}]},
                }
                if state["polls"] == 1:
                    # Before-snapshot taken right after /send: reply row not created yet.
                    return httpx.Response(200, json=[user_row])
                if state["polls"] <= 3:
                    text = partial if state["polls"] == 2 else partial + "我没有主观体验"
                    part_state = "streaming"
                else:
                    text, part_state = full, "done"
                return httpx.Response(200, json=[user_row, {
                    "id": "row-assistant-1",
                    "message": {"role": "assistant", "parts": [
                        {"type": "step-start"},
                        {"type": "reasoning", "text": "think", "state": "done"},
                        {"type": "text", "text": text, "state": part_state},
                    ]},
                }])
        return httpx.Response(404)

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        config = make_config()
        tokens = TokenManager(config.app_id, config.client_secret, client=client)
        alma = AlmaClient(config.alma_base_url, client=client, poll_interval=0.001)
        qq_api = QQRestClient(config, tokens, client=client)
        store = ThreadMappingStore(str(tmp_path / "threads.json"), create_thread=alma.create_thread)
        bridge = QQAlmaBridge(config, tokens, qq_api, alma, store)
        try:
            sent = await bridge.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "qq-trunc-1", "author": {"user_openid": ALLOWED_QQ}, "content": "我把你后台的agent从hermes切换成了alma，你感觉如何"},
            )
            assert sent == ["sent-1"]
            assert len(state["qq_requests"]) == 1
            assert state["qq_requests"][0][1]["markdown"]["content"] == full
            assert state["qq_requests"][0][1]["msg_type"] == 2
            assert state["qq_requests"][0][1]["msg_id"] == "qq-trunc-1"
            assert state["polls"] >= 5  # 1 before + 2 streaming + stable-done window
        finally:
            await client.aclose()

    asyncio.run(run())


def make_voice_bridge(tmp_path: Path, monkeypatch):
    """Bridge with a mock QQ API supporting chunked media upload (no Alma calls expected)."""
    import bridge as bridge_module

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(bridge_module, "MEDIA_ALLOWED_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(bridge_module, "VOICE_CACHE_DIR", str(audio_dir))
    state = {"qq_requests": [], "alma_sends": [], "created": 0, "cos_puts": 0, "messages": []}

    def handler(request):
        host = request.url.host
        if host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        if host == "cos.test":
            state["cos_puts"] += 1
            return httpx.Response(200, json={})
        if host == "api.sgroup.qq.com":
            body = json.loads(request.content)
            path = request.url.path
            state["qq_requests"].append((path, body))
            if path.endswith("/upload_prepare"):
                return httpx.Response(200, json={"data": {
                    "upload_id": "upload-1", "block_size": 1024,
                    "parts": [{"part_index": 1, "presigned_url": "https://cos.test/part1", "block_size": 1024}],
                }})
            if path.endswith("/upload_part_finish") or path.endswith("/files"):
                return httpx.Response(200, json={"code": 0, "file_info": "file-info-1"})
            return httpx.Response(200, json={"id": f"sent-{len(state['qq_requests'])}"})
        if host == "127.0.0.1":
            if request.method == "POST" and request.url.path == "/api/threads":
                state["created"] += 1
                return httpx.Response(200, json={"id": "thread-1"})
            if request.method == "POST" and request.url.path.endswith("/send"):
                text = json.loads(request.content)["text"]
                state["alma_sends"].append(text)
                state["messages"].append({"id": f"u-{len(state['messages'])}", "role": "user", "content": text})
                state["messages"].append(
                    {"id": f"a-{len(state['messages'])}", "role": "assistant", "content": "alma 回复", "status": "completed"}
                )
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and request.url.path.endswith("/messages"):
                return httpx.Response(200, json=state["messages"])
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = make_config()
    tokens = TokenManager(config.app_id, config.client_secret, client=client)
    alma = AlmaClient(config.alma_base_url, client=client, poll_interval=0.001)
    qq_api = QQRestClient(config, tokens, client=client)
    store = ThreadMappingStore(str(tmp_path / "threads.json"), create_thread=alma.create_thread)
    bridge = QQAlmaBridge(config, tokens, qq_api, alma, store)
    return bridge, state, audio_dir, client


def test_parse_voice_triggers():
    import bridge as bridge_module

    assert bridge_module.parse_voice_triggers(None) == ("语音",)
    assert bridge_module.parse_voice_triggers("") == ()
    for off in ("0", "off", "FALSE", "none", "disabled"):
        assert bridge_module.parse_voice_triggers(off) == ()
    assert bridge_module.parse_voice_triggers("语音,重听，再来") == ("语音", "重听", "再来")


def test_voice_trigger_replays_today_audio_without_alma_turn(tmp_path, monkeypatch):
    import time

    today = time.strftime("%Y-%m-%d")
    bridge, state, audio_dir, client = make_voice_bridge(tmp_path, monkeypatch)
    (audio_dir / f"daily_finance_{today}.mp3").write_bytes(b"\xff\xfb\x90\x00" * 300)

    async def run():
        try:
            sent = await bridge.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "voice-1", "author": {"user_openid": ALLOWED_QQ}, "content": " 语音 "},
            )
            assert sent == ["sent-4"]  # prepare, part_finish, files, messages
            assert state["alma_sends"] == []
            assert state["created"] == 0
            assert state["cos_puts"] == 1
            prepare = next(b for p, b in state["qq_requests"] if p.endswith("/upload_prepare"))
            assert prepare["file_name"] == f"daily_finance_{today}.mp3"
            msg = next(b for p, b in state["qq_requests"] if p.endswith("/messages"))
            assert msg["msg_type"] == 7
            assert msg["media"] == {"file_info": "file-info-1"}
            assert state["qq_requests"][-1][0] == f"/v2/users/{ALLOWED_QQ}/messages"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_voice_trigger_missing_audio_replies_hint(tmp_path, monkeypatch):
    bridge, state, _audio_dir, client = make_voice_bridge(tmp_path, monkeypatch)

    async def run():
        try:
            sent = await bridge.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "voice-2", "author": {"user_openid": ALLOWED_QQ}, "content": "语音"},
            )
            assert sent == ["sent-1"]
            assert state["alma_sends"] == []
            assert state["created"] == 0
            path, body = state["qq_requests"][0]
            assert path == f"/v2/users/{ALLOWED_QQ}/messages"
            assert body["markdown"]["content"] == "今天的语音还没生成"
            assert body["msg_id"] == "voice-2"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_voice_trigger_env_switch_and_non_trigger(tmp_path, monkeypatch):
    import time

    today = time.strftime("%Y-%m-%d")
    bridge, state, audio_dir, client = make_voice_bridge(tmp_path, monkeypatch)
    (audio_dir / f"daily_finance_{today}.mp3").write_bytes(b"\xff\xfb\x90\x00" * 300)

    async def run():
        try:
            # Default triggers do not swallow "语音播报": it goes to Alma as usual.
            await bridge.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "msg-other", "author": {"user_openid": ALLOWED_QQ}, "content": "语音播报"},
            )
            assert state["alma_sends"] == ["语音播报"]
            assert state["created"] == 1
        finally:
            await client.aclose()

    asyncio.run(run())

    # Disabled via env: "语音" goes to Alma instead of the shortcut.
    monkeypatch.setenv("ALMA_QQ_BRIDGE_VOICE_TRIGGER", "off")
    bridge_off, state_off, _audio_dir, client_off = make_voice_bridge(tmp_path, monkeypatch)

    async def run_off():
        try:
            await bridge_off.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "msg-off", "author": {"user_openid": ALLOWED_QQ}, "content": "语音"},
            )
            assert state_off["alma_sends"] == ["语音"]
        finally:
            await client_off.aclose()

    asyncio.run(run_off())

    # Custom trigger word via env replaces the default.
    monkeypatch.setenv("ALMA_QQ_BRIDGE_VOICE_TRIGGER", "重听,语音")
    bridge_custom, state_custom, _audio_dir, client_custom = make_voice_bridge(tmp_path, monkeypatch)

    async def run_custom():
        try:
            await bridge_custom.handle_event(
                "C2C_SINGLE_MESSAGE",
                {"id": "msg-custom", "author": {"user_openid": ALLOWED_QQ}, "content": "重听"},
            )
            assert state_custom["alma_sends"] == []
            assert any(p.endswith("/messages") and b.get("msg_type") == 7
                       for p, b in state_custom["qq_requests"])
        finally:
            await client_custom.aclose()

    asyncio.run(run_custom())
