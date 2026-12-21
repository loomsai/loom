"""`anchor_views`: a document's anchors as the outline serves them, with code details
only for a caller who reads the repository, and the warning count a list row carries.
CH-free."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast

import pytest

from server.code.app.repo_scope import Repository
from server.knowledge.api.models_anchors import MarkOut
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeOutlineInput
from server.knowledge.app import anchor_views, anchoring, code_readers, document_reads, marks_read
from server.knowledge.app.anchor_views import DocumentAnchors
from server.knowledge.app.document_reads import _outline_output
from server.knowledge.app.marks_read import DocumentMarks, PageMarks
from server.knowledge.domain import anchor_grammar, check_rules, hidden_text
from server.knowledge.domain.anchor_grammar import (
    EXPLICIT_ANCHORS_MAX,
    AnchorRules,
    AnchorWarning,
    anchor_key,
)
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.hidden_text import Part
from server.knowledge.domain.marks import PartState
from server.knowledge.domain.md_links import TextLinks
from server.knowledge.domain.sections import DOCUMENT_KEY, SectionLookup, from_record
from server.knowledge.store import document_parses
from server.knowledge.store.documents import DocumentListRow, DocumentRow
from tests.unit.embedder_tokens import window_spec

BILLING = Repository("0123456789", "acme/billing", "acme-billing")
HEAD = "c" * 40
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
TEXT = (
    "---\npaths: [src/billing.py]\n---\n"
    "# Guide\n\nIntro.\n\n## Billing\n\n<!-- loom:covers #charge #gone_away -->\n\nCall `charge`.\n"
)
UNRESOLVED = AnchorWarning(
    "symbol_unresolved", "#gone_away", "inline", "Billing", f"not_found@{HEAD}"
)


def _doc(text: str = TEXT, hidden_json: str = "") -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="docs",
        source_uri="doc://guide.md",
        doc_id="d1",
        title="Guide",
        content=text,
        version=1,
        ingested_at=T0,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        hidden_json=hidden_json,
    )


def _recorded(text: str = TEXT, hidden_json: str = "") -> DocumentAnchors:
    doc = _doc(text, hidden_json)
    parsed = anchor_grammar.parse_document(
        text=doc.content,
        frontmatter=read_frontmatter(doc.content),
        source_uri=doc.source_uri,
        tags=[],
        trunk_repo=BILLING.repo_id,
        frontmatter_repo_id="",
        repo_path="",
        rules=AnchorRules(),
        document_flag_off=False,
        previous_sections=[],
        hidden=hidden_text.row_ranges(doc),
    )
    rec = anchoring.record_of(
        doc,
        parsed,
        AnchorRules(),
        [UNRESOLVED],
        writer="ada",
        at=T0,
        rec=None,
        auto_anchors=anchoring.automatic_allowed(parsed),
        text=anchoring.TextFacts(TextLinks([]), *check_rules.sizes(doc.content, parsed.sections)),
    )
    rows = [_row(d.anchor_key, d.section_key, d.kind, d.declared) for d in parsed.explicit]
    return DocumentAnchors(rec, rows)


def _row(key: str, section_key: str, kind: str, declared: str, **fields: Any) -> AnchorRow:
    resolved = declared != "#gone_away"
    return anchor_row(
        version=1,
        anchor_key=key,
        section_key=section_key,
        channel="frontmatter" if section_key == DOCUMENT_KEY else "inline",
        kind=kind,
        declared=declared,
        repo_id=BILLING.repo_id,
        code_namespace=BILLING.code_namespace,
        path="src/billing.py",
        qualified_name="charge"
        if kind == "symbol" and resolved
        else ("*" if kind == "symbol" else ""),
        start_line=3 if resolved else 0,
        end_line=9 if resolved else 0,
        state="fresh" if resolved else "unresolved",
        reason="" if resolved else "not_found",
        tracks=1 if kind == "symbol" else 0,
        anchored_commit=HEAD if resolved else "",
        checked_commit=HEAD,
        **fields,
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The code namespaces the caller reads."""
    readable: set[str] = set()

    async def reach(org: str, namespace: str, role: object) -> bool:
        return namespace in readable

    async def rules_now(org: str, namespace: str, repo_ids: Sequence[str]) -> AnchorRules:
        return AnchorRules()

    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(anchor_views, "repositories_by_id", lambda org: {BILLING.repo_id: BILLING})
    monkeypatch.setattr(anchor_views, "rules_now", rules_now)
    return readable


