"""A stub's fill stores and embeds the texts `memory.set` would.

A stub carries its memory's whole stored value (`embedding_stub_row`) or an excerpt of
it. A fill that embedded that field as it is and kept it on the row would differ from
the row `memory.set` writes for the same memory: no `(#key)` excerpt, no length clip,
a procedure's JSON in the vector instead of its situation, and no key-axis vector, so
search would rank a copied or restored memory unlike the same memory written directly.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as M
from server.core.hashing import sha256_value
from server.embedding.fake import FakeNGramEmbedder
from server.memory.app import set_commit
from server.memory.domain.embed_text import embedding_texts, key_axis_text
from server.memory.domain.excerpt import EXCERPT_LIMIT
from server.memory.domain.import_keys import import_key
from server.memory.store.rows import IDENTITY_COLUMNS
from server.memory.workers import embedding as w

# Run the worker's own head read and served check, over the heads a test gives.
pytestmark = pytest.mark.copy_head_check

# The text and vector columns of a loom.memory_embeddings row.
TEXT_AND_VECTOR_COLUMNS = (
    "content_excerpt",
    "content_excerpt_lemma",
    "embedding_model",
    "embedding_dim",
    "embedding",
    "memory_key_embedding",
    "memory_key_embedding_dim",
)

PROCEDURE = {
    "situation": "a deploy fails its health check",
    "name": "roll_back_deploy",
    "steps": ["stop the rollout", "restore the last release"],
    "stats": {"runs": 41, "successes": 39},
}
LONG = "the staging cluster drains before a deploy. " * 60


class _Embedder(FakeNGramEmbedder):
    """The deterministic embedder, recording each provider call. `bound` is a provider's
    input limit: a longer text fails its call. `refused` texts fail their call too."""

    def __init__(self, *, bound: int = 0, refused: tuple[str, ...] = ()) -> None:
        super().__init__(dim=32)
        self.calls: list[list[str]] = []
        self._bound = bound
        self._refused = refused

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self._bound and any(len(t) > self._bound for t in texts):
            raise RuntimeError("input is longer than the model takes")
        if any(t in self._refused for t in texts):
            raise RuntimeError("refused input")
        return [self._embed_raw(t) for t in texts]

    async def embed(self, text: str) -> list[float]:
        raise AssertionError("a stored vector came from the query path")


def _memory_row(memory_type: str, value: Any, memory_key: str, **over: Any) -> dict[str, Any]:
    """The loom.memory row `memory.set` stores for this value."""
    new = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": memory_key,
        "memory_type": memory_type,
        "value": json.dumps(value),
        "value_json": json.dumps(value) if isinstance(value, dict) else "{}",
        "content_sha256": sha256_value(value),
        "source_class": "asserted",
        "confidence": 1.0,
        "version": 1_000,
    }
    return M.build_first_version_row(new | over, now=datetime(2026, 1, 1))


def _stub(memory_row: dict[str, Any], model: str) -> dict[str, Any]:
    """The stub a writer queues for `memory_row`, from its embedding-mirror row: the
    whole stored value in `content_excerpt` (`memory_mirror_rows_for_keys`)."""
    carried = (
        *IDENTITY_COLUMNS,
        "memory_type",
        "run_id",
        "entities",
        "tags",
        "files",
        "concepts",
        "status",
        "confidence",
        "source_class",
        "content_sha256",
        "created_at",
        "version",
    )
    mirror = {c: memory_row[c] for c in carried} | {"content_excerpt": memory_row["value"]}
    return M.embedding_stub_row(mirror, embedding_model=model)


def _head(memory_row: dict[str, Any]) -> dict[str, Any]:
    """`memory_row` as the worker's head read returns it (`stub_heads`)."""
    columns = (*IDENTITY_COLUMNS, "sensitivity", "memory_type", "value", "content_sha256")
    return {c: memory_row[c] for c in columns}


