"""A knowledge write embeds only the inputs whose vector its namespace's live chunks do not
hold under the embedder's model (`server.knowledge.app.vector_reuse`): the write's own
addresses are read first, in a mirror with the copies its other sources keep of the same
items, the namespace only for a few inputs still missing, and a lookup that fails embeds
what it did not find."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.embedding.alias import AliasEmbedder
from server.knowledge.app import vector_reuse
from server.knowledge.app.vector_reuse import PROBE_MAX, embed_reusing
from server.knowledge.domain.chunking import Chunk, embed_input_digest, embedding_text
from server.knowledge.store import chunks as chunks_repo
from server.observability import metrics
from tests.unit.ch_fake import RecordingCH
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector

ORG, NS, URI = "acme", "handbook", "doc://handbook/returns.md"
# A mirror of the namespace `OWNER`, and an item's address in it.
MIRROR, OWNER, ITEM = "acl-" + "0f" * 12, "team", "doc://drive/returns"


class _Lookups:
    """`vectors_by_input` over `stored` ({digest: vector}), recording each call's model,
    width, digests and addresses; `fail` raises `error` from the call of that index on.
    With `held_at`, a read of listed addresses answers only when it lists that one."""

    def __init__(
        self,
        stored: dict[str, list[float]],
        fail: int | None = None,
        error: Exception | None = None,
        held_at: str | None = None,
    ) -> None:
        self.stored = stored
        self.fail = fail
        self.error = error or ConnectionError("the store did not answer")
        self.held_at = held_at
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        org: str,
        namespace: str,
        model: str,
        dim: int,
        shas: list[str],
        *,
        source_uris: list[str] | None = None,
        **_: Any,
    ) -> dict[str, list[float]]:
        self.calls.append(
            {"scope": (org, namespace), "model": (model, dim), "shas": shas, "at": source_uris}
        )
        if self.fail is not None and len(self.calls) > self.fail:
            raise self.error
        if self.held_at is not None and source_uris is not None and self.held_at not in source_uris:
            return {}
        return {s: self.stored[s] for s in shas if s in self.stored}


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []

    def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
        self.added.append((amount, dict(attributes or {})))


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Counter]:
    """The two reuse counters, as recorded."""
    seen = {"reuse": _Counter(), "saved": _Counter()}
    monkeypatch.setattr(metrics, "_embed_reuse", seen["reuse"])
    monkeypatch.setattr(metrics, "_embed_calls_saved", seen["saved"])
    return seen


def _texts(n: int, tag: str = "") -> list[str]:
    return [f"Section {i}{tag}\n\nRefunds are issued within {i} days." for i in range(n)]


def _stored_of(texts: list[str], dim: int = 8) -> dict[str, list[float]]:
    return {embed_input_digest(t): unit_vector(t, dim) for t in texts}


def _reusing(
    monkeypatch: pytest.MonkeyPatch, lookups: _Lookups, texts: list[str], **kw: Any
) -> tuple[TokenEmbedder, vector_reuse.Embedded]:
    embedder = kw.pop("embedder", None) or TokenEmbedder()
    namespace = kw.pop("namespace", NS)
    monkeypatch.setattr(chunks_repo, "vectors_by_input", lookups)
    kw.setdefault("source_uris", [URI])
    kw.setdefault("copies_of", [])
    kw.setdefault("path", "upsert")
    got = asyncio.run(embed_reusing(ORG, namespace, embedder, texts, **kw))
    return embedder, got


def test_inputs_all_stored_send_no_embedding_call(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(5)
    embedder, got = _reusing(monkeypatch, _Lookups(_stored_of(texts)), texts)
    assert embedder.calls == []
    assert (got.reused, got.embedded) == (5, 0)
    assert got.vectors == [unit_vector(t, 8) for t in texts]
    labels = {"path": "upsert", "model": metrics.UNLISTED_MODEL}
    assert counted["reuse"].added == [(5, {**labels, "outcome": "hit"})]
    assert counted["saved"].added == [(1, labels)]


def test_only_the_missing_inputs_are_embedded_and_the_vectors_keep_input_order(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(6)
    stored = _stored_of(texts[::2], dim=8)
    stored = {d: [x * 2 for x in v] for d, v in stored.items()}  # told apart from fresh ones
    embedder, got = _reusing(monkeypatch, _Lookups(stored), texts)
    assert embedder.calls == [texts[1::2]]
    assert (got.reused, got.embedded) == (3, 3)
    for i, (text, vector) in enumerate(zip(texts, got.vectors, strict=True)):
        fresh = unit_vector(text, 8)
        assert vector == ([x * 2 for x in fresh] if i % 2 == 0 else fresh)
    assert sorted(n for n, _ in counted["reuse"].added) == [3, 3]
    assert counted["saved"].added == []


def test_identical_inputs_of_one_call_are_embedded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Shipping\n\nOrders leave the warehouse within two days."
    embedder, got = _reusing(monkeypatch, _Lookups({}), [text, "other", text])
    assert embedder.calls == [[text, "other"]]
    assert got.vectors[0] == got.vectors[2] == unit_vector(text, 8)
    assert (got.reused, got.embedded) == (0, 2)


def test_a_tally_sums_the_reused_and_embedded_inputs_of_the_calls_inside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call inside `tally()` is not counted, when one outside it is, or when
    a tally reads another's counts."""
    texts = _texts(4)
    monkeypatch.setattr(chunks_repo, "vectors_by_input", _Lookups(_stored_of(texts[:3])))
    embedder = TokenEmbedder()

    async def rechunk(some: list[str]) -> None:
        await embed_reusing(
            ORG, NS, embedder, some, source_uris=[URI], copies_of=[URI], path="rechunk"
        )

    async def calls() -> tuple[vector_reuse.Tally, vector_reuse.Tally]:
        await rechunk(texts)
        with vector_reuse.tally() as first:
            await rechunk(texts)
            await rechunk(texts[:2])
        with vector_reuse.tally() as second:
            await rechunk([texts[3]])
        return first, second

    first, second = asyncio.run(calls())
    assert (first.reused, first.embedded) == (5, 1)
    assert (second.reused, second.embedded) == (0, 1)


