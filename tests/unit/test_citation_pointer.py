"""The reference a row keeps of the documents it cites: built from the quote check's
answers, stored without quoted text, parsed as untrusted text and counted for a reader."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_citations import Citation, CitationAnswer
from server.knowledge.domain import citation_pointer as pointer
from server.memory.domain.grounding import CITED, VERBATIM

NS = "kb"
SHA, DOC_SHA = "a" * 64, "d" * 64
TOKEN, OTHER_TOKEN = f"21:32:{'b' * 64}", f"60:14:{'c' * 64}"
QUOTE = "keeps every pinned row. It drops"


def _cite(key: str = "handbook", version: int = 1, namespace: str = "", **more: Any) -> Citation:
    ref = {"key": key, "version": version, "namespace": namespace}
    return Citation.model_validate({"ref": ref, "quote": QUOTE, **more})


def _found(token: str = TOKEN) -> CitationAnswer:
    answer = CitationAnswer(verdict="found", recheck=token, text_sha256=SHA)
    answer._doc_sha256 = DOC_SHA
    return answer


def _answer(verdict: str, reason: str = "") -> CitationAnswer:
    return CitationAnswer.model_validate({"verdict": verdict, "reason": reason})


def _reference(**changed: Any) -> dict[str, Any]:
    return {
        "kind": "document",
        "namespace": NS,
        "key": "handbook",
        "version": 1,
        "sha256": SHA,
        "doc_sha256": DOC_SHA,
        "recheck": [TOKEN],
        "missed": 0,
        **changed,
    }


def test_a_reference_holds_no_quote_text() -> None:
    """Fails when a reference, or the text a row stores for it, holds a quote's words or
    any field beyond the eight of the shape."""
    references = pointer.build([_cite()], [_found()], [NS])
    assert references == [_reference()]
    stored = pointer.wrap(references)
    assert QUOTE not in stored and "quote" not in stored
    # Canonical: sorted keys and no spaces, so the same references store the same bytes.
    assert stored == json.dumps({"citations": references}, sort_keys=True, separators=(",", ":"))
    assert pointer.parse(CITED, stored, NS) == references


def test_build_groups_by_document_revision_and_counts_the_missed() -> None:
    """Fails when two citations of one revision make two references, when the order of
    first citation is lost, or when a citation that did not read `found` keeps a token
    or goes uncounted."""
    citations = [
        _cite("handbook"),
        _cite("runbook", 3, namespace="ops"),
        _cite("handbook"),
        _cite("handbook", 2),
        _cite("handbook"),
    ]
    answers = [
        _found(TOKEN),
        _answer("unchecked", "unreadable"),
        _answer("not_in_cited_revision"),
        _answer("unchecked", "superseded"),
        _found(OTHER_TOKEN),
    ]
    references = pointer.build(citations, answers, [NS, "ops", NS, NS, NS])
    assert references == [
        _reference(recheck=[TOKEN, OTHER_TOKEN], missed=1),
        _reference(namespace="ops", key="runbook", version=3, sha256="", doc_sha256="",
                   recheck=[], missed=1),
        _reference(version=2, sha256="", doc_sha256="", recheck=[], missed=1),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("grounding", "evidence"),
    [
        (VERBATIM, "we deploy on tuesdays"),  # a transcript quote
        (VERBATIM, '{"citations": []}'),  # a quote that is valid JSON
        (CITED, '{"said": "we deploy on tuesdays"}'),
        (CITED, ""),
        (CITED, "not json"),
        (CITED, "[1, 2]"),
        (CITED, '{"citations": []}'),
        (VERBATIM, pointer.wrap([_reference()])),  # a wrapped list under another grade
        ("", pointer.wrap([_reference()])),
        (CITED, pointer.wrap([_reference(recheck=["21:32:xyz"])])),  # a malformed token
        (CITED, pointer.wrap([_reference(recheck=[f"-1:32:{'b' * 64}"])])),
        (CITED, pointer.wrap([_reference(sha256="abc")])),
        (CITED, pointer.wrap([_reference(version=-1)])),
        (CITED, pointer.wrap([_reference(version=True)])),
        (CITED, pointer.wrap([_reference(missed=51)])),
        (CITED, pointer.wrap([_reference(namespace="@me")])),
        (CITED, pointer.wrap([_reference(namespace="")])),
        (CITED, pointer.wrap([_reference(key="")])),
        (CITED, pointer.wrap([_reference(quote="the words")])),  # a field beyond the shape
        (CITED, pointer.wrap([_reference(), "handbook"])),
        (CITED, json.dumps({"citations": [_reference()], "more": 1})),
        (CITED, pointer.wrap([_reference(recheck=[TOKEN] * 26)] * 2)),  # 52 tokens
        (CITED, pointer.wrap([_reference(recheck=[])] * 51)),
        (CITED, json.dumps({"citations": [_reference(key="k" * pointer.MAX_STORED_BYTES)]})),
        # What the quote check's model refuses: one such row would fail a page's check.
        (CITED, pointer.wrap([_reference(kind="k" * 33)])),
        (CITED, pointer.wrap([_reference(namespace="n" * 129)])),
        (CITED, json.dumps({"citations": [_reference(key="hand\ud800book")]})),  # a lone surrogate
    ],
)
def test_parse_answers_no_citation_for_other_evidence(grounding: str, evidence: str) -> None:
    """Fails when text that is not a `cited` row's references reads as a citation, or
    raises: the column holds transcript quotes and whatever a bulk write stored."""
    assert pointer.parse(grounding, evidence, NS) == []


def test_a_reference_at_the_quote_checks_bounds_is_checked_again() -> None:
    """Fails when `parse` keeps a reference the quote check's model refuses, or drops
    one at the model's bounds: a kept reference must build a citation."""
    longest = _reference(kind="k" * 32, namespace="n" * 128, key="hándbook")
    kept = pointer.parse(CITED, pointer.wrap([longest]), NS)
    assert kept == [longest]
    [again] = [Citation.model_validate(c) for c in pointer.rechecks(kept)]
    assert (again.ref.kind, again.ref.namespace, again.ref.key) == ("k" * 32, "n" * 128, "hándbook")


