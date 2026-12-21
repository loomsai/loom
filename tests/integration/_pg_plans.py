"""How Postgres plans a statement the server sent, for tests that pin how a read reaches
its rows: the statement is recorded as sent, then prepared again from its arguments and
run under EXPLAIN ANALYZE, with the custom plan or the generic one a cached statement may
move to."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import pg

# A statement as the server sent it: its SQL and its arguments.
Statement = tuple[str, tuple[Any, ...]]


def record_statements(conn: Any, monkeypatch: pytest.MonkeyPatch) -> list[Statement]:
    """The statements `pg.fetch` sends from now on, each run on `conn`."""
    sent: list[Statement] = []

    async def _record(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return await conn.fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", _record)
    return sent


def _literal(value: str | int | datetime | Sequence[Any]) -> str:
    """`value` as a SQL literal: text, a boolean, a bigint, a timestamptz, or an array of
    text or of bigint."""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bool):  # before int, which bool is
        return str(value).lower()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, datetime):
        return f"'{value.isoformat()}'::timestamptz"
    if value and isinstance(value[0], int):
        return f"ARRAY[{', '.join(str(v) for v in value)}]::bigint[]"
    return f"ARRAY[{', '.join(_literal(v) for v in value)}]::text[]"


def _type(value: str | int | datetime | Sequence[Any]) -> str:
    if isinstance(value, str):
        return "text"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "bigint"
    if isinstance(value, datetime):
        return "timestamptz"
    return "bigint[]" if value and isinstance(value[0], int) else "text[]"


async def plan_nodes(conn: Any, statement: Statement, plan: str) -> list[dict[str, Any]]:
    """Every node of the plan Postgres runs a sent `statement` with under `plan` (a
    `plan_cache_mode`), with its actual rows, loops and buffers, the root first. Its
    arguments may be text, booleans, bigints, timestamptz values, or arrays of text or of
    bigint."""
    sql, args = statement
    await conn.execute(f"SET plan_cache_mode = {plan}")
    await conn.execute(f"PREPARE q({', '.join(_type(a) for a in args)}) AS {sql}")
    (plan_json,) = await conn.fetchval(
        f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE q({', '.join(_literal(a) for a in args)})"
    )
    await conn.execute("DEALLOCATE q")
    # A generic plan keeps the parameters; a custom one has the values folded in. Postgres
    # 16 also numbers an InitPlan's outputs ("(returns $1)", read as $10 and the like),
    # which are not parameters.
    text = re.sub(r"\(returns [^)]*\)", "", json.dumps(plan_json))
    assert bool(re.search(r"\$1(?!\d)", text)) == (plan == "force_generic_plan")
    nodes, stack = [], [plan_json["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(node.get("Plans", []))
    return nodes


class _Planning:
    """A connection that plans each `fetchval` statement holding `marker` before it runs
    it, on the same connection and under the settings in force there."""

    def __init__(self, conn: Any, marker: str, plans: list[list[dict[str, Any]]]) -> None:
        self._conn, self._marker, self._plans = conn, marker, plans

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if self._marker in sql:
            self._plans.append(await plan_nodes(self._conn, (sql, args), "force_custom_plan"))
        return await self._conn.fetchval(sql, *args)


def plan_dedicated(monkeypatch: pytest.MonkeyPatch, marker: str) -> list[list[dict[str, Any]]]:
    """The custom plan of each statement holding `marker` that a `pg.dedicated` connection
    runs with `fetchval` from now on, in order, as `plan_nodes` answers it."""
    plans: list[list[dict[str, Any]]] = []
    dedicated = pg.dedicated

    @contextlib.asynccontextmanager
    async def _planning(**kw: Any) -> AsyncIterator[_Planning]:
        async with dedicated(**kw) as conn:
            yield _Planning(conn, marker, plans)

    monkeypatch.setattr(pg, "dedicated", _planning)
    return plans
