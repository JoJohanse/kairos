"""Tests for alma_client message parsing (flat and Go nested-row structures)."""
import asyncio
import json
import logging

import httpx

import alma_client
from alma_client import (
    DEFAULT_TOOLS,
    REPLY_STABLE_ENV_VAR,
    REPLY_STABLE_SECONDS,
    TOOLS_ENV_VAR,
    AlmaClient,
    _is_complete_message,
    extract_text,
    parse_tools,
    resolve_stable_seconds,
    resolve_tools,
)
from thread_store import ThreadMappingStore


def _mock_client(rows):
    def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith("/messages")
        return httpx.Response(200, json=rows)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_extract_text_parts_only_text():
    msg = {
        "parts": [
            {"type": "step-start"},
            {"type": "reasoning", "text": "内部思考，不应发送"},
            {"type": "text", "text": "你好，来自 Alma"},
            {"type": "reasoning", "text": "更多思考"},
        ]
    }
    assert extract_text(msg) == "你好，来自 Alma"


def test_extract_text_nested_message_with_parts():
    row = {
        "id": "row-1",
        "message": {
            "role": "assistant",
            "status": "completed",
            "parts": [
                {"type": "reasoning", "text": "think"},
                {"type": "text", "text": "嵌套回复"},
            ],
        },
    }
    assert extract_text(row) == "嵌套回复"


def test_extract_text_flat_content_regression():
    assert extract_text({"role": "assistant", "content": "扁平字符串"}) == "扁平字符串"
    assert extract_text({"content": ["第一段", {"text": "第二段"}]}) == "第一段\n第二段"
    assert extract_text({"content": [{"type": "reasoning", "text": "skip"}, {"type": "text", "text": "keep"}]}) == "keep"


def test_wait_for_assistant_reply_nested_structure():
    rows = [
        {
            "id": "row-old",
            "message": {"role": "user", "content": "ping", "status": "completed"},
        },
        {
            "id": "row-new",
            "message": {
                "role": "assistant",
                "status": "completed",
                "parts": [
                    {"type": "reasoning", "text": "内部推理"},
                    {"type": "text", "text": "嵌套结构的回复"},
                ],
            },
        },
    ]
    client = _mock_client(rows)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            reply = await alma.wait_for_assistant_reply("t1", exclude_ids=["row-old"], timeout=2, stable_seconds=0.0)
            assert reply == "嵌套结构的回复"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_wait_for_assistant_reply_flat_structure_regression():
    rows = [
        {"id": "u-1", "role": "user", "content": "ping", "status": "completed"},
        {"id": "a-1", "role": "assistant", "content": "扁平结构的回复", "status": "completed"},
    ]
    client = _mock_client(rows)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            reply = await alma.wait_for_assistant_reply("t1", exclude_ids=["u-1"], timeout=2, stable_seconds=0.0)
            assert reply == "扁平结构的回复"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_wait_for_assistant_reply_nested_exclusion_uses_top_level_id():
    rows = [
        {
            "id": "row-existing",
            "message": {"role": "assistant", "content": "旧回复", "status": "completed"},
        }
    ]
    client = _mock_client(rows)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            reply = await alma.wait_for_assistant_reply("t1", exclude_ids=["row-existing"], timeout=0.05, stable_seconds=0.0)
            assert reply is None
        finally:
            await client.aclose()

    asyncio.run(run())


def test_wait_for_assistant_reply_nested_pending_status_is_skipped():
    rows = [
        {
            "id": "row-pending",
            "message": {"role": "assistant", "content": "生成中", "status": "streaming"},
        }
    ]
    client = _mock_client(rows)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            reply = await alma.wait_for_assistant_reply("t1", timeout=0.05, stable_seconds=0.0)
            assert reply is None
        finally:
            await client.aclose()

    asyncio.run(run())


def test_extract_text_skips_streaming_parts():
    msg = {
        "role": "assistant",
        "parts": [
            {"type": "reasoning", "text": "think", "state": "done"},
            {"type": "text", "text": "半截内容", "state": "streaming"},
        ],
    }
    assert extract_text(msg) == ""
    msg["parts"][1]["state"] = "done"
    assert extract_text(msg) == "半截内容"