async def _outline(
    found: DocumentAnchors,
    doc: DocumentRow | None = None,
    marks: Sequence[tuple[str, MarkOut]] = (),
) -> Any:
    doc = doc or _doc()
    chunks = chunk_document(doc.content, spec=window_spec(500, 1.0))
    query = KnowledgeOutlineInput(org="acme", namespace="docs", source_uri=doc.source_uri)
    output = _outline_output(query, doc.title, chunks, {})
    return await anchor_views.outline(output, doc, chunks, found, marks)


def _mark(mark_id: str, cause: Literal["code", "source"] = "code") -> MarkOut:
    state: PartState = "changed" if cause == "code" else "revised"
    return MarkOut(
        mark_id=mark_id,
        cause=cause,
        section="",
        state=state,
        demotes=True,
        sorts_last=False,
        change_readable=True,
        since=T0,
        changed_at=T0,
    )


async def test_a_reader_is_served_each_sections_anchors_with_their_code(reads: set[str]) -> None:
    reads.add(BILLING.code_namespace)
    out = await _outline(_recorded())
    billing = next(e for e in out.sections if e.title == "Billing")
    assert (billing.address, billing.section_key != "", billing.section_sha256 != "") == (
        "Billing",
        True,
        True,
    )
    charge, gone = billing.anchors
    assert (charge.declared, charge.state, charge.code_details) == ("#charge", "fresh", True)
    assert (charge.path, charge.name, charge.start_line, charge.end_line) == (
        "src/billing.py",
        "charge",
        3,
        9,
    )
    assert (charge.anchored_commit, charge.repo_id) == (HEAD, BILLING.repo_id)
    assert (gone.state, gone.reason, gone.name) == ("unresolved", "not_found", "")
    (document_level,) = out.document_anchors
    assert (document_level.kind, document_level.section, document_level.coverage_only) == (
        "file",
        "",
        "file_no_names",
    )
    assert [w.model_dump() for w in out.anchor_warnings] == [
        UNRESOLVED.as_json() | {"text": f"`#gone_away` names no definition at {HEAD[:12]}"}
    ]
    assert (out.scope_via, out.repositories, out.anchors_current) == (
        "trunk",
        ["acme/billing"],
        True,
    )


async def test_an_entry_carries_its_sections_code_mark_and_the_document_the_others(
    reads: set[str],
) -> None:
    """FR-16: a listed section's code mark goes on its entry; the document level's, a
    built-from mark and a mark of a section no entry lists go in `document_marks`."""
    found = _recorded()
    keys = {e.title: e.section_key for e in (await _outline(found)).sections}
    billing = _mark("m-billing")
    marks = [
        (DOCUMENT_KEY, _mark("m-document")),
        (keys["Billing"], billing),
        (keys["Guide"], _mark("m-built-from", cause="source")),
        ("unlisted-section", _mark("m-unlisted")),
    ]
    out = await _outline(found, marks=marks)
    assert {e.title: e.mark for e in out.sections} == {"Guide": None, "Billing": billing}
    assert [m.mark_id for m in out.document_marks] == ["m-document", "m-built-from", "m-unlisted"]


@pytest.mark.document_anchors
async def test_the_outline_reads_its_marks_without_tracking_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An outline names no tracking section, so its marks read skips them, as a get's."""
    calls: list[tuple[str, Sequence[tuple[str, str]], bool]] = []

    async def marks_for(
        org: str, docs: Sequence[tuple[str, str]], *, tracking: bool = True
    ) -> PageMarks:
        calls.append((org, docs, tracking))
        return PageMarks(org, {k: DocumentMarks(k, None, (), ()) for k in docs}, {}, {}, {})

    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    assert await document_reads._outline_marks(_doc()) == []
    assert calls == [("acme", [("docs", "doc://guide.md")], False)]


