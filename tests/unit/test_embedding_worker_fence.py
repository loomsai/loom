"""The embedding worker's replacement row must never outrank a write that
happened after the stub was read.

memory_embeddings is ReplacingMergeTree(version). With a fresh write-time
version, a memory.set that rewrote the memory between the stub SELECT and the
worker's INSERT would lose under FINAL: the memory would stay searchable by
stale text, and the new text would never be embedded (its stub out-versioned).
The fence writes stub_version + 1: newer than the stub, older than any
later write.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.workers import embedding as w
from server.memory.workers.embedding import EmbeddingWorkerConfig, _carry_signals, _fenced_version


def test_fenced_version_is_stub_plus_one_or_default() -> None:
    assert _fenced_version({"version": 1_700_000_000_000_000_000}) == 1_700_000_000_000_000_001
    assert _fenced_version({"version": "42"}) == 43
    assert _fenced_version({}) is None  # legacy stub without a version → default
    assert _fenced_version({"version": 0}) is None
    assert _fenced_version({"version": "junk"}) is None


def _stub(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "scope": "private",
        "content_excerpt": "v1 text",
        "embedding_model": "fake-test",
        "created_at": None,
        "embed_attempts": 0,
        "version": 1_000,
        "entities": [],
        "tags": [],
    }
    row.update(over)
    return row


def test_carry_signals_carries_the_fenced_version() -> None:
    assert _carry_signals(_stub())["version"] == 1_001
    assert _carry_signals(_stub(version=None))["version"] is None


class _Embedder:
    model_name = "fake-test"
    dim = 3

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def embed_many(self, texts):
        if self.fail:
            raise RuntimeError("provider down")
        return [[1.0, 2.0, 3.0] for _ in texts]

    async def embed(self, text):
        if self.fail:
            raise RuntimeError("provider down")
        return [1.0, 2.0, 3.0]


@pytest.fixture
def worker_env(monkeypatch):
    from server.memory import store as memory_repo

    inserted: list[list[dict[str, Any]]] = []
    stubs: list[dict[str, Any]] = [_stub()]

    async def find_stubs(**kw):
        return [dict(s) for s in stubs]

    async def insert_rows(rows, *a, **kw):
        inserted.append(list(rows))
        return rows

    async def none_missing(**kw):
        return []

    async def no_refresh(rows):
        return None

    monkeypatch.setattr(memory_repo, "find_embedding_stubs", find_stubs)
    monkeypatch.setattr(memory_repo, "insert_embedding_rows", insert_rows)
    monkeypatch.setattr(memory_repo, "find_memories_without_embedding_rows", none_missing)
    monkeypatch.setattr(w, "_refresh_entities", no_refresh)
    env = {"inserted": inserted, "stubs": stubs, "embedder": _Embedder()}
    monkeypatch.setattr(w, "get_embedder", lambda: env["embedder"])
    return env


@pytest.mark.asyncio
async def test_replacement_row_is_versioned_just_above_the_stub(worker_env) -> None:
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert result.embedded_count == 1
    replacements = [r for batch in worker_env["inserted"] for r in batch if r["embedding_dim"] == 3]
    assert len(replacements) == 1
    row = replacements[0]
    assert row["version"] == 1_001  # stub + 1, not now()
    assert row["content_excerpt"] == "v1 text" and row["memory_key"] == "k"


@pytest.mark.asyncio
async def test_retry_stub_is_versioned_just_above_the_stub_too(worker_env) -> None:
    worker_env["embedder"].fail = True
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10, max_attempts=5))
    assert result.failed_count == 1
    retries = [r for batch in worker_env["inserted"] for r in batch if r["embedding_dim"] == 0]
    assert len(retries) == 1 and retries[0]["version"] == 1_001
    assert retries[0]["embed_attempts"] == 1


@pytest.mark.asyncio
async def test_legacy_stub_without_version_still_gets_a_version(worker_env) -> None:
    worker_env["stubs"][0]["version"] = None
    await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    row = [r for batch in worker_env["inserted"] for r in batch][0]
    assert isinstance(row["version"], int) and row["version"] > 1_000_000


@pytest.mark.asyncio
async def test_a_stub_from_before_a_model_change_is_embedded_and_retired(worker_env) -> None:
    """embedding_model is in the sort key, so the new model's row does not
    replace an old model's stub; without a tombstone the stub would be
    re-picked (and re-embedded) on every pass, forever."""
    worker_env["stubs"][0]["embedding_model"] = "text-embedding-3-small"
    await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    rows = [r for batch in worker_env["inserted"] for r in batch]
    new = [r for r in rows if r["embedding_model"] == "fake-test"]
    old = [r for r in rows if r["embedding_model"] == "text-embedding-3-small"]
    assert len(new) == 1 and new[0]["embedding_dim"] == 3 and new[0]["tombstoned_at"] is None
    assert len(old) == 1 and old[0]["embedding_dim"] == 0 and old[0]["tombstoned_at"] is not None
    assert old[0]["version"] == 1_001  # replaces exactly the stub it retires


@pytest.mark.asyncio
async def test_a_stub_of_the_served_model_gets_no_tombstone(worker_env) -> None:
    await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    rows = [r for batch in worker_env["inserted"] for r in batch]
    assert all(r["tombstoned_at"] is None for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("org", ["", "-", "*"])
async def test_a_stub_naming_no_customer_is_given_up_on_without_a_model_call(
    worker_env, monkeypatch, org: str
) -> None:
    from server.llm import customer
    from server.observability import genai
    from server.settings import settings

    monkeypatch.setattr(settings, "inference_customer_header", "X-Customer")
    genai._identity.set(None)
    worker_env["stubs"][0]["org"] = org
    worker_env["stubs"].append(_stub(memory_key="k2"))  # an org's row in the same batch
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10, max_attempts=5))
    assert result.poisoned_count == 1 and result.failed_count == 0
    assert result.embedded_count == 1
    rows = [r for batch in worker_env["inserted"] for r in batch]
    (retry,) = [r for r in rows if r["embedding_dim"] == 0]
    assert retry["memory_key"] == "k" and retry["embed_last_error"] == customer.NO_CUSTOMER
    assert retry["embed_attempts"] == 1 and retry["embed_failed_at"] is not None
    assert [r["memory_key"] for r in rows if r["embedding_dim"] == 3] == ["k2"]


@pytest.mark.parametrize("held", ["RefusalLocked", "ErasureUnfinished"])
@pytest.mark.asyncio
async def test_an_erasure_holding_one_org_holds_back_only_its_vectors(
    worker_env, monkeypatch, held: str
) -> None:
    """A pass sends every org's vectors together. When an erasure holds one org, by its
    refusal lock or its unfinished ledger row, the others' vectors are sent again a
    namespace at a time and land, and the held org's stub waits for the next pass."""
    from server.memory import store as memory_repo
    from server.memory.store import refusals

    worker_env["stubs"].append(_stub(org="held", memory_key="k2"))
    sent: list[set[str]] = []

    async def insert_rows(rows, *a, **kw):
        sent.append({r["org"] for r in rows})
        if any(r["org"] == "held" for r in rows):
            raise getattr(refusals, held)("an erasure holds the organization")
        return rows

    monkeypatch.setattr(memory_repo, "insert_embedding_rows", insert_rows)
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert result.embedded == [{"namespace": "n", "memory_key": "k"}]
    assert [orgs for orgs in sent if orgs] == [{"o", "held"}, {"o"}, {"held"}]


