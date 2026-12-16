"""knowledge.inspect's living sections: the namespace's anchors by state and channel
and its open marks, each repository the caller reads with its check state and a 30-day
trend, the listed documents' marks, and a section whose read fails named in `skipped`
while the rest stands."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.api.models_inspect import InspectDocument
from server.knowledge.app import anchor_views, inspect_living, marks_read
from server.knowledge.app.marks_read import DocumentMarks, PageMarks
from server.knowledge.domain.check_rules import PRECISION_WINDOW_DAYS
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from tests.unit.test_marks_read import _check, _mark, _read

TODAY = date(2026, 3, 30)
NAMES = {"r1": "widgets", "r2": "secret"}


class _Reads:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scopes = ["r1", "r2", "r9"]
        self.scope_reads = 0
        self.trunks: list[list[str]] = []
        self.counted: list[tuple[list[str], str]] = []
        self.ops: list[str] = []
        patch = monkeypatch.setattr
        patch(document_parses, "repos_of_namespaces", self._scopes)
        patch(inspect_living, "repo_display_names", lambda _org: NAMES)
        patch(document_anchors, "totals", self._totals)
        patch(document_marks, "namespace_states", self._states)
        patch(marks_read, "marks_for", self._marks_for)
        patch(marks_read, "repo_namespaces", self._namespaces)
        patch(marks_read, "event_namespaces", self._event_namespaces)
        patch(document_marks, "repo_open_count", self._open)
        patch(document_marks, "daily_events", self._events)

    async def _scopes(self, org: str, namespaces: Any, **_: Any) -> list[str]:
        self.scope_reads += 1
        return list(self.scopes)

    async def _totals(self, org: str, namespace: str, cns: list[str]) -> list[dict[str, Any]]:
        self.trunks.append(cns)
        row = {"documents": 0, "rolled": 0}
        return [
            {**row, "state": "fresh", "channel": "inline", "anchors": 4, "tracking": 4},
            {**row, "state": "changed", "channel": "frontmatter", "anchors": 1, "tracking": 1},
            {"state": "", "channel": "", "anchors": 5, "tracking": 5, "documents": 2, "rolled": 3},
        ]

    async def _states(self, org: str, namespace: str) -> dict[str, int]:
        return {"code.changed": 2, "code.moved": 1}

    async def _marks_for(self, org: str, docs: Any, *, repos: Any = ()) -> PageMarks:
        assert list(docs) == []
        checks = {"r1": _check(), "r2": _check("r2", "secret")}  # r9: no such repository
        return PageMarks(
            org, {}, {"widgets": True, "secret": False}, checks, NAMES, {"r1": "acme/widgets"}
        )

    async def _namespaces(self, org: str, repo_id: str, *, op: str) -> list[str]:
        self.ops.append(op)
        return ["docs", "team"]

    async def _event_namespaces(self, org: str, repo_id: str, *, op: str, **_: Any) -> list[str]:
        self.ops.append(op)
        return ["docs", "team"]

    async def _open(self, org: str, namespaces: list[str], repo_id: str) -> int:
        self.counted.append((namespaces, repo_id))
        return 4

    async def _events(self, org: str, ns: Any, repo_id: str, *, first: date, last: date) -> Any:
        assert (first, last) == (TODAY - timedelta(days=29), TODAY)
        return {TODAY: (2, 1), TODAY - timedelta(days=3): (1, 0)}


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    return _Reads(monkeypatch)


def _namespaces() -> marks_read.MarkNamespaces:
    return marks_read.MarkNamespaces("acme", op="knowledge.inspect")


async def test_totals_by_state_and_channel(reads: _Reads) -> None:
    """Fails when the anchors are not counted in every scope's trunk and in none, or the
    total row is listed as a state."""
    totals = await inspect_living.anchor_totals("acme", "docs", reads.scopes)
    assert reads.trunks == [["", "secret", "widgets"]]
    assert totals.anchored_documents == 2
    assert [(a.state, a.channel, a.anchors) for a in totals.anchors] == [
        ("fresh", "inline", 4),
        ("changed", "frontmatter", 1),
    ]
    assert (totals.open_marks, totals.open_marks_by_state) == (
        3,
        {"code.changed": 2, "code.moved": 1},
    )


def test_trend_fills_thirty_days() -> None:
    """Fails when a day with no event is left out, or the open count of an earlier day is
    not worked back from today's."""
    days = inspect_living.trend(
        4,
        {TODAY: (2, 1), TODAY - timedelta(days=3): (1, 0)},
        first=TODAY - timedelta(29),
        last=TODAY,
    )
    assert len(days) == 30 and days[0].day == TODAY - timedelta(days=29) and days[-1].day == TODAY
    assert [(d.open, d.raised, d.cleared) for d in days[-4:]] == [
        (3, 1, 0),
        (3, 0, 0),
        (3, 0, 0),
        (4, 2, 1),
    ]
    assert days[0].open == 2