def test_wait_for_assistant_reply_go_streaming_parts_waits_for_done():
    """Reproduce the 2026-12-30 QQ truncation: Go rows have no message status."""
    partial = "切换成功，我这边确认到了 ✅ 现在跑在 Alma 运行时里（localhost:23001），当前线程就是这条 QQ 会话。\n坦白说「感觉」这事儿"
    full = partial + "我没有主观体验，但从**可观察到的能力变化**来看，差别还挺明显的：\n| 维度 | 现在（Alma） | 变化点 |\n|---|---|---|\n整体状态：在线、记忆没丢、手脚利索，切换挺顺滑～"
    polls = [
        # First poll: streaming text, no message-level status.
        [{"id": "row-go", "message": {"id": "a-1", "role": "assistant", "parts": [
            {"type": "step-start"},
            {"type": "reasoning", "text": "thinking", "state": "done"},
            {"type": "text", "text": partial, "state": "streaming"},
        ]}}],
        # Second poll: text grows but is still streaming.
        [{"id": "row-go", "message": {"id": "a-1", "role": "assistant", "parts": [
            {"type": "text", "text": partial + "我没有主观体验", "state": "streaming"},
        ]}}],
        # Third poll: done, full text.
        [{"id": "row-go", "message": {"id": "a-1", "role": "assistant", "parts": [
            {"type": "reasoning", "text": "thinking", "state": "done"},
            {"type": "text", "text": full, "state": "done"},
        ]}}],
    ]
    seen = []

    def handler(request):
        rows = polls[min(len(seen), len(polls) - 1)]
        seen.append(len(rows))
        return httpx.Response(200, json=rows)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            reply = await alma.wait_for_assistant_reply("t1", timeout=1, stable_seconds=0.05)
            assert reply == full
            assert len(seen) >= 4  # did not return on the streaming polls
        finally:
            await client.aclose()

    asyncio.run(run())


def test_wait_for_assistant_reply_input_streaming_part_is_not_terminal():
    rows = [{
        "id": "row-in-flight",
        "message": {"id": "a-2", "role": "assistant", "parts": [
            {"type": "text", "text": "半截", "state": "input-streaming"},
        ]},
    }]
    client = _mock_client(rows)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.001)
            assert await alma.wait_for_assistant_reply("t1", timeout=0.03, stable_seconds=0.0) is None
        finally:
            await client.aclose()

    asyncio.run(run())


def _create_thread_mock(put_response=None):
    """Mock POST /api/threads + PUT /api/threads/t-new; record bodies."""
    state = {"posts": [], "puts": [], "put_requests": []}

    def handler(request):
        if request.method == "POST" and request.url.path == "/api/threads":
            state["posts"].append(json.loads(request.content))
            return httpx.Response(200, json={"id": "t-new"})
        if request.method == "PUT" and request.url.path == "/api/threads/t-new":
            state["puts"].append(json.loads(request.content))
            state["put_requests"].append(request)
            if put_response is not None:
                return put_response
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), state


def test_default_tools_constant():
    assert DEFAULT_TOOLS == (
        "mcp-search-proxy__web-search-prime_web_search_prime",
        "mcp-search-proxy__web-reader_webReader",
    )
    assert parse_tools(" a, b , a \n c ") == ["a", "b", "c"]
    assert resolve_tools({}) == list(DEFAULT_TOOLS)
    assert resolve_tools({TOOLS_ENV_VAR: ""}) == []


def test_create_thread_puts_default_mcp_tools():
    client, state = _create_thread_mock()

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client)
            tid = await alma.create_thread("QQ test")
            assert tid == "t-new"
        finally:
            await client.aclose()

    asyncio.run(run())
    assert state["posts"] == [{"title": "QQ test"}]
    assert state["puts"] == [{"tools": list(DEFAULT_TOOLS)}]
    assert state["put_requests"][0].extensions["timeout"] is not None


def test_create_thread_put_failure_does_not_break(caplog):
    client, state = _create_thread_mock(put_response=httpx.Response(500, text="boom"))
    caplog.set_level(logging.WARNING, logger="alma-qq-bridge.alma")

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client)
            return await alma.create_thread("QQ test")
        finally:
            await client.aclose()

    assert asyncio.run(run()) == "t-new"
    assert len(state["puts"]) == 1
    assert "Failed to set tools for new thread t-new" in caplog.text
    assert "thread still usable" in caplog.text


