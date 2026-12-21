"""knowledge.search's lexical leg ranks a namespace whose postings are complete from
`loom.chunk_terms` and every other namespace from its chunks' text. The leg's own
statements run on clickhouse-local over the production table definitions, with the
postings written by the migration's view, and its pages are held to the ones the text
statement gives over the same chunks."""

from __future__ import annotations

import dataclasses
import random
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import bm25
from server.core.past_time import record_bound_ns
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import copy_freshness, lexical_leg
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.docset import DocSetFilter
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.test_chunk_terms_view import (
    _WORDS,
    _chunks_table,
    _hex,
    _random_text,
    postings_schema,
)

pytestmark = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

MODEL = "m"
# An assigned source whose copies a case withholds.
COPY_SOURCE = "11111111-1111-4111-8111-111111111111"
# The text statement, by the split only it sends.
TEXT_STATEMENT = "splitByNonAlpha(context_lc)"
POSTINGS_RANKING = "FROM loom.chunk_terms WHERE org = {org:String} AND namespace IN"
_INSERT = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
    "embedding_model, embedding_dim, embedding, doc_version, user_id, session_id, tags, "
    "chunk_metadata, source_class, ingested_at, doc_metadata, hidden) VALUES "
)
_COMPLETE = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value) "
    "VALUES ('o', '{ns}', 'terms', 'complete')"
)


class _Kept(KeptCH):
    """The kept database, recording every statement it is sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> list[Any]:
        self.sent.append((" ".join(sql.split()), dict(params or {})))
        return await super().query_all(sql, params, settings=settings)

    def rankings(self) -> list[dict[str, Any]]:
        """The parameters of each postings ranking sent, in order."""
        return [
            params
            for sql, params in self.sent
            if POSTINGS_RANKING in sql and "lexical_bits FROM" in sql
        ]

    def text_statements(self) -> list[str]:
        return [sql for sql, _params in self.sent if TEXT_STATEMENT in sql]

    def text_rankings(self) -> list[dict[str, Any]]:
        """The parameters of each ranking over the chunks' text sent, in order."""
        return [
            params for sql, params in self.sent if TEXT_STATEMENT in sql and "lexical_bits" in sql
        ]


def _chunk(
    uri: str,
    text: str,
    *,
    idx: int = 0,
    ns: str = "n",
    context: str = "",
    version: int = 7,
    user_id: str = "-",
    session_id: str = "-",
    tags: tuple[str, ...] = (),
    fmt: str = "",
    block_type: str = "",
    source_class: str = "",
    age_days: int = 0,
    dated: str = "",
    model: str = MODEL,
    vector: tuple[float, float, float, float] = (0.1, 0.2, 0.3, 0.4),
    hidden: int = 0,
) -> str:
    """One loom.chunks row as VALUES text; the text goes as hex, so a control byte is
    stored as written."""
    meta = "{" + f'"format": "{fmt}", "block_type": "{block_type}"' + "}"
    doc = "{" + (f'"source_modified_at": "{dated}"' if dated else "") + "}"
    tag_list = "[" + ", ".join(f"'{t}'" for t in tags) + "]"
    return (
        f"('o', '{ns}', '{uri}', {idx}, unhex('{_hex(text)}'), unhex('{_hex(context)}'), "
        f"'{model}', 4, {list(vector)}, {version}, '{user_id}', '{session_id}', {tag_list}, "
        f"'{meta}', '{source_class}', now() - INTERVAL {age_days} DAY, '{doc}', {hidden})"
    )


def _db(
    tmp_path: Path, *, before: list[str] | None = None, after: list[str] | None = None
) -> _Kept:
    """The chunk table holding `before`, then the postings table and its view, the
    retirements and the state table, then `after`: the first chunks have no posting,
    the second the view's."""
    setup = [_chunks_table(), *([_INSERT + ", ".join(before)] if before else [])]
    setup += [*postings_schema(), ddl("chunk_supersessions")]
    setup += [ddl("chunk_vector_state")]
    setup += [_INSERT + ", ".join(after)] if after else []
    return _Kept(tmp_path, *setup)


