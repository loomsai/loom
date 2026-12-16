"""The coverage SQL of legal holds on `clickhouse local`, against the production tables:
what a hold covers is read from each document's head, so every case runs on unmerged
versions and again after `OPTIMIZE TABLE loom.documents FINAL` folds them. The unit
fakes compute coverage in Python; here the statements run."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import legal_holds as d
from server.knowledge.domain.legal_holds import Target, target_key
from server.knowledge.store import legal_holds as store
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG = "acme"
# Every version in one month, so one partition holds them and OPTIMIZE FINAL folds them.
_DOCUMENTS = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://a1', 'A1', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://u2', 'U2', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 2, '2026-12-02 10:00:00',
   '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'Old', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'New', ['source:c'], 2, NULL, '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://free', 'Free', ['team'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://a', 'A', ['source:a'], 1, NULL, '2026-12-01 10:00:00')
"""
_ROWS, _ADDRESSES = 10, 8
# In team: H-7 on source a and docs://u2, H-9 on source b, H-11 on docs://a1, and H-5,
# whose newer version released its source c. In other: H-1 on source b only.
_HOLDS = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 7, 'active', 'M', [('source', 'a', 'id-a'), ('document', 'docs://u2', '')],
   'human:ana@acme.com', '2026-12-03 09:30:00', 1),
  ('acme', 'team', 9, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 11, 'active', 'M', [('document', 'docs://a1', '')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'active', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'released', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 2),
  ('acme', 'other', 1, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1)
"""
# Records a deferred deletion keeps: (namespace, address, the source that deleted it).
_RECORDS = (
    "CREATE TABLE loom.records (namespace String, source_uri String, source_name String) "
    "ENGINE = MergeTree ORDER BY tuple()"
)
_RECORD_ROWS = """
INSERT INTO loom.records VALUES
  ('team', 'docs://ab', ''), ('team', 'docs://a1', ''), ('team', 'docs://gone', ''),
  ('team', 'docs://u2', ''), ('team', 'docs://dropped', ''), ('team', 'docs://purged', 'a'),
  ('team', 'docs://purged-b', 'b')
"""
# H-7 lets go of its source a.
_LET_GO_A = {"h": 7, "gone": [target_key(Target("source", "a"))]}


@pytest.fixture
def ch(tmp_path: Path) -> clickhouse_local.KeptCH:
    db = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("documents"), clickhouse_local.ddl("legal_holds"), _RECORDS
    )
    for rows in (_DOCUMENTS, _HOLDS, _RECORD_ROWS):
        asyncio.run(db.execute(rows))
    return db


def _pairs(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(r["namespace"], r["source_uri"]) for r in rows}


async def _observe(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """Every coverage read over the fixture's rows."""
    held_ns = {"org": ORG, "held_ns": ["team", "other"]}
    team = {"org": ORG, "held_ns": ["team"]}
    covered_only_by_let_go = (
        f"SELECT namespace, source_uri FROM loom.records WHERE {d.covered_sql(d.LET_GO)} "
        f"AND NOT {d.covered_sql(d.AFTER)}"
    )
    page = await store.documents_page(ORG, "team", 9, after="", limit=10, ch=ch)  # type: ignore[arg-type]
    return {
        "held": _pairs(await ch.query_all(d.HELD_DOCUMENTS_SQL, held_ns)),
        "presence": await store.source_tags_of(
            ORG,
            "team",
            ["docs://dropped", "docs://gone", "docs://ab", "docs://none"],
            ch=ch,  # type: ignore[arg-type]
        ),
        "released": _pairs(await ch.query_all(d.released_sql(), team | _LET_GO_A)),
        "let_go": await store.let_go(ORG, "team", 7, _LET_GO_A["gone"], ch=ch),  # type: ignore[arg-type]
        "covered_only_by_let_go": _pairs(
            await ch.query_all(covered_only_by_let_go, team | _LET_GO_A)
        ),
        "by_source": await store.on_hold_by_source(ORG, ["team", "other"], ch=ch),  # type: ignore[arg-type]
        "page": [r["source_uri"] for r in page],
    }


EXPECTED = {
    # Every source tag of the head counts (other's docs://ab under a hold on b alone), a
    # tombstone is a head, and a newer version that dropped source:a is out, as is a
    # released hold's source c.
    "held": {
        ("team", "docs://ab"),
        ("team", "docs://a1"),
        ("team", "docs://u2"),
        ("team", "docs://gone"),
        ("other", "docs://ab"),
    },
    "presence": {
        "docs://dropped": (frozenset({"c"}), "New"),
        "docs://gone": (frozenset({"a"}), "Gone"),
        "docs://ab": (frozenset({"a", "b"}), "AB"),
    },
    # Removing source:a from H-7 lets go of its source:a documents but docs://u2, which
    # the hold still names.
    "released": {("team", "docs://ab"), ("team", "docs://a1"), ("team", "docs://gone")},
    # H-9 keeps docs://ab by its source:b tag, H-11 keeps docs://a1 by its address.
    "let_go": (3, {9: 1, 11: 1}),
    # A record covered by the let-go target alone, by head tag or by the source recorded.
    "covered_only_by_let_go": {("team", "docs://gone"), ("team", "docs://purged")},
    "by_source": {
        ("team", "source:a"): 4,
        ("team", "source:b"): 1,
        ("other", "source:a"): 1,
        ("other", "source:b"): 1,
    },
    "page": ["docs://ab"],
}


def _rows(ch: clickhouse_local.KeptCH) -> int:
    return int(asyncio.run(ch.query_one("SELECT count() AS n FROM loom.documents"))["n"])


def test_coverage_reads_the_head_before_and_after_the_versions_fold(
    ch: clickhouse_local.KeptCH,
) -> None:
    assert _rows(ch) == _ROWS  # every version unmerged
    assert asyncio.run(_observe(ch)) == EXPECTED
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert _rows(ch) == _ADDRESSES
    assert asyncio.run(_observe(ch)) == EXPECTED


def test_a_target_of_an_unknown_kind_fails_the_statement(ch: clickhouse_local.KeptCH) -> None:
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets, "
            "placed_by, placed_at, version) VALUES ('acme', 'team', 13, 'active', 'M', "
            "[('person', 'ana', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    with pytest.raises(AssertionError, match="legal hold target of an unknown kind"):
        asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, {"org": ORG, "held_ns": ["team"]}))
