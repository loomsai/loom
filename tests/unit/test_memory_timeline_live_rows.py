"""memory.timeline serves live rows only: the latest version of a deleted row
keeps its vector (embedding_dim > 0), so the read must say tombstoned_at IS NULL,
and expired or retired rows stay out as they do on every other read."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.curation import fetch_timeline
from server.memory.app.identity import EntityIdentity
from tests.unit import clickhouse_local


class _CH:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append(sql)
        self.params = params or {}
        return []


def test_timeline_reads_only_live_served_rows() -> None:
    ch = _CH()
    asyncio.run(
        fetch_timeline(org="o", namespace="n", entities=["nate"], ch=ch, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    )
    [sql] = ch.sql
    assert "tombstoned_at IS NULL" in sql
    assert "(expires_at IS NULL OR expires_at > now())" in sql
    assert "status IN ('active', 'conflicted')" in sql


def test_timeline_entity_matches_every_spelling_a_row_can_hold() -> None:
    """A row an older version wrote says "toma"; one a writer kept plural says "repos".
    With no join in the namespace, the timeline's names are the asked name's spellings."""
    for name, spellings in (("Tomas", {"toma", "tomas"}), ("repo", {"repo", "repos"})):
        assert set(EntityIdentity("o", "n").matching(name)) == spellings


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_fact_that_ended_with_no_start_sits_at_its_end() -> None:
    """A fact that ended before it was written, with no start, happened at its end: the
    timeline orders and windows it there, not at its write. Fails when it sits at its
    write and a window around its end misses it."""
    from server.memory.app.curation import _EVENT_AT

    rows = clickhouse_local.run(
        [],
        f"""SELECT k, toString({_EVENT_AT}) AS at FROM values(
            'k String, valid_at Nullable(DateTime), valid_to Nullable(DateTime), created_at DateTime',
            ('ended', NULL, '2026-03-01 00:00:00', '2026-12-12 00:00:00'),
            ('stated', '2026-02-01 00:00:00', '2026-03-01 00:00:00', '2026-12-12 00:00:00'),
            ('undated', NULL, NULL, '2026-12-12 00:00:00'),
            ('ends_later', NULL, '2027-01-01 00:00:00', '2026-12-12 00:00:00'))
        ORDER BY k""",
    )
    assert {r["k"]: r["at"] for r in rows} == {
        "ended": "2026-03-01 00:00:00",
        "ends_later": "2026-12-12 00:00:00",
        "stated": "2026-02-01 00:00:00",
        "undated": "2026-12-12 00:00:00",
    }
    ch = _CH()
    asyncio.run(
        fetch_timeline(  # type: ignore[arg-type]
            org="o",
            namespace="n",
            entities=["x"],
            since=datetime(2026, 1, 1),
            until=datetime(2026, 4, 1),
            ch=ch,
            scope=WHOLE_NAMESPACE,
        )
    )
    assert ch.sql[0].count(_EVENT_AT) == 3
