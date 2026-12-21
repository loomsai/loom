"""A required regression suite holds new text under a document address it covers: what
the admission decides, what the store refuses, what the refusal says, and that every
writer of a document row passes an admission."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.core.hashing import sha256_document_text
from server.identity.app import request_scope
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import document_gate, suite_checks
from server.knowledge.app import writes as kh
from server.knowledge.domain.document_gate import (
    NO_NEW_TEXT,
    DocumentAdmission,
    HeldDocument,
    decide,
)
from server.knowledge.store import documents as documents_repo
from tests.unit.document_admission import admitting
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _capture_inserts, _doc
from tests.unit.test_documents_repo import StubCH, _doc_row

ROOT = Path(__file__).resolve().parents[2]
URI = "kb://policy.md"
NEW, LIVE = "a" * 64, "b" * 64


def _check(state: str = "missing", **over: Any) -> suite_checks.Checks:
    fields: dict[str, Any] = {
        "suite": "billing",
        "revision": 3,
        "state": state,
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "required": True,
        **over,
    }
    return suite_checks.Checks(**fields)


def _suites(
    monkeypatch: pytest.MonkeyPatch,
    covered: dict[str, suite_checks.Checks],
    live: dict[str, str],
    versions: dict[str, int] | None = None,
) -> dict[str, list[Any]]:
    """The required suites cover the addresses of `covered`, each with one answer for
    every text; `live` is the hash of each address's live head, and `versions` its
    version (0 when not given). Returns what was read."""
    read: dict[str, list[Any]] = {"suites": [], "heads": []}

    async def for_documents(org: str, namespace: str, contents: Any, **kw: Any) -> dict[Any, Any]:
        assert kw == {"required_only": True}
        read["suites"].append((org, namespace, list(contents)))
        return {pair: covered[pair[0]] for pair in contents if pair[0] in covered}

    async def heads(org: str, namespace: str, uris: list[str], **kw: Any) -> dict[str, Any]:
        read["heads"].append(list(uris))
        return {
            u: documents_repo.DocumentHead((versions or {}).get(u, 0), live[u], "-", 0)
            for u in uris
            if u in live
        }

    monkeypatch.setattr(suite_checks, "for_documents", for_documents)
    monkeypatch.setattr(documents_repo, "document_heads", heads)
    return read


def test_new_text_under_a_covered_address_is_held() -> None:
    check = _check("failed", passed=2, failed=1)
    admission = decide("o", "ns", [(URI, NEW), ("kb://free.md", NEW)], {(URI, NEW): check}, {})
    assert admission.passed == {("kb://free.md", NEW)}
    assert admission.held == (
        HeldDocument(
            source_uri=URI,
            suite="billing",
            revision=3,
            state="failed",
            passed=2,
            failed=1,
            unavailable=0,
            content_sha256=NEW,
        ),
    )
    assert not admission.admits({**_doc_row(), "org": "o", "content_sha256": NEW})
    # The same text is admitted once the suite holds satisfied checks for it.
    after = decide("o", "ns", [(URI, NEW)], {(URI, NEW): _check("satisfied", passed=3)}, {})
    assert after.held == () and after.passed == {(URI, NEW)}


def test_the_same_text_and_a_permission_change_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write of the hash the live head already holds stores no new text: a permission,
    tag or description change, a re-chunk. Only an address whose text is not satisfied
    has its head read."""
    read = _suites(monkeypatch, {URI: _check(), "kb://b.md": _check("satisfied")}, {URI: LIVE})
    pairs = [(URI, LIVE), ("kb://b.md", NEW), ("kb://free.md", NEW)]
    admission = asyncio.run(document_gate.admit("o", "ns", pairs))
    assert admission.held == () and admission.passed == set(pairs)
    assert read == {"suites": [("o", "ns", pairs)], "heads": [[URI]]}
    assert admission.admits({**_doc_row(), "org": "o", "source_uri": URI, "content_sha256": LIVE})


def _edit(**fields: Any) -> Any:
    return kh.handle_knowledge_update_metadata(
        KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri="doc-a", **fields)
    )


