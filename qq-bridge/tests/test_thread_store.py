import asyncio
import json

import pytest

from thread_store import ThreadMappingStore


def test_get_or_create_persists_one_to_one(tmp_path):
    path = tmp_path / "threads.json"
    created = []

    async def create_thread(title):
        created.append(title)
        return f"thread-{len(created)}"

    async def run():
        store = ThreadMappingStore(str(path), create_thread=create_thread)
        rec1 = await store.get_or_create("openid-A")
        rec2 = await store.get_or_create("openid-A")
        rec3 = await store.get_or_create("openid-B")
        assert rec1["thread_id"] == rec2["thread_id"] == "thread-1"
        assert rec3["thread_id"] == "thread-2"
        assert len(created) == 2
        assert store.get_thread_id("openid-A") == "thread-1"
        assert json.loads(path.read_text(encoding="utf-8"))["openid-A"]["thread_id"] == "thread-1"
        # Reload from disk
        reloaded = ThreadMappingStore(str(path), create_thread=create_thread)
        assert reloaded.get_thread_id("openid-B") == "thread-2"
        assert await reloaded.get_or_create("openid-A") == await store.get_or_create("openid-A")

    asyncio.run(run())


def test_concurrent_create_is_serialized(tmp_path):
    path = tmp_path / "threads.json"
    calls = []

    async def create_thread(title):
        await asyncio.sleep(0.01)
        calls.append(title)
        return "single-thread"

    async def run():
        store = ThreadMappingStore(str(path), create_thread=create_thread)
        results = await asyncio.gather(*[store.get_or_create("same-user") for _ in range(8)])
        assert len(calls) == 1
        assert all(r["thread_id"] == "single-thread" for r in results)

    asyncio.run(run())


def test_bind_updates_group_and_keeps_created_at(tmp_path):
    path = tmp_path / "threads.json"
    store = ThreadMappingStore(str(path))
    first = store.bind("u1", "t-1", kind="c2c")
    second = store.bind("u1", "t-1", kind="group", group_openid="g-1")
    assert second["created_at"] == first["created_at"]
    assert second["group_openid"] == "g-1"
    assert store.all()["u1"]["kind"] == "group"


def test_requires_create_callback_for_unknown_user(tmp_path):
    async def run():
        store = ThreadMappingStore(str(tmp_path / "threads.json"))
        with pytest.raises(RuntimeError, match="create_thread"):
            await store.get_or_create("new-user")

    asyncio.run(run())