def test_the_writes_addresses_are_read_first_and_what_they_answer_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = _texts(40)
    lookups = _Lookups(_stored_of(texts[:30]))
    embedder, got = _reusing(
        monkeypatch, lookups, texts, source_uris=[URI, "doc://handbook/a.md", URI]
    )
    first, probe = lookups.calls
    assert first["at"] == sorted({URI, "doc://handbook/a.md"})
    assert first["shas"] == sorted({embed_input_digest(t) for t in texts})
    # The ten the addresses did not answer, namespace-wide.
    assert probe["at"] is None
    assert probe["shas"] == sorted(embed_input_digest(t) for t in texts[30:])
    assert embedder.calls == [texts[30:]] and got.reused == 30


@pytest.mark.parametrize(("missing", "probed"), [(PROBE_MAX, True), (PROBE_MAX + 1, False)])
def test_a_few_missing_inputs_are_probed_namespace_wide_and_more_are_embedded(
    monkeypatch: pytest.MonkeyPatch, missing: int, probed: bool
) -> None:
    texts = _texts(20 + missing)
    lookups = _Lookups(_stored_of(texts[:20]))
    embedder, got = _reusing(monkeypatch, lookups, texts)
    probes = [c for c in lookups.calls if c["at"] is None]
    if probed:
        assert [p["shas"] for p in probes] == [sorted(embed_input_digest(t) for t in texts[20:])]
    else:
        assert probes == []
    assert embedder.calls == [texts[20:]] and got.reused == 20


