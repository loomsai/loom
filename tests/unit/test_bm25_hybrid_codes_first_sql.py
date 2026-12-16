"""bm25_hybrid's fact read of a search that reads whole a namespace past
`memory_search_bm25_codes_min_rows`, run on clickhouse-local against the real
`loom.memory_embeddings`. Codes first, the read asks its neighbour test of the nearest
rows: it returns the rows the test in the WHERE returns, and takes them from the codes. A
narrowed search, an exact read and a read of a column without codes keep the test in the
WHERE."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.vectors import codes_state, patch_parts
from server.memory.app import scan_ceiling
from server.memory.app.retrieval.search import vector_search
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, LocalCH, bytes_read
from tests.unit.test_memory_search_service import _q

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_FACT = "{internal_limit:UInt32}"  # the fact read's LIMIT: no other statement binds it
_IN_WHERE = "OR value_distance < 0.6) ORDER BY value_distance ASC LIMIT"
_OF_THE_NEAREST = "cosineDistance(e.embedding, query_vector) AS value_distance FROM"


def _rows(
    count: int, text: str, far: int, key: str, step: int = 1, user: str = "u", version: int = 1
) -> str:
    """`count` rows of `user` that hold `text`, at `version`. Row n's vector differs from
    the query's in `far + n * step` of its 3072 places: each 384 places is 0.25 of
    distance."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at, last_reinforced_at)"
        f" SELECT 'clickhouse', 'ns', 'bot', '{user}', '-', concat('{key}', leftPad(toString(number),"
        f" 4, '0')), 'semantic', 'private', '{text}',"
        f" arrayMap(i -> toFloat32(if(i < {far} + number * {step}, -0.1, 0.1)), range(3072)),"
        f" arrayWithConstant(3072, toFloat32(0.1)), 'text-embedding-3-small', 3072, {version},"
        f" toDateTime(0), toDateTime(0), toDateTime(0) FROM numbers({count})"
    )


