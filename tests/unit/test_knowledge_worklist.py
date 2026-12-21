"""The worklist's lister of open problem reports: the count is the knowledge plane's
one open-report count, the list is the oldest filed first under the limit, an entry
names an id, a kind, a state and a time and no word of the report, and a document's
address is named only for a document of the namespace itself that it still holds. Its
lister of the regression suites whose draft cases wait: one entry a suite, with the
suite's name, how many drafts it holds and when the oldest was filed, from one read
made under sequential reads. Its listers of stale sections and of the agents' document
drafts leave a withheld copy out of both the count and the page. Its lister of the Slack
channels waiting for their notice: one entry a channel, the longest waiting first, a
channel a confirmation settled left out before the next turn. The statements run against
ClickHouse in tests/integration/test_namespace_worklist.py."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch import sequential_reads_var
from server.core.errors import BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import copy_freshness, suite_stores
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.domain import sections
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.drafts import OpenCounts, OpenRow
from server.knowledge.domain.reports import OPEN_STATES, ReportPage
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import reports as reports_store
from server.memory.app import worklist as worklist_app
from server.memory.domain.worklist import KINDS, Caller, Entry
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH
from tests.unit.withheld_copies import withhold

FILED = datetime(2026, 1, 5, 9, 30)
# A WHERE term a store read takes as `exclude`.
Term = Callable[[dict[str, Any]], str]
ADMIN = Caller("admin", "ann")
# What a report holds that no entry may carry.
WORDS = {
    "problem": "The refund window is fourteen days, not thirty.",
    "suggested_correction": "Say fourteen days.",
    "reporter": "reporter@example.com",
    "assignee": "maintainer@example.com",
    "reason": "Checked against the policy page.",
    "reason_by": "lead@example.com",
}


def _report(n: int, **over: Any) -> dict[str, Any]:
    """One open report as the list statement answers it, every column."""
    row: dict[str, Any] = dict.fromkeys(reports_store.COLUMNS, "")
    row |= {
        "org": "o",
        "namespace": "n",
        "report_id": f"r-{n}",
        "version": 1,
        "kind": "incorrect",
        "state": "open",
        "target_kind": "memory",
        "target_key": f"policy/{n}",
        "target_version": 7,
        "created_at": FILED + timedelta(hours=n),
        "updated_at": FILED + timedelta(days=9 - n),
        **WORDS,
    }
    return row | over


class _Reads:
    """The store reads the lister makes, each recorded with its arguments."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.known: set[str] = set()
        self.counted: list[tuple[str, str]] = []
        self.listed: list[dict[str, Any]] = []
        self.checked: list[list[str]] = []
        self.count_error: Exception | None = None
        monkeypatch.setattr(reports_store, "open_counts", self._open_counts)
        monkeypatch.setattr(reports_store, "list_reports", self._list_reports)
        monkeypatch.setattr(documents_repo, "known_uris", self._known_uris)

    async def _open_counts(self, org: str, namespace: str) -> dict[str, Any]:
        self.counted.append((org, namespace))
        if self.count_error is not None:
            raise self.count_error
        kinds = [r["kind"] for r in self.rows]
        counts = {
            kind: kinds.count(kind) for kind in ("missing", "incorrect", "outdated", "remove")
        }
        return {**counts, "oldest_at": min((r["created_at"] for r in self.rows), default=None)}

    async def _list_reports(self, org: str, namespace: str, **kw: Any) -> ReportPage:
        self.listed.append({"org": org, "namespace": namespace, **kw})
        return ReportPage(self.rows[: kw["limit"]])

    async def _known_uris(self, org: str, namespace: str, source_uris: list[str]) -> set[str]:
        assert (org, namespace) == ("o", "n")
        self.checked.append(source_uris)
        return self.known & set(source_uris)


def _read(limit: int = 10) -> tuple[int, bool, list[Entry]]:
    return asyncio.run(knowledge_worklist.open_reports("o", "n", limit, ADMIN))


def test_limit_zero_counts_and_lists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the list statement or the document read runs for a count."""
    reads = _Reads(monkeypatch, [_report(n) for n in range(3)])
    assert _read(0) == (3, False, [])
    assert (reads.counted, reads.listed, reads.checked) == ([("o", "n")], [], [])


def test_the_list_reads_the_three_waiting_states_oldest_first_under_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list asks for another state, another order or more rows than the
    limit, or when the count is taken from the listed rows."""
    reads = _Reads(monkeypatch, [_report(n) for n in range(5)])
    total, capped, entries = _read(2)
    assert (total, capped) == (5, False)
    assert [e.ref for e in entries] == ["r-0", "r-1"]
    assert reads.listed == [
        {
            "org": "o",
            "namespace": "n",
            "states": list(OPEN_STATES),
            "kinds": [],
            "target_kind": "",
            "target_key": "",
            "assignee": "",
            "reporter": "",
            "limit": 2,
            "oldest_first": True,
        }
    ]