async def _row_memory_set_writes(
    memory_row: dict[str, Any], value: Any, embedder: Any
) -> dict[str, Any]:
    """The embedding row of `memory_row` as `memory.set` builds it: its embed phase over
    the request's value, then the search document of the memory row."""
    write = SimpleNamespace(
        input=SimpleNamespace(
            memory_type=memory_row["memory_type"], value=value, memory_key=memory_row["memory_key"]
        ),
        serialized_value=memory_row["value"],
        existing=None,  # a new key: the write replaces no value
    )
    await set_commit._set_embed(write, embedder)  # type: ignore[arg-type]
    return M.search_document_row(
        memory_row,
        embedding_model=embedder.model_name,
        embedding=write.embedding,
        key_embedding=write.key_embedding,
        key_text=write.key_text,
        excerpt=write.excerpt,
    )


class _Pass:
    """One worker pass over `stubs` whose heads are `heads`, with the store faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, embedder: _Embedder) -> None:
        self.embedder = embedder
        self.stubs: list[dict[str, Any]] = []
        self.heads: list[dict[str, Any]] = []
        self.head_reads: list[list[Any]] = []
        self.inserted: list[dict[str, Any]] = []

        async def find_stubs(**_k: Any) -> list[dict[str, Any]]:
            return [dict(s) for s in self.stubs]

        async def stub_heads(keys: list[Any], **_k: Any) -> dict[Any, dict[str, Any]]:
            self.head_reads.append(list(keys))
            found = {M.identity_key(h): h for h in self.heads}
            return {k: found[k] for k in keys if k in found}

        async def insert(rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            self.inserted.extend(rows)
            return rows

        async def nothing(*_a: Any, **_k: Any) -> list[Any]:
            return []

        monkeypatch.setattr(M, "find_embedding_stubs", find_stubs)
        monkeypatch.setattr(M, "stub_heads", stub_heads)
        monkeypatch.setattr(M, "insert_embedding_rows", insert)
        monkeypatch.setattr(M, "find_memories_without_embedding_rows", nothing)
        monkeypatch.setattr(M, "retire_copies_under_unembedded_heads", nothing)
        monkeypatch.setattr(M, "index_late_rows", nothing)
        monkeypatch.setattr(w, "_refresh_entities", nothing)
        monkeypatch.setattr(w, "get_embedder", lambda: embedder)

    def queue(self, memory_row: dict[str, Any], *, head: bool = True) -> dict[str, Any]:
        stub = _stub(memory_row, self.embedder.model_name)
        self.stubs.append(stub)
        if head:
            self.heads.append(_head(memory_row))
        return stub

    async def run(self) -> w.EmbeddingWorkerResult:
        return await w.run_pass(w.EmbeddingWorkerConfig(batch_size=10, max_attempts=5))

    def filled(self, memory_key: str) -> dict[str, Any]:
        (row,) = [
            r for r in self.inserted if r["memory_key"] == memory_key and r["embedding_dim"] > 0
        ]
        return row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("memory_type", "value", "memory_key"),
    [
        ("semantic", "the staging cluster drains before a deploy", "deploy_window"),
        ("semantic", LONG, "deploy_runbook"),
        ("procedural", PROCEDURE, "roll_back_deploy"),
    ],
    ids=["semantic", "long", "procedural"],
)
async def test_a_stub_fill_stores_the_texts_memory_set_stores(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, value: Any, memory_key: str
) -> None:
    """The filled row equals the row `memory.set` writes for the same type, value and
    key, on every text and vector column. A fill that kept the stub's field would store
    the whole value with no `(#key)`, send a long value past the provider's input bound,
    embed a procedure's counters, and leave the key axis empty."""
    embedder = _Embedder(bound=EXCERPT_LIMIT)
    run = _Pass(monkeypatch, embedder)
    memory_row = _memory_row(memory_type, value, memory_key)
    stub = run.queue(memory_row)
    assert stub["content_excerpt"] == memory_row["value"]  # the stub holds the whole value

    result = await run.run()

    assert result.embedded_count == 1 and result.failed_count == 0, result
    filled = run.filled(memory_key)
    written = await _row_memory_set_writes(memory_row, value, _Embedder())
    assert {c: filled[c] for c in TEXT_AND_VECTOR_COLUMNS} == {
        c: written[c] for c in TEXT_AND_VECTOR_COLUMNS
    }
    excerpt, embed_text, key_text = embedding_texts(
        memory_type, value, memory_row["value"], memory_key
    )
    assert filled["content_excerpt"] == excerpt and len(excerpt) <= EXCERPT_LIMIT
    assert embedder.calls == [[embed_text, key_text]]
    assert filled["version"] == stub["version"] + 1