async def test_anyone_else_is_served_the_same_anchors_without_code(reads: set[str]) -> None:
    hidden = await _outline(_recorded())
    reads.add(BILLING.code_namespace)
    shown = await _outline(_recorded())
    for entry_h, entry_s in zip(hidden.sections, shown.sections, strict=True):
        assert [a.anchor_key for a in entry_h.anchors] == [a.anchor_key for a in entry_s.anchors]
    anchors = [a for e in hidden.sections for a in e.anchors] + hidden.document_anchors
    assert anchors
    for a in anchors:
        assert (a.code_details, a.repo_id, a.path, a.name) == (False, "", "", "")
        assert (a.start_line, a.end_line, a.anchored_commit, a.checked_commit) == (0, 0, "", "")
    assert [(a.state, a.reason, a.tracks) for a in anchors] == [
        (a.state, a.reason, a.tracks)
        for a in [a for e in shown.sections for a in e.anchors] + shown.document_anchors
    ]
    (warning,) = hidden.anchor_warnings
    assert (warning.code, warning.declared, warning.detail) == (
        "symbol_unresolved",
        "#gone_away",
        "",
    )
    assert warning.text == "`#gone_away` names no definition"  # its text names no commit
    assert hidden.repositories == []


async def test_a_reader_who_cannot_be_verified_reads_no_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: an unverified answer reads as no, says so once and is kept for the
    page; no code namespace is never asked about."""
    asked: list[str] = []
    noted: list[tuple[str, str, object]] = []

    async def reach(org: str, namespace: str, role: object) -> None:
        asked.append(namespace)

    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(code_readers.degradations, "partial", lambda *note: noted.append(note))
    readers = code_readers.CodeReaders("acme")
    assert await readers.reads(BILLING.code_namespace) is False
    assert await readers.reads_many([BILLING.code_namespace, ""]) == {
        BILLING.code_namespace: False,
        "": False,
    }
    assert asked == [BILLING.code_namespace]
    assert noted == [("knowledge", "code_reader_unverified", BILLING.code_namespace)]


async def test_concurrent_callers_share_one_answer_per_code_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plans of one write wave ask at once: the reach is asked, and an unverified
    answer noted, once per code namespace."""
    asked: list[str] = []
    noted: list[tuple[str, str, object]] = []

    async def reach(org: str, namespace: str, role: object) -> None:
        asked.append(namespace)
        await asyncio.sleep(0)  # the others ask while this one waits

    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(code_readers.degradations, "partial", lambda *note: noted.append(note))
    readers = code_readers.CodeReaders("acme")
    answers = await asyncio.gather(*(readers.reads(BILLING.code_namespace) for _ in range(4)))
    assert answers == [False] * 4
    assert asked == [BILLING.code_namespace]
    assert noted == [("knowledge", "code_reader_unverified", BILLING.code_namespace)]


async def test_an_unverified_reader_is_served_the_outline_without_code(
    monkeypatch: pytest.MonkeyPatch, reads: set[str]
) -> None:
    async def unverified(org: str, namespace: str, role: object) -> None:
        return None

    monkeypatch.setattr(code_readers, "row_reach", unverified)
    out = await _outline(_recorded())
    anchors = [a for e in out.sections for a in e.anchors] + out.document_anchors
    assert anchors and not any(a.code_details or a.path for a in anchors)
    assert [w.detail for w in out.anchor_warnings] == [""]
    assert out.repositories == []


def test_warning_details_that_name_no_code_are_served_to_everyone() -> None:
    warnings = [
        AnchorWarning("limit_exceeded", detail="explicit_anchors:500"),
        AnchorWarning("bad_syntax", "!x", "inline", "", "negation"),
        AnchorWarning("glob_matches_nothing", "lib/**", "frontmatter", "", HEAD),
    ]
    served = anchor_views.warnings_served(warnings, reads_scope=False)
    assert [w.detail for w in served] == ["explicit_anchors:500", "negation", ""]
    assert [w.detail for w in anchor_views.warnings_served(warnings, reads_scope=True)] == [
        "explicit_anchors:500",
        "negation",
        HEAD,
    ]


