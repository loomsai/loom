"""A recording stand-in for `server.core.ch.CHClient`.

Reads are answered from routes matched against the SQL text, every call is
recorded, and a read no route answers fails the test with the statement
rather than returning an empty result that a wrong query would also get:

    ch = RecordingCH().on("FROM loom.memory", [{"memory_key": "k"}])
    ch.install(monkeypatch)
    ...
    assert ch.inserted("memory")[0]["memory_key"] == "k"
    assert "FINAL" in ch.statements("FROM loom.memory")[0].sql
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from clickhouse_connect.driver.common import ShowClickHouseErrors
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_connect.driver.external import ExternalData

Rows = list[dict[str, Any]]
Answer = Rows | Callable[[str, dict[str, Any]], Rows]


SERVER_URL = "http://db.invalid:8123"


def server_error(
    message: str,
    code: int = 395,
    *,
    body_code: int | None = None,
    with_header: bool = True,
    detail: ShowClickHouseErrors = True,
    retried: bool = False,
) -> DatabaseError:
    """A ClickHouse server error as the HTTP driver raises it: `message` after the
    server's `Code: <n>. DB::Exception: `, the code also in the exception-code header
    unless `with_header` is false. `detail` is the driver's `show_clickhouse_errors`."""
    # The driver's private builder, imported here so that a driver release moving it
    # breaks only the tests that build a server error.
    from clickhouse_connect.driver._backend.httpcommon import build_http_error

    body = f"Code: {code if body_code is None else body_code}. DB::Exception: {message}"
    header = str(code) if with_header else None
    return build_http_error(
        500, header, body, show_clickhouse_errors=detail, url=SERVER_URL, retried=retried
    )


def chdb_error(message: str, code: int = 395) -> DatabaseError:
    """A ClickHouse engine error as clickhouse-connect's chDB backend raises it (Loom
    Lite): the engine's `Code: <n>. DB::Exception: <message>`, with no driver prefix
    (`chdb_backend.ChdbBackend._wrap_exception`, which needs chdb-core to import)."""
    return DatabaseError(f"Code: {code}. DB::Exception: {message}", code=code)


@dataclass(frozen=True)
class Statement:
    kind: str  # query_one | query_all | raw_stream | execute | insert
    sql: str
    params: dict[str, Any]
    table: str | None = None
    rows: tuple[dict[str, Any], ...] = ()
    external_data: ExternalData | None = None


@dataclass
class _Route:
    needle: str | re.Pattern[str]
    answer: Answer
    times: int | None
    used: int = 0

    def matches(self, sql: str) -> bool:
        if self.times is not None and self.used >= self.times:
            return False
        if isinstance(self.needle, re.Pattern):
            return self.needle.search(sql) is not None
        return self.needle in sql

    def rows(self, sql: str, params: dict[str, Any]) -> Rows:
        self.used += 1
        rows = self.answer(sql, params) if callable(self.answer) else self.answer
        return [dict(r) for r in rows]


@dataclass
class RecordingCH:
    """`strict=False` answers an unrouted read with no rows instead of failing."""

    strict: bool = True
    calls: list[Statement] = field(default_factory=list)
    _routes: list[_Route] = field(default_factory=list)

    def on(
        self, needle: str | re.Pattern[str], answer: Answer, *, times: int | None = None
    ) -> RecordingCH:
        """Answer reads whose SQL contains `needle` (or matches the pattern).
        Routes are tried in the order added; `times` retires a route after that
        many answers, so a sequence of reads can get a sequence of answers."""
        self._routes.append(_Route(needle, answer, times))
        return self

    def _read(
        self,
        kind: str,
        sql: str,
        params: dict[str, Any] | None,
        external_data: ExternalData | None = None,
    ) -> Rows:
        params = dict(params or {})
        self.calls.append(Statement(kind, sql, params, external_data=external_data))
        for route in self._routes:
            if route.matches(sql):
                return route.rows(sql, params)
        if self.strict:
            head = " ".join(sql.split())[:300]
            known = [
                r.needle if isinstance(r.needle, str) else r.needle.pattern for r in self._routes
            ]
            raise AssertionError(f"unrouted {kind}: {head!r}; routes: {known}")
        return []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
        external_data: ExternalData | None = None,
        **_: Any,
    ) -> Rows:
        return self._read("query_all", sql, params, external_data)

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any] | None:
        rows = self._read("query_one", sql, params)
        return rows[0] if rows else None

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        """A read's rows as `FORMAT JSONEachRow` bytes, each row split across two
        chunks, so a reader that assumes whole lines per chunk fails."""
        rows = self._read("raw_stream", sql, params)

        async def chunks() -> AsyncIterator[bytes]:
            for row in rows:
                line = (json.dumps(row) + "\n").encode()
                yield line[: len(line) // 2]
                yield line[len(line) // 2 :]

        yield chunks()

    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
        external_data: ExternalData | None = None,
        form_params: bool = False,
        **_: Any,
    ) -> None:
        self.calls.append(
            Statement("execute", sql, dict(params or {}), external_data=external_data)
        )

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        *,
        required_columns: frozenset[str] = frozenset(),
        **_: Any,
    ) -> None:
        self.calls.append(
            Statement("insert", "", {}, table=table, rows=tuple(dict(r) for r in rows))
        )

    def statements(self, needle: str = "", *, kind: str | None = None) -> list[Statement]:
        """The recorded reads and executes whose SQL contains `needle`."""
        return [
            s
            for s in self.calls
            if s.kind != "insert" and needle in s.sql and (kind is None or s.kind == kind)
        ]

    def inserted(self, table: str) -> list[dict[str, Any]]:
        """Every row inserted into `table` (with or without the `loom.` prefix)."""
        names = {table, table.removeprefix("loom."), f"loom.{table.removeprefix('loom.')}"}
        return [r for s in self.calls if s.kind == "insert" and s.table in names for r in s.rows]

    def unused_routes(self) -> Sequence[str]:
        """Routes that answered nothing: the code no longer issues that read."""
        return [
            r.needle if isinstance(r.needle, str) else r.needle.pattern
            for r in self._routes
            if r.used == 0
        ]

    def install(self, monkeypatch: pytest.MonkeyPatch, *also: str) -> RecordingCH:
        """Serve `server.core.ch.get_client()` and any module that imported the name
        itself (`"server.memory.app.write"`)."""
        for target in ("server.core.ch", *also):
            monkeypatch.setattr(f"{target}.get_client", lambda: self)
        return self