@pytest.mark.asyncio
async def test_a_procedure_fill_embeds_its_situation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vector of a procedure is its situation, name and steps: its counters change
    on every run, and a vector of the stored JSON would drift with them."""
    embedder = _Embedder()
    run = _Pass(monkeypatch, embedder)
    run.queue(_memory_row("procedural", PROCEDURE, "roll_back_deploy"))
    await run.run()
    (sent,) = embedder.calls
    assert sent[0].startswith("a deploy fails its health check\nroll back deploy\n")
    assert "successes" not in sent[0]


@pytest.mark.asyncio
async def test_a_stub_fill_embeds_the_key_axis(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fill writes the key-axis vector of the humanized key, embedded in the batch
    of the content text. A key with no words (an import key) gets the zero vector at
    dim 0, as `memory.set` stores it."""
    embedder = _Embedder()
    run = _Pass(monkeypatch, embedder)
    hashed = import_key("an imported fact")
    run.queue(_memory_row("semantic", "the dog is called Rex", "user_dog_name"))
    run.queue(_memory_row("semantic", "an imported fact", hashed))

    assert (await run.run()).embedded_count == 2

    named, imported = run.filled("user_dog_name"), run.filled(hashed)
    assert key_axis_text("user_dog_name") == "user dog name"
    assert named["memory_key_embedding"] == embedder._embed_raw("user dog name")
    assert named["memory_key_embedding_dim"] == embedder.dim
    assert imported["memory_key_embedding"] == [0.0] * embedder.dim
    assert imported["memory_key_embedding_dim"] == 0
    assert imported["content_excerpt"] == json.dumps("an imported fact")
    # One provider call: both content texts, then the one key-axis text.
    assert len(embedder.calls) == 1 and embedder.calls[0][2:] == ["user dog name"]


@pytest.mark.asyncio
async def test_a_fill_batch_is_one_head_read_and_one_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads of a batch come from the pass's one keyed read and the key-axis texts
    ride the content texts' provider call, each distinct text once. A read or a call
    per row would multiply the statements and requests of a full batch by its size."""
    embedder = _Embedder()
    run = _Pass(monkeypatch, embedder)
    rows = [
        _memory_row("semantic", "deploys go out on tuesdays", "deploy_day", agent="a"),
        _memory_row("semantic", "deploys go out on fridays", "deploy_day", agent="b"),
        _memory_row("semantic", "the pager is loud", "pager_volume", agent="a"),
    ]
    for row in rows:
        run.queue(row)

    assert (await run.run()).embedded_count == 3

    assert len(run.head_reads) == 1 and len(run.head_reads[0]) == 3
    embed_texts = [embedding_texts("semantic", None, r["value"], r["memory_key"])[1] for r in rows]
    assert embedder.calls == [[*embed_texts, "deploy day", "pager volume"]]


@pytest.mark.asyncio
async def test_a_refused_key_axis_text_fails_its_row_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fill needs both vectors. A key-axis text the provider refuses fails the rows of
    that key with its error and spends their attempt; the retry stub keeps the whole
    value, and the other rows of the batch are filled."""
    embedder = _Embedder(refused=("pager volume",))
    run = _Pass(monkeypatch, embedder)
    run.queue(_memory_row("semantic", "deploys go out on tuesdays", "deploy_day"))
    refused = _memory_row("semantic", "the pager is loud", "pager_volume")
    run.queue(refused)

    result = await run.run()

    assert [r["memory_key"] for r in result.embedded] == ["deploy_day"]
    assert [(r["memory_key"], r["attempts"]) for r in result.failed] == [("pager_volume", 1)]
    (retry,) = [r for r in run.inserted if r["embedding_dim"] == 0]
    assert retry["memory_key"] == "pager_volume" and "refused input" in retry["embed_last_error"]
    assert retry["content_excerpt"] == refused["value"]
    assert retry["memory_key_embedding_dim"] == 0


def _no_head(stub: dict[str, Any], head: dict[str, Any]) -> None:
    return None