@pytest.fixture(autouse=True)
def _a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing kept from another test, and the statement that orders a tie group runs
    as a plain scan, whose order is exact."""
    index_state.reset_cache()
    knowledge_bm25.reset_cache()
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """What the leg counted: the namespaces each statement ranked (`lexical_rank`, by
    method) and the short pages (`lexical_page_short`)."""
    seen: dict[str, list[Any]] = {"ranked": [], "short": []}

    def add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
        if name == "lexical_rank":
            seen["ranked"].append(((attributes or {})["method"], n))
        if name == "lexical_page_short":
            seen["short"].append(n)

    monkeypatch.setattr(lexical_leg, "_add", add)
    return seen


def _serve(monkeypatch: pytest.MonkeyPatch, ch: _Kept) -> None:
    """The process's client is `ch`: the state of an org is read through it."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


def _q(tokens: list[str], *, top_k: int = 5, idfs: list[float] | None = None, **more: Any) -> Any:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("n",),
        "embedding_model": MODEL,
        "query_vec": [0.3, 0.1, 0.4, 0.2],
        "top_k": top_k,
        "tokens": tokens,
        "idfs": idfs or [bm25.idf(3 + i, 60) for i in range(len(tokens))],
        "avgdl": 11.5,
    }
    return HybridSearchQuery(**(base | more))


def _retire(uri: str, version: int = 7, ns: str = "n") -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('o', '{ns}', '{MODEL}', '{uri}', {version}, now())"
    )


def _keys(hits: list[ChunkHit]) -> list[tuple[str, int, int]]:
    return [(h.source_uri, h.chunk_idx, h.doc_version) for h in hits]


def _vector(rng: random.Random) -> tuple[float, float, float, float]:
    return (rng.random(), rng.random(), rng.random(), rng.random())


def _corpus(rng: random.Random) -> list[str]:
    """Sixty chunks of the parity alphabet in twenty documents, with what each filter
    of a search tells apart: two writers, two sessions, tags, formats, block types,
    classes, ages and dates, and addresses under two folders."""
    stamp = datetime.now(UTC).replace(microsecond=0)
    chunks = []
    for i in range(60):
        doc = i // 3
        chunks.append(
            _chunk(
                f"{'guides' if doc % 2 else 'notes'}/doc{doc:02d}",
                _random_text(rng, rng.randint(1, 40)),
                context=_random_text(rng, rng.randint(0, 4)),
                idx=i % 3,
                user_id="-" if doc % 3 else "alice",
                session_id="s1" if doc % 4 == 0 else "-",
                tags=(("red",), ("blue",), ("red", "blue"), ())[doc % 4],
                fmt=("markdown", "sql", "")[doc % 3],
                block_type=("sql_statement", "")[doc % 2],
                source_class=("", "imported")[doc % 2],
                age_days=doc,
                dated=(stamp - timedelta(days=doc)).isoformat(),
                vector=_vector(rng),
            )
        )
    return chunks


# Every filter `search._common_where` renders, one a case, and none.
def _filters() -> list[dict[str, Any]]:
    now = datetime.now(UTC).replace(tzinfo=None)
    return [
        {},
        {"shared_only": True},
        {"tags": ["red"]},
        {"tags": ["red", "blue"], "tags_every": True},
        {"since_seconds": 6 * 86400},
        {"dated": DateRange(since=now - timedelta(days=9), until=None)},
        {"dated": DateRange(since=None, until=now - timedelta(days=4))},
        {"uri_prefixes": ["guides/"]},
        {"session_ids": ["s1"]},
        {"source_classes": ["imported"]},
        {"formats": ["sql", ""]},
        {"block_types": ["sql_statement"]},
        {"every_token": ["alpha"]},
        {"docset": DocSetFilter(contains="Beta")},
        {"docset": DocSetFilter(contains="Beta", contains_whole=True)},
        {"shared_only": True, "uri_prefixes": ["notes/"], "tags": ["blue"]},
    ]