@pytest.mark.parametrize(
    ("code", "detail", "text"),
    [
        ("symbol_unresolved", f"not_found@{HEAD}", "`x` names no definition"),
        (
            "symbol_unresolved",
            f"ambiguous@{HEAD}",
            "`x` names several definitions: write it with its file (`path#Name`)",
        ),
        (
            "symbol_unresolved",
            "ambiguous_repositories",
            "`x` is defined in more than one of this document's repositories, so it is not "
            "tracked: write it with its file (`path#Name`)",
        ),
        ("glob_matches_nothing", HEAD, "x matches no file"),
        (
            "glob_matches_nothing",
            "ambiguous_repositories",
            "`x` matches files in more than one of this document's repositories, so it is not "
            "tracked",
        ),
    ],
)
def test_a_withheld_detail_keeps_its_reason_in_the_text(
    code: anchor_grammar.WarningCode, detail: str, text: str
) -> None:
    """Fails when a caller who does not read the scope's repositories is served the commit,
    or a sentence the withheld detail contradicts (an ambiguous name as one with no
    definition)."""
    warning = AnchorWarning(code, "x", "inline", "", detail)
    (served,) = anchor_views.warnings_served([warning], reads_scope=False)
    assert (served.detail, served.text) == ("", text)


def test_tombstoned_rows_are_never_served() -> None:
    live = _row("a1", DOCUMENT_KEY, "glob", "src/**")
    dead = _row("a2", DOCUMENT_KEY, "glob", "lib/**", tombstoned_at=T0)
    (served,) = anchor_views.served(
        [live, dead], SectionLookup([]), readable=set(), auto_seen=False
    )
    assert (served.anchor_key, served.coverage_only) == ("a1", "glob")


def test_anchors_are_served_in_text_order_whatever_order_the_store_keeps() -> None:
    """Sections in text order, then channel and declaration: never the store's order,
    which hashes the document's address and leads with the repository."""
    found = _recorded()
    assert found.record is not None
    where = SectionLookup(from_record(found.record["sections"]))
    served = anchor_views.served(found.rows[::-1], where, readable=set(), auto_seen=False)
    assert [(a.section, a.declared) for a in served] == [
        ("", "src/billing.py"),
        ("Billing", "#charge"),
        ("Billing", "#gone_away"),
    ]
    assert anchor_views.served(found.rows, where, readable=set(), auto_seen=False) == served


async def test_an_outline_of_many_sections_is_served_in_linear_time(reads: set[str]) -> None:
    """Each entry's section, address and anchors are found once: an outline of 20,000
    sections of one title is served within seconds, where a scan of every section per
    entry or per address takes minutes."""
    text = "# Step\n\n<!-- loom:covers #charge -->\nCall it.\n" * 20_000
    found = _recorded(text)
    started = time.perf_counter()
    out = await _outline(found, _doc(text))
    assert time.perf_counter() - started < 10
    assert [e.address for e in out.sections[:2]] == ["Step", "Step [2]"]
    placed = [len(e.anchors) for e in out.sections]
    assert placed[: EXPLICIT_ANCHORS_MAX + 1] == [1] * EXPLICIT_ANCHORS_MAX + [0]
    assert sum(placed) == EXPLICIT_ANCHORS_MAX
    assert out.sections[1].anchors[0].section == "Step [2]"


async def test_anchors_behind_the_text_say_so(reads: set[str]) -> None:
    out = await _outline(_recorded(), _doc(TEXT + "\nMore.\n"))
    assert out.anchors_current is False


async def test_a_document_with_no_record_answers_its_outline_alone(reads: set[str]) -> None:
    out = await _outline(DocumentAnchors())
    assert out.document_anchors == [] and out.anchor_warnings == []
    assert all(e.section_key == "" and e.anchors == [] for e in out.sections)
    assert (out.scope_via, out.anchors_current) == ("none", False)


def _list_row(uri: str) -> DocumentListRow:
    row = {
        "namespace": "docs",
        "source_uri": uri,
        "title": "T",
        "tags": [],
        "ingested_at": T0,
        "superseded_at": None,
        "chunk_count": 1,
        "version": 1,
        "content_sha256": f"h-{uri}",
    }
    return cast(DocumentListRow, row)


