"""The gap leg scores a search document the search overlay carries as the fact leg scores
the same document once ClickHouse holds it, sending the documents as external tables and
never in the statement's text, and the merge drops the fact leg's rows of a key the
overlay replaces (`server.memory.app.retrieval.gap_leg`). Both legs join one WHERE list
with AND, so each of its entries is one term and every filter holds in every mode."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.retrieval import gap_leg, search, vector_search
from server.memory.domain.search_types import Overlay, SearchQuery
from server.memory.store.rows import build_embedding_row
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, FieldBoundCH, ddl

_VECTORS = ("embedding", "memory_key_embedding")


def _table_columns() -> dict[str, str]:
    """memory_embeddings' columns by name: each one's type, or for a MATERIALIZED one its
    expression."""
    body = ddl("memory_embeddings").split("(", 1)[1]
    columns = {}
    for line in body.splitlines():
        found = re.match(r"\s+`(\w+)` (.+?),?$", line)
        if not found:
            continue
        name, rest = found.groups()
        rest = re.sub(r" CODEC\(.*\)$", "", rest)
        if " MATERIALIZED " in rest:
            columns[name] = "= " + rest.split(" MATERIALIZED ", 1)[1]
        else:
            columns[name] = rest.split(" DEFAULT ", 1)[0]
    return columns


def test_the_documents_columns_are_the_tables() -> None:
    """Every stored column but the vectors is bound by the table's type, and the
    MATERIALIZED ones are computed by the table's expressions, so the rank terms read the
    same values over a document as over its stored row."""
    table = _table_columns()
    bound = dict(re.findall(r"(\w+) ((?:[^,(]|\([^()]*(?:\([^()]*\)[^()]*)*\))+)", gap_leg.COLUMNS))
    stored = {k: v for k, v in table.items() if not v.startswith("= ") and k not in _VECTORS}
    assert {k: v.strip() for k, v in bound.items()} == stored
    derived = {k: v.removeprefix("= ") for k, v in table.items() if v.startswith("= ")}
    assert gap_leg.DERIVED == derived


def _document(key: str, vector: list[float], version: int, **extra: Any) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "content_excerpt": f"the deploy window for {key} is friday",
        "embedding_model": "m",
        "embedding_dim": len(vector),
        "embedding": vector,
        "memory_key_embedding": [v / 2 for v in vector],
        "memory_key_embedding_dim": len(vector),
        "version": version,
        "tags": ["ops"],
        "entities": ["deploy"],
    }
    return build_embedding_row(**(columns | extra))


def _vector(seed: int) -> list[float]:
    return [((i * seed) % 17 - 8) / 8 for i in range(3072)]


def _query(overlay: Overlay | None, mode: str, key_axis: bool) -> SearchQuery:
    return SearchQuery(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        scope="private",
        embedding_model="m",
        query_vec=_vector(3),
        query_text="deploy window",
        top_k=5,
        search_mode=mode,
        key_axis=key_axis,
        entity_filter=["deploy"],
        execution_planes=("fact",),
        overlay=overlay,
    )


class _Legs:
    """The fact and gap legs' statements on clickhouse-local; every other read finds no
    rows."""

    def __init__(self, ch: FieldBoundCH) -> None:
        self.ch = ch
        self.gap_reads = 0

    async def query_all(
        self, sql: str, params: Any = None, *, external_data: Any = None, **_: Any
    ) -> list[Any]:
        if "FROM gap_rows" in sql:
            self.gap_reads += 1
            return await self.ch.query_all(sql, params, external_data=external_data)
        if "FROM loom.memory_embeddings AS e" in sql:
            return await self.ch.query_all(sql, params)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


def _scored(hits: list[Any]) -> list[tuple[Any, ...]]:
    return [
        (h.memory_key, h.version, round(h.distance, 6), round(h.score_components["rank_score"], 6))
        for h in hits
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("mode", ["semantic", "rrf", "lexical"])
@pytest.mark.parametrize("key_axis", [False, True])
async def test_an_overlaid_document_scores_as_its_stored_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, key_axis: bool
) -> None:
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 0)
    documents = [_document("k1", _vector(5), 10), _document("k2", _vector(7), 11)]
    stored = FieldBoundCH(tmp_path / "stored", *EMBEDDINGS)
    await stored.insert("loom.memory_embeddings", documents)
    published = await vector_search(_query(None, mode, key_axis), ch=_Legs(stored))

    empty = _Legs(FieldBoundCH(tmp_path / "empty", *EMBEDDINGS))
    overlay = gap_leg.overlay(documents, {("a", "u", "-", "k1"): 10, ("a", "u", "-", "k2"): 11})
    overlaid = await vector_search(_query(overlay, mode, key_axis), ch=empty)

    # ClickHouse holds nothing in `empty`, so every hit there was scored from the overlay.
    assert published and _scored(overlaid) == _scored(published)
    assert empty.gap_reads == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_overlay_replaces_the_rows_of_its_keys(tmp_path: Path) -> None:
    """A key's stored document through the overlay's version is dropped for the overlay's;
    a newer stored one (a later revision published first) is kept over the overlay's."""
    stored = FieldBoundCH(tmp_path / "stored", *EMBEDDINGS)
    await stored.insert(
        "loom.memory_embeddings",
        [_document("k1", _vector(5), 10), _document("k2", _vector(7), 30)],
    )
    overlay = gap_leg.overlay(
        (_document("k1", _vector(11), 20), _document("k2", _vector(13), 20)),
        {("a", "u", "-", "k1"): 20, ("a", "u", "-", "k2"): 20, ("a", "u", "-", "k3"): 5},
    )
    hits = await vector_search(_query(overlay, "semantic", False), ch=_Legs(stored))
    # Each version is held by one side only: k1's 20 by the overlay, k2's 30 by ClickHouse.
    assert sorted((h.memory_key, h.version) for h in hits) == [("k1", 20), ("k2", 30)]


