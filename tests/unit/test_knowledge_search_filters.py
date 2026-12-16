"""knowledge.search's date range and its every-tag switch: the request's bounds, the
terms each leg's statement carries, and what those terms keep when the statement runs
on clickhouse-local against the real `loom.chunks`, whose `dated_at` column the terms
read.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.core.errors import DateRangeEmptyError
from server.knowledge.api.models_knowledge import (
    KnowledgeListInput,
    KnowledgeSearchInput,
    _SearchHit,
)
from server.knowledge.app import knowledge_search, source_search
from server.knowledge.app.search import (
    HybridSearchQuery,
    _common_where,
    hybrid_search,
    keys_search,
    lexical_search,
)
from server.knowledge.domain.date_range import DateRange, date_range
from server.knowledge.store import source_candidates
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
SINCE = datetime(2024, 3, 1, 12, 0, 0)
UNTIL = datetime(2024, 3, 31, 12, 0, 0)
RANGE = DateRange(SINCE, UNTIL)
# Loom wrote this chunk long before any `since_seconds` window a test asks for.
LONG_AGO = "2021-06-01 00:00:00"
MIRROR = "acl-" + "1" * 24  # the namespace that holds a mirrored source's copies
SID = "11111111-1111-4111-8111-111111111111"


def _chunk(
    uri: str,
    *,
    source_date: str | None = None,
    written: str = "now()",
    tags: tuple[str, ...] = (),
) -> str:
    """One embedded chunk of `uri`, its document dated `source_date` by its source (an
    ISO 8601 text, as a write stores it) and written at `written` (SQL)."""
    metadata = "{}" if source_date is None else f'{{"source_modified_at": "{source_date}"}}'
    listed = "[" + ", ".join(f"'{t}'" for t in tags) + "]"
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "doc_version, embedding_model, embedding_dim, embedding, tags, keys, doc_metadata, "
        f"ingested_at) VALUES ('o', 'ns', '{uri}', 0, 'deploy window', 'runbook', 1, "
        f"'{MODEL}', 3072, arrayWithConstant(3072, toBFloat16(0.1)), {listed}, ['deploys'], "
        f"'{metadata}', {written})"
    )


def _setup(*chunks: str) -> list[str]:
    return ["SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions"), *chunks]


def _q(**overrides: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("ns",),
        "embedding_model": MODEL,
        "query_vec": [0.1] * 3072,
        "top_k": 20,
    }
    base.update(overrides)
    return HybridSearchQuery(**base)


def _found(q: HybridSearchQuery, *chunks: str) -> set[str]:
    hits = asyncio.run(hybrid_search(q, ch=LocalCH(*_setup(*chunks))))
    return {h.source_uri for h in hits}


def _iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat()


@needs_clickhouse
def test_since_and_until_are_inclusive_on_dated_at() -> None:
    """A document dated exactly `since` or exactly `until` is inside the range, and one a
    second outside either is not: fails when a bound is exclusive or reads another column."""
    second = timedelta(seconds=1)
    found = _found(
        _q(dated=RANGE),
        _chunk("before", source_date=_iso(SINCE - second)),
        _chunk("at-since", source_date=_iso(SINCE)),
        _chunk("inside", source_date=_iso(SINCE + second)),
        _chunk("at-until", source_date=_iso(UNTIL)),
        _chunk("after", source_date=_iso(UNTIL + second)),
    )
    assert found == {"at-since", "inside", "at-until"}


@needs_clickhouse
def test_one_bound_leaves_the_other_side_open() -> None:
    chunks = (
        _chunk("old", source_date=_iso(SINCE - timedelta(days=400))),
        _chunk("new", source_date=_iso(UNTIL + timedelta(days=400))),
    )
    assert _found(_q(dated=DateRange(since=SINCE)), *chunks) == {"new"}
    assert _found(_q(dated=DateRange(until=UNTIL)), *chunks) == {"old"}


@needs_clickhouse
def test_a_document_without_a_source_date_is_filtered_by_its_write_time() -> None:
    """A document with no source date is kept or dropped by when Loom wrote it; one with
    a source date is judged by that date, whenever it was written: fails when the filter
    drops every undated document, or reads the write time of a dated one."""
    inside = "toDateTime('2024-03-10 00:00:00', 'UTC')"
    found = _found(
        _q(dated=RANGE),
        _chunk("undated-written-inside", written=inside),
        _chunk("undated-written-outside", written=f"toDateTime('{LONG_AGO}', 'UTC')"),
        _chunk(
            "dated-outside-written-inside", source_date="2019-01-01T00:00:00+00:00", written=inside
        ),
        _chunk("dated-inside-written-outside", source_date="2024-03-10T00:00:00+00:00"),
    )
    assert found == {"undated-written-inside", "dated-inside-written-outside"}


@needs_clickhouse
def test_since_seconds_and_since_apply_together() -> None:
    """`since_seconds` reads the time Loom wrote the chunk and `since` the document's
    date, each under its own parameter: fails when the two bind one parameter, which
    would keep a chunk that passes only one of them."""
    q = _q(since_seconds=3600, dated=DateRange(since=SINCE))
    found = _found(
        q,
        _chunk("recent-write-old-source", source_date="2019-01-01T00:00:00+00:00"),
        _chunk(
            "old-write-new-source",
            source_date=_iso(SINCE + timedelta(days=1)),
            written=f"toDateTime('{LONG_AGO}', 'UTC')",
        ),
        _chunk("recent-write-new-source", source_date=_iso(SINCE + timedelta(days=1))),
    )
    assert found == {"recent-write-new-source"}
    _where, params = _common_where(q)
    assert params["dated_since"] == SINCE and params["since"] != SINCE


@needs_clickhouse
def test_tags_every_needs_all_and_keeps_exact_case() -> None:
    """With the switch every tag of `tags` must be on the chunk as written; without it
    one is enough: fails when the switch keeps `hasAny`, or folds case."""
    chunks = (
        _chunk("both", tags=("billing", "open")),
        _chunk("one", tags=("billing",)),
        _chunk("other-case", tags=("Billing", "open")),
        _chunk("neither", tags=("closed",)),
    )
    asked = ["billing", "open"]
    assert _found(_q(tags=asked, tags_every=True), *chunks) == {"both"}
    assert _found(_q(tags=asked), *chunks) == {"both", "one", "other-case"}
    # The switch with no tag names no filter.
    assert len(_found(_q(tags_every=True), *chunks)) == 4


class _Recorder:
    def __init__(self) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.statements.append((sql, params or {}))
        return []


class _TiedLexicalLeg(_Recorder):
    """Answers the ranking of the lexical leg with a full window of one score, so the
    leg sends its three statements: the ranking, the one that orders the tie group and
    the row read."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        await super().query_all(sql, params)
        key = {"namespace": "ns", "source_uri": "kb://a", "doc_version": 1}
        if "lexical_bits" in sql:
            return [
                {**key, "chunk_idx": i, "lexical": 1.0, "lexical_bits": 7}
                for i in range((params or {})["window"])
            ]
        if "{bits:UInt64}" in sql:
            return [{**key, "chunk_idx": 0, "distance": 0.5}]
        return []