class ConversationsCH:
    """loom.conversations for conversation.compact: answers every read with
    `rows` (none from the embeddings reconcile), and records each insert,
    by table, and each statement."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.inserted: list[dict[str, Any]] = []  # loom.conversations rows
        self.embedded: list[dict[str, Any]] = []  # loom.conversation_embeddings rows
        self.sql: list[str] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.sql.append(sql)
        # ClickHouse answers FINAL on a plain MergeTree with code 181.
        assert "loom.conversations FINAL" not in sql, "FINAL on plain MergeTree"
        # The embeddings reconcile's re-read finds no row left to reconcile.
        return [] if "FROM loom.conversation_embeddings FINAL" in sql else self.rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        return None  # the shared embedding cache reads it as a miss

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        (self.embedded if table == "loom.conversation_embeddings" else self.inserted).extend(rows)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        self.sql.append(sql)
        self.executed.append((sql, params or {}))


def identity_has_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The identity helper's slices (`server.memory.app.identity`) long enough that a
    loaded runner never cuts a gather against a fake: these tests check what it reads."""
    from server.settings import settings

    monkeypatch.setattr(settings, "latency_budget_multiplier", 100.0)


def namespace_identity(joins: dict[str, str], hidden: Sequence[str] = ()) -> Any:
    """The whole identity of a namespace whose map joins each mention of `joins` to its
    canonical and where a `not_entity` hides each of `hidden`, as
    `identity.namespace_mapping` answers it."""
    from datetime import UTC, datetime

    from server.memory.app.identity import EntityIdentity
    from server.memory.domain.entity_identity import (
        Decision,
        Facts,
        MapRow,
        clusters,
        decisions,
    )

    at = datetime(2026, 1, 1, tzinfo=UTC)
    made = [Decision(f"hide-{n}", "not_entity", n, "", "", "human:ana", at) for n in hidden]
    facts = Facts(forward={m: MapRow(m, c) for m, c in joins.items()}, decisions=decisions(made))
    names = {*joins, *joins.values(), *hidden}
    return EntityIdentity(
        "o", "n", facts=facts, by_name=clusters(facts, names), read=frozenset(names)
    )


def identity_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The identity helper's reads (`server.memory.app.identity`) answer no row: no map
    row, member, decision or degree, and no identity key in the window. Each name is its
    own entity, and a stub scripted for a read's own statements sees none of them."""
    from server.core import namespace_write_marks
    from server.memory.store import entity_identity

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return {}

    async def no_members(*_a: Any, **_kw: Any) -> tuple[dict[str, list[str]], set[str]]:
        return {}, set()

    async def no_rows(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def no_names(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    async def no_keys(*_a: Any, **_kw: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(entity_identity, "map_rows", nothing)
    monkeypatch.setattr(entity_identity, "namespace_joins", nothing)
    monkeypatch.setattr(entity_identity, "namespace_decisions", no_rows)
    monkeypatch.setattr(entity_identity, "degree", nothing)
    monkeypatch.setattr(entity_identity, "members_of", no_members)
    monkeypatch.setattr(entity_identity, "decisions_naming", no_rows)
    monkeypatch.setattr(entity_identity, "hidden_names", no_names)
    monkeypatch.setattr(namespace_write_marks, "identity_keys_within", no_keys)
