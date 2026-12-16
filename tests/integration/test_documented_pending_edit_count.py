"""The statements of the maintenance page that count proposals edited while pending,
run as the page holds them.

Versions are written straight into `loom.memory` (the history view copies each into
`loom.memory_versions`) and, for the Postgres form, into `loom.memory_revisions` of a
database the test creates, so the versions counted are exactly the ones listed here.
Every run is read-only: `readonly = 1` on ClickHouse, a `READ ONLY` transaction on
Postgres.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from tests.integration._documented_sql import read_only_statements
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

PAGE = "operations/maintenance.md"
HEADING = "Counting proposals edited while pending"
NS = "facts"
OTHER_NS = "other"
AGENT = "release-bot"

# (namespace, agent, key, versions in write order); a version is (status, text, pinned).
_Key = tuple[str, str, str, list[tuple[str, str, int]]]
EDITED_PINNED_AND_SINGLE: list[_Key] = [
    (
        NS,
        AGENT,
        "deploy_window",
        [("proposed", "A", 0), ("proposed", "B", 0), ("proposed", "C", 0)],
    ),
    (NS, AGENT, "standup_time", [("proposed", "A", 0), ("proposed", "A", 1)]),
    (NS, AGENT, "parking", [("proposed", "A", 0)]),
]
THE_REST: list[_Key] = [
    # Proposed again with other text after a rejection: the case the page says is overstated.
    (NS, AGENT, "badge_office", [("proposed", "A", 0), ("rejected", "A", 0), ("proposed", "B", 0)]),
    # A fact revised with no proposal.
    (NS, AGENT, "release_freeze", [("active", "A", 0), ("active", "B", 0)]),
    # Another identity's row of a key counted above.
    (NS, "docs-bot", "deploy_window", [("proposed", "A", 0)]),
    (OTHER_NS, AGENT, "deploy_window", [("proposed", "A", 0), ("proposed", "B", 0)]),
]
OTHER_ORG: list[_Key] = [
    (NS, AGENT, "deploy_window", [("proposed", "A", 0), ("proposed", "B", 0)]),
]


def _versions(org: str, keys: list[_Key]) -> list[dict[str, Any]]:
    """One row a version: the same identity, key and `memory_id`, a rising `version`, and
    the SHA-256 of its text."""
    at = datetime.now(UTC).replace(microsecond=0)
    stamp = time.time_ns()
    rows = []
    for namespace, agent, key, versions in keys:
        memory_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{namespace}/{agent}/{key}"))
        for status, text, pinned in versions:
            value = f"{key}: text {text}"
            rows.append(
                {
                    "org": org,
                    "namespace": namespace,
                    "agent": agent,
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": key,
                    "memory_id": memory_id,
                    "memory_type": "semantic",
                    "value": value,
                    "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
                    "version": stamp + len(rows),
                    "status": status,
                    "pinned": pinned,
                    "created_at": at,
                    "updated_at": at,
                    "actor": f"process:{agent}",
                    "source_class": "asserted",
                }
            )
    return rows


def _write(ch: Any, rows: list[dict[str, Any]]) -> None:
    """One insert a version, as a writer sends them, so the history view copies each."""
    for row in rows:
        ch.insert("loom.memory", [list(row.values())], column_names=list(row))


def _clickhouse_count(ch: Any, org: str, ns: str = NS) -> tuple[int, int]:
    statement = read_only_statements(PAGE, HEADING)[0]
    result = ch.query(statement, parameters={"org": org, "ns": ns}, settings={"readonly": 1})
    assert result.column_names == ("proposed_keys", "edited_while_pending")
    (row,) = result.result_rows
    return int(row[0]), int(row[1])


def test_the_pending_edit_count_counts_edited_proposals(ch_client: Any) -> None:
    """A proposal edited twice is one edited key, a pin of a pending proposal is no edit,
    and a proposal written once is counted as proposed."""
    org = unique_org("pending-edits")
    _write(ch_client, _versions(org, EDITED_PINNED_AND_SINGLE))
    assert _clickhouse_count(ch_client, org) == (3, 1)


def test_the_count_overstates_a_key_proposed_again_after_a_decision(ch_client: Any) -> None:
    """A key proposed again with other text after a rejection counts as edited, as the
    page says. A fact revised with no proposal counts nothing, another identity's row of a
    counted key is its own proposed key, and another namespace's or org's rows change
    nothing."""
    org, other_org = unique_org("pending-edits"), unique_org("pending-edits")
    _write(ch_client, _versions(org, EDITED_PINNED_AND_SINGLE + THE_REST))
    _write(ch_client, _versions(other_org, OTHER_ORG))
    assert _clickhouse_count(ch_client, org) == (5, 2)
    # The rows that must change nothing are stored: each scope answers for itself.
    assert _clickhouse_count(ch_client, org, OTHER_NS) == (1, 1)
    assert _clickhouse_count(ch_client, other_org) == (1, 1)


def test_an_empty_namespace_counts_nothing(ch_client: Any) -> None:
    org = unique_org("pending-edits")
    _write(ch_client, _versions(org, EDITED_PINNED_AND_SINGLE))
    assert _clickhouse_count(ch_client, org, "no-proposal-here") == (0, 0)


async def test_the_postgres_form_counts_the_same() -> None:
    """The journal form answers what the ClickHouse form answers for the same versions,
    two of them revisions with no typed columns, as a build that predates the columns
    wrote them."""
    import asyncpg

    org, other_org = unique_org("pending-edits"), unique_org("pending-edits")
    rows = _versions(org, EDITED_PINNED_AND_SINGLE + THE_REST) + _versions(other_org, OTHER_ORG)
    statement = read_only_statements(PAGE, HEADING)[1]
    assert ":'org'" in statement and ":'ns'" in statement
    statement = statement.replace(":'org'", "$1").replace(":'ns'", "$2")
    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            seqs: dict[tuple[str, str], int] = {}
            for r in rows:
                scope = (r["org"], r["namespace"])
                seqs[scope] = seqs.get(scope, 0) + 1
                payload = {k: r[k] for k in ("agent", "session_id", "memory_key", "status")}
                await conn.execute(
                    "INSERT INTO loom.memory_revisions (org, namespace, seq, user_id, memory_id, "
                    "version, content_sha256, actor, source_class, request_id, row, audit) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, '{}'::jsonb)",
                    *scope,
                    seqs[scope],
                    r["user_id"],
                    r["memory_id"],
                    r["version"],
                    r["content_sha256"],
                    r["actor"],
                    r["source_class"],
                    uuid.uuid4().hex,
                    json.dumps(payload),
                )
            # The only proposed version of one key and the second text of another lose
            # their typed columns. The trigger fires on `row` alone, so it refills none.
            stripped = await conn.execute(
                "UPDATE loom.memory_revisions SET agent = NULL, session_id = NULL, "
                "memory_key = NULL, status = NULL WHERE org = $1 AND namespace = $2 "
                "AND ((row->>'memory_key' = 'parking') OR (row->>'memory_key' = 'badge_office' "
                "AND version = (SELECT max(version) FROM loom.memory_revisions "
                "WHERE org = $1 AND namespace = $2 AND row->>'memory_key' = 'badge_office')))",
                org,
                NS,
            )
            assert stripped == "UPDATE 2"
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM loom.memory_revisions WHERE org = $1 "
                    "AND status IS NULL AND memory_key IS NULL AND row IS NOT NULL",
                    org,
                )
                == 2
            )
            async with conn.transaction(readonly=True):
                assert await conn.fetchval("SHOW transaction_read_only") == "on"
                answer = await conn.fetchrow(statement, org, NS)
                empty = await conn.fetchrow(statement, org, "no-proposal-here")
        finally:
            await conn.close()
    assert dict(answer) == {"proposed_keys": 5, "edited_while_pending": 2}
    assert dict(empty) == {"proposed_keys": 0, "edited_while_pending": 0}