async def test_the_filters_reach_every_leg_and_the_mirrored_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vector and exact-key statements of the ordinary pass, the three of its
    lexical leg (the ranking, the statement that orders a tie group and the row read),
    and the three the pass over a mirrored source's copies opens, each carry the two
    date terms and the every-tag term: fails when one statement lacks a term, so that
    leg would rank or return documents outside the filter."""
    q = _q(
        tags=["billing", "open"],
        tags_every=True,
        dated=RANGE,
        tokens=["deploy"],
        idfs=[1.0],
        avgdl=4.0,
        keys=["deploys"],
    )
    ch = _TiedLexicalLeg()
    for search in (hybrid_search, lexical_search, keys_search):
        await search(q, ch=ch)
    lexical_leg = [sql for sql, _bound in ch.statements[1:4]]
    assert "lexical_bits" in lexical_leg[0] and "{bits:UInt64}" in lexical_leg[1]
    assert "{keys:Array(Tuple(" in lexical_leg[2]

    opened: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def candidates(sql: str, params: dict[str, Any]) -> Any:
        opened.append((sql, params))

        async def rows() -> Any:
            for row in ():
                yield row

        yield rows()

    monkeypatch.setattr(source_search.store, "candidates", candidates)
    monkeypatch.setattr(source_search.pg, "enabled", lambda: False)
    plan: Any = SimpleNamespace(
        org="o",
        discovery_sources={(MIRROR, SID): "ns"},
        discovery_reader=None,
        failed=False,
        unread=False,
        check=AsyncMock(return_value=[]),
    )
    legs: tuple[source_candidates.Leg, ...] = ("semantic", "lexical", "keys")
    for leg in legs:
        assert await source_search.collect_leg(plan, q, leg, limit=5) == []
    assert not plan.failed
    # One statement a leg, each over the namespace that holds the copies.
    assert len({sql for sql, _bound in opened}) == 3
    assert all(bound["nss"] == [MIRROR] for _sql, bound in opened)

    statements = [*ch.statements, *opened]
    assert len(statements) == 8
    for sql, bound in statements:
        assert "dated_at >= {dated_since:DateTime}" in sql
        assert "dated_at <= {dated_until:DateTime}" in sql
        assert "hasAll(tags, {tags:Array(String)})" in sql
        assert "hasAny(tags, {tags:Array(String)})" not in sql
        assert (bound["dated_since"], bound["dated_until"]) == (SINCE, UNTIL)
        assert bound["tags"] == ["billing", "open"]


def test_a_search_without_the_filters_carries_none_of_their_terms() -> None:
    where, params = _common_where(_q(tags=["billing"]))
    assert "hasAny(tags, {tags:Array(String)})" in where
    assert not any("dated_at" in term or "hasAll" in term for term in where)
    assert not {"dated_since", "dated_until"} & set(params)


def test_the_request_bounds_become_whole_utc_seconds() -> None:
    """A bound with an offset is compared as the instant it names, and a fraction of a
    second never widens the range: `since` rounds up and `until` down."""
    plus_two = timezone(timedelta(hours=2))
    got = date_range(
        datetime(2024, 3, 1, 14, 0, 0, 250_000, tzinfo=plus_two),
        datetime(2024, 3, 31, 14, 0, 0, 750_000, tzinfo=plus_two),
    )
    assert got == DateRange(datetime(2024, 3, 1, 12, 0, 1), datetime(2024, 3, 31, 12, 0, 0))
    assert date_range(None, None) is None
    # A bound a DateTime column cannot hold moves to the column's nearer end.
    far = date_range(datetime(1600, 1, 1, tzinfo=UTC), datetime(9000, 1, 1, tzinfo=UTC))
    assert far == DateRange(datetime(1970, 1, 1), datetime(2106, 2, 7, 6, 28, 15))


def test_an_until_before_the_first_second_holds_no_document() -> None:
    """The first second a document's date can hold is a date sources report, and
    `until` is inclusive: a range that ends before that second keeps no document, the
    one dated exactly then included. Fails when such an `until` is moved to that second."""
    first = datetime(1970, 1, 1, tzinfo=UTC)
    later = datetime(2024, 3, 10, tzinfo=UTC)
    before = (
        datetime(1960, 1, 1, tzinfo=UTC),
        first - timedelta(microseconds=1),
        # An offset that carries the time before the first one Python holds.
        datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=2))),
    )
    for until in before:
        for since in (None, until):
            got = date_range(since, until)
            assert got is not None and got.since is not None and got.until is not None
            # The statement binds both, and no date is at or after the one and at or
            # before the other.
            assert got.since > got.until
            assert not got.holds(first) and not got.holds(later)
    at_first = date_range(None, first)
    assert at_first is not None and at_first.holds(first) and not at_first.holds(later)


@needs_clickhouse
def test_a_search_until_before_the_first_second_finds_no_document() -> None:
    """The statement run with that range returns nothing, the document its source dates
    at the first second included; `until` at that second returns it."""
    first = datetime(1970, 1, 1, tzinfo=UTC)
    chunk = _chunk("first-second", source_date=first.isoformat())
    assert _found(_q(dated=date_range(None, datetime(1960, 1, 1, tzinfo=UTC))), chunk) == set()
    assert _found(_q(dated=date_range(None, first)), chunk) == {"first-second"}


def test_until_earlier_than_since_is_refused_and_an_instant_is_a_range() -> None:
    at = datetime(2024, 3, 1, tzinfo=UTC)
    with pytest.raises(DateRangeEmptyError) as refused:
        date_range(at, at - timedelta(seconds=1))
    assert refused.value.code == "DATE_RANGE_EMPTY" and refused.value.status_code == 422
    assert "swap" in refused.value.message
    assert date_range(at, at) == DateRange(at.replace(tzinfo=None), at.replace(tzinfo=None))


@pytest.mark.parametrize("model", [KnowledgeSearchInput, KnowledgeListInput])
@pytest.mark.parametrize("field", ["since", "until"])
def test_a_bound_without_an_offset_is_refused(model: Any, field: str) -> None:
    base = {"org": "o", "namespace": "ns", "query": "q"}
    with pytest.raises(ValidationError):
        model(**base, **{field: "2024-03-01T00:00:00"})
    assert getattr(model(**base, **{field: "2024-03-01T00:00:00Z"}), field) == datetime(
        2024, 3, 1, tzinfo=UTC
    )


def test_each_filter_marks_the_search_as_filtered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search narrowed by date or by every tag that finds nothing close is no gap, and
    the every-tag switch with no tag narrows nothing, so its miss is one: fails when a
    filter's miss is recorded, or the bare switch hides a miss."""
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    at = datetime(2024, 3, 1, tzinfo=UTC)
    far = _SearchHit(
        source_uri="doc", chunk_idx=0, content="", tags=[], distance=1.5, similarity=-0.5
    )

    def missed(**fields: Any) -> bool:
        input = KnowledgeSearchInput(org="o", namespace="ns", query="deploy window", **fields)
        return knowledge_search._missed(input, [far], skipped=False, dropped=False)

    assert missed()
    assert not missed(since=at)
    assert not missed(until=at)
    assert not missed(tags=["billing", "open"], tags_every=True)
    assert missed(tags_every=True)
