"""memory.reindex reaches every memory it should, against a live ClickHouse: a forced
rebuild follows its cursor past the first page, and a memory whose only vector row is
a stub the embedding worker marked failed is re-embedded, by its whole identity."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration.test_vector_retire_race import ORG, _memory_row

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _memory(ch: Any, ns: str, key: str, user: str = "-") -> None:
    from server.memory import store as M

    row = _memory_row(ns, M.next_version(), f"the {key} vault rotates on friday", "")
    await M.insert_memory_versions([{**row, "memory_key": key, "user_id": user}], ch=ch)


async def _vectors(ch: Any, ns: str) -> dict[tuple[str, str], tuple[int, int]]:
    """(user, key) -> (embedding_dim, version) of each live embedding row's head."""
    rows = await ch.query_all(
        "SELECT user_id, memory_key, embedding_dim, version FROM loom.memory_embeddings FINAL"
        " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        params={"o": ORG, "n": ns},
    )
    return {
        (r["user_id"], r["memory_key"]): (int(r["embedding_dim"]), int(r["version"])) for r in rows
    }


async def _clean(ch: Any, ns: str) -> None:
    for table in ("memory", "memory_embeddings"):
        await ch.execute(
            f"DELETE FROM loom.{table} WHERE org = {{o:String}} AND namespace = {{n:String}}",
            params={"o": ORG, "n": ns},
        )


async def test_a_forced_reindex_follows_its_cursor_past_the_first_page(ch: Any) -> None:
    from server.memory.api.models_admin import MemoryReindexInput
    from server.memory.app import ops

    ns = f"itest-{uuid.uuid4().hex[:12]}"
    try:
        for i in range(3):
            await _memory(ch, ns, f"walk_{i}")
        await ops.handle_memory_reindex(MemoryReindexInput(org=ORG, namespace=ns))
        before = await _vectors(ch, ns)
        assert len(before) == 3
        pages, cursor = [], None
        for _ in range(5):
            out = await ops.handle_memory_reindex(
                MemoryReindexInput(org=ORG, namespace=ns, force=True, limit=2, cursor=cursor)
            )
            pages.append(out.processed)
            cursor = out.next_cursor
            if cursor is None:
                break
        assert pages == [2, 1]
        after = await _vectors(ch, ns)
        assert all(after[k][1] > before[k][1] for k in before)  # each re-embedded
    finally:
        await _clean(ch, ns)


async def test_a_failed_stub_is_re_embedded_though_another_user_has_the_key(ch: Any) -> None:
    from server.embedding import get_embedder
    from server.memory import store as M
    from server.memory.api.models_admin import MemoryReindexInput
    from server.memory.app import ops

    ns = f"itest-{uuid.uuid4().hex[:12]}"
    try:
        await _memory(ch, ns, "prefs_theme", user="u1")
        await _memory(ch, ns, "prefs_theme", user="u2")
        await ops.handle_memory_reindex(MemoryReindexInput(org=ORG, namespace=ns))
        embedded = await _vectors(ch, ns)
        failed = await ch.query_one(
            "SELECT org, namespace, agent, user_id, session_id, memory_key, scope, memory_type,"
            " content_excerpt, content_sha256, created_at FROM loom.memory_embeddings FINAL"
            " WHERE org = {o:String} AND namespace = {n:String} AND user_id = 'u2'",
            params={"o": ORG, "n": ns},
        )
        stub = {
            **failed,
            "version": embedded[("u2", "prefs_theme")][1] + 1,
            "embedding_dim": 0,
            "embed_attempts": 5,
            "embed_failed_at": datetime.now(UTC).replace(tzinfo=None),
            "embed_last_error": "EmbedderInputTooLarge",
            "embedding_model": get_embedder().model_name,
        }
        await M.insert_embedding_rows([M.build_embedding_row(**stub)], ch=ch)
        assert (await _vectors(ch, ns))[("u2", "prefs_theme")][0] == 0

        out = await ops.handle_memory_reindex(MemoryReindexInput(org=ORG, namespace=ns))
        assert out.processed == 1  # u2's memory only; u1's has its vector
        assert (await _vectors(ch, ns))[("u2", "prefs_theme")][0] > 0
    finally:
        await _clean(ch, ns)