class _Recorded(LocalCH):
    """What each statement answered, beside the answer."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*EMBEDDINGS, *setup)
        self.answers: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append((sql, dict(params or {}), rows))
        return rows


async def _fact_read(
    monkeypatch: pytest.MonkeyPatch, vector_rows: int, *setup: str, **narrowed: Any
) -> tuple[str, dict[str, Any], list[str], str]:
    """The fact read of a bm25_hybrid search for `alpha` in a namespace whose kept count is
    `vector_rows`, against a bound of 10 rows: its statement, its parameters, its keys in
    the order read, and the statement on one line. The search reads the namespace whole
    unless `narrowed` names a filter."""
    monkeypatch.setattr(settings, "memory_search_bm25_codes_min_rows", 10)
    scan_ceiling._keep(("clickhouse", "ns"), vector_rows)
    ch = _Recorded(*setup)
    q = _q(
        query_vec=[0.1] * 3072,
        agent="*",
        query_text="alpha",
        search_mode="bm25_hybrid",
        execution_planes=["lexical"],  # the fact read and the lexical pool, no other leg
        **narrowed,
    )
    await vector_search(q, ch=ch)
    sql, params, rows = next(a for a in ch.answers if _FACT in a[0])
    lines = [ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")]
    return sql, params, [r["memory_key"] for r in rows], " ".join(" ".join(lines).split())


@pytest.fixture
def coded(codes_first_reads: None) -> None:
    """The deployment reads codes first and the last reading found the codes on the column."""
    codes_state.set_coded({f"{patch_parts.TABLE}.embedding"})


# One near row; then, all past 0.6: a token match, 60 rows that hold no token, and last a
# second token match. The read's LIMIT is 60.
_FAR_ROWS = (
    _rows(1, "beta", 384, "near"),
    _rows(1, "alpha", 1150, "held"),
    _rows(60, "gamma", 1152, "far"),
    _rows(1, "alpha", 1920, "past"),
)
# 150 rows, every distance its own. Within 0.6: 20 rows without a token and 10 with one.
# Past 0.6: 30 token matches among 90 rows without one. The predicate keeps 60 rows, the
# read's LIMIT, and 30 of them lie past the 60 nearest rows of the namespace.
_MIXED_ROWS = (
    _rows(20, "beta", 3, "near", 10),
    _rows(10, "alpha", 400, "nearheld", 10),
    _rows(30, "alpha", 1000, "farheld", 30),
    _rows(90, "gamma", 995, "far", 10),
)
# Rows without a token that a set of bare keys, or of versions FINAL drops, would let in:
# one key near for one user and far for another, and a key whose second version, in a
# second part, moved far. A token match beside them.
_IDENTITIES = (
    _rows(1, "beta", 384, "same", user="u"),
    _rows(1, "beta", 1920, "same", user="v"),
    _rows(1, "beta", 384, "moved", version=1),
    _rows(1, "beta", 1920, "moved", version=2),
    _rows(1, "alpha", 1150, "held"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup",
    [
        # 70 rows within 0.05 that hold no token, and a token match at 1.25: near rows fill
        # the LIMIT
        (_rows(70, "beta", 0, "near"), _rows(1, "alpha", 1920, "token")),
        # the far rows among the 60 nearest are dropped, and the token match past them is kept
        _FAR_ROWS,
        _MIXED_ROWS,
        _IDENTITIES,
    ],
    ids=[
        "near rows fill the limit",
        "a token match past the nearest rows",
        "mixed",
        "one key under two users, and a replaced version",
    ],
)
async def test_in_a_large_namespace_the_read_returns_the_rows_of_the_test_in_the_where(
    monkeypatch: pytest.MonkeyPatch, coded: None, setup: tuple[str, ...]
) -> None:
    _, _, in_where, one_test = await _fact_read(monkeypatch, 10, *setup)
    _, _, of_nearest, two_reads = await _fact_read(monkeypatch, 11, *setup)
    assert _IN_WHERE in one_test and _OF_THE_NEAREST not in one_test
    assert _IN_WHERE not in two_reads and _OF_THE_NEAREST in two_reads
    assert of_nearest == in_where and in_where


@pytest.mark.asyncio
async def test_the_fixtures_tell_a_wrong_form_apart(
    monkeypatch: pytest.MonkeyPatch, coded: None
) -> None:
    _, _, far, _ = await _fact_read(monkeypatch, 11, *_FAR_ROWS)
    assert far == ["near0000", "held0000", "past0000"]
    _, _, mixed, _ = await _fact_read(monkeypatch, 11, *_MIXED_ROWS)
    assert len(mixed) == 60
    assert {k.rstrip("0123456789") for k in mixed} == {"near", "nearheld", "farheld"}
    # 30 of the 60 rows lie past the namespace's 60 nearest: a read of those alone loses them
    assert sum(k.startswith("farheld") for k in mixed) == 30
    # the far row of the other user and the key's far second version are out
    _, _, identities, _ = await _fact_read(monkeypatch, 11, *_IDENTITIES)
    assert identities == ["same0000", "held0000"]


@pytest.mark.asyncio
async def test_a_narrowed_search_an_exact_read_and_a_plain_column_keep_the_test_in_the_where(
    monkeypatch: pytest.MonkeyPatch, coded: None
) -> None:
    whole = ["near0000", "held0000", "past0000"]
    # narrowed to one user: the read is that user's rows, however large the namespace
    _, _, keys, statement = await _fact_read(monkeypatch, 11, *_FAR_ROWS, user_id="u")
    assert keys == whole and _IN_WHERE in statement
    # a column that carries no codes: the flag serves nothing, and two reads would each
    # compute every row's distance
    codes_state.set_coded(set())
    _, _, keys, statement = await _fact_read(monkeypatch, 11, *_FAR_ROWS)
    assert keys == whole and _IN_WHERE in statement
    assert "vector_search_use_quantized_codes = 1" in statement
    # no codes at all: the sort computes every row's distance, with the test or without
    codes_state.set_coded({f"{patch_parts.TABLE}.embedding"})
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    _, _, keys, statement = await _fact_read(monkeypatch, 11, *_FAR_ROWS)
    assert keys == whole and _IN_WHERE in statement
    assert "vector_search_use_quantized_codes" not in statement


@pytest.mark.asyncio
async def test_in_a_large_namespace_the_read_takes_its_rows_from_the_codes(
    monkeypatch: pytest.MonkeyPatch, coded: None
) -> None:
    # 3,000 rows in one part, the nearest first in row order: the rows the codes shortlist
    # share a few granules, so this tells the two forms apart, not what a read saves
    setup = [*EMBEDDINGS, _rows(3000, "alpha", 0, "near")]
    one_test, one_params, in_where, _ = await _fact_read(monkeypatch, 10, *setup[2:])
    two_reads, two_params, of_nearest, _ = await _fact_read(monkeypatch, 11, *setup[2:])
    assert "vector_search_use_quantized_codes = 1" in one_test
    assert of_nearest == in_where and len(in_where) == 60
    # the distance in the WHERE is computed from the vector of all 3,000 rows; each of the
    # two reads ranks them by their codes and reads the vectors of its shortlist
    assert bytes_read(setup, two_reads, two_params) * 2 < bytes_read(setup, one_test, one_params)