async def test_without_an_overlay_no_gap_statement_is_sent() -> None:
    """ClickHouse alone, or a namespace with nothing owed: the fact leg reads as before."""
    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    await vector_search(_query(None, "semantic", False), ch=_CH())
    await vector_search(_query(gap_leg.overlay((), {}), "semantic", False), ch=_CH())
    assert sent and not any("gap_rows" in sql for sql in sent)


def _row(key: str, version: int, distance: float, rank: float) -> dict[str, Any]:
    return {
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": key,
        "version": version,
        "value_distance": distance,
        "distance": distance,
        "rank_score": rank,
    }


@pytest.mark.parametrize("mode", ["semantic", "lexical"])
def test_the_merge_keeps_the_legs_order_and_limit(mode: str) -> None:
    overlay = gap_leg.overlay((), {("a", "u", "-", "old"): 4})
    q = _query(overlay, mode, False)
    fact = [_row("old", 4, 0.1, 0.9), _row("far", 1, 0.5, 0.2), _row("near", 2, 0.3, 0.6)]
    # "near" was published at 2 after the overlay's revision 1 of it was read
    gap = [_row("old", 5, 0.2, 0.7), _row("new", 6, 0.4, 0.4), _row("near", 1, 0.05, 0.95)]
    merged = gap_leg.overlaid(overlay, fact, gap, mode=q.search_mode, limit=3)
    assert [(r["memory_key"], r["version"]) for r in merged] == [
        ("old", 5),
        ("near", 2),
        ("new", 6),
    ]


@pytest.mark.parametrize("key_axis", [False, True])
def test_a_documents_content_goes_in_the_tables_and_not_in_the_statement(key_axis: bool) -> None:
    """ClickHouse writes a statement's parameters into its text in system.query_log and
    system.processes, so nothing of a document is bound as one: its row and vectors travel
    as external tables in the request's body, the key vectors only on the key axis."""
    from server.memory.app.retrieval.fact_rank import _FactRankTerms

    document = _document("secret-key", _vector(5), 10)
    overlay = gap_leg.overlay([document], {})
    t = _FactRankTerms(*["0.0"] * 12)
    gap = gap_leg.gap_leg_sql(_query(overlay, "semantic", key_axis), ["1"], t, key_axis)
    assert gap is not None
    sql, data = gap
    assert "secret-key" not in sql and "deploy window" not in sql
    assert [f.name for f in data.files] == ["gap_rows", "gap_vectors"] + ["gap_keys"] * key_axis
    assert b"secret-key" in data.files[0].data
    # Each vector as its 3,072 BFloat16 values, two bytes each, not as text.
    assert len(data.files[1].data) == 4 + 2 + 2 * 3072


