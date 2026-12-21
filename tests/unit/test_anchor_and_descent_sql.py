"""The anchor pool's and digest descent's statements, run on clickhouse-local against the
real `loom.memory_embeddings`: rows that hold one value tie on distance, and are taken in row
order however the parts are read; the anchor pool's read keeps no more rows than its pool
has, exact and codes first."""

from __future__ import annotations

import pytest

from server.memory.app.search.sql import anchor_pool_sql, digest_descent_sql
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, VECTOR, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture(autouse=True)
def _exact_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads are exact unless a test asks for `codes_first_reads`."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


def _row(user: str, session: str, key: str = "user_city", scope: str = "private") -> str:
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version) VALUES ('o', 'n', 'a',"
        f" '{user}', '{session}', '{key}', 'semantic', '{scope}', 'Lives in Berlin', {VECTOR},"
        f" {VECTOR}, 'm', 3072, 1)"
    )


def _setup(*rows: str) -> list[str]:
    return [*EMBEDDINGS, *rows]


_POOL = {"org": "o", "qv": [0.1] * 3072, "limit": 3}


def test_the_anchor_pool_takes_tied_rows_in_row_order() -> None:
    rows = [_row("u", s) for s in ("s4", "s2", "s3", "s1")]
    got = run(
        _setup(*rows, _row("u", "s1", "user_location")),
        anchor_pool_sql("e.org = {org:String}", _POOL["limit"]),
        _POOL,
    )
    assert [(r["session_id"], r["memory_key"]) for r in got] == [
        ("s1", "user_city"),
        ("s1", "user_location"),
        ("s2", "user_city"),
    ]


def test_codes_first_the_anchor_pool_returns_its_rows_nearest_first_ties_in_row_order(
    codes_first_reads: None,
) -> None:
    statement = anchor_pool_sql("e.org = {org:String}", _POOL["limit"])
    assert "vector_search_use_quantized_codes = 1" in statement and "WITH TIES" not in statement
    rows = [_row("u", s) for s in ("s4", "s2", "s3", "s1")]
    got = run(_setup(*rows, _row("u", "s1", "user_location")), statement, _POOL)
    # three of the five rows that hold the value: which three is the read's choice,
    # their order is row order
    served = [(r["session_id"], r["memory_key"]) for r in got]
    assert len(served) == 3 and served == sorted(served)
    assert set(served) <= {(s, "user_city") for s in ("s1", "s2", "s3", "s4")} | {
        ("s1", "user_location")
    }
    assert len({r["similarity"] for r in got}) == 1 and "distance" not in got[0]


# 15,000 sessions hold one key with one value: every row ties on distance.
_TIED_ROWS = 15_000
_TIED = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
    " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
    " embedding_model, embedding_dim, version) SELECT 'o', 'n', 'a', 'u',"
    " concat('s', leftPad(toString(number), 5, '0')), 'user_city', 'semantic', 'private',"
    " repeat('x', 1900), arrayWithConstant(3072, toFloat32(0.1)),"
    f" arrayWithConstant(3072, toFloat32(0.1)), 'm', 3072, 1 FROM numbers({_TIED_ROWS})"
)
# A sort that keeps the pool's 30 rows stays far under this; one that holds every tied row
# with its 1,900-byte excerpt does not fit.
_MEMORY = 32 * 1024 * 1024


def _capped(statement: str) -> str:
    """`statement` with a memory limit for the query."""
    if "SETTINGS" in statement:
        return f"{statement.rstrip()}, max_memory_usage = {_MEMORY}"
    return f"{statement.rstrip()} SETTINGS max_memory_usage = {_MEMORY}"


def test_the_anchor_pool_keeps_only_its_pool_of_many_tied_rows() -> None:
    got = run(
        _setup(_TIED),
        _capped(anchor_pool_sql("e.org = {org:String}", 30)),
        {**_POOL, "limit": 30},
    )
    assert [r["session_id"] for r in got] == [f"s{n:05d}" for n in range(30)]


def test_codes_first_the_anchor_pool_keeps_only_its_pool_of_many_tied_rows(
    codes_first_reads: None,
) -> None:
    statement = anchor_pool_sql("e.org = {org:String}", 30)
    assert "vector_search_use_quantized_codes = 1" in statement
    got = run(_setup(_TIED), _capped(statement), {**_POOL, "limit": 30})
    served = [r["session_id"] for r in got]
    assert len(served) == 30 and served == sorted(set(served))


def test_digest_descent_takes_tied_rows_in_row_order() -> None:
    # a shared row sorts after a private one in the table's key, so FINAL reads
    # `user_location` first; only the memory_key tiebreak puts `user_city` first
    rows = [_row("u1", "s1", "user_city", scope="shared"), _row("u1", "s1", "user_location")]
    got = run(
        _setup(*rows),
        digest_descent_sql("org = {org:String}"),
        {"org": "o", "qv": [0.1] * 3072, "k": 2},
    )
    assert [r["memory_key"] for r in got] == ["user_city", "user_location"]