async def test_a_list_row_carries_a_warning_count_whatever_fields_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a projected list row leaves out a count above 0 its `fields` do not
    name (a reader who named it would get a 422 from a build without it), when a row
    with none grows the key nobody named, or when the counts go unread for a projection."""
    asked: list[tuple[dict[tuple[str, str], tuple[str, int]], bool]] = []

    async def page_parses(org: str, heads: Any, *, warnings: bool) -> document_parses.PageParses:
        asked.append((dict(heads), warnings))
        return document_parses.PageParses(anchor_warnings={("docs", "warned"): 2})

    monkeypatch.setattr(document_parses, "page_parses", page_parses)
    page = [_list_row("warned"), _list_row("clean")]

    async def listed(fields: list[str]) -> list[dict[str, Any]]:
        input = KnowledgeListInput(org="acme", namespace="docs", fields=fields)
        parsed = await document_reads.list_parses(input.org, page)
        facts = document_reads.ListFacts(parsed)
        return [r.model_dump() for r in document_reads.list_entries(page, input, facts)]

    bare = {"namespace": "docs", "title": "T"}
    assert await listed(["title"]) == [
        {**bare, "source_uri": "warned", "anchor_warnings": 2},
        {**bare, "source_uri": "clean"},
    ]
    heads = {("docs", "warned"): ("h-warned", 1), ("docs", "clean"): ("h-clean", 1)}
    assert asked == [(heads, True)]
    named = await listed(["title", "anchor_warnings"])
    assert [r["anchor_warnings"] for r in named] == [2, 0]


async def test_a_marker_above_the_first_heading_turns_the_whole_document_off(
    reads: set[str],
) -> None:
    reads.add(BILLING.code_namespace)
    text = TEXT.replace("# Guide", "<!-- loom:auto-anchors off -->\n\n# Guide")
    found = _recorded(text)
    assert found.record["auto_anchors"] == 0
    out = await _outline(found, _doc(text))
    assert out.automatic is not None
    assert (out.automatic.allowed, out.automatic.off_by, out.automatic.off_sections) == (
        False,
        "",
        [""],
    )


async def test_a_file_anchor_in_a_section_a_marker_turns_off_reads_auto_off(
    reads: set[str],
) -> None:
    reads.add(BILLING.code_namespace)
    text = (
        "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py -->\n\nIt pays.\n\n"
        "## Refunds\n\n<!-- loom:auto-anchors off -->\n<!-- loom:covers src/refund.py -->\n\n"
        "It refunds.\n"
    )
    out = await _outline(_recorded(text), _doc(text))
    coverage = {a.declared: a.coverage_only for e in out.sections for a in e.anchors}
    assert coverage == {"src/billing.py": "file_no_names", "src/refund.py": "auto_off"}
    assert out.automatic is not None and out.automatic.off_sections == ["Refunds"]


async def test_a_marker_in_a_hidden_passage_turns_no_section_off(reads: set[str]) -> None:
    """Fails when the outline reads markers in the stored text: the parse never read a
    marker in a passage the original hid, so it turns no section off."""
    reads.add(BILLING.code_namespace)
    r = hidden_text.join_parts(
        [
            Part("# Guide"),
            Part("## Refunds"),
            Part("<!-- loom:auto-anchors off -->", "vanish"),
            Part("It refunds."),
        ]
    )
    hidden_json = hidden_text.spans_json(r.spans, checked=True)
    out = await _outline(_recorded(r.content, hidden_json), _doc(r.content, hidden_json))
    assert out.anchors_current is True
    assert out.automatic is not None and out.automatic.off_sections == []


async def test_marker_sections_are_read_from_the_text_when_the_record_trails_it(
    reads: set[str],
) -> None:
    """The marker sits where the record's next section started: the record's offsets
    would place it there."""
    reads.add(BILLING.code_namespace)
    now = _doc(TEXT.replace("Intro.\n\n", "Intro.\n\n<!-- loom:auto-anchors off -->\n\n"))
    out = await _outline(_recorded(), now)
    assert out.anchors_current is False
    assert out.automatic is not None and out.automatic.off_sections == ["Guide"]


async def test_an_unknown_scope_repository_answers_as_one_the_caller_cannot_read(
    reads: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope repository the registry lacks counts as one the caller does not read: the
    outline of a scope with it equals the one with a repository the caller cannot read,
    so it tells neither apart, and serves no automatic block."""
    private = Repository("abcdef0123", "acme/private", "acme-private")
    reads.add(BILLING.code_namespace)
    found = _recorded()
    assert found.record is not None
    rec = cast(
        document_parses.ParseRow,
        {**found.record, "repo_ids": [BILLING.repo_id, private.repo_id]},
    )
    scoped = DocumentAnchors(rec, found.rows)
    unknown = await _outline(scoped)
    monkeypatch.setattr(
        anchor_views,
        "repositories_by_id",
        lambda org: {BILLING.repo_id: BILLING, private.repo_id: private},
    )
    unreadable = await _outline(scoped)
    assert unknown.model_dump() == unreadable.model_dump()
    assert unknown.automatic is None and unknown.repositories == ["acme/billing"]