def test_a_title_change_under_a_covered_address_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hash covers the title: a new title is new text, a new description is not."""
    rows = _capture_inserts(monkeypatch)
    doc = _doc(ingestion_id="")

    async def get_one(*a: Any, **kw: Any) -> Any:
        return doc

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    read = _suites(
        monkeypatch, {"doc-a": _check()}, {"doc-a": doc.content_sha256}, {"doc-a": doc.version}
    )

    with pytest.raises(ChecksRequiredError) as refused:
        asyncio.run(_edit(title="New title"))
    assert rows == []
    [held] = refused.value.held
    assert (held.source_uri, held.content_sha256) == (
        "doc-a",
        sha256_document_text("New title\nbody text"),
    )

    out = asyncio.run(_edit(description="said another way"))
    assert out.updated and [r["description"] for r in rows] == ["said another way"]
    assert read["suites"][-1] == ("o", "n", [("doc-a", doc.content_sha256)])


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("many", [False, True], ids=["insert_one", "insert_many"])
@pytest.mark.parametrize(
    "admission",
    [
        NO_NEW_TEXT,
        DocumentAdmission("clickhouse", "ns"),
        DocumentAdmission("clickhouse", "ns", frozenset({("kb://policy.md", "d" * 64)})),
        DocumentAdmission("clickhouse", "other", frozenset({("kb://policy.md", "c" * 64)})),
    ],
    ids=["none", "empty", "another text", "another namespace"],
)
def test_a_live_row_the_admission_does_not_name_is_refused(
    many: bool, admission: DocumentAdmission, authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's own check: a writer that asked the suites about another text, another
    namespace or nothing stores no row, under either authority: the check runs before
    the Postgres commit as before the ClickHouse insert."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    async def commit(*a: Any, **kw: Any) -> Any:
        pytest.fail("a row no admission names reached the Postgres commit")

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg_documents, "commit", commit)
    ch, row = StubCH(), _doc_row()
    with pytest.raises(BackendUnavailableError, match="not checked against the regression"):
        if many:
            named = {**row, "source_uri": "kb://named.md"}
            both = DocumentAdmission(
                admission.org, admission.namespace, admission.passed | admitting(named).passed
            )
            asyncio.run(
                documents_repo.insert_many([named, row], admission=both, over={}, ch=ch)  # type: ignore[arg-type]
            )
        else:
            asyncio.run(
                documents_repo.insert_one(row, admission=admission, over=0, ch=ch)  # type: ignore[arg-type]
            )
    assert ch.insert_calls == [] and ch.query_one_calls == [] and ch.query_all_calls == []


def test_a_tombstone_needs_no_admission() -> None:
    ch = StubCH()
    tombstone = {**_doc_row(), "superseded_at": _doc_row()["ingested_at"]}
    asyncio.run(
        documents_repo.insert_one(tombstone, admission=NO_NEW_TEXT, over=0, ch=ch)  # type: ignore[arg-type]
    )
    [(table, rows, _)] = ch.insert_calls
    assert table == "loom.documents" and rows == [tombstone]


@pytest.mark.parametrize("failing", ["suites", "heads"])
def test_a_read_that_fails_refuses_new_text(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    _suites(monkeypatch, {URI: _check()}, {})

    async def down(*a: Any, **kw: Any) -> Any:
        raise TimeoutError("replica behind")

    target = suite_checks if failing == "suites" else documents_repo
    monkeypatch.setattr(target, "for_documents" if failing == "suites" else "document_heads", down)
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(document_gate.admit("o", "ns", [(URI, NEW)]))
    assert refused.value.status_code == 503 and "replica behind" not in refused.value.message
    with pytest.raises(BackendUnavailableError):
        asyncio.run(document_gate.require("o", "ns", URI, NEW))


# The writers of a row that stores no text: a deletion, a move's delete of the source
# and a restore's undo.
_NO_TEXT_WRITERS = {"_delete_found", "_bulk_delete_judged", "_delete_source", "_undo"}
_STORE = "server.knowledge.store.documents"


def _document_inserts(path: Path) -> list[tuple[str, ast.Call]]:
    """Each call of the document store's `insert_one` / `insert_many` in the module,
    with the name of the function that makes it."""
    tree = ast.parse(path.read_text())
    aliases = {
        (name.asname or name.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "server.knowledge.store"
        for name in node.names
        if name.name == "documents"
    }
    own = path.as_posix().endswith("server/knowledge/store/documents.py")
    calls: list[tuple[str, ast.Call]] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            through_alias = (
                isinstance(f, ast.Attribute)
                and isinstance(f.value, ast.Name)
                and f.value.id in aliases
                and f.attr in ("insert_one", "insert_many")
            )
            in_store = own and isinstance(f, ast.Name) and f.id in ("insert_one", "insert_many")
            if through_alias or in_store:
                calls.append((function.name, node))
    return calls


def test_every_document_writer_passes_an_admission() -> None:
    """Fails when a route that stores a document row is added without the suite read: a
    call with no `admission`, or one passing `NO_NEW_TEXT` from a function that stores
    text."""
    seen: dict[str, set[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        for function, call in _document_inserts(path):
            where = f"{path.relative_to(ROOT)}:{call.lineno} ({function})"
            passed = [k.value for k in call.keywords if k.arg == "admission"]
            assert len(passed) == 1, f"{where} passes no admission"
            no_text = isinstance(passed[0], ast.Name) and passed[0].id == "NO_NEW_TEXT"
            assert no_text == (function in _NO_TEXT_WRITERS), where
            seen.setdefault(str(path.relative_to(ROOT)), set()).add(function)
    # The scan found the writers: an import style it does not follow would pass it empty.
    assert set(seen) == {
        "server/knowledge/app/ingest_run.py",
        "server/knowledge/app/move.py",
        "server/knowledge/app/restore.py",
        "server/knowledge/app/source_sync_mirror.py",
        "server/knowledge/app/source_worker_turns.py",
        "server/knowledge/app/writes.py",
        "server/knowledge/store/documents.py",
    }
    assert {f for fs in seen.values() for f in fs} >= _NO_TEXT_WRITERS
    # No module binds the two functions by name, which the scan would not follow.
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module == _STORE:
                assert not {n.name for n in node.names} & {"insert_one", "insert_many"}, path


def _held(**over: Any) -> HeldDocument:
    fields: dict[str, Any] = {
        "source_uri": URI,
        "suite": "billing",
        "revision": 3,
        "state": "failed",
        "passed": 2,
        "failed": 1,
        "unavailable": 0,
        "content_sha256": NEW,
        **over,
    }
    return HeldDocument(**fields)


def test_the_refusal_names_the_address_the_suite_and_the_hash() -> None:
    error = ChecksRequiredError([_held(), _held(source_uri="kb://b.md")], narrowed=False)
    assert (error.status_code, error.code) == (409, "CHECKS_REQUIRED")
    for part in (URI, "'billing'", "revision 3", "knowledge.suites.submit_results", "source_uri"):
        assert part in error.message
    assert "1 more document is held" in error.message
    assert error.extra["held_total"] == 2
    assert error.extra["held"][0] == {
        "source_uri": URI,
        "suite": "billing",
        "revision": 3,
        "state": "failed",
        "passed": 2,
        "failed": 1,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": NEW,
    }


def test_a_held_text_keeps_its_drifted_cases_in_the_refusal_and_the_sync_record() -> None:
    """Fails when the cases left out because their pinned evidence changed are served
    by the refusal and lost from the record a source's status reads."""
    from server.knowledge.domain import document_gate as rules
    from server.knowledge.domain.sources import checks_held_shown

    held = _held(state="missing", failed=0, drifted=2)
    error = ChecksRequiredError([held], narrowed=False)
    assert error.extra["held"][0]["drifted"] == 2
    # Results cannot clear drift: the message names the re-pin, then results for the
    # address at the revision it writes.
    assert error.message.startswith(
        f"'{URI}' is held by required regression suite 'billing' (revision 3, missing): "
        "2 cases drifted: the pinned evidence changed or is gone; an administrator of the "
        "namespace pins the current evidence (Pin current evidence on the Regression suites "
        "page, or `loom suites show billing --namespace <namespace> --out suite.json`, then "
    )
    assert error.message.endswith(
        "removed from suite.json first), then records passing results at the new revision "
        f"for content hash {NEW} with knowledge.suites.submit_results (source_uri), then "
        "send the same write again."
    )
    for message in (
        ChecksRequiredError([_held()], narrowed=False).message,
        ChecksRequiredError([held], narrowed=True).message,  # served no counts, so no drift
    ):
        assert "drifted" not in message and "new revision" not in message
        assert message.endswith(
            f"records passing results for content hash {NEW} with "
            "knowledge.suites.submit_results (source_uri), then send the same write again."
        )
    record = rules.held_record(held, revision="")
    assert record["drifted"] == 2
    (shown,) = checks_held_shown({"checks_held": {"k": record}})["checks_held"]
    assert (shown["state"], shown["drifted"]) == ("missing", 2)
    # a record a build without the field wrote reads no drift
    del record["drifted"]
    assert checks_held_shown({"checks_held": {"k": record}})["checks_held"][0]["drifted"] == 0


