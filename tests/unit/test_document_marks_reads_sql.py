"""The stale list's, worklist's, reminder's and inspect's reads of open marks, parse
records, anchors and mark events, run as real SQL on clickhouse-local: each sees a key's
newest version, filters a repository after FINAL, pages by its keyset and counts what it
names."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import copy_freshness
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.document_links import target_key
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view
from tests.unit.withheld_copies import SOURCE_ID

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

T0 = datetime(2026, 3, 1, 9, 0, 0)
MARK = "00000000-0000-4000-8000-0000000000{:02d}"
EDGE = "00000000-0000-4000-8000-0000000000e{}"


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(
        tmp_path,
        *(ddl(t) for t in ("document_open_marks", "document_mark_events", "document_parses")),
        *(ddl(t) for t in ("document_anchors", "documents")),
    )


async def _mark(
    ch: KeptCH,
    n: int,
    uri: str,
    *,
    namespace: str = "docs",
    section: str = "s",
    repos: tuple[str, ...] = ("r1",),
    opened: timedelta = timedelta(0),
    alarm: timedelta | None = timedelta(0),
    sorts_last: int = 0,
    returned_only: int = 0,
    state: str = "changed",
    cause: str = "code",
    closed: bool = False,
    version: int = 1,
) -> None:
    """One version of an open mark (`closed`: its tombstone)."""
    at = T0 + opened
    alarm_sql = "NULL" if alarm is None else f"toDateTime64('{T0 + alarm}', 3)"
    tomb = f"toDateTime64('{T0 + timedelta(days=60)}', 3)" if closed else "NULL"
    await ch.execute(
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, tombstoned_at, version) VALUES"
        f" ('acme', '{namespace}', '{uri}', '{section}', '{cause}', '{MARK.format(n)}',"
        f" ['Guide', '{section}'], {list(repos)}, '{state}', {sorts_last}, {returned_only},"
        f" toDateTime64('{at}', 3), {alarm_sql}, toDateTime64('{at}', 3), {tomb}, {version})"
    )


async def test_the_stale_page_orders_by_sorts_last_then_oldest_alarm_and_pages_by_keyset(
    ch: KeptCH,
) -> None:
    await _mark(ch, 1, "doc://b.md", alarm=timedelta(days=2))
    await _mark(ch, 2, "doc://a.md", alarm=timedelta(days=3))
    await _mark(ch, 3, "doc://a.md", section="t", alarm=timedelta(days=1))
    await _mark(ch, 4, "doc://moved.md", sorts_last=1, alarm=None)
    await _mark(ch, 5, "doc://closed.md", closed=True)
    first = await document_marks.stale_page(
        "acme", ["docs"], repo_id="", after=document_marks.STALE_START, limit=2, ch=ch
    )
    assert [(k.source_uri, k.marks, k.sorts_last) for k in first] == [
        ("doc://a.md", 2, False),
        ("doc://b.md", 1, False),
    ]
    # The oldest alarm of the document, not of its first mark.
    assert first[0].since == T0 + timedelta(days=1)
    last = first[-1]
    rest = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=(last.sorts_last, last.since, last.namespace, last.source_uri),
        limit=2,
        ch=ch,
    )
    # A mark with no alarm sorts by its opening, after every document that alarms.
    assert [(k.source_uri, k.sorts_last, k.since) for k in rest] == [("doc://moved.md", True, T0)]


async def test_a_repository_filter_reads_each_keys_newest_version(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", repos=("r1", "r2"))
    await _mark(ch, 2, "doc://b.md", repos=("r1",))
    # Its newest version no longer has an open part in r1.
    await _mark(ch, 2, "doc://b.md", repos=("r2",), version=2)
    page = await document_marks.stale_page(
        "acme", ["docs"], repo_id="r1", after=document_marks.STALE_START, limit=10, ch=ch
    )
    assert [k.source_uri for k in page] == ["doc://a.md"]
    term = document_marks.open_documents_term("acme", ["docs"], "r2")
    params: dict[str, Any] = {}
    sql = term(params)
    rows = await ch.query_all(
        f"SELECT DISTINCT source_uri FROM loom.document_open_marks WHERE {sql} ORDER BY source_uri",
        params,
    )
    assert [r["source_uri"] for r in rows] == ["doc://a.md", "doc://b.md"]
    assert await document_marks.repo_namespaces_page("acme", "r1", after="", ch=ch) == ["docs"]


async def test_a_repositorys_namespaces_hold_its_documents_decision_marks(ch: KeptCH) -> None:
    """A decision part names no repository: the namespace of a repository's own document
    marked only by a decision is still read for that repository, and no other's."""
    await _mark(ch, 1, "repo-doc:r1:docs/a.md", namespace="team", repos=(), cause="decision")
    await _mark(ch, 2, "repo-doc:r2:docs/b.md", namespace="other", repos=(), cause="decision")
    await _mark(ch, 3, "doc://c.md", namespace="docs")
    page = await document_marks.repo_namespaces_page("acme", "r1", after="", ch=ch)
    assert page == ["docs", "team"]


