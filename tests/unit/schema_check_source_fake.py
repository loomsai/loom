"""A scripted source for the schema-check tests: it answers the grant checks and the
two metadata reads by statement and records each one. It stands in for the client
`query_history_remote.connection` yields."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

_GRANT = re.compile(r"^CHECK GRANT SELECT\((.*)\) ON `([^`]*)`\.`([^`]*)`$")


class ScriptedSource:
    """`columns` is what the source holds: (database, table, column) to its live type.
    `grants` answers a table's grant check (1 unless set); `fail` raises at a stage
    (`connect`, `grants`, `tables`, `columns`); `delay_s` is slept before each
    answer."""

    def __init__(self, columns: dict[tuple[str, str, str], str] | None = None) -> None:
        self.columns = dict(columns or {})
        self.grants: dict[tuple[str, str], Any] = {}
        self.fail: dict[str, BaseException] = {}
        self.delay_s = 0.0
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.connections = 0
        self.registrations: list[dict[str, Any]] = []

    @asynccontextmanager
    async def connection(self, source: dict[str, Any]) -> AsyncIterator[ScriptedSource]:
        self.connections += 1
        self.registrations.append(source)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if "connect" in self.fail:
            raise self.fail["connect"]
        yield self

    def install(self, monkeypatch: Any) -> ScriptedSource:
        from server.knowledge.store import query_history_remote

        monkeypatch.setattr(query_history_remote, "connection", self.connection)
        return self

    async def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        sql, parameters = sql.strip(), parameters or {}
        self.sent.append((sql, parameters))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        grant = _GRANT.match(sql)
        if grant is not None:
            if "grants" in self.fail:
                raise self.fail["grants"]
            return SimpleNamespace(result_rows=[[self.grants.get((grant[2], grant[3]), 1)]])
        if "FROM system.tables" in sql:
            if "tables" in self.fail:
                raise self.fail["tables"]
            asked = {tuple(p) for p in parameters["pairs"]}
            held = {(d, t) for d, t, _ in self.columns}
            return SimpleNamespace(result_rows=sorted(asked & held))
        if "FROM system.columns" in sql:
            if "columns" in self.fail:
                raise self.fail["columns"]
            asked = {tuple(t) for t in parameters["triples"]}
            return SimpleNamespace(
                result_rows=[
                    (*key, self.columns[key]) for key in sorted(asked) if key in self.columns
                ]
            )
        raise AssertionError(f"the source received another statement: {sql}")

    def grant_checks(self) -> list[str]:
        return [sql for sql, _ in self.sent if sql.startswith("CHECK GRANT")]

    def metadata_reads(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sql, p) for sql, p in self.sent if not sql.startswith("CHECK GRANT")]