def test_a_text_moved_from_another_address_is_found_by_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A new address holds no chunk: the write lists none, and the probe finds the text.
    texts = _texts(3)
    lookups = _Lookups(_stored_of(texts))
    embedder, got = _reusing(monkeypatch, lookups, texts, source_uris=[])
    assert [c["at"] for c in lookups.calls] == [None]
    assert embedder.calls == [] and got.reused == 3


def test_a_new_batch_of_many_inputs_makes_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = _texts(PROBE_MAX + 1)
    lookups = _Lookups({})
    embedder, got = _reusing(monkeypatch, lookups, texts, source_uris=[])
    assert lookups.calls == []
    assert embedder.calls == [texts] and got.embedded == len(texts)


@pytest.mark.parametrize("fails_at", [0, 1])
def test_a_failed_lookup_embeds_what_it_did_not_find(
    monkeypatch: pytest.MonkeyPatch,
    counted: dict[str, _Counter],
    caplog: pytest.LogCaptureFixture,
    fails_at: int,
) -> None:
    # The by-address read fails (0), or the probe after it (1), which keeps its hits.
    texts = _texts(8)
    lookups = _Lookups(_stored_of(texts[:5]), fail=fails_at)
    with caplog.at_level(logging.WARNING, logger=vector_reuse.__name__):
        embedder, got = _reusing(monkeypatch, lookups, texts)
    kept = texts[:5] if fails_at else []
    assert embedder.calls == [[t for t in texts if t not in kept]]
    assert got.reused == len(kept)
    assert got.vectors == [unit_vector(t, 8) for t in texts]
    outcomes = {a["outcome"]: n for n, a in counted["reuse"].added}
    assert outcomes == ({"hit": 5, "lookup_failed": 3} if fails_at else {"lookup_failed": 8})
    (record,) = caplog.records
    assert record.getMessage() == (
        "vector reuse lookup failed on upsert (ConnectionError); embedding the rest"
    )


def test_a_failed_lookup_logs_the_clickhouse_code_and_no_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    timeout = DatabaseError("Code: 159. DB::Exception: Timeout exceeded: doc://secret.md")
    with caplog.at_level(logging.WARNING, logger=vector_reuse.__name__):
        _reusing(monkeypatch, _Lookups({}, fail=0, error=timeout), _texts(2))
    (record,) = caplog.records
    assert record.getMessage() == (
        "vector reuse lookup failed on upsert (DatabaseError code 159); embedding the rest"
    )


def test_a_writer_that_must_embed_again_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(3)
    lookups = _Lookups(_stored_of(texts))
    embedder, got = _reusing(monkeypatch, lookups, texts, reuse=False)
    assert lookups.calls == []
    assert embedder.calls == [texts] and got.reused == 0
    assert counted["reuse"].added == [] and counted["saved"].added == []


def test_the_lookup_is_keyed_by_the_embedders_own_model_and_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A label over the served model stores its rows under the label, never the served name.
    base = TokenEmbedder(dim=4)
    base.model_name = "text-embedding-3-large"
    alias = AliasEmbedder(base=base, spec="ctx:text-embedding-3-large")  # type: ignore[arg-type]
    lookups = _Lookups({})
    _reusing(monkeypatch, lookups, _texts(2), embedder=alias)
    assert {c["model"] for c in lookups.calls} == {("ctx:text-embedding-3-large", 4)}
    assert {c["scope"] for c in lookups.calls} == {(ORG, NS)}