async def test_the_stale_page_takes_a_documents_term(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md")
    await _mark(ch, 2, "doc://b.md")
    term = documents_repo.addresses_term("mine", {("docs", "doc://b.md")})
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        uri_prefixes=["doc://"],
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://b.md"]


async def test_the_stale_page_keeps_the_property_filter(ch: KeptCH) -> None:
    """Fails when the stale_since page keeps a marked document whose current parse record
    lacks a pair of `property_equals`, or one whose record is behind its text, so the
    filter would keep other documents than the list by time keeps."""
    # (source_uri, the document's hash, its record's hash, the record's status)
    docs = [
        ("doc://a.md", "h-a", "h-a", "accepted"),
        ("doc://b.md", "h-b", "h-b", "draft"),
        ("doc://c.md", "h-c2", "h-c1", "accepted"),
    ]
    for n, (uri, sha, rec_sha, status) in enumerate(docs, start=1):
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
            f" content_sha256) VALUES ('acme', 'docs', '{uri}', 'text', 1, '{sha}')"
        )
        await ch.execute(
            "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
            f" content_sha256, properties, version) VALUES ('acme', 'docs', '{uri}', 1,"
            f" '{rec_sha}', map('status', '{status}'), 1)"
        )
        await _mark(ch, n, uri)
    term = documents_repo.documents_term(
        "acme",
        ["docs"],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals={"status": "accepted"},
        exclude_replaced=False,
        exclude=None,
    )
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://a.md"]


async def test_the_stale_page_leaves_out_a_document_a_live_replaces_edge_names(
    ch: KeptCH,
) -> None:
    """Fails when the stale_since page under `exclude_replaced` keeps a document a live
    replaces edge names, or leaves out one only an ended edge names, so the filter would
    keep other documents than the list by time keeps; or when the term needs a parameter
    of the statement it is nested in, so it reads nothing on its own."""
    ch.create(ddl("document_links"), ddl("document_link_targets"), view("document_link_targets_mv"))
    for n, uri in enumerate(("doc://a.md", "doc://b.md", "doc://c.md"), start=1):
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
            f" content_sha256) VALUES ('acme', 'docs', '{uri}', 'text', 1, 'h{n}')"
        )
        await _mark(ch, n, uri)
    # A document of another namespace replaces a.md; its edge naming b.md has ended.
    edges = [(1, "doc://a.md", 1, False), (2, "doc://b.md", 1, False), (2, "doc://b.md", 2, True)]
    for n, uri, version, ended in edges:
        tomb = f"toDateTime64('{T0}', 3)" if ended else "NULL"
        await ch.execute(
            "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
            " declared_by, target_namespace, target_uri, target_key, state, tombstoned_at,"
            f" version) VALUES ('acme', 'drafts', 'doc://new.md', 'replaces', '{EDGE.format(n)}',"
            f" 'field', 'docs', '{uri}', {target_key('acme', 'docs', uri)}, 'live', {tomb},"
            f" {version})"
        )
    term = documents_repo.documents_term(
        "acme",
        ["docs"],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals=None,
        exclude_replaced=True,
        exclude=None,
    )
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://b.md", "doc://c.md"]
    params: dict[str, Any] = {}  # only what the term binds
    sql = term(params)
    rows = await ch.query_all(
        f"SELECT source_uri FROM loom.documents WHERE {sql} ORDER BY source_uri", params
    )
    assert [r["source_uri"] for r in rows] == ["doc://b.md", "doc://c.md"]


