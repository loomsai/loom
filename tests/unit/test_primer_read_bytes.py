"""The session primer's listing (`reads.list_by_namespace` with `standing_only`, as
`context.pack` lists at session start) leaves refuted and set-aside rows out with a
predicate over the `memory_type` and `tags` it already reads: it selects no new column, and
on clickhouse-local a namespace of facts reads the same bytes as the same statement without
the predicate, and one holding kind rows at most 5% more."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.record_kinds import NOT_CURRENT_SQL
from server.memory.store import reads
from server.memory.store.rows import Identity
from tests.unit.clickhouse_local import CLICKHOUSE, bytes_read, ddl

IDENT = Identity(org="o", namespace="ns", agent="x")
PREDICATE = f" AND NOT {NOT_CURRENT_SQL}"


class _Recorded:
    """A client that records each statement and its parameters and returns no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> list:
        self.calls.append((sql, dict(params or {})))
        return []


async def _primer_statement(**kw: Any) -> tuple[str, dict[str, Any]]:
    ch = _Recorded()
    await reads.list_by_namespace(IDENT, scope=WHOLE_NAMESPACE, ch=ch, **kw)  # type: ignore[arg-type]
    (call,) = ch.calls
    return call


async def test_the_primer_leaves_not_current_rows_out_and_selects_no_new_column() -> None:
    primer, _ = await _primer_statement(standing_only=True)
    plain, _ = await _primer_statement()
    assert PREDICATE in primer and NOT_CURRENT_SQL not in plain
    assert primer.split("FROM", 1)[0] == plain.split("FROM", 1)[0]


# Row states a namespace holds: plain facts, and the kind states the filter tells apart.
FACT = ("semantic", ["source:x"])
KIND_STATES = [
    FACT,
    ("hypothesis", ["kind-status:refuted", "kind-status-by:writer"]),
    ("experiment", ["set-aside:priority", "set-aside-on:2026-12-14"]),
    ("hypothesis", ["kind-status:open"]),
    ("decision", ["decision", "decision:proposed"]),
]


def _seed(states: list[tuple[str, list[str]]]) -> str:
    """5,000 rows cycling through `states`, enough for the read to span granules."""
    values = ", ".join(
        f"('o', 'ns', 'x', '-', '-', 'k{i}', '{mtype}', '{json.dumps(f'fact number {i}')}', "
        f"{tags}, 1)"
        for i in range(5000)
        for mtype, tags in [states[i % len(states)]]
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_type, value, tags, version) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("states", "bound"), [([FACT], 1.0), (KIND_STATES, 1.05)])
async def test_the_not_current_filter_reads_no_more_bytes(
    states: list[tuple[str, list[str]]], bound: float
) -> None:
    """Fails when the filter reads a column the listing did not: a namespace of facts
    reads the same bytes, and one holding kind rows at most 5% more."""
    sql, params = await _primer_statement(standing_only=True)
    setup = [ddl("memory"), _seed(states)]
    filtered = bytes_read(setup, sql, params)
    unfiltered = bytes_read(setup, sql.replace(PREDICATE, ""), params)
    assert 0 < filtered <= unfiltered * bound
