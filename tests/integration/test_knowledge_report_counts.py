"""The open-report reads against a real ClickHouse: a namespace's open reports counted by
kind with the oldest filing time, and the memory rows and documents they are about. Rows
are written through the store, each a whole report version; one case files and dismisses
a report through the handlers, in-process with auth off."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.knowledge.api.models_reports import (  # noqa: E402
    KnowledgeReportsSubmitInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import reports as reports_app  # noqa: E402
from server.knowledge.app.report_counts import (  # noqa: E402
    OpenReportCounts,
    ReportedTarget,
    ReportedTargets,
    open_report_counts,
    reported_targets,
)
from server.knowledge.store import reports as reports_store  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")
# Cases that seed or count ClickHouse report versions or statements, which the Postgres
# authority neither reads nor sends; tests/integration/test_pg_reports_writes.py covers its
# reads.
_CLICKHOUSE_VERSIONS = pytest.mark.skipif(pg.enabled(), reason="ClickHouse report versions")

NS = "reports"
OTHER_NS = "reports-other"
T0 = datetime(2026, 1, 5, 9, 30, 0, 123000)
ADDRESS = "docs/pricing.md"
COPY_A = "acl-0123456789abcdef01234567/11111111-1111-4111-8111-111111111111"
COPY_B = "acl-0123456789abcdef01234567/22222222-2222-4222-8222-222222222222"
CAP = 50


@pytest.fixture(autouse=True)
async def _ch_connected():
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _row(org: str, report_id: str, **kw: Any) -> dict[str, Any]:
    """An open `incorrect` report about the namespace's own document at `ADDRESS`."""
    return {
        "org": org,
        "namespace": NS,
        "agent": "claude-code",
        "user_id": "bob",
        "session_id": "s1",
        "report_id": report_id,
        "version": 1,
        "kind": "incorrect",
        "state": "open",
        "target_kind": "document",
        "target_key": ADDRESS,
        "target_version": 3,
        "target_sha256": "a" * 64,
        "target_copy": "",
        "problem": "The price changed.",
        "suggested_correction": "",
        "run_id": "",
        "evidence": [],
        "related": [],
        "reporter": "alice",
        "assignee": "",
        "reason": "",
        "reason_by": "",
        "resolution_revision": "",
        "resolution_kind": "",
        "resolution_key": "",
        "resolution_agent": "",
        "search": "",
        "resolution_action": "",
        "remove_what": "",
        "actor": "human:alice",
        "written_by": "alice",
        "source_class": "asserted",
        "created_at": T0,
        "updated_at": T0,
        **kw,
    }


def _memory(
    org: str, report_id: str, key: str, identity: tuple[str, str, str], **kw: Any
) -> dict[str, Any]:
    """A report about the memory row `identity` holds under `key`."""
    agent, user_id, session_id = identity
    return _row(
        org,
        report_id,
        target_kind="memory",
        target_key=key,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        **kw,
    )


def _no_target(org: str, report_id: str, **kw: Any) -> dict[str, Any]:
    """A missing-knowledge report that names nothing."""
    blank = {"target_kind": "", "target_key": "", "target_version": 0, "target_sha256": ""}
    return _row(org, report_id, kind="missing", **blank, **kw)


async def _store(*rows: dict[str, Any]) -> None:
    for row in rows:
        await reports_store.insert_version(row)


def _next(row: dict[str, Any], state: str, version: int = 2) -> dict[str, Any]:
    """The next version of `row` in `state`: every column carried forward, as the
    handlers write it, with a later `updated_at`."""
    return {**row, "version": version, "state": state, "updated_at": T0 + timedelta(hours=version)}


def _counts(got: OpenReportCounts) -> tuple[int, int, int]:
    return got.missing, got.incorrect, got.outdated


@_CLICKHOUSE_VERSIONS
async def test_resolved_and_dismissed_reports_are_not_counted() -> None:
    org = unique_org("reportc")
    missing = _no_target(org, "r-missing")
    incorrect = _row(org, "r-incorrect")
    outdated = _row(org, "r-outdated", kind="outdated")
    await _store(missing, incorrect, outdated)
    assert _counts(await open_report_counts(org, NS)) == (1, 1, 1)

    # A closed report still has its open first version in the table.
    await _store(_next(missing, "resolved"), _next(incorrect, "dismissed"))
    got = await open_report_counts(org, NS)
    assert _counts(got) == (0, 0, 1) and got.total == 1
    assert [t.newest_report_id for t in (await reported_targets(org, NS, CAP)).targets] == [
        "r-outdated"
    ]