def test_parse_never_raises_on_values_that_are_not_text() -> None:
    for evidence in (None, 7, b"{}", ["x"], "[" * 100_000):
        assert pointer.parse(CITED, evidence, NS) == []


def test_a_reference_without_the_newer_fields_parses_to_their_defaults() -> None:
    """Fails when a reference stored without `namespace`, `missed` or `doc_sha256` is
    dropped, or reads another namespace than the row's."""
    earlier = {"kind": "document", "key": "handbook", "version": 4, "sha256": SHA, "recheck": []}
    assert pointer.parse(CITED, json.dumps({"citations": [earlier]}), "team") == [
        {**earlier, "namespace": "team", "doc_sha256": "", "missed": 0}
    ]


def test_references_past_the_byte_bound_are_refused() -> None:
    """Fails when references past 16 KiB are stored, or the refusal carries another
    reason than `citations_too_large`."""
    at_bound = [_reference(key="k" * 16_000)]
    assert len(pointer.wrap(at_bound).encode()) <= pointer.MAX_STORED_BYTES
    for refuse in (
        lambda: pointer.wrap([_reference(key="k" * 16_300)]),
        # Counted in bytes: a two-byte character is two.
        lambda: pointer.wrap([_reference(key="é" * 8_200)]),
        lambda: pointer.refuse_oversized(["a" * 9_000, "b" * 9_000]),
    ):
        with pytest.raises(ValidationError) as refused:
            refuse()
        assert refused.value.status_code == 422
        assert refused.value.extra == {"reason": "citations_too_large"}
    # The same key cited twice is kept once.
    pointer.refuse_oversized(["a" * 9_000, "a" * 9_000])


def test_every_stored_token_is_checked_again_in_order() -> None:
    """Fails when a token is left out of the check, sent without its reference's text
    hash, or in another order than `summarize` reads the answers in."""
    references = [
        _reference(recheck=[TOKEN, OTHER_TOKEN]),
        _reference(key="empty", recheck=[], sha256="", missed=2),
        _reference(namespace="ops", key="runbook", version=3),
    ]
    again = [Citation.model_validate(c) for c in pointer.rechecks(references)]
    assert [(c.ref.namespace, c.ref.key, c.ref.version, c.ref.sha256, c.recheck) for c in again] == [
        (NS, "handbook", 1, SHA, TOKEN),
        (NS, "handbook", 1, SHA, OTHER_TOKEN),
        ("ops", "runbook", 3, SHA, TOKEN),
    ]  # fmt: skip
    assert not any(c.quote for c in again)


def test_summarize_adds_the_missed_to_not_in_cited_revision() -> None:
    """Fails when a citation that kept no token is counted as found, as unchecked, or
    not at all."""
    references = [_reference(recheck=[TOKEN, OTHER_TOKEN], missed=2), _reference(key="b", missed=1)]
    answers = [_found(), _answer("not_in_cited_revision", "partial_word"), _found()]
    summary = pointer.summarize(references, answers)
    assert summary["verdict_counts"] == {"found": 2, "not_in_cited_revision": 4, "unchecked": 0}
    assert summary["reason_counts"] == {"partial_word": 1}
    assert summary["documents"] == [
        {"namespace": NS, "key": "handbook", "revision": 1, "verdict": "not_in_cited_revision",
         "reason": "partial_word", "missed": 2},
        {"namespace": NS, "key": "b", "revision": 1, "verdict": "found", "reason": "", "missed": 1},
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("reason", "named"),
    [
        ("superseded", True),
        ("too_large", True),
        ("missing", False),
        ("unreadable", False),
        ("over_budget", False),
        ("revision_not_recorded", False),
        ("kind_not_checked", False),
    ],
)
def test_summarize_names_a_document_only_when_its_head_was_read(reason: str, named: bool) -> None:
    """Fails when `missing`, `unreadable` or `over_budget` yields a document line: each
    is what a caller who cannot read the document is answered, so a line would say the
    document is there."""
    summary = pointer.summarize([_reference()], [_answer("unchecked", reason)])
    assert summary["verdict_counts"] == {"found": 0, "not_in_cited_revision": 0, "unchecked": 1}
    assert summary["reason_counts"] == {reason: 1}
    lines = summary["documents"]
    assert [(d["key"], d["verdict"], d["reason"]) for d in lines] == (
        [("handbook", "unchecked", reason)] if named else []
    )


def test_summarize_names_no_document_for_a_reference_without_a_token() -> None:
    """Fails when a reference no token was kept for is named: nothing was read for it
    under the caller's token."""
    summary = pointer.summarize([_reference(recheck=[], sha256="", doc_sha256="", missed=3)], [])
    assert summary == {
        "verdict_counts": {"found": 0, "not_in_cited_revision": 3, "unchecked": 0},
        "reason_counts": {},
        "documents": [],
    }


def test_one_unread_token_keeps_the_document_unnamed() -> None:
    """Fails when a document is named although one of its tokens was not read."""
    summary = pointer.summarize(
        [_reference(recheck=[TOKEN, OTHER_TOKEN])], [_found(), _answer("unchecked", "unreadable")]
    )
    assert summary["documents"] == []
