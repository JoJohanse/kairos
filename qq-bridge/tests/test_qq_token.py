import asyncio

import httpx
import pytest

from qq_token import TokenError, TokenManager


def make_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_singleflight_refresh():
    calls = []

    def handler(request):
        calls.append(request.url)
        assert request.url == "https://bots.qq.com/app/getAppAccessToken"
        return httpx.Response(200, json={"access_token": "tok-1", "expires_in": "7200"})

    async def run():
        async with make_client(handler) as client:
            tm = TokenManager("appid", "secret-value", client=client)
            results = await asyncio.gather(*[tm.get() for _ in range(10)])
            assert results == ["tok-1"] * 10
            assert tm.refresh_count == 1
            assert len(calls) == 1
            assert (await tm.auth_header())["Authorization"] == "QQBot tok-1"

    asyncio.run(run())


def test_refresh_margin_and_invalidation():
    now = [1000.0]

    def handler(request):
        return httpx.Response(200, json={"access_token": f"tok-{len(calls)}", "expires_in": 7200})

    calls = []
    real_handler = handler

    def counting(request):
        calls.append(request)
        return real_handler(request)

    async def run():
        async with make_client(counting) as client:
            tm = TokenManager("appid", "secret", client=client, refresh_margin=60.0, clock=lambda: now[0])
            assert await tm.get() == "tok-1"
            now[0] += 7139.0  # 61s before expiry -> still fresh
            assert await tm.get() == "tok-1"
            now[0] += 2.0  # 59s before expiry -> refresh
            assert await tm.get() == "tok-2"
            tm.invalidate()
            assert await tm.get() == "tok-3"
            assert tm.refresh_count == 3

    asyncio.run(run())


def test_business_error_code_is_rejected_without_leaking_secret():
    secret = "TOPSECRET-SHOULD-NEVER-APPEAR"

    def handler(request):
        return httpx.Response(200, json={"code": 100016, "message": "invalid appid or secret"})

    async def run():
        async with make_client(handler) as client:
            tm = TokenManager("appid", secret, client=client)
            with pytest.raises(TokenError) as exc:
                await tm.get()
            assert "100016" in str(exc.value)
            assert secret not in str(exc.value)

    asyncio.run(run())


def test_http_error_and_missing_token():
    async def run():
        async with make_client(lambda req: httpx.Response(500)) as client:
            with pytest.raises(TokenError, match="HTTP 500"):
                await TokenManager("a", "b", client=client).get()
        async with make_client(lambda req: httpx.Response(200, json={})) as client:
            with pytest.raises(TokenError, match="missing access_token"):
                await TokenManager("a", "b", client=client).get()

    asyncio.run(run())