@_CLICKHOUSE_VERSIONS
async def test_each_kind_is_counted_and_a_kind_with_no_open_report_is_zero() -> None:
    org = unique_org("reportc")
    await _store(
        _row(org, "r-1", state="taken", assignee="maria"),
        _row(org, "r-2", state="needs_evidence"),
        _row(org, "r-3", kind="outdated"),
    )
    got = await open_report_counts(org, NS)
    assert got == OpenReportCounts(missing=0, incorrect=2, outdated=1, remove=0, oldest_at=T0)
    assert got.total == 3


@_CLICKHOUSE_VERSIONS
async def test_the_oldest_open_report_is_served_and_none_is_none() -> None:
    org = unique_org("reportc")
    # No report, and a namespace nothing was written to: no time, not the epoch.
    assert await open_report_counts(org, NS) == OpenReportCounts(0, 0, 0, 0, None)

    filed_first = T0 - timedelta(days=2)
    old = _row(org, "r-old", created_at=filed_first, updated_at=filed_first)
    await _store(old, _next(old, "resolved"), _row(org, "r-new"))
    # The oldest report is closed, so it does not set the time.
    assert (await open_report_counts(org, NS)).oldest_at == T0

    # Reopened, it counts again with the time it was filed, not the time it changed.
    await _store({**_next(old, "open", version=3), "updated_at": T0 + timedelta(days=1)})
    got = await open_report_counts(org, NS)
    assert got.oldest_at == filed_first and got.incorrect == 2


async def test_a_filed_and_dismissed_report_moves_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("reportc")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    filed = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org, namespace=NS, agent="cli", kind="missing", problem="No refund policy."
        )
    )
    got = await open_report_counts(org, NS)
    assert _counts(got) == (1, 0, 0) and got.total == 1 and got.oldest_at is not None

    dismissed = await reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(
            org=org,
            namespace=NS,
            report_id=filed.report_id,
            action="dismiss",
            reason="The policy is in the handbook.",
        )
    )
    assert dismissed.state == "dismissed"
    assert await open_report_counts(org, NS) == OpenReportCounts(0, 0, 0, 0, None)


@_CLICKHOUSE_VERSIONS
async def test_another_namespace_s_reports_are_not_counted() -> None:
    org, other_org = unique_org("reportc"), unique_org("reportc")
    await _store(
        _row(org, "r-1"),
        # The same ids under another namespace and another org, and more beside them.
        _row(org, "r-1", namespace=OTHER_NS, kind="outdated", target_key="docs/b.md"),
        _row(org, "r-2", namespace=OTHER_NS, kind="outdated", target_key="docs/b.md"),
        _no_target(org, "r-3", namespace=OTHER_NS, created_at=T0 - timedelta(days=9)),
        _row(other_org, "r-1", kind="outdated", target_key="docs/c.md"),
        _no_target(other_org, "r-4", created_at=T0 - timedelta(days=9)),
    )
    assert await open_report_counts(org, NS) == OpenReportCounts(0, 1, 0, 0, T0)
    assert await reported_targets(org, NS, CAP) == ReportedTargets(
        (ReportedTarget("document", ADDRESS, "", "", "", 1, "r-1", False),), False
    )


@_CLICKHOUSE_VERSIONS
async def test_one_document_reported_by_three_people_is_one_target() -> None:
    org = unique_org("reportc")
    later = T0 + timedelta(minutes=1)
    shared, private = ("docs-bot", "-", "-"), ("docs-bot", "carol", "-")
    await _store(
        # Three reporters in three sessions; the last two filed in one millisecond.
        _row(org, "d-9", agent="cli", user_id="ann", session_id="s1", reporter="ann"),
        _row(org, "d-1", agent="ide", user_id="bea", session_id="s2", created_at=later),
        _row(
            org,
            "d-2",
            agent="web",
            user_id="cy",
            session_id="s3",
            kind="outdated",
            created_at=later,
        ),
        # One key under two row identities is two memory rows.
        _memory(org, "m-1", "policy/refunds", shared),
        _memory(org, "m-2", "policy/refunds", private),
        # Neither a missing-knowledge report that names a target nor a closed one lists it.
        _row(org, "x-1", kind="missing", target_key="docs/wanted.md"),
        _row(org, "x-2", state="resolved", target_key="docs/fixed.md"),
    )
    assert await reported_targets(org, NS, CAP) == ReportedTargets(
        (
            ReportedTarget("document", ADDRESS, "", "", "", 3, "d-2", False),
            ReportedTarget("memory", "policy/refunds", "docs-bot", "-", "-", 1, "m-1", False),
            ReportedTarget("memory", "policy/refunds", "docs-bot", "carol", "-", 1, "m-2", False),
        ),
        False,
    )