def test_a_document_report_names_its_address_only_when_the_namespace_still_knows_the_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the address of a mirrored copy, or of a document the namespace no
    longer holds, is served, or when a mirrored copy's address is read at all."""
    own = {"target_kind": "document", "target_copy": ""}
    reads = _Reads(
        monkeypatch,
        [
            _report(0, **own, target_key="wiki:held"),
            _report(1, **own, target_key="wiki:gone"),
            # A mirrored copy at an address the namespace also holds a document at.
            _report(2, target_kind="document", target_key="wiki:held", target_copy="mirror/7"),
            _report(3, target_kind="document", target_key="drive:plan", target_copy="mirror/8"),
        ],
    )
    reads.known = {"wiki:held", "drive:plan"}
    _, _, entries = _read()
    assert [(e.target_kind, e.target_key) for e in entries] == [
        ("document", "wiki:held"),
        ("document", ""),
        ("document", ""),
        ("document", ""),
    ]
    # Only the namespace's own documents are looked up.
    assert reads.checked == [["wiki:held", "wiki:gone"]]
    assert "drive:plan" not in str(entries) and "mirror/" not in str(entries)


def test_a_report_about_a_withheld_copy_names_no_address_and_the_copy_is_not_looked_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the address of an assigned source's copy that nobody verified within
    the bound is served, or when the store is asked for it."""
    withheld = withhold("o", "n")
    # A copy of another source of the namespace, which holds no stamp past the bound.
    verified = assigned_uri("7b1e2c3d-4f5a-4b6c-8d7e-9f0a1b2c3d4e", "doc-2")
    own = {"target_kind": "document", "target_copy": ""}
    reads = _Reads(
        monkeypatch,
        [
            _report(0, **own, target_key="wiki:held"),
            _report(1, **own, target_key=withheld),
            _report(2, **own, target_key=verified),
        ],
    )
    reads.known = {"wiki:held", withheld, verified}
    _, _, entries = _read()
    assert [(e.target_kind, e.target_key) for e in entries] == [
        ("document", "wiki:held"),
        ("document", ""),
        ("document", verified),
    ]
    assert reads.checked == [["wiki:held", verified]]


def test_a_report_with_no_target_is_an_entry_with_no_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_report(0, kind="missing", target_kind="", target_key="")])
    _, _, (entry,) = _read()
    assert (entry.target_kind, entry.target_key, entry.label) == ("report", "", "missing")
    # No document is named, so none is read.
    assert reads.checked == []


@pytest.mark.parametrize("state", OPEN_STATES)
def test_an_entry_carries_no_words_of_the_report(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when a problem text, a correction, a reporter, an assignee or a reason is
    in the entry."""
    _Reads(monkeypatch, [_report(4, kind="outdated", state=state)])
    _, _, (entry,) = _read()
    assert entry == Entry(
        kind="report",
        target_kind="memory",
        target_key="policy/4",
        agent="-",
        ref="r-4",
        revision=None,
        state=state,
        label="outdated",
        # When the report was filed, not when it last changed.
        waiting_since=FILED + timedelta(hours=4),
    )
    assert not [word for word in WORDS.values() if word in str(entry)]


def _waiting(caller: Caller) -> Any:
    return asyncio.run(
        worklist_app.waiting("o", "n", 30, 10, WHOLE_NAMESPACE, caller=caller, kinds=None)
    )


def _reader_row(k: Any) -> bool:
    """A kind of memory rows every reader lists."""
    return k.row and k.listing_role == "viewer"


