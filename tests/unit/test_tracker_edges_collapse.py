"""The tracker's link read on `clickhouse local`: rows of one (relation, from, to) are one
link whichever registered spelling the view wrote, each answered by its relation name, and
the read's row limit counts links."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain import relations
from server.settings import settings
from server.tracker.domain.contract import REL_BACKPORT_OF
from server.tracker.domain.item_ids import legacy_id
from server.tracker.domain.relation_names import RelationNames
from server.tracker.store import source as src
from server.tracker.store.source import base, contract_reports
from tests.unit import clickhouse_local
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS, REPO, DB = "acme", "tracker-acme", "acme/widgets", "tracker_record"
OURS = f"{REPO}#1"
_EDGES = f"""CREATE TABLE {DB}.edges (rel_type String, from_type String, to_type String,
    from_id UUID, to_id UUID, created_at DateTime64(3)) ENGINE = MergeTree
    ORDER BY (rel_type, from_id, to_id)"""
# the item tables: a graph read looks its own end up in them under the namespace's scope
_ITEMS = tuple(
    f"""CREATE TABLE {DB}.{table} (id UUID, source_id String, upstream_id String,
    is_private UInt8)
    ENGINE = ReplacingMergeTree ORDER BY id"""
    for table in ("github_issues", "github_prs")
) + (
    # with no report cached the source is taken to hold it: an item's rows are read with
    # its earlier refs
    f"""CREATE TABLE {DB}.item_aliases (source_id String, earlier_source_id String,
    moved_at DateTime) ENGINE = MergeTree ORDER BY source_id""",
)


def _pr(number: int) -> str:
    return str(legacy_id("github_pr", f"{REPO}#{number}"))


class _LocalGate:
    """The source gate over clickhouse-local: every statement runs after `setup`, and
    each read's rows are kept."""

    def __init__(self, *setup: str) -> None:
        self.setup = [f"CREATE DATABASE {DB}", *setup]
        self.reads: list[list[dict[str, Any]]] = []

    async def refresh_sources(self) -> None:
        return None

    def credential_configured(self, credential: str) -> bool:
        return True

    async def ensure_contract(self, cfg: Any) -> None:
        return None

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False

    async def relations(self, org: str, namespace: str) -> RelationNames:
        return RelationNames.of(relations.index(()))

    async def query_rows(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        rows = clickhouse_local.run(self.setup, sql, params)
        self.reads.append(rows)
        return rows


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch) -> None:
    src.reset_cache_for_tests()
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json({REPO: NS}, source="local", database=DB, org=ORG),
    )
    monkeypatch.setattr(
        settings, "tracker_credentials_json", tracker_credentials_json(source="local")
    )
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    # a local process per statement, with its table setup, takes seconds
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 120_000)
    monkeypatch.setattr(contract_reports, "cached", lambda credential: None)


async def test_rows_of_one_link_under_either_spelling_are_one_edge(monkeypatch) -> None:
    # 2,500 rows behind three links of #1: to #2 and #3, and from #4; each link is
    # written under both spellings the seed gives the backport relation
    froms, tos = [_pr(1), _pr(1), _pr(4)], [_pr(2), _pr(3), _pr(1)]
    gate = _LocalGate(
        _EDGES,
        f"""INSERT INTO {DB}.edges SELECT
                if(intDiv(number, 3) % 2 = 0, 'backports', 'backport_of'), 'github_pr', 'github_pr',
                arrayElement({froms}::Array(UUID), number % 3 + 1),
                arrayElement({tos}::Array(UUID), number % 3 + 1),
                toDateTime64('2026-01-01 00:00:00', 3) + number
            FROM numbers(2500)""",
        *_ITEMS,
        f"""INSERT INTO {DB}.github_prs VALUES ('{_pr(1)}', '{REPO}#1', '', 0),
                ('{_pr(2)}', '{REPO}#2', '', 0), ('{_pr(3)}', '{REPO}#3', '', 0),
                ('{_pr(4)}', '{REPO}#4', '', 0)""",
    )
    monkeypatch.setattr(base, "_gate", gate)
    edges = await src.TrackerSource(ORG, NS).edges_from(ORG, NS, [OURS], [REL_BACKPORT_OF])
    # the first read is our item's row, the second the links
    assert len(gate.reads[1]) == 3
    assert {r["relation"] for r in gate.reads[1]} == {REL_BACKPORT_OF}
    assert [(e["src_ref"], e["rel_type"], e["dst_ref"], e["direction"]) for e in edges] == [
        (OURS, REL_BACKPORT_OF, f"{REPO}#2", "out"),
        (OURS, REL_BACKPORT_OF, f"{REPO}#3", "out"),
        (OURS, REL_BACKPORT_OF, f"{REPO}#4", "in"),
    ]


async def test_the_row_limit_counts_links(monkeypatch) -> None:
    # 5,000 rows behind 2,100 links from #1: the read stops at 2,000 links, not rows
    to = "toUUID(concat('00000000-0000-0000-0000-', leftPad(toString(number % 2100), 12, '0')))"
    gate = _LocalGate(
        _EDGES,
        f"""INSERT INTO {DB}.edges SELECT
                if(number % 2 = 0, 'backports', 'backport_of'), 'github_pr', 'github_pr',
                toUUID('{_pr(1)}'), {to}, toDateTime64('2026-01-01 00:00:00', 3)
            FROM numbers(5000)""",
        *_ITEMS,
        f"INSERT INTO {DB}.github_prs VALUES ('{_pr(1)}', '{REPO}#1', '', 0)",
    )
    monkeypatch.setattr(base, "_gate", gate)
    assert await src.TrackerSource(ORG, NS).edges_from(ORG, NS, [OURS], [REL_BACKPORT_OF]) == []
    links = gate.reads[1]
    assert len(links) == 2000
    assert len({(r["relation"], r["from_id"], r["to_id"]) for r in links}) == 2000
