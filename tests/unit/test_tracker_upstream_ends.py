"""The readers that compare an issue or PR row with an edge end, on `clickhouse local` over
a mapped team schema whose items carry upstream ids and whose links name their ends by
ref: a row's id follows its upstream id and an edge end is the id over its ref, so each
reader finds the links only by comparing the row's `source_id` form too."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.identity.domain import relations
from server.settings import settings
from server.tracker.domain import contract as rc
from server.tracker.domain import mapping as m
from server.tracker.domain.relation_names import RelationNames
from server.tracker.store import source as src
from server.tracker.store.source import base, contract_reports
from tests.unit import clickhouse_local
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS, REPO, DB = "acme", "tracker-acme", "acme/widgets", "team_record"
NOW = datetime.now(UTC).replace(microsecond=0, tzinfo=None)

LIVE = {
    f"{DB}.tickets": {
        "node": "String",
        "repo": "String",
        "n": "UInt32",
        "title": "String",
        "reason": "String",
        "opened": "DateTime64(3)",
    },
    f"{DB}.changes": {
        "node": "String",
        "repo": "String",
        "n": "UInt32",
        "title": "String",
        "merged": "UInt8",
        "closed": "DateTime64(3)",
        "author": "String",
    },
    f"{DB}.links": {
        "src": "String",
        "dst": "String",
        "src_type": "String",
        "dst_type": "String",
        "rel": "String",
        "at": "DateTime64(3)",
    },
}


def _mapping(*, upstream: bool) -> m.SourceMapping:
    ref = {"concat": ["repo", {"lit": "#"}, "n"]}
    node = {"upstream_id": "node"} if upstream else {}
    return m.parse(
        {
            "tables": {
                "github_issues": {
                    "source": f"{DB}.tickets",
                    "columns": {
                        "source_id": ref,
                        "number": "n",
                        "title": "title",
                        "state_reason": "reason",
                        "created_at": "opened",
                        **node,
                    },
                },
                "github_prs": {
                    "source": f"{DB}.changes",
                    "columns": {
                        "source_id": ref,
                        "pr_number": "n",
                        "title": "title",
                        "is_merged": "merged",
                        "closed_at": "closed",
                        "author": "author",
                        **node,
                    },
                },
                "edges": {
                    "source": f"{DB}.links",
                    "columns": {
                        "from_ref": "src",
                        "to_ref": "dst",
                        "from_type": "src_type",
                        "to_type": "dst_type",
                        "rel_type": "rel",
                        "created_at": "at",
                    },
                },
            }
        }
    )


def _at(days: int) -> str:
    return f"'{NOW - timedelta(days=days)}'"


def _issue(n: int, reason: str, days: int) -> str:
    return f"('I_{n}', '{REPO}', {n}, 'Issue {n}', '{reason}', {_at(days)})"


def _change(n: int) -> str:
    return f"('P_{n}', '{REPO}', {n}, 'Change {n}', 1, {_at(n)}, 'octo')"


def _link(src_type: str, src: int, rel: str, dst_type: str, dst: int) -> str:
    return f"('{REPO}#{src}', '{REPO}#{dst}', '{src_type}', '{dst_type}', '{rel}', {_at(1)})"


SETUP = [
    f"CREATE DATABASE {DB}",
    *(
        f"CREATE TABLE {table} ({', '.join(f'{c} {t}' for c, t in cols.items())}) ENGINE = Memory"
        for table, cols in LIVE.items()
    ),
    # #2 is a duplicate of #1; #3 was closed alone, and traced to #10
    f"INSERT INTO {DB}.tickets VALUES {_issue(1, 'completed', 30)}, "
    f"{_issue(2, 'duplicate', 10)}, {_issue(3, 'completed', 20)}",
    f"INSERT INTO {DB}.changes VALUES {_change(10)}, {_change(11)}, {_change(12)}",
    "INSERT INTO "
    f"{DB}.links VALUES "
    + ", ".join(
        [
            # a link written while #1 was private names its end by the private type
            _link("github_pr", 10, "fixes", "github_issue_private", 1),
            _link("github_issue", 2, "references", "github_issue", 1),
            _link("github_pr", 12, "reverts", "github_pr", 11),
            _link("github_issue", 3, "caused_by", "github_pr", 10),
        ]
    ),
]


class _LocalGate:
    """The source gate over clickhouse-local: every statement, rewritten onto the team's
    tables by the mapping, runs after `SETUP`."""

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
        return clickhouse_local.run(SETUP, sql, params)


@pytest.fixture(params=[True, False], ids=["upstream", "source_id"])
def tracker(request, monkeypatch: pytest.MonkeyPatch) -> src.TrackerSource:
    """The namespace's source, whose items' ids follow their upstream id, or, unmapped,
    their `source_id`: the answers are the same."""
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
    for budget in ("text", "bisect"):
        monkeypatch.setattr(settings, f"tracker_live_{budget}_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 120_000)
    report = rc.diff_mapped("local", DB, _mapping(upstream=request.param), LIVE)
    assert report.has_column("github_issues", "upstream_id") is request.param
    monkeypatch.setattr(contract_reports, "cached", lambda credential: report)
    monkeypatch.setattr(base, "_gate", _LocalGate())
    yield src.TrackerSource(ORG, NS)
    src.reset_cache_for_tests()


async def test_a_far_end_resolves_to_its_row(tracker) -> None:
    edges = await tracker.edges_from(ORG, NS, [f"{REPO}#1"])
    assert [(e["rel_type"], e["dst_kind"], e["dst_ref"], e["direction"]) for e in edges] == [
        ("fixes", "github_pr", f"{REPO}#10", "in"),
        ("references", "github_issue", f"{REPO}#2", "in"),
    ]


async def test_the_fixing_change_of_an_issue_is_found(tracker) -> None:
    (fix,) = await tracker.fix_prs_of_issue(ORG, NS, 1)
    assert fix["pr_number"] == 10 and fix["is_merged"] == 1
    fixes = await tracker.fix_prs_of_issues(ORG, NS, [(REPO, 1), (REPO, 3)])
    assert {key: [p["pr_number"] for p in prs] for key, prs in fixes.items()} == {(REPO, 1): [10]}


async def test_a_reverted_change_and_a_change_an_issue_names_are_labelled(tracker) -> None:
    outcomes = await tracker.merged_pr_outcomes(ORG, NS)
    assert {o["pr_number"]: (o["reverted"], o["caused"]) for o in outcomes} == {
        10: (0, 1),
        11: (1, 0),
        12: (0, 0),
    }


async def test_the_duplicate_fit_reads_the_pair_and_leaves_its_issues_out_of_the_negatives(
    tracker,
) -> None:
    gold = await tracker.duplicate_gold(ORG, NS)
    assert [(g["number"], g["targets"]) for g in gold] == [(2, [1])]
    since, until = NOW - timedelta(days=60), NOW
    negatives = await tracker.duplicate_negatives(ORG, NS, since=since, until=until)
    assert [n["number"] for n in negatives] == [3]


async def test_the_issue_a_duplicate_names_is_found(tracker) -> None:
    (dup,) = await tracker.duplicates_of(ORG, NS, number=1)
    assert (dup["source_id"], dup["rel_type"], dup["direction"]) == (
        f"{REPO}#2",
        "references",
        "in",
    )