def _other_content(stub: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    return head | {"value": json.dumps("rewritten"), "content_sha256": sha256_value("rewritten")}


def _profile(stub: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    return head | {"memory_type": "profile"}


def _no_hash(stub: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    stub["content_sha256"] = ""
    return head | {"content_sha256": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head_as_read",
    [_no_head, _other_content, _profile, _no_hash],
    ids=["no head on a lagging read", "a head of other content", "a profile head", "no hash"],
)
async def test_a_stub_whose_head_is_not_its_source_is_filled_from_its_own_text(
    monkeypatch: pytest.MonkeyPatch, head_as_read: Any
) -> None:
    """The head's value stands in for the stub's text only when it is the content the
    stub was queued for and a type `memory.set` embeds. Otherwise the stub's own text is
    embedded and stored: a head of other content would put its text under the stub's
    content hash, two rows stored without a hash prove no shared content, and a profile
    section's stub carries the profile leg's text."""
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: False)
    embedder = _Embedder()
    run = _Pass(monkeypatch, embedder)
    memory_row = _memory_row("semantic", "the pager is loud", "pager_volume")
    stub = run.queue(memory_row, head=False)
    head = head_as_read(stub, _head(memory_row))
    if head is not None:
        run.heads.append(head)

    assert (await run.run()).embedded_count == 1

    filled = run.filled("pager_volume")
    assert embedder.calls == [[stub["content_excerpt"]]]
    assert filled["content_excerpt"] == stub["content_excerpt"]
    assert filled["memory_key_embedding_dim"] == 0


def test_a_shared_stub_keeps_its_own_text() -> None:
    """A shared stub's text is the excerpt of its promoted source, proven before the
    embed; a private head under the same identity is another memory."""
    memory_row = _memory_row("semantic", "the pager is loud", "pager_volume")
    stub = _stub(memory_row, "fake-ngram-32")
    assert w._fill_of(stub, _head(memory_row)) is not None
    assert w._fill_of(stub | {"scope": "shared"}, _head(memory_row)) is None


def test_the_head_read_asks_once_per_batch_for_the_columns_the_fill_reads() -> None:
    """`stub_heads` reads the sensitivity, type, value and content hash of every key, at
    most `_HEAD_READ_BATCH` keys a keyed FINAL statement, and answers by identity key."""
    from server.memory.store import embeddings

    key = ("o", "n", "a", "-", "-", "k")
    statements: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            statements.append((" ".join(sql.split()), params))
            head = dict(zip(IDENTITY_COLUMNS, key, strict=True))
            return [head | {"sensitivity": "", "memory_type": "semantic", "value": '"v"'}]

    keys = [key] + [("o", "n", "a", "-", "-", f"k{i}") for i in range(embeddings._HEAD_READ_BATCH)]
    heads = asyncio.run(embeddings.stub_heads(keys, ch=_CH(), sequential=False))  # type: ignore[arg-type]

    assert [len(p["keys"]) for _, p in statements] == [embeddings._HEAD_READ_BATCH, 1]
    assert statements[0][0].startswith(
        "SELECT org, namespace, agent, user_id, session_id, memory_key, "
        "sensitivity, memory_type, value, content_sha256 FROM loom.memory FINAL PREWHERE"
    )
    assert heads[key]["value"] == '"v"'
    assert asyncio.run(embeddings.stub_heads([], ch=_CH())) == {}  # type: ignore[arg-type]
    assert len(statements) == 2


def test_the_head_reads_of_long_keys_bind_a_form_field_at_a_time() -> None:
    """500 long keys exceed one form field (ClickHouse refuses it: "Field value too
    long"): the worker's head read and the post-copy check send them in statements whose
    key list fits one field, and answer for every key."""
    from server.core.ch_params import FIELD_BYTES, format_bind_value
    from server.memory.store import embeddings

    sent: list[list[Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params["keys"])
            return [
                dict(zip(IDENTITY_COLUMNS, k, strict=True)) | {"sensitivity": "low"}
                for k in params["keys"]
            ]

    keys = [("o", "n", "a", "-", "-", "project/" + "x" * 400 + f"/{i}") for i in range(500)]
    for read in (embeddings.stub_heads, embeddings.head_sensitivities):
        sent.clear()
        assert sorted(asyncio.run(read(keys, ch=_CH()))) == sorted(keys)  # type: ignore[operator]
        assert len(sent) > 1 and [k for part in sent for k in part] == keys
        assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in sent)
