"""The memory plane's reads of the namespace settings under the Postgres authority, on a
database of the test's own (LOOM_PG_DSN) and no ClickHouse: each answers with the values
the registry's Postgres head holds, and, under a verified listener, a change another
process announces reaches the cached settings by name, and a move that names no row drops
the org's."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest

from server.core import grant_cache, pg, pg_generations, pg_listen, pg_mirrors, pg_registry
from server.core.grant_cache import NAMESPACES
from server.memory.app import (
    classify,
    coverage_sweep_gate,
    namespace_retrieval_defaults,
    proposals,
    rerank,
)
from server.memory.store import code_links, conflicts, curator, reminders, review_gate
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "registry-settings"
OTHER = "registry-settings-other"

ROWS: list[dict[str, Any]] = [
    {
        "org": ORG,
        "namespace": "tuned",
        "classify_endpoint": "https://classify.example.com/v1",
        "classify_prompt_template": "classify {text}",
        "rerank_endpoint": "builtin:openai",
        "rerank_prompt_template": "rank {query}",
        "retrieval_defaults": '{"top_k":5}',
        "proposal_policy": '{"mode":"auto"}',
        "coverage_sweep": True,
        "review_policy": "independent",
        "code_change_policy": "revise",
        "conflict_threshold": 0.5,
        "duplicate_threshold": 0.75,
        "default_conflict_policy": "auto_reinforce",
        "captured_conflict_policy": "flag",
        "captured_conflict_confidence": 0.25,
        "curator_mode": "assist",
        "reminder_inbox": "ops",
    },
    {"org": ORG, "namespace": "plain"},
    {
        "org": ORG,
        "namespace": "retired",
        "active": False,
        "curator_mode": "assist",
        "reminder_inbox": "old",
    },
    {"org": ORG, "namespace": "repo", "kind": "code", "curator_mode": "assist"},
    {"org": OTHER, "namespace": "elsewhere", "curator_mode": "findings", "reminder_inbox": "x"},
]


def _clear() -> None:
    grant_cache.clear()
    namespace_retrieval_defaults.clear_cache()
    coverage_sweep_gate.invalidate()
    proposals._POLICY_CACHE.clear()


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a write owes its delivery and does not wait for it.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        _clear()
        try:
            await pg_registry.write(ROWS)
            yield target
        finally:
            _clear()
            await pg.close_pool()


async def test_each_read_answers_from_the_head(dsn: str) -> None:
    assert await classify.get_namespace_classify_config(ORG, "tuned") == (
        "https://classify.example.com/v1",
        "classify {text}",
    )
    assert await classify.get_namespace_classify_config(ORG, "nobody") == ("", "")
    assert await rerank.get_namespace_rerank_config(ORG, "tuned") == (
        "builtin:openai",
        "rank {query}",
    )
    assert await rerank.get_namespace_rerank_config(ORG, "plain") == ("", "")
    assert await namespace_retrieval_defaults.resolve(ORG, "tuned") == {"top_k": 5}
    assert await namespace_retrieval_defaults.resolve(ORG, "plain") == {}
    assert (await proposals.policy_for(ORG, "tuned")).mode == "auto"
    assert (await proposals.policy_for(ORG, "nobody")).mode == "manual"
    assert await coverage_sweep_gate.resolve(ORG, "tuned") is True
    assert await coverage_sweep_gate.resolve(ORG, "plain") is None

    assert await review_gate.read(None, ORG, ["tuned", "plain", "nobody"]) == {
        "tuned": "independent",
        "plain": "",
        "nobody": "",
    }
    row = await conflicts.namespace_write_row(ORG, "tuned")
    assert {c: row[c] for c in conflicts._WRITE_COLUMNS} == {
        "conflict_threshold": 0.5,
        "duplicate_threshold": 0.75,
        "default_conflict_policy": "auto_reinforce",
        "captured_conflict_policy": "flag",
        "captured_conflict_confidence": 0.25,
    }
    assert (await conflicts.namespace_write_row(ORG, "plain"))["conflict_threshold"] is None
    assert await conflicts.namespace_write_row(ORG, "nobody") == {}
    assert await code_links.code_change_policies(ORG, ["tuned", "plain", "nobody"]) == {
        "tuned": "revise",
        "plain": "",
    }


async def test_the_scheduled_passes_select_from_the_head(dsn: str) -> None:
    # Active, of kind memory, with a mode set: in every org but the refused ones.
    assert await curator.opted_in(limit=10, refused=[]) == [
        {"org": ORG, "namespace": "tuned", "mode": "assist"},
        {"org": OTHER, "namespace": "elsewhere", "mode": "findings"},
    ]
    assert await curator.opted_in(limit=10, refused=[OTHER]) == [
        {"org": ORG, "namespace": "tuned", "mode": "assist"}
    ]
    assert await curator.opted_in(limit=1, refused=[]) == [
        {"org": ORG, "namespace": "tuned", "mode": "assist"}
    ]
    # A deleted org's namespaces take no slot either.
    await pg.execute(
        "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleted', 1)", OTHER
    )
    assert await curator.opted_in(limit=10, refused=[]) == [
        {"org": ORG, "namespace": "tuned", "mode": "assist"}
    ]
    assert await curator.pass_mode(ORG, "tuned") == "assist"
    for name in ("plain", "retired", "repo", "nobody"):
        assert await curator.pass_mode(ORG, name) == curator.MODE_OFF, name

    # Keyset pages over (org, namespace), active namespaces with an inbox alone.
    assert await reminders.named_inboxes(("", ""), 10) == [
        (ORG, "tuned", "ops"),
        (OTHER, "elsewhere", "x"),
    ]
    assert await reminders.named_inboxes(("", ""), 1) == [(ORG, "tuned", "ops")]
    assert await reminders.named_inboxes((ORG, "tuned"), 10) == [(OTHER, "elsewhere", "x")]
    assert await reminders.reminder_inbox(ORG, "tuned") == "ops"
    assert await reminders.reminder_inbox(ORG, "plain") == ""
    assert await reminders.reminder_inbox(ORG, "nobody") == ""


@pytest.fixture
async def listener(
    dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[None]:
    """The process's listener, verified, polling only every 30 s: a change seen sooner was
    heard from its notice."""
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 30.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 60.0)
    caplog.set_level(logging.INFO, logger=pg_listen.__name__)
    await pg_listen.poll()
    task = pg_listen.start()
    try:
        await _until(
            lambda: any(r.getMessage() == "cache generations: listening" for r in caplog.records)
        )
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def _change_elsewhere(dsn: str, settings_: dict[str, Any], *, named: bool) -> None:
    """What another process's write does: change the row and bump the org's generation in
    one transaction, then announce it, naming the row or not."""
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute(
                "UPDATE loom.namespaces SET retrieval_defaults = $2, proposal_policy = $3, "
                "coverage_sweep = $4 WHERE org = $1 AND namespace = 'tuned'",
                ORG,
                settings_["retrieval_defaults"],
                settings_["proposal_policy"],
                settings_["coverage_sweep"],
            )
            (notice,) = await pg_generations.bump(conn, ORG, [NAMESPACES], "tuned" if named else "")
        await conn.execute("SELECT pg_notify($1, $2)", pg_generations.CHANNEL, notice)
    finally:
        await conn.close()


async def _served() -> tuple[Any, ...]:
    return (
        await namespace_retrieval_defaults.resolve(ORG, "tuned"),
        (await proposals.policy_for(ORG, "tuned")).mode,
        await coverage_sweep_gate.resolve(ORG, "tuned"),
    )


async def _wait_served(expected: tuple[Any, ...]) -> None:
    deadline = time.monotonic() + 5
    while await _served() != expected:
        assert time.monotonic() < deadline, await _served()
        await asyncio.sleep(0.05)


async def test_a_change_another_process_announces_reaches_the_cached_settings(
    dsn: str, listener: None
) -> None:
    assert await _served() == ({"top_k": 5}, "auto", True)
    changed = {"retrieval_defaults": '{"top_k":9}', "proposal_policy": "", "coverage_sweep": False}
    await _change_elsewhere(dsn, changed, named=True)
    await _wait_served(({"top_k": 9}, "manual", False))
    # A move that names no row drops every setting kept for the org.
    first = {"retrieval_defaults": '{"top_k":5}', "proposal_policy": '{"mode":"auto"}'}
    await _change_elsewhere(dsn, {**first, "coverage_sweep": True}, named=False)
    await _wait_served(({"top_k": 5}, "auto", True))