def test_an_empty_call_reads_and_embeds_nothing(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    lookups = _Lookups({})
    embedder, got = _reusing(monkeypatch, lookups, [])
    assert (lookups.calls, embedder.calls, got) == ([], [], vector_reuse.Embedded([], 0, 0))
    assert counted["reuse"].added == []


def test_a_batch_over_many_addresses_is_read_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2,500 digests over 500 addresses: no list is bound as a parameter, so none is cut.
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(chunks_repo, "_default_client", lambda: ch)
    uris = [f"doc://handbook/{i:03d}.md" for i in range(500)]
    texts = _texts(2500)
    embedder = TokenEmbedder()
    asyncio.run(
        embed_reusing(ORG, NS, embedder, texts, source_uris=uris, copies_of=uris, path="bulk_add")
    )
    (statement,) = ch.calls
    assert statement.external_data is not None
    assert embedder.calls == [texts]


def test_the_digest_is_the_one_a_stored_chunk_row_carries() -> None:
    # Rows an older build wrote are reused by this one, and the other way round: a change of
    # the digest fails here.
    context, text = "Handbook › Returns", "Refunds are issued within 14 days."
    row = chunks_repo.build_chunk_rows(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        title="Handbook",
        chunks=[Chunk(0, text, context=context)],
        contexts=[context],
        embeddings=[[0.0] * 8],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="markdown",
        embedding_model="token-test-embedder",
        embedding_dim=8,
        now=datetime(2026, 1, 1),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "imported"},
    )
    assert row[0]["embed_input_sha256"] == embed_input_digest(embedding_text(context, text))
    assert embed_input_digest("Refunds are issued within 14 days.") == (
        "ff07d2ea9d568b03e9728035735fad8055ac401f27b10dd57a02217c46028ca4"
    )