async def test_pages_and_score_bits_equal_the_text_statement_s(tmp_path: Path) -> None:
    """Random chunks and queries of the parity alphabet, under each filter of a search,
    over a namespace that holds retired, restored and erased versions, chunks of
    another model, postings stored twice and a term whose document frequency is above
    the corpus size. Fails when the postings rank a chunk the text statement does not
    or leave one out, when a score differs in a bit, or when a page differs in a hit,
    its order, a distance or a column."""
    rng = random.Random(1232)
    ch = _db(tmp_path, after=_corpus(rng))
    # A retired document; one retired and restored; one an erasure stamped after its
    # postings were written; a chunk stored under another model; every posting of two
    # documents stored a second time.
    ch.create(_retire("guides/doc01"), _retire("notes/doc02"))
    await ch.execute(
        "DELETE FROM loom.chunk_supersessions WHERE source_uri = 'notes/doc02' "
        "SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "ALTER TABLE loom.chunks UPDATE doc_superseded_at = now() "
        "WHERE source_uri = 'guides/doc03' SETTINGS mutations_sync = 2"
    )
    ch.create(_INSERT + _chunk("notes/other", "alpha beta gamma delta", model="other"))
    ch.create(
        "INSERT INTO loom.chunk_terms SELECT * FROM loom.chunk_terms "
        "WHERE source_uri IN ('notes/doc04', 'guides/doc05') OR version_id IN ("
        "SELECT version_id FROM loom.chunk_terms "
        "WHERE source_uri IN ('notes/doc04', 'guides/doc05'))"
    )
    words = [w for w in knowledge_bm25.tokenize(" ".join(_WORDS)) if w]
    compared, found = 0, set()
    for case, narrowed in enumerate(_filters()):
        tokens = rng.sample(words, rng.randint(1, 4))
        if "every_token" in narrowed:
            tokens = ["alpha", *[t for t in tokens if t != "alpha"]]
        # The last token's frequency is above the corpus size: its weight is the
        # smallest a term can have, never a negative one.
        idfs = [bm25.idf(rng.randint(1, 40), 57) for _ in tokens[:-1]] + [bm25.idf(90, 57)]
        for top_k in (200, 3) if case % 2 == 0 else (200,):
            q = _q(tokens, top_k=top_k, idfs=idfs, **narrowed)
            text = await lexical_leg._text_page(q, ch)
            posted = await lexical_leg._postings_page(q, ch)
            assert posted.hits == text.hits, (narrowed, tokens, top_k)
            assert [h.lexical_score.hex() for h in posted.hits] == [
                h.lexical_score.hex() for h in text.hits
            ]
            compared += len(text.hits)
            found |= {h.source_uri for h in posted.hits}
    # The cases together scored chunks: an alphabet no chunk matched would prove nothing.
    assert compared > 150
    assert "notes/doc02" in found and not found & {"guides/doc01", "guides/doc03", "notes/other"}


async def test_a_request_over_a_complete_and_an_incomplete_namespace_merges_both_rankings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Two namespaces of one request: `n`, whose postings are complete, and `old`,
    written before the view. Fails when the page is not the best chunks of both by
    score, then distance, when `old` is ranked from postings it does not hold, or when
    `n` is ranked from its text."""
    rng = random.Random(7)
    old = [
        _chunk(f"old/doc{i}", "deploy " * (i % 5 + 1) + "filler", ns="old", vector=_vector(rng))
        for i in range(8)
    ]
    new = [
        _chunk(f"new/doc{i}", "deploy " * (i % 4 + 1) + "filler filler", vector=_vector(rng))
        for i in range(8)
    ]
    ch = _db(tmp_path, before=old, after=new)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=6, namespaces=("n", "old"))
    page = await lexical_leg.rank(q, ch=ch)
    [ranking], [text] = ch.rankings(), ch.text_rankings()
    assert ranking["nss"] == ["n"] and text["nss"] == ["old"]
    assert counted["ranked"] == [("postings", 1), ("text", 1)]
    assert page.methods == ("postings", "text")

    single = await lexical_leg._text_page(dataclasses.replace(q, top_k=16), ch)
    assert page.hits == single.hits[:6]
    assert {h.namespace for h in page.hits} == {"n", "old"}


async def test_a_state_row_ahead_of_its_postings_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A namespace whose `terms` row says `complete` while two of its five chunks hold
    no posting, as on a replica the state row reached first. Fails when the leg ranks
    it from postings: the two chunks would never be found."""
    before = [_chunk(f"old/doc{i}", "deploy window opens") for i in range(2)]
    after = [_chunk(f"new/doc{i}", "deploy window") for i in range(3)]
    ch = _db(tmp_path, before=before, after=after)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=5)
    page = await lexical_leg.rank(q, ch=ch)
    assert sorted(h.source_uri for h in page.hits) == sorted(
        [f"old/doc{i}" for i in range(2)] + [f"new/doc{i}" for i in range(3)]
    )
    assert counted["ranked"] == [("text", 1)] and page.methods == ("text",)
    assert not ch.rankings() and len(ch.text_statements()) == 1
    # A state that cannot be read ranks from text too.
    index_state.reset_cache()
    monkeypatch.setattr(index_state, "read_state", _unreadable)
    assert len((await lexical_leg.rank(q, ch=ch)).hits) == 5
    assert counted["ranked"][-1] == ("text", 1) and not ch.rankings()


