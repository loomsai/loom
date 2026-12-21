"""The cache tables fake keeps the last row written for each (model, key) and finds no
vector of another dimension; `settle` returns once the writes both caches left running
are done."""

from __future__ import annotations

import asyncio

import server.embedding._cache as ec
from server.llm import cache as lc
from tests.unit.model_cache_fake import CacheTables, settle


async def test_the_tables_keep_the_last_row_for_each_model_and_key() -> None:
    ch = CacheTables()
    await ch.insert("t", [{"model": "m", "key": "k", "text": "old"}])
    await ch.insert("t", [{"model": "m", "key": "k", "text": "new"}])
    assert await ch.query_one("SELECT …", {"model": "m", "key": "k"}) == {
        "model": "m",
        "key": "k",
        "text": "new",
    }
    assert await ch.query_one("SELECT …", {"model": "other", "key": "k"}) is None
    await ch.insert("t", [{"model": "e", "key": "k", "embedding": [0.5, 0.5]}])
    assert await ch.query_one("SELECT …", {"model": "e", "key": "k", "dim": 2}) is not None
    assert await ch.query_one("SELECT …", {"model": "e", "key": "k", "dim": 3}) is None


async def test_settle_waits_for_the_writes_both_caches_left_running() -> None:
    done: list[str] = []

    async def write(name: str) -> None:
        await asyncio.sleep(0.01)
        done.append(name)

    lc._TASKS.spawn(write("llm"), name="llm-response-cache-put")
    ec._SHARED_TASKS.spawn(write("embedding"), name="embedding-cache-put")
    await settle()
    assert sorted(done) == ["embedding", "llm"]
