"""A proposal's citations on the write path, and the guards that keep the grade `cited`
to rows whose references the server checked."""

from __future__ import annotations

import json
from typing import Any

import pydantic
import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import citations
from server.knowledge.domain import citation_pointer
from server.memory.api.models_bulk import _BulkSetEntry
from server.memory.api.models_crud import MAX_PROPOSAL_CITATIONS, MemorySetInput
from server.memory.api.models_proposals import ProposalCitationCheck
from server.memory.app import proposal_citations, write
from server.memory.app.copy_ops import copied_memory_row
from server.memory.domain.grounding import CITED, VERBATIM
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from server.transport.mcp_schemas import _strip_blob_fields_from_knowledge
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_rmt_write_is_typed import _every_column_row

SHA = "a" * 64
QUOTE = "keeps every pinned row. It drops"


def _token(n: int = 0) -> str:
    return f"{n}:32:{'b' * 64}"


def _reference(key: str = "handbook", tokens: int = 1, **changed: Any) -> dict[str, Any]:
    return {
        "kind": "document",
        "namespace": "kb",
        "key": key,
        "version": 1,
        "sha256": SHA,
        "doc_sha256": "",
        "recheck": [_token(n) for n in range(tokens)],
        "missed": 0,
        **changed,
    }


def _write(**more: Any) -> MemorySetInput:
    cited = [{"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}]
    fields = {"org": "o", "namespace": "kb", "agent": "a", "memory_key": "k", "value": "v"}
    return MemorySetInput.model_validate({**fields, "citations": cited, **more})


async def test_citations_need_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a direct write with citations is stored, graded, or issues a
    statement before it is refused."""
    ch = RecordingCH().install(monkeypatch)
    sent = _write()
    with pytest.raises(ValidationError) as refused:
        await write._handle_memory_set(sent)
    assert refused.value.status_code == 422
    assert refused.value.to_detail()["code"] == "VALIDATION_FAILED"
    assert refused.value.extra == {"reason": "citations_need_proposed"}
    assert (sent._grounding, sent._evidence) == ("", "")
    assert ch.calls == []


def test_the_wire_model_bounds_the_citations() -> None:
    cited = {"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}
    assert len(_write(citations=[cited] * MAX_PROPOSAL_CITATIONS).citations) == 10
    with pytest.raises(pydantic.ValidationError):
        _write(citations=[cited] * (MAX_PROPOSAL_CITATIONS + 1))
    # No body sets the grade or the stored references.
    claimed = _write(_grounding=CITED, _evidence="{}", grounding=CITED, evidence="{}")
    assert (claimed._grounding, claimed._evidence) == ("", "")


def test_a_bulk_entry_cannot_claim_the_cited_grade() -> None:
    """Fails when a bulk entry, which sets the column directly and carries no checked
    reference, stores the grade `cited`."""
    with pytest.raises(pydantic.ValidationError) as refused:
        _BulkSetEntry(memory_key="k", value="v", grounding=CITED, evidence='{"citations": []}')
    assert "cited" in str(refused.value)
    # The grades of the extraction pass stay an entry's to set.
    kept = _BulkSetEntry(memory_key="k", value="v", grounding=VERBATIM, evidence="we said so")
    assert (kept.grounding, kept.evidence) == (VERBATIM, "we said so")


def _copy(src: Any, namespace: str) -> dict[str, Any]:
    return copied_memory_row(
        src,
        org=src.org,
        namespace=namespace,
        agent="b",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='"v"',
        from_memory_id=src.memory_id,
        from_namespace=src.namespace,
        actor="human:carol",
    )


def test_a_copy_into_another_namespace_drops_the_references() -> None:
    """Fails when a copy written into another namespace names a document of the
    source's namespace, or keeps the grade without the references."""
    stored = citation_pointer.wrap([_reference(namespace="src-ns")])
    cited = {"grounding": CITED, "evidence": stored, "user_id": "-", "session_id": "-"}
    src = _every_column_row().model_copy(update=cited)
    away = _copy(src, "dst-ns")
    assert (away["grounding"], away["evidence"]) == ("", "")
    # A copy of a namespace-wide row inside its namespace is read by the same readers
    # and keeps both.
    home = _copy(src, src.namespace)
    assert (home["grounding"], home["evidence"]) == (CITED, stored)
    # A copy is namespace-wide: one of a user's or a session's row would show every
    # reader of the namespace what that scope's proposal was allowed to cite.
    for scope in ({"user_id": "alice"}, {"session_id": "s1"}):
        own = _copy(src.model_copy(update=scope), src.namespace)
        assert (own["user_id"], own["session_id"]) == ("-", "-")
        assert (own["grounding"], own["evidence"]) == ("", ""), scope
    # Another grade's evidence travels as it did.
    quoted = _every_column_row().model_copy(update={"grounding": VERBATIM, "evidence": "said"})
    carried = _copy(quoted, "dst-ns")
    assert (carried["grounding"], carried["evidence"]) == (VERBATIM, "said")


def test_the_references_survive_the_write_retry_copy() -> None:
    """Fails when the copy a retried write starts from loses the grade or the
    references the first pass checked: the retry would store a proposal without them."""
    sent = _write(proposed=True)
    sent._grounding, sent._evidence = CITED, citation_pointer.wrap([_reference()])
    for again in (sent.model_copy(), sent.model_copy(update={"memory_type": "semantic"})):
        assert (again._grounding, again._evidence) == (sent._grounding, sent._evidence)
    assert "_evidence" not in sent.model_dump() and "_grounding" not in sent.model_dump()


def test_the_pin_tool_hides_citations() -> None:
    """Fails when the pin tool, which takes no proposal, lists `citations`, or the
    write tool stops listing it."""
    schema = MemorySetInput.model_json_schema()
    assert "citations" in schema["properties"]
    pin = _strip_blob_fields_from_knowledge("memory.pin", schema)
    assert "citations" not in pin["properties"] and "pinned" not in pin["properties"]
    listed = _strip_blob_fields_from_knowledge("memory.set", schema)
    assert "citations" in listed["properties"]


async def test_a_namespace_wide_write_cites_only_its_own_shared_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a proposal every reader of the namespace reads keeps a reference to
    another namespace's document or to one user's, or when a cited address with no
    document is refused instead of counted as missed."""
    heads: dict[str, Any] = {}

    async def document_heads(org: str, namespace: str, keys: list[str]) -> dict[str, Any]:
        assert (org, namespace) == ("o", "kb")
        return {k: heads[k] for k in keys if k in heads}

    async def check_citations(org: str, namespace: str, cited: Any) -> Any:
        answers = [CitationAnswer(verdict="unchecked", reason="missing") for _ in cited]
        return type("Out", (), {"citations": answers})()

    monkeypatch.setattr(citations, "document_heads", document_heads)
    monkeypatch.setattr(citations, "check_citations", check_citations)
    monkeypatch.setattr(citations, "current_auth", lambda: None)
    here = {"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}
    elsewhere = {"ref": {"key": "runbook", "version": 1, "namespace": "ops"}, "quote": QUOTE}

    for cited, index in (([here, elsewhere], 1), ([elsewhere], 0)):
        with pytest.raises(ValidationError) as refused:
            await proposal_citations.attach(_write(proposed=True, citations=cited))
        assert refused.value.extra == {"reason": "citation_not_shared", "index": index}

    heads["handbook"] = type("Head", (), {"user_id": "alice"})()
    with pytest.raises(ValidationError) as refused:
        await proposal_citations.attach(_write(proposed=True))
    assert refused.value.extra == {"reason": "citation_not_shared", "index": 0}

    # No document at the address: stored, and counted as missed.
    del heads["handbook"]
    absent = _write(proposed=True)
    await proposal_citations.attach(absent)
    assert absent._grounding == CITED
    [kept] = citation_pointer.parse(CITED, absent._evidence, "kb")
    assert (kept["key"], kept["recheck"], kept["missed"]) == ("handbook", [], 1)
    assert QUOTE not in absent._evidence

    # A proposal in one user's scope may cite what that user reads elsewhere.
    own = _write(proposed=True, user_id="alice", citations=[elsewhere])
    await proposal_citations.attach(own)
    [kept] = citation_pointer.parse(CITED, own._evidence, "kb")
    assert kept["namespace"] == "ops"


@pytest.mark.parametrize("named", ["@me", "acl-" + "0" * 24, "crs-" + "0" * 24])
async def test_a_namespace_no_reference_is_kept_for_is_refused(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """Fails when a reference is stored under `@me`, which names another collection
    for each reader, or under a reserved name."""
    monkeypatch.setattr(citations, "current_auth", lambda: None)
    cited = [{"ref": {"key": "handbook", "version": 1, "namespace": named}, "quote": QUOTE}]
    with pytest.raises(ValidationError) as refused:
        await proposal_citations.attach(_write(proposed=True, user_id="alice", citations=cited))
    assert refused.value.extra == {"reason": "citation_namespace", "index": 0}


# ---- the counts a reader is served -------------------------------------------------


class _Check:
    """`recheck_pointers`, recording each call's references."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.fails = fails
        monkeypatch.setattr(citations, "recheck_pointers", self)

    async def __call__(self, org: str, namespace: str, references: Any) -> list[CitationAnswer]:
        self.calls.append(list(references))
        if self.fails:
            raise RuntimeError("the store did not answer")
        return [
            CitationAnswer(verdict="found", recheck=token, text_sha256=SHA)
            for r in references
            for token in r["recheck"]
        ]


async def _checked(cited: list[list[dict[str, Any]] | None], shape: str = "") -> list[Any]:
    return await proposal_citations.checked("o", "kb", cited, op="memory.proposals", shape=shape)


async def test_rows_that_cite_nothing_make_no_check_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page without a stored token calls the check, or notes its shape."""
    check = _Check(monkeypatch)
    note_budget_shape("")
    missed_only = [_reference(tokens=0, sha256="", missed=2)]
    out = await _checked([[], missed_only, []], shape="citations")
    assert check.calls == [] and current_budget_shape() == ""
    assert out[0] is None and out[2] is None
    assert out[1] == ProposalCitationCheck(
        checked=True,
        note=citations.NOTE,
        verdict_counts={"found": 0, "not_in_cited_revision": 2, "unchecked": 0},
    )


async def test_one_check_takes_the_rows_whose_tokens_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page makes a second check call, sends more tokens than one check
    takes, or serves a row past the budget as anything but `checked: false`."""
    check = _Check(monkeypatch)
    note_budget_shape("")
    rows = [[_reference(f"doc-{n}", tokens=20)] for n in range(4)]
    rows.insert(1, [])
    # The last row would fit by itself: every citing row after the first that does not
    # fit is left out, so the page's answer does not depend on a later row's size.
    rows.append([_reference("small", tokens=1)])
    out = await _checked(rows, shape=proposal_citations.CITATIONS_SHAPE)
    [sent] = check.calls
    assert [r["key"] for r in sent] == ["doc-0", "doc-1"]
    # The shape the handler notes is the one the catalog prices.
    assert current_budget_shape() == proposal_citations.CITATIONS_SHAPE
    assert OP_SHAPE_BUDGETS_P99_MS["memory.proposals"] == {proposal_citations.CITATIONS_SHAPE: 700}
    assert [None if c is None else (c.checked, c.reason) for c in out] == [
        (True, ""),
        None,
        (True, ""),
        (False, "over_budget"),
        (False, "over_budget"),
        (False, "over_budget"),
    ]
    assert out[0].verdict_counts == {"found": 20, "not_in_cited_revision": 0, "unchecked": 0}
    assert out[3].verdict_counts == {} and out[3].documents == []


async def test_a_failed_check_reads_unavailable_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check that raised fails the caller, or a row's counts read zero
    instead of `unavailable`."""
    check = _Check(monkeypatch, fails=True)
    degradations.begin()
    out = await _checked([[_reference()], [], [_reference("other", tokens=60)]])
    assert len(check.calls) == 1
    assert out[0] == ProposalCitationCheck(checked=False, reason="unavailable")
    assert out[1] is None
    assert out[2] == ProposalCitationCheck(checked=False, reason="over_budget")
    assert any("citations_unread" in note for note in degradations.current())


async def test_a_row_whose_references_were_not_read_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row whose references could not be read answers as one that cites
    nothing, takes a share of the check, or leaves no degradation."""
    check = _Check(monkeypatch)
    degradations.begin()
    out = await _checked([None, [_reference()], [], None])
    assert [len(call) for call in check.calls] == [1]
    assert [None if c is None else (c.checked, c.reason) for c in out] == [
        (False, "unavailable"),
        (True, ""),
        None,
        (False, "unavailable"),
    ]
    assert [note for note in degradations.current() if "citations_unread" in note] == [
        "memory.proposals: citations_unread (2 listed proposals' text was not read)"
    ]

    # Unread rows alone: no check call, and the rows still say why they carry no count.
    check = _Check(monkeypatch)
    assert await _checked([None]) == [ProposalCitationCheck(checked=False, reason="unavailable")]
    assert check.calls == []


def test_a_check_serves_no_stored_hash_or_token() -> None:
    """Fails when the served check gains a field for a stored hash or token."""
    assert set(ProposalCitationCheck.model_fields) == {
        "checked",
        "reason",
        "verdict_counts",
        "reason_counts",
        "note",
        "documents",
    }
    served = json.dumps(ProposalCitationCheck.model_json_schema())
    assert "sha256" not in served and "recheck" not in served