async def _unreadable(*_args: Any, **_kwargs: Any) -> Any:
    raise ConnectionError("the state table does not answer")


async def test_a_search_at_a_past_time_ranks_from_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A complete namespace read at a record time before one of its versions was
    retired. Fails when the leg ranks it from postings, which leave out every version
    retired by now: the version live at that time is not found."""
    ch = _db(tmp_path, after=[_chunk("retired", "deploy window"), _chunk("kept", "deploy")])
    ch.create(_retire("retired"), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    an_hour_ago = record_bound_ns(datetime.now(UTC) - timedelta(hours=1))
    page = await lexical_leg.rank(_q(["deploy"], record_ns=an_hour_ago), ch=ch)
    assert sorted(h.source_uri for h in page.hits) == ["kept", "retired"]
    assert counted["ranked"] == [("text", 1)] and page.methods == ("text",) and not ch.rankings()
    # Read now, the same namespace ranks from its postings and the version is retired.
    now = await lexical_leg.rank(_q(["deploy"]), ch=ch)
    assert [h.source_uri for h in now.hits] == ["kept"]
    assert counted["ranked"][-1] == ("postings", 1) and len(ch.rankings()) == 1


class _Walked(list[dict[str, Any]]):
    """An org's state rows, counting each walk of them."""

    walks = 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.walks += 1
        return super().__iter__()


class _Counts:
    """Each namespace asked holds two live chunks with a vector and their chunk rows."""

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        counted = {"n": 2, "avgdl": 3.0, "rankable": 2, "chunk_rows": 2}
        return [{"namespace": ns} | counted for ns in params["nss"]]


async def test_a_search_looks_its_namespaces_up_and_walks_no_state_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org's state is read once and kept, and a search asks it for its own
    namespaces. Fails when each search walks every state row of the org to learn which
    namespaces are complete: a search would cost more with each namespace of the org."""
    rows = _Walked(
        {"namespace": ns, "slot": "terms", "value": value}
        for ns, value in (("n", "complete"), ("old", "filling"), ("other", "complete"))
    )

    async def read_state(*_args: Any, **_kwargs: Any) -> _Walked:
        return rows

    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    asked: dict[str, Any] = {"org": "o", "namespaces": ["n", "old", "absent"]}
    asked["embedding_model"] = MODEL
    assert await knowledge_bm25.postings_namespaces(_Counts(), **asked) == frozenset({"n"})
    walked = rows.walks
    assert walked > 0
    assert await knowledge_bm25.postings_namespaces(_Counts(), **asked) == frozenset({"n"})
    assert rows.walks == walked


def _dead_postings(n: int, *, count: int = 9) -> str:
    """Postings of `n` chunks that no chunk row and no row of loom.chunks stands
    behind, each holding `deploy` `count` times in ten words: they outrank a chunk that
    holds it less often."""
    rows = ", ".join(f"('o', 'n', 'deploy', {1000 + i}, 0, {count}, 10, 1)" for i in range(n))
    return (
        "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, "
        f"term_count, doc_len, shared) VALUES {rows}"
    )


async def test_a_dead_key_is_skipped_and_the_next_window_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Five postings without a chunk rank above three live chunks, and the page asks
    for two. Fails when a dead id takes a place of the page, when the page is returned
    short while live chunks follow, or when the second window starts anywhere but
    after the last row of the first."""
    live = [_chunk(f"doc{i}", "deploy " * (3 - i) + "filler " * (7 + i)) for i in range(3)]
    ch = _db(tmp_path, after=live)
    ch.create(_dead_postings(5), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert _keys(page.hits) == [("doc0", 0, 7), ("doc1", 0, 7)]
    first, second = ch.rankings()
    assert first["window"] == 4 and "after_bits" not in first
    # The first window held four dead ids: the fifth and the live chunks follow it.
    assert second["window"] == 8 and (second["after_id"], second["after_idx"]) == (1003, 0)
    assert not counted["short"] and not ch.text_statements()


async def test_the_text_statement_is_never_issued_for_a_complete_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A complete namespace searched with and without a filter, for a term no chunk
    holds, for a page a tie group overflows and for one dead ids leave short. Fails
    when any of them sends the statement that splits the text of every chunk."""
    rng = random.Random(3)
    tied = [_chunk(f"tied{i:02d}", "deploy window opens", vector=_vector(rng)) for i in range(9)]
    ch = _db(tmp_path, after=[*tied, _chunk("guide", "rollback window", tags=("red",))])
    ch.create(_dead_postings(3), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    tied_page = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert len(tied_page.hits) == 2 and tied_page.shortlisted
    nearest = await lexical_leg._text_page(_q(["deploy"], top_k=2), ch)
    assert tied_page.hits == nearest.hits
    ch.sent.clear()
    absent = await lexical_leg.rank(_q(["absent"], top_k=3), ch=ch)
    assert absent == lexical_leg.LexicalPage([], methods=("postings",), lexical="exhaustive")
    filtered = await lexical_leg.rank(_q(["window"], top_k=3, tags=["red"]), ch=ch)
    assert _keys(filtered.hits) == [("guide", 0, 7)]
    assert len((await lexical_leg.rank(_q(["rollback", "deploy"], top_k=20), ch=ch)).hits) == 10
    assert not ch.text_statements()
    assert set(counted["ranked"]) == {("postings", 1)}


async def test_a_page_past_five_windows_is_returned_short_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Seventy postings without a chunk rank above the one live chunk, and the page
    asks for one: five windows hold 62 ids. Fails when a sixth window is read, when the
    text statement stands in, or when the short page is not counted."""
    ch = _db(tmp_path, after=[_chunk("doc", "deploy filler filler")])
    ch.create(_dead_postings(70), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], top_k=1), ch=ch)
    assert page.hits == []
    assert [r["window"] for r in ch.rankings()] == [2, 4, 8, 16, 32]
    assert counted["short"] == [1] and not ch.text_statements()

    # Sixty dead ids: the live chunk is the 61st row, inside the fifth window.
    ch.create("DELETE FROM loom.chunk_terms WHERE version_id BETWEEN 1060 AND 1069")
    ch.sent.clear()
    page = await lexical_leg.rank(_q(["deploy"], top_k=1), ch=ch)
    assert _keys(page.hits) == [("doc", 0, 7)]
    assert len(ch.rankings()) == 5 and counted["short"] == [1]