def test_tools_env_override(monkeypatch):
    monkeypatch.setenv(TOOLS_ENV_VAR, "tool.a, tool.b ,tool.a")
    client, state = _create_thread_mock()

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client)
            return await alma.create_thread("QQ test")
        finally:
            await client.aclose()

    assert asyncio.run(run()) == "t-new"
    assert state["puts"] == [{"tools": ["tool.a", "tool.b"]}]


def test_existing_thread_does_not_repeat_tool_put(tmp_path):
    client, state = _create_thread_mock()

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client)
            store = ThreadMappingStore(str(tmp_path / "threads.json"), create_thread=alma.create_thread)
            first = await store.get_or_create("openid-1")
            second = await store.get_or_create("openid-1")
            assert first["thread_id"] == second["thread_id"] == "t-new"
        finally:
            await client.aclose()

    asyncio.run(run())
    assert len(state["posts"]) == 1
    assert len(state["puts"]) == 1


OPENING = "走 MCP 搜索链路拉数据～"
FINAL_ANSWER = "今日国际黄金现货 XAU/USD 约 2640 美元/盎司，数据来源：web-search-prime。"


def _go_row(parts, row_id="row-go"):
    return {"id": row_id, "message": {"id": "a-1", "role": "assistant", "parts": parts}}


def _part(kind, text="", state="done"):
    part = {"type": kind, "state": state}
    if text:
        part["text"] = text
    return part


