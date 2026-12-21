"""The seams of the namespace registry's read tests: the statements each store was sent,
and the rows each answers. `install` puts them in place of the ClickHouse client's reads
and of the Postgres module's."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from server.core import ch, pg


def flat(sql: str) -> str:
    """`sql` with its whitespace collapsed, to compare statements by their words."""
    return " ".join(sql.split())


class Seams:
    """`ch` holds each ClickHouse statement, `params` its parameters and `sequential` whether
    it read with sequential consistency; `pg` each Postgres statement, and any Postgres
    connection a read opens another way. A Postgres read answers from `pg_answers` as a
    ClickHouse one does from `answers`, else `rows`. A ClickHouse read answers from
    `answers`, by the first fragment its statement holds: `query_all` with those rows,
    `query_one` with the first of them. `during_read` runs in each read, after a ClickHouse
    one took its answer."""

    def __init__(self) -> None:
        self.ch: list[str] = []
        self.params: list[dict[str, Any]] = []
        self.sequential: list[bool] = []
        self.pg: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.answers: dict[str, list[dict[str, Any]]] = {}
        self.pg_answers: dict[str, list[dict[str, Any]]] = {}
        self.during_read: Callable[[], None] = lambda: None

    def registry_reads(self) -> list[str]:
        return [sql for sql in self.ch if "loom.namespaces" in sql]

    def sent(self, sql: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.ch.append(sql)
        self.params.append(dict((args[0] if args else None) or kwargs.get("params") or {}))
        self.sequential.append(ch.sequential_reads_active())

    def answer(self, sql: str) -> list[dict[str, Any]]:
        rows = _answer(self.answers, sql) or []
        self.during_read()
        return rows

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.pg.append(sql)
        self.during_read()
        answered = _answer(self.pg_answers, sql)
        return list(self.rows) if answered is None else answered

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.pg.append(sql)
        return len(self.rows) if "count(*)" in sql else bool(self.rows)

    async def pool(self) -> Any:
        self.pg.append("a Postgres connection")
        raise RuntimeError("no Postgres in this test")


def _answer(answers: dict[str, list[dict[str, Any]]], sql: str) -> list[dict[str, Any]] | None:
    for fragment, rows in answers.items():
        if fragment in sql:
            return list(rows)
    return None


def install(monkeypatch: pytest.MonkeyPatch) -> Seams:
    out = Seams()

    async def query_one(client: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        out.sent(sql, args, kwargs)
        rows = out.answer(sql)
        return rows[0] if rows else None

    async def query_all(client: Any, sql: str, *args: Any, **kwargs: Any) -> list[Any]:
        out.sent(sql, args, kwargs)
        return out.answer(sql)

    monkeypatch.setattr(ch.CHClient, "query_one", query_one)
    monkeypatch.setattr(ch.CHClient, "query_all", query_all)
    for name in ("fetch", "fetchrow", "fetchval"):
        monkeypatch.setattr(pg, name, getattr(out, name))
    monkeypatch.setattr(pg, "_pool_for_loop", out.pool)
    return out