async def test_a_token_above_128_bytes_is_dropped_on_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk holds a word of 129 bytes, which is no term of the postings. Fails when
    the text statement counts that word where the postings cannot, so one chunk scores
    two numbers by the state of its namespace, or when a query of that word alone
    sends a statement."""
    long = "x" * (TERM_MAX_BYTES + 1)
    edge = "y" * TERM_MAX_BYTES

    def chunks(ns: str) -> list[str]:
        return [
            _chunk("long", f"deploy {long} {edge}", ns=ns),
            _chunk("plain", "deploy window", ns=ns),
        ]

    ch = _db(tmp_path, before=chunks("old"), after=chunks("n"))
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    tokens, idfs = ["deploy", long, edge], [0.5, 2.0, 3.0]
    posted = await lexical_leg.rank(_q(tokens, idfs=idfs), ch=ch)
    text = await lexical_leg.rank(_q(tokens, idfs=idfs, namespaces=("old",)), ch=ch)
    assert ch.rankings()[0]["toks"] == ["deploy", edge]
    [sent] = ch.text_rankings()
    assert sent["toks"] == ["deploy", edge] and sent["idfs"] == [0.5, 3.0]
    assert [(h.source_uri, h.lexical_score) for h in posted.hits] == [
        (h.source_uri, h.lexical_score) for h in text.hits
    ]
    # The word of 128 bytes is a term: it lifts the chunk that holds it above the other.
    assert [h.source_uri for h in posted.hits] == ["long", "plain"]
    ch.sent.clear()
    for namespace in ("n", "old"):
        alone = await lexical_leg.rank(_q([long], idfs=[2.0], namespaces=(namespace,)), ch=ch)
        assert alone.hits == []
    assert ch.sent == []


async def test_shared_only_reads_the_flag_and_no_row_of_loom_chunks_in_the_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search for the shared chunks of a namespace that also holds a user's. Fails
    when the ranking returns the user's chunk, or reads loom.chunks to learn which
    chunks are shared, which the posting's flag says; any other filter is a key set of
    loom.chunks inside the ranking."""
    chunks = [
        _chunk("shared", "deploy window"),
        _chunk("private", "deploy deploy window", user_id="alice"),
        _chunk("tagged", "deploy", tags=("red",)),
    ]
    ch = _db(tmp_path, after=chunks)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], shared_only=True), ch=ch)
    assert sorted(h.source_uri for h in page.hits) == ["shared", "tagged"]
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert "AND shared = 1 AND hidden = 0 GROUP BY version_id, chunk_idx" in ranking
    assert "loom.chunks" not in ranking and not re.search(
        r"\b(content|context|embedding)\b", ranking
    )
    everyone = await lexical_leg.rank(_q(["deploy"]), ch=ch)
    assert [h.source_uri for h in everyone.hits][0] == "private"

    ch.sent.clear()
    page = await lexical_leg.rank(_q(["deploy"], shared_only=True, tags=["red"]), ch=ch)
    assert [h.source_uri for h in page.hits] == ["tagged"]
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert (
        "AND shared = 1 AND hidden = 0 AND (version_id, chunk_idx) IN (SELECT sipHash64(namespace, "
        "source_uri, doc_version), chunk_idx FROM loom.chunks WHERE org = {org:String}"
    ) in ranking
    assert "hasAny(tags, {tags:Array(String)})" in ranking