def _only_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kinds of memory rows, none waiting, and the report kind with its lister."""
    kinds = tuple(k for k in KINDS if _reader_row(k) or k.kind == "report")
    monkeypatch.setattr(worklist_app, "KINDS", kinds)
    monkeypatch.setattr(worklist_app, "LISTERS", {"report": knowledge_worklist.open_reports})
    RecordingCH(strict=False).install(monkeypatch)


def test_a_count_that_cannot_be_read_makes_the_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call fails, when an unread table is answered as holding no report,
    or when the other kinds do not answer."""
    reads = _Reads(monkeypatch, [_report(0)])
    reads.count_error = BackendUnavailableError("the store is away")
    _only_reports(monkeypatch)
    with degradations.scoped():
        found = _waiting(ADMIN)
        noted = degradations.current()
    assert [(c.kind.kind, c.total) for c in found.kinds] == [
        ("conflict", 0),
        ("evidence_changed", 0),
        ("stale_verification", 0),
        ("proposal", 0),
    ]
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("report", "unavailable", "admin", "BACKEND_UNAVAILABLE")
    ]
    assert (found.entries, reads.listed) == ([], [])
    assert noted == ["namespace.worklist: kind_unavailable (report)"]


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_caller_below_admin_never_reaches_the_report_reads(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a report is counted or listed for a caller below admin."""
    reads = _Reads(monkeypatch, [_report(0)])
    _only_reports(monkeypatch)
    found = _waiting(Caller(role, "bob"))
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("report", "role", "admin", "")
    ]
    assert all(c.kind.kind != "report" for c in found.kinds)
    assert (found.entries, reads.counted, reads.listed) == ([], [], [])
    # An admin is listed it.
    found = _waiting(ADMIN)
    assert [(e.kind, e.ref) for e in found.entries] == [("report", "r-0")]
    assert found.not_listed == []


# ---- Stale sections ----


class _Marks:
    """The namespace's open marks that alarm, oldest first, and the parse records of their
    documents. The two mark reads answer as their statements do: without the rows of the
    copies their `exclude` term leaves out, before the cap or limit."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.counted: list[int] = []
        self.indexed: list[list[tuple[str, str]]] = []
        monkeypatch.setattr(knowledge_worklist.document_marks, "open_count", self.open_count)
        monkeypatch.setattr(knowledge_worklist.document_marks, "open_oldest", self.open_oldest)
        monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", self.index)

    async def open_count(self, org: str, namespace: str, cap: int, *, exclude: Term) -> int:
        self.counted.append(cap)
        return min(len(await self._kept(org, namespace, exclude)), cap)

    async def open_oldest(
        self, org: str, namespace: str, limit: int, *, exclude: Term
    ) -> list[dict[str, Any]]:
        return (await self._kept(org, namespace, exclude))[:limit]

    async def _kept(self, org: str, namespace: str, exclude: Term) -> list[dict[str, Any]]:
        """The rows a statement keeps."""
        held = await _withheld_by(org, namespace, exclude)
        return [r for r in self.rows if not held.hides(namespace, r["source_uri"])]

    async def index(self, org: str, keys: list[tuple[str, str]]) -> dict[Any, Any]:
        self.indexed.append(keys)
        text = "# Guide\n## Auth\n\nbody\n"
        return {
            k: {"sections": sections.to_record(sections.keyed(k[1], text, []))}
            for k in keys
            if k[1] == "doc://indexed.md"
        }


async def _withheld_by(org: str, namespace: str, exclude: Term) -> copy_freshness.Withheld:
    """The namespace's withheld copies; fails unless `exclude` is their term."""
    held = await copy_freshness.withheld(org, [namespace])
    sent: dict[str, Any] = {}
    want: dict[str, Any] = {}
    assert (exclude(sent), sent) == (held.sql(want), want)
    return held


def _open(uri: str, key: str, path: tuple[str, ...], n: int) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "section_key": key,
        "section_path": list(path),
        "mark_id": f"m-{n}",
        "worst_state": "changed",
        "since": FILED + timedelta(days=n),
        # What a mark holds that no entry may carry.
        "latest_commit": "a1b2c3d4e5f6",
        "latest_commit_author": "Ada Lovelace",
    }


