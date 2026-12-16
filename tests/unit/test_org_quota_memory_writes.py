"""memory.set against an org's memories limit. Under the Postgres authority the commit
checks (test_org_usage_counts.py), and memory.set refuses early, before anything is
embedded, only an org this process saw at its limit: a revision adds no head, and a move
without a redirect retires as many heads as it adds, so an org over its limit may still make
it (the merges are tested in test_memory_consolidate_handler.py and
test_consolidate_apply_handler.py). A ClickHouse-only deployment holds no org to a limit.
The stores here are the ClickHouse fakes; the Postgres tests run only the early check as
under that authority."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.core import org_quota, pg
from server.core.errors import QuotaExceededError
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_move import MemoryMoveInput
from server.memory.app import set_commit
from server.memory.app import write as write_mod
from server.memory.app.move import handle_memory_move
from server.settings import settings
from tests.unit.memory_store import FixedEmbedder, MemoryStore, wire_memory_store

IDENTITY = {"org": "o", "namespace": "n", "agent": "a"}


class _CountingEmbedder(FixedEmbedder):
    calls = 0

    async def embed(self, text: str) -> list[float]:
        type(self).calls += 1
        return await super().embed(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        type(self).calls += 1
        return await super().embed_many(texts)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "org_default_max_memories", 2)
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    _CountingEmbedder.calls = 0
    for mod in (write_mod, set_commit):
        monkeypatch.setattr(mod, "get_embedder", lambda: _CountingEmbedder())
    yield store
    org_quota.reset()


async def _set(key: str, value: str) -> None:
    await write_mod.handle_memory_set(
        MemorySetInput(**IDENTITY, memory_key=key, value=value, classify=False)
    )


def counted(monkeypatch: pytest.MonkeyPatch, n: int) -> list[str]:
    """The early check as under the Postgres authority, every org counted at `n` live
    memories; the orgs whose count was read."""
    reads: list[str] = []

    async def read(org: str, unit: str) -> int | None:
        reads.append(org)
        return n

    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "counted_usage", read)
    return reads


@pytest.mark.asyncio
async def test_under_postgres_a_hinted_org_is_refused_before_it_is_embedded(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = counted(monkeypatch, 2)
    await _set("q/fact/a", "one")  # no hint: nothing read, the commit checks
    assert reads == [] and _CountingEmbedder.calls > 0
    org_quota.hold("o", org_quota.MEMORIES)  # a commit of this process was refused
    rows, embeds = len(store.versions), _CountingEmbedder.calls
    with pytest.raises(QuotaExceededError) as e:
        await _set("q/fact/c", "three")
    assert e.value.status_code == 409 and e.value.extra["usage"] == 2 and reads == ["o"]
    assert (len(store.versions), _CountingEmbedder.calls) == (rows, embeds)
    await _set("q/fact/a", "one, revised")  # a revision reads nothing
    assert reads == ["o"]
    head = store.head(memory_key="q/fact/a", agent="a")
    assert head is not None and "revised" in head["value"]


@pytest.mark.asyncio
async def test_under_postgres_an_org_over_its_limit_may_move_a_key_only_without_a_redirect(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the move's write is not marked as retiring its source.
    for key in ("q/fact/a", "q/fact/b", "q/fact/c"):
        await _set(key, key)
    counted(monkeypatch, 3)  # past the limit of 2
    org_quota.hold("o", org_quota.MEMORIES)

    def move(keep_redirect: bool) -> MemoryMoveInput:
        return MemoryMoveInput(
            **IDENTITY, from_key="q/fact/a", to_key="q/fact/d", keep_redirect=keep_redirect
        )

    # A redirect keeps the source live: one more head.
    with pytest.raises(QuotaExceededError):
        await handle_memory_move(move(True))
    assert store.head(memory_key="q/fact/d", agent="a") is None
    out = await handle_memory_move(move(False))
    assert out.redirected is False
    source = store.head(memory_key="q/fact/a", agent="a")
    assert source is not None and source["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_clickhouse_only_admits_new_keys_past_any_limit_and_reads_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse-only deployment holds no memories limit: with the default and the
    org's own limit set, every new key is written and no limit or count is read."""
    org_quota.set_limit("o", org_quota.MEMORIES, 1)

    def unread(*args: object) -> None:
        raise AssertionError("a limit or a count was read")

    monkeypatch.setattr(org_quota, "limit", unread)
    monkeypatch.setattr(org_quota, "counted_usage", unread)
    keys = ("q/fact/a", "q/fact/b", "q/fact/c")
    for key in keys:
        await _set(key, key)
    assert all(store.head(memory_key=k, agent="a") is not None for k in keys)