@_CLICKHOUSE_VERSIONS
async def test_a_mirrored_copy_is_a_target_without_an_address() -> None:
    org = unique_org("reportc")
    await _store(_row(org, "r-own"), _row(org, "r-mirrored", target_copy=COPY_A))
    assert await reported_targets(org, NS, CAP) == ReportedTargets(
        (
            ReportedTarget("document", ADDRESS, "", "", "", 1, "r-own", False),
            ReportedTarget("document", "", "", "", "", 1, "r-mirrored", True),
        ),
        False,
    )
    # The store's rows hold neither the address nor the copy of the mirrored document.
    rows = (await reports_store.open_on_targets(org, NS, CAP)).rows
    assert COPY_A not in repr(rows) and repr(rows).count(ADDRESS) == 1


@_CLICKHOUSE_VERSIONS
async def test_targets_are_ordered_by_open_reports_and_a_full_read_says_so() -> None:
    org = unique_org("reportc")
    await _store(
        _row(org, "b-1", target_key="docs/b.md"),
        _row(org, "a-1", target_key="docs/a.md"),
        _row(org, "a-2", target_key="docs/a.md", kind="outdated"),
        _row(org, "c-1", target_key="docs/c.md"),
        _row(org, "c-2", target_key="docs/c.md"),
        _row(org, "c-3", target_key="docs/c.md"),
    )
    got = await reported_targets(org, NS, 2)
    assert got.filled
    assert [(t.key, t.reports) for t in got.targets] == [("docs/c.md", 3), ("docs/a.md", 2)]
    whole = await reported_targets(org, NS, 3)
    assert not whole.filled and [t.key for t in whole.targets][2] == "docs/b.md"

    # Two copies that differ only in what the answer leaves out: their newest reports
    # order them, the same way in every call.
    await _store(
        _row(org, "m-2", namespace=OTHER_NS, target_copy=COPY_A),
        _row(org, "m-1", namespace=OTHER_NS, target_copy=COPY_B),
    )
    first = await reported_targets(org, OTHER_NS, CAP)
    assert [(t.newest_report_id, t.key, t.mirrored) for t in first.targets] == [
        ("m-1", "", True),
        ("m-2", "", True),
    ]
    assert await reported_targets(org, OTHER_NS, CAP) == first
    assert (await reported_targets(org, OTHER_NS, 1)).targets == first.targets[:1]


@_CLICKHOUSE_VERSIONS
async def test_counts_during_writes_never_exceed_the_reports_filed() -> None:
    """Eight writers file 24 reports each and close every second one while eight readers
    read both answers: no read counts more than was filed, and the last counts exactly
    what is left open."""
    org = unique_org("reportc")
    writers, each, kinds = 8, 24, ("missing", "incorrect", "outdated")
    filed = writers * each
    done = asyncio.Event()

    async def write(w: int) -> None:
        for i in range(each):
            row = _row(
                org,
                f"w{w}-{i:02d}",
                kind=kinds[i % 3],
                target_key=f"docs/{i % 4}.md",
                created_at=T0 + timedelta(seconds=i),
            )
            await reports_store.insert_version(row)
            if i % 2:
                await reports_store.insert_version(
                    _next(row, "resolved" if i % 4 == 1 else "dismissed")
                )

    async def read() -> int:
        reads = 0
        while True:
            # Sampled before the read: a reader's last read starts after the last write.
            finished = done.is_set()
            counts, listed = await asyncio.gather(
                open_report_counts(org, NS), reported_targets(org, NS, CAP)
            )
            assert min(_counts(counts)) >= 0 and counts.total <= filed
            assert all(t.reports >= 1 for t in listed.targets)
            assert sum(t.reports for t in listed.targets) <= filed and not listed.filled
            reads += 1
            if finished:
                return reads

    async def write_all() -> None:
        try:
            await asyncio.gather(*(write(w) for w in range(writers)))
        finally:
            done.set()

    results = await asyncio.gather(write_all(), *(read() for _ in range(writers)))
    assert all(reads >= 1 for reads in results[1:])

    # Per writer the 12 even reports stay open, four of each kind; the open `incorrect`
    # and `outdated` ones are about two documents, four each.
    left = writers * 4
    assert await open_report_counts(org, NS) == OpenReportCounts(left, left, left, 0, T0)
    last = await reported_targets(org, NS, CAP)
    assert [(t.key, t.reports) for t in last.targets] == [
        ("docs/0.md", left),
        ("docs/2.md", left),
    ]