def test_stale_section_entries_oldest_first_with_address_and_mark_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry leaves the read's order, names a section by anything but its
    address, or carries a commit or author."""
    auth = sections.keyed("doc://indexed.md", "# Guide\n## Auth\n\nbody\n", [])[1]
    reads = _Marks(
        monkeypatch,
        [
            _open("doc://indexed.md", auth.key, ("Guide", "Auth"), 0),
            _open("doc://plain.md", "", (), 1),
            _open("doc://plain.md", "k9", ("Guide", "x" * 200), 2),
        ],
    )
    total, capped, entries = asyncio.run(
        knowledge_worklist.stale_sections("o", "n", 10, Caller("viewer", "bob"))
    )
    assert (total, capped) == (3, False)
    assert [(e.target_key, e.ref, e.label, e.state) for e in entries] == [
        ("doc://indexed.md", "m-0", "Auth", "changed"),
        ("doc://plain.md", "m-1", "(whole document)", "changed"),
        ("doc://plain.md", "m-2", f"Guide > {'x' * 112}", "changed"),
    ]
    assert all(
        (e.kind, e.target_kind, e.agent) == ("stale_section", "document", "-") for e in entries
    )
    assert [e.waiting_since for e in entries] == [FILED + timedelta(days=n) for n in range(3)]
    assert not [e for e in entries if "a1b2c3d4e5f6" in str(e) or "Ada" in str(e)]
    assert reads.indexed == [[("n", "doc://indexed.md"), ("n", "doc://plain.md")]]


def test_withheld_copies_take_no_place_of_the_stale_count_or_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a withheld copy's marks are counted, or fill the page so the marks a
    reader is served are not listed: here the oldest marks, as many as the limit, sit on
    a copy of an assigned source nobody verified within the bound."""
    withheld = withhold("o", "n")
    _Marks(
        monkeypatch,
        [
            *(_open(withheld, f"k{n}", ("Copy",), n) for n in range(2)),
            _open("doc://plain.md", "", (), 2),
            _open("doc://plain.md", "k9", ("Guide",), 3),
        ],
    )
    total, capped, entries = asyncio.run(
        knowledge_worklist.stale_sections("o", "n", 2, Caller("viewer", "bob"))
    )
    assert (total, capped) == (2, False)
    assert [(e.target_key, e.ref) for e in entries] == [
        ("doc://plain.md", "m-2"),
        ("doc://plain.md", "m-3"),
    ]


def test_stale_section_listed_for_viewers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a viewer of the namespace is not listed its stale sections, or one
    caller's read is not shared with another's."""
    _Marks(monkeypatch, [_open("doc://plain.md", "", (), 0)])
    kinds = tuple(k for k in KINDS if _reader_row(k) or k.kind == "stale_section")
    monkeypatch.setattr(worklist_app, "KINDS", kinds)
    monkeypatch.setattr(
        worklist_app, "LISTERS", {"stale_section": knowledge_worklist.stale_sections}
    )
    RecordingCH(strict=False).install(monkeypatch)
    found = _waiting(Caller("viewer", "bob"))
    assert [(e.kind, e.ref) for e in found.entries] == [("stale_section", "m-0")]
    assert found.not_listed == [] and "stale_section" in worklist_app.ANY_CALLER


def test_stale_section_count_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the count reads past its cap or says it is whole when it is not."""
    cap = knowledge_worklist.STALE_COUNT_CAP
    reads = _Marks(monkeypatch, [_open("doc://plain.md", "", (), 0)] * (cap + 5))
    total, capped, entries = asyncio.run(
        knowledge_worklist.stale_sections("o", "n", 0, Caller("viewer", "bob"))
    )
    assert (total, capped, entries, reads.counted) == (cap, True, [], [cap + 1])


# ---- Document drafts ----