async def test_a_hidden_chunk_takes_no_place_of_a_default_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Five hidden chunks score above the two visible ones, and the page asks for two.
    Fails when the view writes no flag on a hidden chunk's postings or the ranking does
    not read it: the hidden chunks would fill the window, each costs a row read, and
    enough of them return the page short as `lexical_page_short`. A search with
    `include_hidden` ranks them from the same postings."""
    hidden = [_chunk(f"hidden{i}", "deploy " * 5, hidden=1) for i in range(5)]
    visible = [_chunk(f"doc{i}", "deploy " * (2 - i) + "filler " * 6) for i in range(2)]
    ch = _db(tmp_path, after=[*hidden, *visible])
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert _keys(page.hits) == [("doc0", 0, 7), ("doc1", 0, 7)]
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert "AND hidden = 0 GROUP BY version_id, chunk_idx" in ranking
    assert not counted["short"] and not ch.text_statements()

    ch.sent.clear()
    page = await lexical_leg.rank(_q(["deploy"], top_k=2, include_hidden=True), ch=ch)
    assert len(page.hits) == 2 and all(h.source_uri.startswith("hidden") for h in page.hits)
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert "hidden = 0" not in ranking and not ch.text_statements()


def test_a_filter_or_a_withheld_source_makes_the_ranking_take_a_key_set() -> None:
    """Fails when a request with a filter beside `shared_only`, or one over a namespace
    in which the copies of a source are withheld, ranks its postings with no key set:
    the window would hold the ids of chunks the request's scope leaves out."""
    none = copy_freshness.Withheld()
    assert not lexical_leg._narrowed(_q(["deploy"]), none)
    assert not lexical_leg._narrowed(_q(["deploy"], shared_only=True), none)
    assert lexical_leg._narrowed(_q(["deploy"], tags=["team"]), none)
    assert lexical_leg._narrowed(_q(["deploy"], uri_prefixes=["guides/"]), none)
    held = copy_freshness.Withheld(pairs=frozenset({("n", COPY_SOURCE)}))
    assert lexical_leg._narrowed(_q(["deploy"]), held)


async def test_a_postings_page_counts_the_withheld_copies_it_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A withheld copy outscores the two documents the page serves. Fails when the
    page changes, when the copy is not counted once under an open tally, when the copy
    ranked below a full page's last hit is counted, or when a statement is sent to
    count without a tally."""
    from server.knowledge.app import coverage_tally
    from server.knowledge.domain.assigned_source import assigned_uri

    ahead, below = assigned_uri(COPY_SOURCE, "page-1"), assigned_uri(COPY_SOURCE, "page-2")
    ch = _db(
        tmp_path,
        after=[
            _chunk(ahead, "deploy " * 6),
            _chunk("doc0", "deploy deploy filler"),
            _chunk("doc1", "deploy filler filler"),
            _chunk(below, "deploy " + "filler " * 12),
        ],
    )
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(pairs=frozenset({("n", COPY_SOURCE)}))

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    plain = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert _keys(plain.hits) == [("doc0", 0, 7), ("doc1", 0, 7)]
    assert not any(" AS stale" in sql for sql, _params in ch.sent)
    ch.sent.clear()
    with coverage_tally.collect() as tally:
        counted = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert counted == plain
    assert tally.withheld == {"unverified_copy": {("n", ahead)}}
    [count] = [sql for sql, _params in ch.sent if " AS stale" in sql]
    # Every row it reads is a withheld copy: the ranking's first window, no more.
    assert "FROM loom.chunks" in count and " AS held" not in count
    assert count.endswith("LIMIT {window:UInt32}") and "* 2" not in count
