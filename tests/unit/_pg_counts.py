"""A dedicated Postgres connection that answers the erasure census's and failover guard's
counts, for the tests of the steps that find a user's rows by the names they hold."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_pg

Asked = list[tuple[str, tuple[Any, ...]]]


class CountConn:
    """A dedicated connection that answers every count with 1 and records each, with the
    statements it sends and where its transactions begin and end."""

    def __init__(self) -> None:
        self.asked: Asked = []

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.asked.append((sql, args))
        return 1

    async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *args: Any, **_: Any) -> str:
        self.asked.append((sql, args))
        return ""

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.asked.append(("BEGIN", ()))
        yield
        self.asked.append(("COMMIT", ()))


def counting(monkeypatch: pytest.MonkeyPatch) -> CountConn:
    """The connection every `pg.dedicated` yields from now on, under the Postgres authority
    and with no report held."""
    conn = CountConn()

    @contextlib.asynccontextmanager
    async def _dedicated(**_: Any) -> AsyncIterator[CountConn]:
        yield conn

    async def _held(_conn: Any, org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", _dedicated)
    monkeypatch.setattr(steps_pg, "_held_reports", _held)
    return conn


def on_a_bitmap_read(count: str, *args: Any) -> Asked:
    """What a count of a user's rows by a name they hold sends: `count` alone in a
    transaction, under the settings that force a bitmap read of an index."""
    return [("BEGIN", ()), (steps_pg._BITMAP_READ, ()), (count, args), ("COMMIT", ())]
