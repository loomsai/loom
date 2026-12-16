"""The report rules in `server.knowledge.domain.reports`: targets, evidence references
and the transitions a maintainer action makes."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain.reports import (
    MAX_EVIDENCE,
    REFERENCE_REASONS,
    RESOLVE_REASONS,
    SEARCH_MAX_BYTES,
    ReportRefused,
    after_evidence,
    check_accepted,
    check_action,
    check_evidence,
    check_reference,
    check_resolution,
    check_search,
    check_target,
    next_state,
    parse_search,
    reference_gone,
    search_text,
)


def test_a_missing_knowledge_report_needs_no_target() -> None:
    check_target("missing", "", "")


@pytest.mark.parametrize("kind", ["incorrect", "outdated"])
def test_an_incorrect_or_outdated_report_names_its_target(kind: str) -> None:
    with pytest.raises(ReportRefused, match="names the memory or document"):
        check_target(kind, "", "")
    check_target(kind, "memory", "deploy_config")


def test_a_target_has_both_its_kind_and_its_key() -> None:
    with pytest.raises(ReportRefused, match="names its memory key"):
        check_target("incorrect", "document", "")
    with pytest.raises(ReportRefused, match="needs target_kind"):
        check_target("missing", "", "doc-1")


def test_only_a_document_names_the_doc_id_it_was_read_as() -> None:
    with pytest.raises(ReportRefused, match="names the target_doc_id"):
        check_target("incorrect", "document", "gdrive:plan")
    check_target("incorrect", "document", "gdrive:plan", "doc-1")
    with pytest.raises(ReportRefused, match="only for a document"):
        check_target("incorrect", "memory", "deploy_config", "doc-1")


RESULT = "schema_check:5f0c8b52-7d4e-4c55-9a51-0d1c2b3a4f5e"


def test_evidence_keeps_order_and_drops_repeats() -> None:
    refs = ["gap:g1", RESULT, "run:r-9", "gap:g1", "reflection:x.1", RESULT]
    assert check_evidence(refs) == ["gap:g1", RESULT, "run:r-9", "reflection:x.1"]


@pytest.mark.parametrize(
    "ref",
    [
        "memory:k",
        "gap:",
        "run",
        "gap:has space",
        "run:" + "x" * 129,
        # A result id is a UUID as the API serves it: no other id is a result's.
        "schema_check:r1",
    ],
)
def test_evidence_refuses_an_unknown_or_malformed_reference(ref: str) -> None:
    with pytest.raises(ReportRefused, match="evidence reference"):
        check_evidence([ref])


def test_evidence_is_bounded() -> None:
    with pytest.raises(ReportRefused, match=f"at most {MAX_EVIDENCE}"):
        check_evidence([f"run:r{i}" for i in range(MAX_EVIDENCE + 1)])
    # Repeats do not count toward the bound.
    refs = [f"run:r{i}" for i in range(MAX_EVIDENCE)]
    assert check_evidence(refs + refs[:5]) == refs


@pytest.mark.parametrize(
    ("state", "action", "after"),
    [
        ("open", "take", "taken"),
        ("taken", "take", "taken"),
        ("taken", "release", "open"),
        ("open", "request_evidence", "needs_evidence"),
        ("taken", "resolve", "resolved"),
        ("needs_evidence", "dismiss", "dismissed"),
        ("resolved", "reopen", "open"),
        ("dismissed", "reopen", "open"),
    ],
)
def test_maintainer_actions_move_the_report(state: str, action: str, after: str) -> None:
    assert next_state(state, action) == after


@pytest.mark.parametrize(
    ("state", "action"),
    [("resolved", "take"), ("dismissed", "resolve"), ("open", "release"), ("open", "reopen")],
)
def test_an_action_that_does_not_apply_is_refused(state: str, action: str) -> None:
    with pytest.raises(ReportRefused):
        next_state(state, action)


@pytest.mark.parametrize("action", ["dismiss", "request_evidence", "reopen"])
def test_these_actions_say_why(action: str) -> None:
    with pytest.raises(ReportRefused, match="needs a reason"):
        check_action(action, reason="  ", resolution_revision="")
    check_action(action, reason="duplicate of another report", resolution_revision="")


def test_a_resolution_names_the_published_revision() -> None:
    with pytest.raises(ReportRefused, match="published revision"):
        check_reference("resolve", True, "", "", "", "")
    check_reference("resolve", True, "", "", "", "7")
    # Whether a resolve needs a revision depends on the report, which is not read yet.
    check_action("resolve", reason="", resolution_revision="")
    check_action("resolve", reason="", resolution_revision="memory:deploy_config@7")
    with pytest.raises(ReportRefused, match="only for resolve"):
        check_action("take", reason="", resolution_revision="memory:deploy_config@7")


@pytest.mark.parametrize(
    ("state", "assignee", "after"),
    [
        ("needs_evidence", "maintainer-a", "taken"),
        ("needs_evidence", "", "open"),
        ("taken", "maintainer-a", "taken"),
        ("open", "", "open"),
    ],
)
def test_evidence_from_the_reporter_returns_the_report(
    state: str, assignee: str, after: str
) -> None:
    assert after_evidence(state, assignee) == after


def test_a_closed_report_takes_no_more_evidence() -> None:
    with pytest.raises(ReportRefused, match="takes no more evidence"):
        after_evidence("dismissed", "")


def _refused(call: Any, *args: Any, **kwargs: Any) -> ReportRefused:
    with pytest.raises(ReportRefused) as caught:
        call(*args, **kwargs)
    return caught.value


def test_every_resolve_refusal_has_a_reason() -> None:
    """A caller acts on the code, so a refusal of the resolution without one, or a code
    no check raises, breaks the contract. The words stay the ones a person reads."""
    refusals = [
        (
            _refused(check_reference, "resolve", True, "", "", "", " "),
            "revision_missing",
            "resolve names the published revision that corrected the target",
        ),
        (
            _refused(check_resolution, "7", 3, None),
            "target_gone",
            "the target is gone, so no published revision corrects it",
        ),
        (
            _refused(check_resolution, "draft-8", 3, 7),
            "not_a_revision",
            "resolution_revision is the target's revision number",
        ),
        (
            _refused(check_resolution, "3", 3, 3),
            "not_newer",
            "the target has no revision newer than reported revision 3",
        ),
        (
            _refused(check_resolution, "8", 3, 7),
            "not_served_revision",
            "readers are served revision 7, not 8",
        ),
        (
            _refused(check_accepted, "not_accepted"),
            "not_accepted",
            "the newest revision is not accepted: it awaits review or is not served",
        ),
        (
            _refused(check_accepted, "awaits_promotion"),
            "awaits_promotion",
            "the newest revision is not promoted: the shared copy holds other text",
        ),
    ]
    assert [(e.reason, str(e)) for e, _, _ in refusals] == [(r, m) for _, r, m in refusals]
    assert tuple(e.reason for e, _, _ in refusals) == RESOLVE_REASONS
    # A resolution that passes every check raises nothing.
    check_resolution("7", 3, 7)
    check_accepted("")


def test_a_refusal_of_another_action_has_no_reason() -> None:
    """A code on a refusal that is not about the resolution would read as one."""
    others = [
        _refused(next_state, "resolved", "resolve"),
        _refused(next_state, "dismissed", "take"),
        _refused(check_action, "dismiss", reason="", resolution_revision=""),
        _refused(check_action, "take", reason="", resolution_revision="7"),
        _refused(check_target, "incorrect", "", ""),
        _refused(after_evidence, "resolved", ""),
    ]
    assert [e.reason for e in others] == [""] * len(others)


def test_every_reference_refusal_has_a_reason() -> None:
    """A caller acts on the code: a rule that raises with none, or with one outside the
    table, breaks the contract."""
    refusals = [
        (
            _refused(check_reference, "take", False, "shared", "k", "", ""),
            "reference_misplaced",
            "a reference is taken only by a resolve of a report with no target",
        ),
        (
            _refused(check_reference, "resolve", False, "", "", "", "See the FAQ."),
            "reference_missing",
            "a report with no target is resolved by naming the memory or document that now"
            " holds the knowledge; words go in reason",
        ),
        (
            _refused(check_reference, "resolve", False, "shared", "k", "", "7"),
            "revision_with_reference",
            "the server reads the revision of a reference: send no resolution_revision",
        ),
        (
            _refused(check_reference, "resolve", False, "memory", "k", "", ""),
            "reference_incomplete",
            "a reference names a key, and an agent only for kind memory",
        ),
        (
            reference_gone(),
            "reference_gone",
            "nothing at that key is served to the whole namespace: a user's private memory"
            " and a mirrored document cannot be named",
        ),
    ]
    assert [(e.reason, str(e)) for e, _, _ in refusals] == [(r, m) for _, r, m in refusals]
    assert tuple(e.reason for e, _, _ in refusals) == REFERENCE_REASONS
    assert not set(REFERENCE_REASONS) & set(RESOLVE_REASONS)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        # Any of the three fields beside another action, a link alone or a report about an item.
        (("take", False, "shared", "k", "", ""), "reference_misplaced"),
        (("dismiss", False, "", "k", "", ""), "reference_misplaced"),
        ((None, False, "", "", "a", ""), "reference_misplaced"),
        (("resolve", True, "document", "k", "", "7"), "reference_misplaced"),
        (("resolve", True, "", "", "a", ""), "reference_misplaced"),
        # A key or an agent with no kind on a report with no target.
        (("resolve", False, "", "k", "", ""), "reference_missing"),
        (("resolve", False, "", "", "a", "7"), "reference_missing"),
        (("resolve", False, "", "", "", ""), "reference_missing"),
        (("resolve", False, "memory", "", "", "7"), "revision_with_reference"),
        (("resolve", False, "memory", " ", "a", ""), "reference_incomplete"),
        (("resolve", False, "memory", "k", " ", ""), "reference_incomplete"),
        (("resolve", False, "memory", "k", "*", ""), "reference_incomplete"),
        (("resolve", False, "shared", "k", "a", ""), "reference_incomplete"),
        (("resolve", False, "document", "k", "-", ""), "reference_incomplete"),
    ],
)
def test_reference_refusals_come_in_one_order(args: tuple[Any, ...], reason: str) -> None:
    """A request that breaks two rules gets the earlier one: misplaced, then a missing
    revision for a report about an item, then for a report with no target a missing
    reference, a revision beside one, an incomplete one."""
    assert _refused(check_reference, *args).reason == reason


@pytest.mark.parametrize(
    "args",
    [
        ("resolve", False, "memory", "k", "docs-bot", ""),
        # An agent of '-' is an agent: rows are stored under it.
        ("resolve", False, "memory", "k", "-", ""),
        ("resolve", False, "shared", "k", "", ""),
        ("resolve", False, "document", "docs/k.md", " ", " "),
        ("resolve", True, "", "", "", "7"),
        ("take", False, "", "", "", ""),
        (None, True, "", " ", "", ""),
    ],
)
def test_a_well_formed_update_passes_the_reference_rules(args: tuple[Any, ...]) -> None:
    check_reference(*args)


def _sent(**kw: Any) -> dict[str, Any]:
    """A search reference as the wire model hands it over: every field, versions numbers."""
    return {
        "request_id": "req-1",
        "op": "memory.search",
        "abstain_code": "no_match",
        "term_leg": "empty",
        "retrieval_risk": "abstain",
        "degraded": ["rerank: input_order_kept (ReadTimeout)"],
        "hits": [],
        **kw,
    }


def test_the_canonical_search_reads_back() -> None:
    """The stored text is one JSON object with its keys in one order and no white space,
    the mark set only on the pairs the read record held, and it parses back to what was
    sent with each version a number."""
    version = 1765400000123456789  # above 2^53: decimal text keeps it exact
    hits = [
        {"kind": "memory", "key": "policy/réfunds", "version": version},
        {"kind": "document", "key": "kb://refunds", "version": 4},
    ]
    reference = check_search("", _sent(hits=hits))
    text = search_text(reference, {("document", "kb://refunds"), ("memory", "another")})
    assert text == (
        '{"request_id":"req-1","op":"memory.search","abstain_code":"no_match",'
        '"term_leg":"empty","retrieval_risk":"abstain",'
        '"degraded":["rerank: input_order_kept (ReadTimeout)"],'
        '"hits":[{"kind":"memory","key":"policy/r\\u00e9funds",'
        f'"version":"{version}","recorded":false}},'
        '{"kind":"document","key":"kb://refunds","version":"4","recorded":true}]}'
    )
    assert text.isascii() and "query" not in text
    read = parse_search(text)
    assert read == {
        **_sent(),
        "hits": [
            {**hits[0], "recorded": False},
            {**hits[1], "recorded": True},
        ],
    }
    # No reference is no text, and neither '' nor text that is no reference reads as one.
    assert check_search("", None) is None and check_search("memory", None) is None
    assert search_text(None) == ""
    for stored in ("", "not json", "[]", "{}", '{"request_id":"r","op":"memory.search"}', "7"):
        assert parse_search(stored) is None


def test_a_search_goes_with_no_target() -> None:
    for target_kind in ("memory", "document"):
        refused = _refused(check_search, target_kind, _sent())
        assert str(refused) == "a search reference goes with a report that names no target"
        assert refused.reason == ""


def test_a_search_reference_over_16_kb_is_refused() -> None:
    """The bound is on the stored text, measured with every hit unrecorded, the longer
    spelling: twenty ASCII keys of 512 characters and eight degraded entries of 200 fit,
    and keys that are not ASCII, which the text escapes, do not."""
    degraded = ["d" * 200] * 8

    def hits(char: str) -> list[dict[str, Any]]:
        return [
            {"kind": "document", "key": f"{i:02d}" + char * 510, "version": 2**64 - 1}
            for i in range(20)
        ]

    widest = check_search("", _sent(degraded=degraded, hits=hits("k")))
    marked = {(hit["kind"], hit["key"]) for hit in hits("k")}
    assert len(search_text(widest, marked)) < len(search_text(widest)) <= SEARCH_MAX_BYTES
    refused = _refused(check_search, "", _sent(degraded=degraded, hits=hits("é")))
    assert str(refused) == "a search reference is at most 16 KB"


def test_a_repeated_hit_is_stored_once() -> None:
    """A hit that repeats an earlier kind and key is dropped, whatever version it names;
    the same key under the other kind is another hit."""
    hits = [
        {"kind": "memory", "key": "k", "version": 3},
        {"kind": "document", "key": "k", "version": 1},
        {"kind": "memory", "key": "k", "version": 9},
        {"kind": "memory", "key": "k2", "version": 0},
    ]
    reference = check_search("", _sent(hits=hits))
    assert reference is not None
    assert [(h["kind"], h["key"], h["version"]) for h in reference["hits"]] == [
        ("memory", "k", "3"),
        ("document", "k", "1"),
        ("memory", "k2", "0"),
    ]