def test_trend_never_counts_below_zero() -> None:
    """Fails when a day reads a negative open count: past their caps, the open count and
    the events cover different namespaces, so the events can hold openings the count
    does not."""
    days = inspect_living.trend(1, {TODAY: (3, 0)}, first=TODAY - timedelta(1), last=TODAY)
    assert [(d.open, d.raised) for d in days] == [(0, 0), (1, 3)]


async def test_repositories_lists_only_readable_ones(reads: _Reads) -> None:
    """Fails when an unreadable or an unknown scope repository gets an entry, or the
    readable one's check state, counts or trend are missing."""
    (repo,) = await inspect_living.repositories("acme", reads.scopes, TODAY, _namespaces())
    assert repo.repo == "r1" and repo.open_marks == 4
    assert (repo.checked.name, repo.checked.code_namespace) == ("acme/widgets", "widgets")
    assert len(repo.trend) == 30 and repo.trend[-1].open == 4
    assert reads.counted == [(["docs", "team"], "r1")]
    assert reads.ops == ["knowledge.inspect"] * 2  # a cut list is noted under inspect


async def test_repositories_are_totalled_a_few_at_a_time(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect totals more than `REPOSITORY_CONCURRENCY` repositories at once:
    each holds statements on the process's ClickHouse slots, and a scope may name 200."""
    ids = [f"r{i:02d}" for i in range(3 * inspect_living.REPOSITORY_CONCURRENCY)]
    running = peak = 0

    async def page(org: str, docs: Any, *, repos: Any = ()) -> PageMarks:
        checks = {rid: _check(rid, f"cns-{rid}") for rid in ids}
        return PageMarks(org, {}, {f"cns-{rid}": True for rid in ids}, checks, {})

    async def totals(org: str, view: Any, today: date, namespaces: Any) -> str:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return view.repo_id

    monkeypatch.setattr(marks_read, "marks_for", page)
    monkeypatch.setattr(inspect_living, "_repository", totals)
    assert await inspect_living.repositories("acme", ids, TODAY, _namespaces()) == ids
    assert peak == inspect_living.REPOSITORY_CONCURRENCY


async def test_repository_totals_reuse_the_namespaces_the_flag_precision_read(
    reads: _Reads,
) -> None:
    """Fails when a report's repository totals read a repository's mark namespaces again
    after its document check read them over the precision window."""
    shared = _namespaces()
    since = TODAY - timedelta(days=PRECISION_WINDOW_DAYS)
    await shared.of("r1", first=since, last=TODAY)
    (repo,) = await inspect_living.repositories("acme", reads.scopes, TODAY, shared)
    assert repo.open_marks == 4 and len(repo.trend) == 30
    assert reads.ops == ["knowledge.inspect"] * 2  # the check's two reads, none after


async def test_repository_totals_leave_out_namespaces_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a repository's open marks or trend count a namespace the caller cannot
    read, or the trend leaves out a namespace whose marks in it all closed in the days
    (marks fixed this month must show the days they were cleared)."""
    held = {"docs": 3, "secret": 7}  # open code marks in r1 now
    events = {  # day -> (opened, closed), per namespace
        "docs": {TODAY: (1, 0)},
        "fixed": {TODAY - timedelta(days=2): (0, 2)},
        "secret": {TODAY: (5, 5)},
    }

    async def open_page(org: str, repo_id: str, *, after: str) -> list[str]:
        return [ns for ns in sorted(held) if ns > after]

    async def event_page(org: str, repo_id: str, *, after: str, **_: Any) -> list[str]:
        return [ns for ns in sorted(events) if ns > after]

    async def count(org: str, namespaces: list[str], repo_id: str) -> int:
        return sum(held[ns] for ns in namespaces)

    async def daily(org: str, namespaces: list[str], repo_id: str, **_: Any) -> Any:
        days: dict[date, tuple[int, int]] = {}
        for ns in namespaces:
            for day, (raised, cleared) in events[ns].items():
                was = days.get(day, (0, 0))
                days[day] = (was[0] + raised, was[1] + cleared)
        return days

    async def reach(org: str, namespace: str, role: Any) -> bool:
        return namespace != "secret"

    async def page(org: str, docs: Any, *, repos: Any = ()) -> PageMarks:
        return PageMarks(org, {}, {"widgets": True}, {"r1": _check()}, NAMES)

    patch = monkeypatch.setattr
    patch(document_marks, "repo_namespaces_page", open_page)
    patch(document_marks, "event_namespaces_page", event_page)
    patch(document_marks, "repo_open_count", count)
    patch(document_marks, "daily_events", daily)
    patch(marks_read, "current_auth", lambda: None)
    patch(marks_read, "row_reach", reach)
    patch(marks_read, "marks_for", page)
    (repo,) = await inspect_living.repositories("acme", ["r1"], TODAY, _namespaces())
    assert repo.open_marks == 3
    assert [(d.open, d.raised, d.cleared) for d in repo.trend[-4:]] == [
        (4, 0, 0),
        (2, 0, 2),
        (2, 0, 0),
        (3, 1, 0),
    ]


async def test_listed_documents_carry_marks_read_with_their_owner_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the listed documents' marks need the list rows (preview and chunk
    counts) to word their notes, or a deleted document gets anchors or marks."""

    async def owners(org: str, keys: Any) -> list[dict[str, Any]]:
        row = {
            "superseded_at": None,
            "tags": [],
            "actor": "user:ada",
            "format": "",
            "protected_by": "",
        }
        return [{**row, "namespace": ns, "source_uri": uri} for ns, uri in keys]

    async def list_rows(*_: Any, **__: Any) -> Any:
        raise AssertionError("the list rows are not read")

    async def page(org: str, keys: Any, **_: Any) -> PageMarks:
        docs = {k: DocumentMarks(k, None, (_read(_mark()),), ()) for k in keys}
        return PageMarks(org, docs, {"widgets": True}, {"r1": _check()}, NAMES)

    async def anchors(org: str, namespace: str, uris: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(documents_repo, "owner_rows_at", owners)
    monkeypatch.setattr(documents_repo, "list_rows_at", list_rows)
    monkeypatch.setattr(marks_read, "marks_for", page)
    monkeypatch.setattr(anchor_views, "documents_served", anchors)
    at = datetime(2026, 3, 1)
    live, gone = (
        InspectDocument(
            source_uri=uri,
            title=uri,
            format="(none)",
            source_scheme="doc",
            version=1,
            revision=1,
            ingested_at=at,
            deleted_at=deleted,
        )
        for uri, deleted in (("doc://live.md", None), ("doc://gone.md", at))
    )
    await inspect_living.document_living(
        "acme", "docs", [live, gone], lambda: inspect_living.agent_rules("acme", "docs")
    )
    assert live.marks is not None and [m.state for m in live.marks] == ["changed"]
    assert live.anchors == [] and (gone.anchors, gone.marks) == (None, None)


async def test_failed_section_lands_in_skipped(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a living section whose read fails fails the report or is not named in
    `skipped` with its fields left null."""
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.app import inspect as ki

    async def broken(*_: Any) -> Any:
        raise RuntimeError("the anchor table is away")

    monkeypatch.setattr(inspect_living, "anchor_totals", broken)
    run = ki._Inspect(KnowledgeInspectInput(org="acme", namespace="docs"))
    anchors, repositories = await run.living([], TODAY)
    assert anchors.anchored_documents is None and anchors.open_marks is None
    assert [r.repo for r in repositories] == ["r1"]
    assert run.skipped == ["anchors: RuntimeError"]


async def test_the_scope_is_read_once_for_both_totals(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the anchors and repositories sections each read the repositories the
    namespace's records are scoped to, or a failed read is not named in both sections'
    `skipped`."""
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.app import inspect as ki

    asked = KnowledgeInspectInput(org="acme", namespace="docs")
    anchors, repositories = await ki._Inspect(asked).living([], TODAY)
    assert reads.scope_reads == 1
    assert anchors.anchored_documents == 2 and [r.repo for r in repositories] == ["r1"]

    async def broken(*_: Any) -> Any:
        raise RuntimeError("the parse table is away")

    monkeypatch.setattr(document_parses, "repos_of_namespaces", broken)
    run = ki._Inspect(asked)
    anchors, repositories = await run.living([], TODAY)
    assert (anchors.anchored_documents, repositories) == (None, [])
    assert sorted(run.skipped) == ["anchors: RuntimeError", "repositories: RuntimeError"]