class _Drafts:
    """The namespace's effective-open drafts, oldest first. The count and the page answer
    as their statements do: without the drafts at the copies their `exclude` term leaves
    out, before the limit."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[OpenRow]) -> None:
        self.rows = rows
        monkeypatch.setattr(knowledge_worklist.document_drafts, "open_counts", self.open_counts)
        monkeypatch.setattr(knowledge_worklist.document_drafts, "open_rows", self.open_rows)

    async def open_counts(
        self, org: str, namespaces: list[str], *, exclude: Term
    ) -> dict[str, OpenCounts]:
        kept = await self._kept(org, namespaces, exclude)
        return {"n": OpenCounts(len(kept), 0, kept[0].created_at)} if kept else {}

    async def open_rows(
        self, org: str, namespaces: list[str], *, limit: int, exclude: Term
    ) -> list[OpenRow]:
        return (await self._kept(org, namespaces, exclude))[:limit]

    async def _kept(self, org: str, namespaces: list[str], exclude: Term) -> list[OpenRow]:
        assert namespaces == ["n"]
        held = await _withheld_by(org, "n", exclude)
        return [r for r in self.rows if not held.hides(r.namespace, r.source_uri)]


def _draft(uri: str, n: int) -> OpenRow:
    return OpenRow(
        namespace="n",
        source_uri=uri,
        draft_id=f"00000000-0000-4000-8000-00000000000{n}",
        agent="ci-bot",
        actor="process:ci-bot",
        session_id="s-1",
        base_revision=2,
        change_note="",
        created_at=FILED + timedelta(hours=n),
        bytes=10,
        live_bytes=8,
        clears=(),
        keeps_open=(),
    )


def test_drafts_at_a_withheld_copy_are_neither_counted_nor_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft at a copy of an assigned source nobody verified within the
    bound is counted, by the kind or by the reminder and the review counts, or fills the
    page so the drafts a writer can open are not listed: no read serves such a draft,
    and its entry's review link would answer that the draft is gone."""
    held = [withhold("o", "n", f"doc-{n}") for n in range(2)]
    _Drafts(
        monkeypatch,
        [_draft(uri, n) for n, uri in enumerate(held)]
        + [_draft("guides/a.md", 2), _draft("guides/b.md", 3)],
    )
    writer = Caller("writer", "bob")
    total, capped, entries = asyncio.run(
        knowledge_worklist.document_drafts_waiting("o", "n", 2, writer)
    )
    assert (total, capped) == (2, False)
    assert [(e.target_key, e.ref) for e in entries] == [
        ("guides/a.md", "00000000-0000-4000-8000-000000000002"),
        ("guides/b.md", "00000000-0000-4000-8000-000000000003"),
    ]
    assert asyncio.run(knowledge_worklist.document_drafts_waiting("o", "n", 0, writer)) == (
        2,
        False,
        [],
    )
    counted = asyncio.run(knowledge_worklist.drafts.waiting_counts("o", ["n"]))
    assert counted == {"n": (2, FILED + timedelta(hours=2))}


# ---- Suite drafts ----


class _Suites:
    """The namespace's suites that hold a pending draft as the store answers them, the
    oldest draft first, each row with the whole count. `asked` holds the scope and the
    limit of each read, and whether it ran under sequential reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked: list[tuple[str, str, int, bool]] = []
        self.error: Exception | None = None
        monkeypatch.setattr(suite_stores, "pending_suites", self)

    async def __call__(self, org: str, namespace: str, *, limit: int) -> list[dict[str, Any]]:
        self.asked.append((org, namespace, limit, sequential_reads_var.get()))
        if self.error is not None:
            raise self.error
        return [{**row, "total": len(self.rows)} for row in self.rows[:limit]]


def _suite(name: str, pending: int, n: int) -> dict[str, Any]:
    """A suite with `pending` drafts, the oldest filed `n` hours after `FILED`."""
    return {"suite": name, "pending": pending, "oldest_at": FILED + timedelta(hours=n)}


def _drafts(limit: int = 10) -> tuple[int, bool, list[Entry]]:
    return asyncio.run(knowledge_worklist.suite_drafts_waiting("o", "n", limit, ADMIN))


def test_a_suite_with_pending_drafts_is_one_entry_named_by_the_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a suite's entry names anything but the suite, counts its drafts
    wrongly in the label, or waits since another time than its oldest draft's filing."""
    reads = _Suites(monkeypatch, [_suite("billing", 3, 0), _suite("shipping", 1, 2)])
    total, capped, entries = _drafts()
    assert (total, capped) == (2, False)
    assert entries == [
        Entry(
            kind="suite_draft",
            target_kind="suite",
            target_key="billing",
            agent="-",
            ref="billing",
            revision=None,
            state="pending",
            label="3 draft cases",
            waiting_since=FILED,
        ),
        Entry(
            kind="suite_draft",
            target_kind="suite",
            target_key="shipping",
            agent="-",
            ref="shipping",
            revision=None,
            state="pending",
            label="1 draft case",
            waiting_since=FILED + timedelta(hours=2),
        ),
    ]
    # Stewardship addresses no suite, and the entry is no row of another writer.
    assert all((e.steward, e.responsible, e.steward_problem) == ("", "", "") for e in entries)
    assert all(e.user_id is None and e.upstream is None for e in entries)
    # One read, of the scope the lister was given, after the caller's own writes.
    assert reads.asked == [("o", "n", 10, True)]


def test_no_suite_with_drafts_is_a_count_of_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _Suites(monkeypatch, [])
    assert _drafts() == (0, False, [])