# what a reader's write leaves beside the explicit rows where automatic anchors are on
BOUNDS = [
    AnchorWarning("limit_exceeded", "", "automatic", "Billing", "automatic:16/17"),
    AnchorWarning("limit_exceeded", detail="anchor_rows:4000"),
]


def _with_derived(found: DocumentAnchors) -> DocumentAnchors:
    """`found` with an automatic anchor and a per-section row of the document-level file
    anchor in Billing, and the bounds such rows meet."""
    assert found.record is not None
    billing = next(
        s.key for s in from_record(found.record["sections"]) if s.path[-1:] == ("Billing",)
    )
    automatic = _row(anchor_key(billing, "automatic", "refund"), billing, "symbol", "refund")
    companion = _row(
        anchor_key(billing, "frontmatter", "src/billing.py"), billing, "file", "src/billing.py"
    )
    warnings = [UNRESOLVED, *BOUNDS]
    rec = cast(
        document_parses.ParseRow,
        {**found.record, "anchor_warnings": json.dumps([w.as_json() for w in warnings])},
    )
    rows = [{**automatic, "channel": "automatic"}, {**companion, "channel": "frontmatter"}]
    return DocumentAnchors(rec, [*found.rows, *cast(list[AnchorRow], rows)])


async def test_derived_rows_and_their_bounds_go_only_to_a_reader_of_the_scope(
    reads: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such rows exist only where automatic anchors are on: anyone else is served the
    outline of the same record without them, which is also the outline of a scope whose
    repository the registry lacks. A reader is served them."""
    found = _recorded()
    derived = _with_derived(found)
    hidden = await _outline(derived)
    assert hidden.model_dump() == (await _outline(found)).model_dump()
    with monkeypatch.context() as m:
        m.setattr(anchor_views, "repositories_by_id", lambda org: {})
        assert (await _outline(derived)).model_dump() == hidden.model_dump()
    reads.add(BILLING.code_namespace)
    shown = await _outline(derived)
    billing = next(e for e in shown.sections if e.title == "Billing")
    assert {(a.channel, a.declared) for a in billing.anchors} >= {
        ("automatic", "refund"),
        ("frontmatter", "src/billing.py"),
    }
    assert shown.anchor_warnings == [anchor_views.warning_out(w) for w in [UNRESOLVED, *BOUNDS]]


async def test_a_list_row_counts_the_bounds_of_derived_rows_only_for_a_reader_of_the_scope(
    reads: set[str],
) -> None:
    """The count is of the warnings the document's outline serves the caller; a bound of
    the explicit anchors is served to everyone."""
    key = ("docs", "doc://guide.md")
    explicit = AnchorWarning("limit_exceeded", detail="explicit_anchors:500")
    stored = [json.dumps(w.as_json()) for w in [explicit, *BOUNDS]]

    async def counted(repo_ids: list[str]) -> int:
        bounds = document_parses.Bounds(stored, repo_ids)
        parsed = document_parses.PageParses(anchor_warnings={key: 4}, bounds={key: bounds})
        return (await anchor_views.warning_counts("acme", parsed)).anchor_warnings[key]

    assert await counted([BILLING.repo_id]) == 2
    reads.add(BILLING.code_namespace)
    assert await counted([BILLING.repo_id]) == 4
    assert await counted([BILLING.repo_id, "0a1b2c3d4e"]) == 2  # one the registry lacks