@pytest.mark.asyncio
async def test_a_session_erasure_holds_back_only_its_sessions_vectors(
    worker_env, monkeypatch
) -> None:
    """A session erasure's ledger row refuses the namespace's send whenever one of its
    rows is of the erased session: the namespace is sent again a session at a time, so
    the other sessions' vectors land and only the erased session's stub waits."""
    from server.memory import store as memory_repo
    from server.memory.store import refusals

    worker_env["stubs"][:] = [
        _stub(session_id="s1", memory_key="k1"),
        _stub(session_id="s2", memory_key="k2"),
        _stub(session_id="s3", memory_key="k3"),
    ]
    sent: list[list[str]] = []

    async def insert_rows(rows, *a, **kw):
        sent.append([r["memory_key"] for r in rows])
        if any(r["session_id"] == "s1" for r in rows):
            raise refusals.ErasureUnfinished("an erasure may reach session s1")
        return rows

    monkeypatch.setattr(memory_repo, "insert_embedding_rows", insert_rows)
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert result.embedded == [
        {"namespace": "n", "memory_key": "k2"},
        {"namespace": "n", "memory_key": "k3"},
    ]
    together = ["k1", "k2", "k3"]
    assert [keys for keys in sent if keys] == [together, together, ["k1"], ["k2"], ["k3"]]


@pytest.mark.asyncio
async def test_an_erasure_of_the_whole_namespace_sends_no_session_alone(
    worker_env, monkeypatch
) -> None:
    """A ledger row that reaches every row of the namespace (a namespace or user erasure, or
    a full page of them) refuses each session's send too: the namespace's stubs wait for the
    next pass, and no session is sent alone."""
    from server.memory import store as memory_repo
    from server.memory.store import refusals

    worker_env["stubs"][:] = [
        _stub(session_id="s1", memory_key="k1"),
        _stub(session_id="s2", memory_key="k2"),
    ]
    sent: list[list[str]] = []

    async def insert_rows(rows, *a, **kw):
        sent.append([r["memory_key"] for r in rows])
        raise refusals.ErasureUnfinished("an erasure holds the namespace", whole_namespace=True)

    monkeypatch.setattr(memory_repo, "insert_embedding_rows", insert_rows)
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert result.embedded == []
    assert [keys for keys in sent if keys] == [["k1", "k2"], ["k1", "k2"]]


@pytest.mark.asyncio
async def test_an_erasure_of_the_whole_namespace_opened_mid_pass_stops_the_session_sends(
    worker_env, monkeypatch
) -> None:
    """Only a session erasure refuses the namespace's send, then a namespace or user erasure
    opens and refuses the first session sent alone: the namespace's other sessions are not
    sent, since none of their sends can land."""
    from server.memory import store as memory_repo
    from server.memory.store import refusals

    worker_env["stubs"][:] = [
        _stub(session_id="s1", memory_key="k1"),
        _stub(session_id="s2", memory_key="k2"),
        _stub(session_id="s3", memory_key="k3"),
    ]
    sent: list[list[str]] = []

    async def insert_rows(rows, *a, **kw):
        sent.append([r["memory_key"] for r in rows])
        whole = len(rows) == 1
        raise refusals.ErasureUnfinished("an erasure holds rows", whole_namespace=whole)

    monkeypatch.setattr(memory_repo, "insert_embedding_rows", insert_rows)
    result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert result.embedded == []
    together = ["k1", "k2", "k3"]
    assert [keys for keys in sent if keys] == [together, together, ["k1"]]