def test_a_count_of_suite_drafts_asks_for_one_row_and_lists_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count-only call reads no row, so the total is lost, or lists the row
    it read for the total."""
    reads = _Suites(monkeypatch, [_suite("billing", 2, 0), _suite("shipping", 1, 1)])
    assert _drafts(0) == (2, False, [])
    assert reads.asked == [("o", "n", 1, True)]


def test_suites_keep_the_reads_order_and_the_total_counts_those_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the lister reorders the suites, or takes the total from the rows it
    lists."""
    rows = [_suite("shipping", 1, 0), _suite("billing", 5, 1), _suite("returns", 2, 2)]
    reads = _Suites(monkeypatch, rows)
    total, capped, entries = _drafts(2)
    assert (total, capped) == (3, False)
    assert [(e.ref, e.label) for e in entries] == [
        ("shipping", "1 draft case"),
        ("billing", "5 draft cases"),
    ]
    assert reads.asked == [("o", "n", 2, True)]


def _only_suite_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kinds of memory rows, none waiting, and the suite draft kind with its lister."""
    kinds = tuple(k for k in KINDS if _reader_row(k) or k.kind == "suite_draft")
    monkeypatch.setattr(worklist_app, "KINDS", kinds)
    monkeypatch.setattr(
        worklist_app, "LISTERS", {"suite_draft": knowledge_worklist.suite_drafts_waiting}
    )
    RecordingCH(strict=False).install(monkeypatch)


def test_a_suite_read_that_fails_makes_the_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call fails, when a store that did not answer is served as holding
    no suite with drafts, or when the other kinds do not answer."""
    reads = _Suites(monkeypatch, [_suite("billing", 2, 0)])
    reads.error = BackendUnavailableError("the store is away")
    _only_suite_drafts(monkeypatch)
    with degradations.scoped():
        found = _waiting(ADMIN)
        noted = degradations.current()
    assert [(c.kind.kind, c.total) for c in found.kinds] == [
        ("conflict", 0),
        ("evidence_changed", 0),
        ("stale_verification", 0),
        ("proposal", 0),
    ]
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("suite_draft", "unavailable", "admin", "BACKEND_UNAVAILABLE")
    ]
    assert found.entries == []
    assert noted == ["namespace.worklist: kind_unavailable (suite_draft)"]


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_caller_below_admin_never_reaches_the_suite_read(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a suite is counted or named for a caller below admin, the role that
    reads a suite: a writer is the agent the suite grades."""
    reads = _Suites(monkeypatch, [_suite("billing", 2, 0)])
    _only_suite_drafts(monkeypatch)
    found = _waiting(Caller(role, "bob"))
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("suite_draft", "role", "admin", "")
    ]
    assert all(c.kind.kind != "suite_draft" for c in found.kinds)
    assert (found.entries, reads.asked) == ([], [])
    assert "billing" not in str(found)
    # An admin is listed it, whoever the admin is: the read is shared by every caller.
    found = _waiting(ADMIN)
    assert [(e.kind, e.ref, e.label) for e in found.entries] == [
        ("suite_draft", "billing", "2 draft cases")
    ]
    assert found.not_listed == [] and "suite_draft" in worklist_app.ANY_CALLER


# The Slack channels waiting for their notice.
WAITED = "2026-01-05T09:30:00+00:00"
FOLLOW = {"type": "follow", "include": ["eng-*"], "exclude": []}
# The namespace's mirror, where a member-access source keeps its state.
MIRROR = "n-mirror"


def _at(hours: int) -> str:
    """`WAITED` plus `hours`, as the sync state stores a time."""
    return (datetime.fromisoformat(WAITED) + timedelta(hours=hours)).isoformat()


def _slack(name: str, items: list[dict[str, Any]] | None = None, **over: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="o",
        namespace="n",
        name=name,
        kind=over.pop("kind", "slack"),
        source_id=f"id-{name}",
        items=[FOLLOW] if items is None else items,
        **over,
    )


def _pending(name: str, hours: int) -> dict[str, str]:
    """A followed channel's entry, waiting since `hours` after `WAITED`, as stored."""
    return {"name": name, "follow": "pending_notice", "pending_since": _at(hours)}


class _Channels:
    """The namespace's sources and their sync states as the store answers them, and the
    hash of each source's notice as it reads now (`notice`); `asked` holds whether each
    read ran under sequential reads, and `noticed` the sources whose notice was built. A
    source whose copies live in the namespace's mirror keeps its state in its own row of
    the `mirror` ('' when the namespace has none), keyed by its id."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources: list[KnowledgeSource] = []
        self.details: dict[str, dict[str, Any]] = {}
        self.asked: list[tuple[str, bool]] = []
        self.notice = "a" * 64
        self.noticed: list[str] = []
        self.mirror = MIRROR
        monkeypatch.setattr(knowledge_worklist, "sources_store", self)
        monkeypatch.setattr(knowledge_worklist.slack_sources, "store", self)
        monkeypatch.setattr(knowledge_worklist.slack_sources.mirrors, "live_mirror", self.live)
        monkeypatch.setattr(
            knowledge_worklist.slack_sources, "follow_notice_sha256", self.notice_sha256
        )

    async def notice_sha256(self, src: KnowledgeSource, detail: dict[str, Any]) -> str:
        # The source's own state, whose config copy the notice's window may come from.
        assert detail["slack_channels"] == self.details[src.source_id]["slack_channels"]
        self.noticed.append(src.name)
        return self.notice

    def add(self, src: KnowledgeSource, channels: dict[str, Any], **detail: Any) -> None:
        self.sources.append(src)
        self.details[src.source_id] = {"slack_channels": channels, **detail}

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        assert (org, namespace) == ("o", "n")
        self.asked.append(("list", sequential_reads_var.get()))
        return self.sources

    async def live(self, org: str, namespace: str) -> str:
        assert (org, namespace) == ("o", "n")
        return self.mirror

    async def read_follow_states(
        self, org: str, namespace: str, names: dict[str, str]
    ) -> dict[str, dict[str, Any]]:
        mirrored = namespace == MIRROR
        self.asked.append(("mirror" if mirrored else "states", sequential_reads_var.get()))
        # A namespace row by the source's name, a mirror row by its id.
        rows = {
            s.source_id if mirrored else s.name: s.source_id
            for s in self.sources
            if (s.access == "mirrored") == mirrored
        }
        assert names == {k: v for k, v in rows.items() if k in names}
        members = ("slack_channels", "follow_confirmed", "slack_config")
        return {
            n: {m: self.details[sid].get(m) or {} for m in members}
            for n, sid in names.items()
            if sid in self.details
        }


def _channels(limit: int = 10) -> tuple[int, bool, list[Entry]]:
    return asyncio.run(knowledge_worklist.channels_waiting("o", "n", limit, ADMIN))


def test_each_waiting_channel_is_one_entry_naming_its_source_the_longest_waiting_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry names anything but the source, the channel's id and name and
    when it began to wait, or when the entries are not the longest waiting first across
    the sources."""
    store = _Channels(monkeypatch)
    store.add(_slack("eng"), {"C0API": _pending("eng-api", 2), "C0WEB": _pending("eng-web", 0)})
    store.add(_slack("ops"), {"C0OPS": _pending("", 1)})
    total, capped, entries = _channels()
    assert (total, capped) == (3, False)
    assert entries[0] == Entry(
        kind="channel_pending_notice",
        target_kind="channel",
        target_key="eng",
        agent="-",
        ref="C0WEB",
        revision=None,
        state="pending_notice",
        label="#eng-web",
        waiting_since=datetime.fromisoformat(WAITED).replace(tzinfo=None),
    )
    # A channel whose name was not read yet is labelled by its id.
    assert [(e.target_key, e.ref, e.label) for e in entries] == [
        ("eng", "C0WEB", "#eng-web"),
        ("ops", "C0OPS", "#C0OPS"),
        ("eng", "C0API", "#eng-api"),
    ]
    assert [e.waiting_since.hour for e in entries] == [9, 10, 11]
    # Both reads after the caller's own writes: a confirmation just made is seen.
    assert store.asked == [("list", True), ("states", True)]


def test_a_confirmed_channel_leaves_the_list_before_any_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a confirmation since a channel began to wait leaves it counted until the
    next turn, or when an older confirmation settles a channel that waits again."""
    store = _Channels(monkeypatch)
    confirmed = {
        "C0API": {"at": _at(3), "notice_sha256": "a" * 64},
        # Given before the channel began to wait again.
        "C0WEB": {"at": _at(-1), "notice_sha256": "a" * 64},
    }
    store.add(
        _slack("eng"),
        {"C0API": _pending("eng-api", 2), "C0WEB": _pending("eng-web", 0)},
        follow_confirmed=confirmed,
    )
    total, _, entries = _channels()
    assert (total, [e.ref for e in entries]) == (1, ["C0WEB"])
    assert store.noticed == ["eng"]


def test_a_channel_confirmed_for_a_notice_changed_since_stays_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a confirmation of an older notice, or one checked against a notice that
    could not be built, leaves the channel out while the source's details show it waiting,
    or when the notice is built for a source with no confirmation a turn has yet to take."""
    store = _Channels(monkeypatch)
    store.add(
        _slack("eng"),
        {"C0API": _pending("eng-api", 2)},
        follow_confirmed={"C0API": {"at": _at(3), "notice_sha256": "b" * 64}},
    )
    store.add(_slack("ops"), {"C0OPS": _pending("eng-ops", 1)})
    for notice in ("a" * 64, ""):
        store.notice = notice
        total, _, entries = _channels()
        assert (total, [e.ref for e in entries]) == (2, ["C0OPS", "C0API"])
    assert store.noticed == ["eng", "eng"]


def test_only_a_followed_channel_waiting_for_its_notice_is_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a channel item, a followed channel read, stopped or past the follow
    limit, a removed follow item's entries, or another kind's state or that of a source
    whose access this build does not serve is listed."""
    store = _Channels(monkeypatch)
    channels = {
        "C0ITEM": {"name": "design", "read_from": _at(0)},
        "C0READ": {"name": "eng-api", "follow": "reading", "pending_since": _at(0)},
        "C0STOP": {"name": "eng-old", "follow": "stopped", "pending_since": _at(0)},
        "C0CAP": {"name": "eng-x", "follow": "follow_capped", "pending_since": _at(0)},
        "C0WEB": _pending("eng-web", 1),
    }
    store.add(_slack("eng", [{"type": "channel", "id": "C0ITEM"}, FOLLOW]), channels)
    store.add(_slack("unfollowed", [{"type": "channel", "id": "C0ITEM"}]), channels)
    store.add(_slack("drive", kind="gdrive"), channels)
    store.add(_slack("later", access="team"), channels)
    total, _, entries = _channels()
    assert (total, [(e.target_key, e.ref) for e in entries]) == (1, [("eng", "C0WEB")])


def test_a_private_source_s_waiting_channels_are_read_from_its_mirror_row_and_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the channels of a source of private channels whose copies live in the
    namespace's mirror are left out, or read from its namespace row, which holds no
    channel: its turns and confirmations keep them in its own row of the mirror."""
    store = _Channels(monkeypatch)
    store.add(_slack("eng"), {"C0WEB": _pending("eng-web", 1)})
    private = {"private_channels": {"access": "members"}}
    store.add(
        _slack(
            "secret", [{**FOLLOW, "include": ["secret-*"]}], access="mirrored", kind_options=private
        ),
        {"G0API": _pending("secret-api", 0), "G0OPS": _pending("secret-ops", 2)},
        follow_confirmed={"G0OPS": {"at": _at(3), "notice_sha256": "a" * 64}},
    )
    total, _, entries = _channels()
    assert (total, [(e.target_key, e.ref, e.label) for e in entries]) == (
        2,
        [("secret", "G0API", "#secret-api"), ("eng", "C0WEB", "#eng-web")],
    )
    # The confirmation in the mirror row settles its channel at once.
    assert store.noticed == ["secret"]
    assert store.asked == [("list", True), ("states", True), ("mirror", True)]
    # A namespace with no mirror holds no state of the source: none of its channels.
    store.mirror = ""
    total, _, entries = _channels()
    assert (total, [e.ref for e in entries]) == (1, ["C0WEB"])


def test_a_channel_an_exclude_pattern_now_matches_leaves_the_list_before_any_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a channel the follow item's patterns no longer match stays listed until
    the next turn drops it."""
    store = _Channels(monkeypatch)
    follow = {"type": "follow", "include": ["eng-*"], "exclude": ["eng-web"]}
    channels = {"C0API": _pending("eng-api", 2), "C0WEB": _pending("eng-web", 0)}
    store.add(_slack("eng", [follow]), channels)
    total, _, entries = _channels()
    assert (total, [e.ref for e in entries]) == (1, ["C0API"])


def test_a_count_of_waiting_channels_answers_the_whole_count_and_lists_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Channels(monkeypatch)
    store.add(_slack("eng"), {f"C0{n}": _pending(f"eng-{n}", n) for n in range(4)})
    assert _channels(0) == (4, False, [])
    total, _, entries = _channels(2)
    assert (total, [e.ref for e in entries]) == (4, ["C00", "C01"])


def test_a_namespace_with_no_slack_source_reads_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Channels(monkeypatch)
    assert _channels() == (0, False, [])
    assert store.asked == [("list", True)]
