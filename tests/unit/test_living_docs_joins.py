"""The four ledger joins of living documents on a fixture ledger."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from itertools import count
from typing import Any

from bench.living_docs_joins import joins

DOC_A = "repo-doc:abc:docs/a.md"
DOC_B = "repo-doc:abc:docs/b.md"
DOC_C = "repo-doc:abc:docs/c.md"
LONG = "repo-doc:abc:docs/" + "deep/" * 40 + "page.md"
_START = datetime(2026, 1, 1)
_TS = count()


def anchor(uri: str, section_key: str, path: str, kind: str = "symbol") -> dict[str, str]:
    return {
        "namespace": "code-x",
        "source_uri": uri,
        "section_key": section_key,
        "path": path,
        "kind": kind,
        "repo_id": "abc",
    }


ANCHORS = [
    anchor(DOC_A, "s1", "src/billing.py"),
    anchor(DOC_A, "s2", "src/tax.py"),
    anchor(DOC_B, "t1", "src/pay/", kind="glob"),
    # a document-level anchor covers every section of its document
    anchor(DOC_C, "", "lib/c.py", kind="file"),
]


def row(session: str, operation: str, namespace: str = "code-x", **args: Any) -> dict[str, Any]:
    """A ledger row, later than every row made before it: the export's fixed-width `ts`
    orders as a string."""
    ts = f"{_START + timedelta(seconds=next(_TS)):%Y-%m-%d %H:%M:%S}.000"
    return {
        "ts": ts,
        "org": "acme",
        "namespace": namespace,
        "session_id": session,
        "operation": operation,
        "args": {k: str(v) for k, v in args.items()},
    }


def sections(*entries: str) -> str:
    return json.dumps(list(entries))


def ledger() -> list[dict[str, Any]]:
    a1, a2 = f"code-x|{DOC_A}#s1", f"code-x|{DOC_A}#s2"
    return [
        # s1: an anchored session that is offered two sections, then reads their document
        row(
            "s1",
            "memory.for_file",
            path="src/billing.py",
            tags="repo:abc,lang:py",
            out_documents_shown=2,
            out_document_sections=sections(a1, a2),
            session_document_tokens=400,
        ),
        row(
            "s1",
            "memory.for_file",
            path="src/billing.py",
            tags="repo:abc",
            out_documents_shown=1,
            out_document_sections=sections(a1),
            session_document_tokens=700,
        ),
        row("s1", "knowledge.get", source_uri=DOC_A),
        # s2: an anchored session that is offered nothing
        row(
            "s2",
            "memory.for_file",
            path="src/x.py",
            tags="repo:abc",
            out_documents_shown=0,
            session_document_tokens=100,
        ),
        # s3: a session outside anchored repositories, whose offer is read only before
        row("s3", "knowledge.get", namespace="code-y", source_uri="doc-b"),
        row(
            "s3",
            "memory.for_file",
            path="y.py",
            tags="repo:zzz",
            out_documents_shown=1,
            out_document_sections=sections("code-y|doc-b#k"),
            session_document_tokens=2500,
        ),
        # s4: two stale hits; the code of one is read after
        row("s4", "knowledge.search", out_marked_sections=sections(a1, a2)),
        row("s4", "code.read_file", path="src/billing.py"),
        # s5: a stale hit whose document is written after
        row("s5", "loom_search", out_marked_sections=sections(a1)),
        row("s5", "knowledge.upsert", source_uri=DOC_A),
        # s6: a stale hit under a glob anchor; the code read is outside its prefix
        row("s6", "knowledge.search", out_marked_sections=sections(f"code-x|{DOC_B}#t1")),
        row("s6", "code.read_file", path="src/payments.py"),
        row("s6", "memory.for_file", path="src/other.py"),
        # s7: a stale hit acted on through its document-level anchor
        row("s7", "knowledge.search", out_marked_sections=sections(f"code-x|{DOC_C}#k9")),
        row("s7", "code.grep", path="lib/c.py"),
        # s8: the ledger cut a long URI in the entry; the write names it whole
        row("s8", "knowledge.search", out_marked_sections=sections(f"code-x|{LONG[:160]}#s1")),
        row("s8", "knowledge.upsert", source_uri=LONG),
        # no session: never joined
        row(
            "-",
            "memory.for_file",
            path="src/billing.py",
            tags="repo:abc",
            out_documents_shown=5,
            session_document_tokens=9000,
        ),
    ]


def test_hook_tokens_are_the_largest_running_total_of_each_session() -> None:
    tokens = joins(ledger(), ANCHORS)["hook_tokens"]
    # sessions 100, 700 and 2,500: p50 700 is past the guardrail
    assert tokens == {"sessions": 3, "p50": 700, "p95": 2500, "passes": False}


def test_covering_counts_sessions_in_anchored_repositories_that_were_shown_a_section() -> None:
    shown = joins(ledger(), ANCHORS)["covering"]
    assert (shown["k"], shown["n"], shown["passes"]) == (1, 2, True)


def test_a_handed_section_counts_as_used_only_when_its_document_is_read_after() -> None:
    used = joins(ledger(), ANCHORS)["handed_used"]
    assert (used["k"], used["n"], used["passes"]) == (2, 3, True)


def test_a_stale_hit_is_acted_on_by_reading_its_anchored_code_or_writing_its_document() -> None:
    stale = joins(ledger(), ANCHORS)["stale_action"]
    assert (stale["k"], stale["n"], stale["passes"]) == (4, 5, True)
    assert (stale["entries"]["k"], stale["entries"]["n"]) == (4, 6)


def test_a_malformed_section_list_names_no_section() -> None:
    rows = [row("s9", "knowledge.search", out_marked_sections="code-x|a#b,c")]
    assert joins(rows, ANCHORS)["stale_action"]["n"] == 0


def test_no_ledger_passes_nothing() -> None:
    out = joins([], ANCHORS)
    assert out["hook_tokens"]["passes"] is False
    assert [out[k]["n"] for k in ("covering", "handed_used", "stale_action")] == [0, 0, 0]
    assert not any(out[k]["passes"] for k in ("covering", "handed_used", "stale_action"))