async def test_counts_summary_and_states_leave_closed_marks_out(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", alarm=timedelta(days=4))
    await _mark(ch, 2, "doc://a.md", section="t", state="moved", alarm=timedelta(days=2))
    await _mark(ch, 3, "doc://b.md", state="returned", returned_only=1, alarm=None)
    await _mark(ch, 4, "doc://c.md", closed=True)
    counts = await document_marks.open_counts("acme", "docs", ["doc://a.md", "doc://c.md"], ch=ch)
    assert counts == {"doc://a.md": 2}
    assert await document_marks.open_summary("acme", "docs", ch=ch) == (
        3,
        T0 + timedelta(days=2),
    )
    assert await document_marks.namespace_states("acme", "docs", ch=ch) == {
        "code.changed": 1,
        "code.moved": 1,
        "code.returned": 1,
    }
    # The worklist leaves out a mark whose open parts are all back to the text.
    assert await document_marks.open_count("acme", "docs", 10, ch=ch) == 2
    assert await document_marks.open_count("acme", "docs", 1, ch=ch) == 1
    oldest = await document_marks.open_oldest("acme", "docs", 10, ch=ch)
    assert [(r["section_key"], r["worst_state"]) for r in oldest] == [
        ("t", "moved"),
        ("s", "changed"),
    ]


async def test_the_worklist_reads_leave_withheld_copies_out_before_the_limit(
    ch: KeptCH,
) -> None:
    """Fails when a withheld copy's marks are counted or take a place of the page: here
    they are the oldest, as many as the limit."""
    copy = assigned_uri(SOURCE_ID, "doc-1")
    for n in range(2):
        await _mark(ch, n + 1, copy, section=f"c{n}", alarm=timedelta(days=n))
    await _mark(ch, 3, "doc://a.md", alarm=timedelta(days=3))
    await _mark(ch, 4, "doc://b.md", alarm=timedelta(days=4))
    held = copy_freshness.Withheld(pairs=frozenset({("docs", SOURCE_ID)}))
    oldest = await document_marks.open_oldest("acme", "docs", 2, exclude=held.sql, ch=ch)
    assert [r["source_uri"] for r in oldest] == ["doc://a.md", "doc://b.md"]
    assert await document_marks.open_count("acme", "docs", 10, exclude=held.sql, ch=ch) == 2
    # Unexcluded, the copy's marks come first and count.
    every = await document_marks.open_oldest("acme", "docs", 2, ch=ch)
    assert [r["source_uri"] for r in every] == [copy, copy]
    assert await document_marks.open_count("acme", "docs", 10, ch=ch) == 4


async def test_the_trend_reads_one_repositorys_events_per_day(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", repos=("r1",))
    await ch.execute(
        "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
        " mark_id, at, cause, event, opened_at) VALUES"
        f" ('acme', 'r1', '2026-03-02', 'docs', 'doc://a.md', '{MARK.format(1)}',"
        f" '2026-03-02 10:00:00', 'code', 'opened', '2026-03-02 10:00:00'),"
        f" ('acme', 'r1', '2026-03-03', 'docs', 'doc://z.md', '{MARK.format(9)}',"
        f" '2026-03-03 10:00:00', 'code', 'closed', '2026-03-01 10:00:00'),"
        f" ('acme', 'r2', '2026-03-03', 'docs', 'doc://y.md', '{MARK.format(8)}',"
        f" '2026-03-03 10:00:00', 'code', 'opened', '2026-03-03 10:00:00'),"
        f" ('acme', 'r1', '2026-03-03', 'other', 'doc://x.md', '{MARK.format(7)}',"
        f" '2026-03-03 10:00:00', 'code', 'opened', '2026-03-03 10:00:00')"
    )
    assert await document_marks.repo_open_count("acme", ["docs"], "r1", ch=ch) == 1
    events = await document_marks.daily_events(
        "acme", ["docs"], "r1", first=date(2026, 3, 1), last=date(2026, 3, 3), ch=ch
    )
    assert events == {date(2026, 3, 2): (1, 0), date(2026, 3, 3): (0, 1)}
    # The namespaces the trend reads: those with an event of the repository in the days.
    pages = [
        await document_marks.event_namespaces_page(
            "acme", "r1", first=date(2026, 3, 1), last=last, after=after, ch=ch
        )
        for last, after in ((date(2026, 3, 3), ""), (date(2026, 3, 3), "docs"), (T0.date(), ""))
    ]
    assert pages == [["docs", "other"], ["other"], []]
    # No namespace, no read.
    assert await document_marks.repo_open_count("acme", [], "r1", ch=None) == 0
    assert (
        await document_marks.daily_events("acme", [], "r1", first=T0.date(), last=T0.date()) == {}
    )


async def test_repos_of_namespaces_and_anchor_totals(ch: KeptCH) -> None:
    await ch.execute(
        "INSERT INTO loom.document_parses (org, namespace, source_uri, repo_ids, version)"
        " VALUES ('acme', 'docs', 'doc://a.md', ['r1', 'r2'], 1),"
        " ('acme', 'docs', 'doc://b.md', ['r1'], 1), ('acme', 'other', 'doc://c.md', ['r3'], 1)"
    )
    assert await document_parses.repos_of_namespaces("acme", ["docs"], ch=ch) == ["r1", "r2"]
    # a cut list keeps the first by id, the same at every read
    assert await document_parses.repos_of_namespaces("acme", ["docs"], limit=1, ch=ch) == ["r1"]
    await ch.execute(
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, channel, state, tracks, version) VALUES"
        " ('acme', 'widgets', 'a.py', 'f', 'docs', 'doc://a.md', 'k1', 'inline', 'fresh', 1, 1),"
        " ('acme', 'widgets', 'b.py', 'g', 'docs', 'doc://a.md', 'k2', 'inline', 'changed', 1, 1),"
        " ('acme', '', '', '*', 'docs', 'doc://b.md', 'k3', 'automatic', 'unresolved', 0, 1),"
        " ('acme', 'secret', 'c.py', 'h', 'docs', 'doc://b.md', 'k4', 'inline', 'fresh', 1, 1)"
    )
    rows = await document_anchors.totals("acme", "docs", ["widgets", ""], ch=ch)
    by = {(r["state"], r["channel"]): r for r in rows if not r["rolled"]}
    assert {k: (r["anchors"], r["tracking"]) for k, r in by.items()} == {
        ("fresh", "inline"): (1, 1),
        ("changed", "inline"): (1, 1),
        ("unresolved", "automatic"): (1, 0),
    }
    (rolled,) = [r for r in rows if r["rolled"]]
    assert (rolled["anchors"], rolled["documents"]) == (3, 2)