def test_a_narrowed_token_gets_no_state_and_no_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token narrowed below the namespace reads the address, the suite, its revision
    and the hash of the text it sent, and nothing the results say."""
    monkeypatch.setattr(request_scope, "request_narrowed", lambda: True)
    monkeypatch.setattr(document_gate, "request_narrowed", lambda: True)
    admission = DocumentAdmission("o", "ns", held=(_held(),))
    entry = {"source_uri": URI, "suite": "billing", "revision": 3, "state": ""}
    assert document_gate.held_wire(admission) == [{**entry, "content_sha256": NEW}]
    error = document_gate.refusal(admission)
    assert error.extra["held"] == [{**entry, "content_sha256": NEW}]
    assert "failed" not in error.message


def test_a_learning_promotion_a_suite_holds_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promotion to knowledge writes through `knowledge.upsert`: a held document is
    the review's own 409, raised before the candidate's status row."""
    from server.memory.app import learnings

    rows = _capture_inserts(monkeypatch)
    candidate = "11111111-2222-3333-4444-555555555555"
    uri = f"learning://{candidate}"

    async def none(*a: Any, **kw: Any) -> Any:
        return None

    async def zero(*a: Any, **kw: Any) -> int:
        return 0

    async def no_duplicate(*a: Any, **kw: Any) -> str:
        return ""

    from server.knowledge.store import chunks as chunks_repo

    monkeypatch.setattr(documents_repo, "get_one", none)
    monkeypatch.setattr(chunks_repo, "count_active_for_doc", zero)
    monkeypatch.setattr(kh, "_duplicate_of", no_duplicate)
    monkeypatch.setattr(kh.codes_state, "refuse_width", none)
    _suites(monkeypatch, {uri: _check()}, {})
    row = {
        "candidate_id": candidate,
        "memory_key": "refund_window",
        "proposed_value": "Refunds close after 30 days.",
        "source_kind": "memory_supporters",
    }
    with pytest.raises(ChecksRequiredError) as refused:
        asyncio.run(learnings._do_promote_to_knowledge("o", "ns", row, "admin", ""))
    [held] = refused.value.held
    assert (held.source_uri, held.suite, held.content_sha256) == (
        uri,
        "billing",
        sha256_document_text("refund_window\nRefunds close after 30 days."),
    )
    assert rows == []


def test_the_rolling_upgrade_rule_states_both_cases() -> None:
    page = (ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    rules = re.split(r"\n(?=\d+\. )", page)
    [rule] = [r for r in rules if "holds new text under a document address" in r]
    text = " ".join(rule.split())
    # A server of the earlier build writes a covered document unchecked.
    assert "earlier build" in text and "writes a covered document unchecked" in text
    # A source worker of the earlier build ends its turn at the first held put.
    assert "source worker" in text and "CHECKS_REQUIRED" in text
    assert "before" in text and "publish" in text