# A temporal search's anchor, and a date inside its 7-day window.
_ANCHOR = "2023-05-05"
_IN_WINDOW = datetime(2023, 5, 7)


# The OR keyword, as a word: not the start of ORDER, not the end of color.
_OR = re.compile(r"\bOR\b", re.IGNORECASE)


def _top_level_or(term: str) -> bool:
    """Whether `term` holds an OR outside every parenthesis and quoted literal."""
    depth, quoted = 0, False
    for i, c in enumerate(term):
        if c == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and _OR.match(term, i):
            return True
    return False


@pytest.mark.parametrize(
    ("term", "top_level"),
    [
        ("(a) OR (b)", True),
        ("(a)OR(b)", True),
        ("x OR(y)", True),
        ("a\nor b", True),
        ("(a OR b)", False),
        ("x = 'a OR b'", False),
        ("ORDER BY color", False),
        ("e.or_flag = 1", False),
    ],
)
def test_a_top_level_or_is_found_in_any_spelling(term: str, top_level: bool) -> None:
    assert _top_level_or(term) is top_level


@pytest.mark.parametrize(
    "type_filter", [{}, {"memory_type": "semantic"}, {"memory_types": ("semantic",)}]
)
@pytest.mark.parametrize("mode", get_args(MemorySearchInput.model_fields["search_mode"].annotation))
async def test_each_entry_of_the_legs_where_is_one_term(
    monkeypatch: pytest.MonkeyPatch, mode: str, type_filter: dict[str, Any]
) -> None:
    """An entry with an OR outside parentheses, joined with AND, would let a row its last
    arm matches skip every entry before it. The list is the one `vector_search`'s own
    phases hand both legs, for a search of today's rows that sets a date anchor, every
    filter `_build_where` reads, each form of the memory type filter, and the lexical,
    graph and temporal planes, so no mode falls back to semantic."""
    handed: list[tuple[str, list[str]]] = []

    def gap_leg_sql(q: SearchQuery, where: list[str], *args: Any) -> Any:
        handed.append((q.search_mode, list(where)))
        return gap_leg.gap_leg_sql(q, where, *args)

    monkeypatch.setattr(search, "gap_leg_sql", gap_leg_sql)
    q = replace(
        _query(None, mode, False),
        tags=["ops"],
        query_anchor_iso=_ANCHOR,
        anchor_window_days=7,
        category="ops",
        since=datetime(2023, 5, 1),
        until=datetime(2023, 5, 31),
        session_id="s",
        session_ids=["s"],
        run_id="r",
        reviewed_only=True,
        execution_planes=["fact", "lexical", "graph", "temporal"],
        **type_filter,
    )
    await vector_search(q, ch=RecordingCH(strict=False))
    [(searched_mode, where)] = handed
    assert searched_mode == mode
    assert [w for w in where if _top_level_or(w)] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("leg", ["fact", "gap"])
async def test_a_temporal_searchs_date_window_keeps_the_other_filters(
    tmp_path: Path, leg: str
) -> None:
    """A row dated inside the window by its valid_at alone is still bound by the user,
    the hard tag and the tombstone, on the fact leg and on the gap leg."""
    documents = [
        _document("kept", _vector(5), 10, valid_at=_IN_WINDOW),
        _document("another_user", _vector(5), 11, valid_at=_IN_WINDOW, user_id="v"),
        _document("untagged", _vector(5), 12, valid_at=_IN_WINDOW, tags=["misc"]),
        _document("deleted", _vector(5), 13, valid_at=_IN_WINDOW, tombstoned_at=_IN_WINDOW),
    ]
    stored = FieldBoundCH(tmp_path / "stored", *EMBEDDINGS)
    overlay = None
    if leg == "fact":
        await stored.insert("loom.memory_embeddings", documents)
    else:
        overlay = gap_leg.overlay(documents, {})
    q = replace(
        _query(overlay, "temporal", False),
        tags=["ops"],
        query_anchor_iso=_ANCHOR,
        anchor_window_days=7,
        # The temporal plane on, or the search falls back to semantic.
        execution_planes=["fact", "temporal"],
    )
    hits = await vector_search(q, ch=_Legs(stored))
    assert [h.memory_key for h in hits] == ["kept"]