def _clock_client(monkeypatch, snapshot_at):
    """Virtual clock so 180s timeouts / 10s tool pauses run instantly."""
    class _Clock:
        def __init__(self):
            self.now = 0.0

        def time(self):
            return self.now

    clock = _Clock()
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        clock.now += delay
        await real_sleep(0)

    monkeypatch.setattr(alma_client.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(alma_client.asyncio, "sleep", fake_sleep)

    async def handler(request):
        return httpx.Response(200, json=snapshot_at(clock.now))

    return clock, httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_extract_text_keeps_only_last_text_part():
    msg = {
        "parts": [
            _part("step-start", state=None),
            _part("reasoning", "think"),
            _part("text", OPENING),
            _part("tool-mcp-search-proxy__web-search-prime_web_search_prime", state="output-available"),
            _part("step-start", state=None),
            _part("text", FINAL_ANSWER),
        ]
    }
    assert extract_text(msg) == FINAL_ANSWER
    assert OPENING not in extract_text(msg)


def test_is_complete_message_requires_terminal_text_as_last_part():
    opening_parts = [_part("reasoning", "think"), _part("text", OPENING)]
    row = _go_row(opening_parts)
    assert _is_complete_message(row, row["message"]) is True

    tool_parts = opening_parts + [
        _part("tool-mcp-search-proxy__web-search-prime_web_search_prime", state="output-available")
    ]
    row = _go_row(tool_parts)
    assert _is_complete_message(row, row["message"]) is False

    in_flight = tool_parts + [_part("tool-Bash", state="input-available")]
    row = _go_row(in_flight)
    assert _is_complete_message(row, row["message"]) is False

    done = tool_parts + [_part("text", FINAL_ANSWER)]
    row = _go_row(done)
    assert _is_complete_message(row, row["message"]) is True


def test_resolve_stable_seconds():
    assert REPLY_STABLE_SECONDS == 4.0
    assert resolve_stable_seconds({}) == 4.0
    assert resolve_stable_seconds({REPLY_STABLE_ENV_VAR: "2.5"}) == 2.5
    assert resolve_stable_seconds({REPLY_STABLE_ENV_VAR: "bad"}) == 4.0


def test_wait_two_text_parts_with_tool_calls_returns_final_only():
    """Real timing: opening text first, tool parts, then final text; no early send."""
    first_poll = {}

    def snapshot_at(now):
        parts = [_part("step-start", state=None), _part("reasoning", "think"), _part("text", OPENING)]
        if now >= 0.15:
            parts += [_part("tool-mcp-search-proxy__web-search-prime_web_search_prime", state="output-available")]
        if now >= 0.45:
            parts += [_part("step-start", state=None), _part("text", FINAL_ANSWER)]
        rows = [_go_row(parts)]
        first_poll.setdefault("seen", rows)
        return rows

    t0 = {"value": None}

    async def handler(request):
        now = asyncio.get_running_loop().time()
        if t0["value"] is None:
            t0["value"] = now
        return httpx.Response(200, json=snapshot_at(now - t0["value"]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.01)
            reply = await alma.wait_for_assistant_reply("t1", timeout=2.0, stable_seconds=0.3)
            return reply, asyncio.get_running_loop().time() - t0["value"]
        finally:
            await client.aclose()

    reply, elapsed = asyncio.run(run())
    assert reply == FINAL_ANSWER
    assert OPENING not in reply
    assert elapsed >= 0.75  # final text appeared at 0.45 + 0.3s stability
    assert elapsed < 1.5
    assert extract_text(first_poll["seen"][0]) == OPENING  # first poll really had only the opening


def test_wait_slow_tool_pause_10s_does_not_prematurely_finish(monkeypatch):
    """Tool part appears then 10s pass before final text; default 4s stability."""
    opening_parts = [_part("step-start", state=None), _part("text", OPENING)]
    tool_parts = opening_parts + [
        _part("tool-mcp-search-proxy__web-search-prime_web_search_prime", state="input-available")
    ]
    tool_done_parts = opening_parts + [
        _part("tool-mcp-search-proxy__web-search-prime_web_search_prime", state="output-available")
    ]
    final_parts = tool_done_parts + [_part("step-start", state=None), _part("text", FINAL_ANSWER)]

    def snapshot_at(now):
        # Tool part appears immediately, then 10s pass with no final text.
        if now < 1.0:
            return [_go_row(tool_parts)]
        if now < 11.0:
            return [_go_row(tool_done_parts)]
        return [_go_row(final_parts)]

    clock, client = _clock_client(monkeypatch, snapshot_at)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=1.0)
            return await alma.wait_for_assistant_reply("t1", timeout=60.0)
        finally:
            await client.aclose()

    reply = asyncio.run(run())
    assert reply == FINAL_ANSWER
    assert clock.now >= 15.0  # final text at 11s + default 4s stability


def test_wait_simple_single_text_reply_regression():
    """A plain single-turn answer still returns once stable."""
    done = [_part("reasoning", "think"), _part("text", "你好，这是简单回复")]
    polls = [[_go_row([_part("text", "你好，", state="streaming")])], [_go_row(done)]]
    state = {"n": 0}

    async def counting_handler(request):
        idx = min(state["n"], len(polls) - 1)
        state["n"] += 1
        return httpx.Response(200, json=polls[idx])

    client = httpx.AsyncClient(transport=httpx.MockTransport(counting_handler))

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=0.01)
            return await alma.wait_for_assistant_reply("t1", timeout=2.0, stable_seconds=0.15)
        finally:
            await client.aclose()

    assert asyncio.run(run()) == "你好，这是简单回复"
    assert state["n"] >= 3  # stayed stable for the threshold, not just 2 polls


def test_wait_timeout_returns_opening_text_and_logs_warning(caplog, monkeypatch):
    """180s timeout with only an opening line: send it with a truncation warning."""
    caplog.set_level(logging.WARNING, logger="alma-qq-bridge.alma")

    def snapshot_at(now):
        # New tool part every 3s: the turn never settles for the 4s stability window.
        parts = [_part("text", OPENING)] + [
            _part("tool-Bash", state="output-available") for _ in range(int(now // 3))
        ]
        return [_go_row(parts)]

    clock, client = _clock_client(monkeypatch, snapshot_at)

    async def run():
        try:
            alma = AlmaClient("http://127.0.0.1:23001", client=client, poll_interval=1.0)
            return await alma.wait_for_assistant_reply("t1", timeout=180.0)
        finally:
            await client.aclose()

    assert asyncio.run(run()) == OPENING
    assert clock.now >= 180.0
    assert "timed out after 180s" in caplog.text
    assert "possibly truncated" in caplog.text