class _Registry:
    """The registry as `vector_reuse._registrations` reads it: `MIRROR` held by `OWNER`
    (none with `owned` false), whose active mirrored sources are `sources`. Records each
    read; `fail` raises from the sources read."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sources: Sequence[str] = ("s1", "s2"),
        *,
        owned: bool = True,
        fail: Exception | None = None,
    ) -> None:
        self.owner_reads: list[list[tuple[str, str]]] = []
        self.source_reads: list[tuple[str, list[str], bool]] = []

        async def owners_of(keys: Sequence[tuple[str, str]], **_: Any) -> dict:
            self.owner_reads.append(list(keys))
            return {(ORG, MIRROR): OWNER} if owned else {}

        async def active_sources(
            org: str, namespaces: list[str], *, workers: bool = False, **_: Any
        ) -> list[dict[str, Any]]:
            self.source_reads.append((org, namespaces, workers))
            if fail is not None:
                raise fail
            return [{"namespace": OWNER, "name": f"drive-{s}", "source_id": s} for s in sources]

        monkeypatch.setattr(vector_reuse.mirrors_repo, "owners_of", owners_of)
        monkeypatch.setattr(vector_reuse.access_repo, "active_sources", active_sources)


def _copy(source_id: str, address: str = ITEM) -> str:
    return f"{address}#{source_id}"


@pytest.mark.parametrize(
    ("own", "listed"),
    [([], [_copy("s1")]), ([_copy("s2")], [_copy("s1"), _copy("s2")])],
    ids=["new copy", "live copy"],
)
def test_a_copy_in_a_mirror_reads_the_other_sources_copies_whatever_is_missing(
    monkeypatch: pytest.MonkeyPatch, own: list[str], listed: list[str]
) -> None:
    """Fails when a second source's copy of an item embeds a window the first source's copy
    holds, when more missing inputs than the probe takes skip the copies, or when the
    copies are read in more than the one by-address statement."""
    texts = _texts(40)
    assert len(texts) > PROBE_MAX
    registry = _Registry(monkeypatch)
    lookups = _Lookups(_stored_of(texts), held_at=_copy("s1"))
    embedder, got = _reusing(
        monkeypatch, lookups, texts, namespace=MIRROR, source_uris=own, copies_of=[_copy("s2")]
    )
    assert registry.owner_reads == [[(ORG, MIRROR)]]
    assert registry.source_reads == [(ORG, [OWNER], True)]
    [call] = lookups.calls
    assert (call["scope"], call["at"]) == ((ORG, MIRROR), listed)
    assert embedder.calls == [] and (got.reused, got.embedded) == (40, 0)


def test_the_probe_takes_what_the_copies_left(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = _texts(40)
    _Registry(monkeypatch)
    lookups = _Lookups(_stored_of(texts[:30]), held_at=_copy("s1"))
    embedder, got = _reusing(
        monkeypatch, lookups, texts, namespace=MIRROR, source_uris=[], copies_of=[_copy("s2")]
    )
    copies, probe = lookups.calls
    assert copies["at"] == [_copy("s1")]
    assert probe["at"] is None
    assert probe["shas"] == sorted(embed_input_digest(t) for t in texts[30:])
    assert embedder.calls == [texts[30:]] and got.reused == 30


def test_a_bulk_write_reads_the_copies_of_its_new_entries_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One entry holds a live document of the writer; the other's address is new to it.
    other = "doc://drive/shipping"
    _Registry(monkeypatch)
    lookups = _Lookups({})
    _reusing(
        monkeypatch,
        lookups,
        _texts(40),
        namespace=MIRROR,
        source_uris=[_copy("s2")],
        copies_of=[_copy("s2"), _copy("s2", other)],
    )
    assert lookups.calls[0]["at"] == [_copy("s1"), _copy("s2"), _copy("s1", other)]


def test_a_writer_the_replica_has_not_seen_still_reads_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Registry(monkeypatch, sources=("s1",))
    lookups = _Lookups({})
    _reusing(
        monkeypatch, lookups, _texts(2), namespace=MIRROR, source_uris=[], copies_of=[_copy("s2")]
    )
    assert lookups.calls[0]["at"] == [_copy("s1")]


@pytest.mark.parametrize(
    ("namespace", "sources", "owned"),
    [(OWNER, ("s1", "s2"), True), (MIRROR, ("s2",), True), (MIRROR, ("s1", "s2"), False)],
    ids=["outside a mirror", "one source", "no mirror row"],
)
def test_where_no_other_copy_can_be_held_only_the_given_addresses_are_read(
    monkeypatch: pytest.MonkeyPatch, namespace: str, sources: tuple[str, ...], owned: bool
) -> None:
    """Fails when a `#` outside a mirror is read as a copy suffix, when a mirror with one
    source or a mirror the registry does not name lists an address that holds nothing, or
    when the sources are read for a mirror no namespace holds."""
    registry = _Registry(monkeypatch, sources, owned=owned)
    lookups = _Lookups({})
    # A bulk call's new addresses: none listed, and too many inputs for the probe.
    embedder, _ = _reusing(
        monkeypatch,
        lookups,
        _texts(PROBE_MAX + 1),
        namespace=namespace,
        source_uris=[],
        copies_of=[_copy("s2"), _copy("s2", "doc://drive/shipping")],
    )
    assert lookups.calls == [] and len(embedder.calls) == 1
    assert registry.owner_reads == ([] if namespace == OWNER else [[(ORG, MIRROR)]])
    assert registry.source_reads == (
        [(ORG, [OWNER], True)] if namespace == MIRROR and owned else []
    )


def test_a_failed_registration_read_embeds_everything(
    monkeypatch: pytest.MonkeyPatch,
    counted: dict[str, _Counter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    texts = _texts(8)
    _Registry(monkeypatch, fail=ConnectionError("the registry did not answer"))
    lookups = _Lookups(_stored_of(texts))
    with caplog.at_level(logging.WARNING, logger=vector_reuse.__name__):
        embedder, got = _reusing(
            monkeypatch, lookups, texts, namespace=MIRROR, copies_of=[_copy("s2")]
        )
    assert lookups.calls == []
    assert embedder.calls == [texts] and got.reused == 0
    assert {a["outcome"]: n for n, a in counted["reuse"].added} == {"lookup_failed": 8}
    (record,) = caplog.records
    assert record.getMessage() == (
        "vector reuse lookup failed on upsert (ConnectionError); embedding the rest"
    )
