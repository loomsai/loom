"""Reference rules: compile refusals, structure exclusions, captures and the address
template, validators, outputs, repeats and the budgets (server/knowledge/domain/
reference_rules.py). Pure: no ClickHouse."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import reference_rules as rr

SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "links" / "profile_samples"
CONTAINER = rr.MatchContext(container={"owner": "o", "repo": "r"})
FIELDS = frozenset({"owner", "repo"})


def rule(pattern: str, template: str = "ref://{value}", **body: Any) -> rr.ReferenceRule:
    address = {"template": template, "context": "none", **body.pop("address", {})}
    return rr.ReferenceRule.model_validate(
        {
            "id": "sample",
            "pattern": pattern,
            "address": address,
            "output": [{"type": "link", "relation": "references"}],
            **body,
        }
    )


def closing(**exclusions: Any) -> rr.Compiled:
    """The shipped closing-reference rule, with `exclusions` changed."""
    shipped = rr.default_rule("closing_references")
    changed = shipped.exclusions.model_copy(update=exclusions)
    return rr.compile(shipped.model_copy(update={"exclusions": changed}), context_fields=FIELDS)


def run(
    c: rr.Compiled,
    text: str,
    ctx: rr.MatchContext = CONTAINER,
    budget: rr.Budget | None = None,
) -> rr.MatchResult:
    return rr.match(c, rr.prepare(text), ctx, budget or rr.Budget(500, 2_000))


def addresses(res: rr.MatchResult) -> list[str]:
    return [m.address for m in res.matches]


def refusal(r: rr.ReferenceRule, **kw: Any) -> dict[str, Any]:
    with pytest.raises(ValidationError) as caught:
        rr.compile(r, **kw)
    return caught.value.to_detail()


# ---- the shipped closing-reference rule ----


def test_a_closing_reference_at_line_start_links_the_containers_issue() -> None:
    res = run(closing(), "Closes #12")
    (m,) = res.matches
    assert (m.address, m.bare, m.container, m.span, m.outcome) == (
        "github://o/r/issues/12",
        True,
        "o/r",
        (0, 10),
        "accepted",
    )
    assert m.outputs == (rr.OutputHit("link", relation="fixes"),)
    assert m.captures == {"number": "12"}
    assert res.counts["matched"] == 1


def test_a_bulleted_reference_to_another_container_names_it() -> None:
    (m,) = run(closing(), "- Fixes Other/Repo#3").matches
    assert (m.address, m.bare, m.container, m.span) == (
        "github://other/repo/issues/3",
        False,
        "other/repo",
        (2, 20),
    )
    assert m.captures == {"owner": "Other", "repo": "Repo", "number": "3"}


def test_a_url_form_gives_the_same_address() -> None:
    res = run(closing(), "fixes: https://github.com/other/repo/issues/3")
    assert addresses(res) == ["github://other/repo/issues/3"]
    assert not res.matches[0].bare


@pytest.mark.parametrize(
    ("text", "counts"),
    [
        ("```\ncloses #12\n```", {"excluded_code": 1}),
        ("<!--\nCloses #12\n-->", {"excluded_comment": 1}),
        # Line anchoring leaves no candidate in these: the reference does not start its line.
        ("see `closes #12`", {}),
        ("> closes #12", {}),
        ("does not close #12", {}),
        ("fixture #12", {}),
    ],
)
def test_the_shipped_rule_links_nothing_from_code_quotes_negations_or_other_words(
    text: str, counts: dict[str, int]
) -> None:
    res = run(closing(), text)
    assert res.matches == []
    assert dict(res.counts) == counts


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("see `closes #12`", "excluded_code"),
        ("> closes #12", "excluded_quote"),
        ("does not close #12", "excluded_negation"),
        ("it never closes #12", "excluded_negation"),
        ("not closes #12", "excluded_negation"),
        ("ok\nnever closes #12", "excluded_negation"),
        ("a <!-- fixes #12 --> b", "excluded_comment"),
        ("this doesn't fix #12", "excluded_negation"),
    ],
)
def test_without_line_anchoring_each_exclusion_counts_its_reason(text: str, reason: str) -> None:
    res = run(closing(line_start=False), text)
    assert res.matches == []
    assert dict(res.counts) == {reason: 1}
    assert [m.outcome for m in res.sample] == [reason]


def test_fixture_is_no_keyword_whatever_the_anchoring() -> None:
    assert dict(run(closing(line_start=False), "fixture #12").counts) == {}


def test_a_negation_term_must_start_a_word() -> None:
    # "cannot" holds "not" inside a word; "notably" starts with it but is another word.
    for text in ("this cannot closes #12", "notably closes #12"):
        assert addresses(run(closing(line_start=False), text)) == ["github://o/r/issues/12"]


def test_a_negation_term_must_end_a_word_before_the_reference() -> None:
    c = rr.compile(
        rule(r"(?P<value>[A-Z]+-\d+)", exclusions={"negation_window": {"terms": ["not"]}})
    )
    # "notABC-1" is one word; "#" after a term ends the word.
    res = run(c, "notABC-1 not ABC-2")
    assert addresses(res) == ["ref://ABC-1"]
    assert res.counts["excluded_negation"] == 1
    hashed = rr.compile(
        rule(r"#(?P<value>\d+)", exclusions={"negation_window": {"terms": ["not"]}})
    )
    assert dict(run(hashed, "not#12").counts) == {"excluded_negation": 1}


def test_a_negation_outside_the_window_or_the_line_excludes_nothing() -> None:
    c = closing(line_start=False)
    assert addresses(run(c, "not now\ncloses #12")) == ["github://o/r/issues/12"]
    far = "not " + "x" * 30 + " closes #12"
    assert addresses(run(c, far)) == ["github://o/r/issues/12"]


def test_a_window_cut_inside_a_word_takes_no_term_from_its_tail() -> None:
    c = closing(line_start=False)
    # The 24-character window starts at the "n" of "xnot": its "not" follows a letter.
    assert addresses(run(c, "x" * 10 + "xnot" + " " * 21 + "closes #12")) == [
        "github://o/r/issues/12"
    ]
    # At the same cut, a "not" after a blank starts a word.
    assert run(c, "x" * 10 + " not" + " " * 21 + "closes #12").matches == []
    # The window starts at the "o": the character before it bounds a term and starts none.
    for text in ("x" * 10 + "xnot" + " " * 22, "cannot" + " " * 22):
        assert addresses(run(c, text + "closes #12")) == ["github://o/r/issues/12"]


def test_a_negative_pattern_cut_inside_a_word_sees_no_word_boundary() -> None:
    c = rr.compile(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": [r"\bfixit\b"]}))
    # 200 characters back the reach starts after "y"; 200 on it ends before "x".
    for text in ("yfixit" + " " * 195 + "#1", "#1" + " " * 195 + "fixitx"):
        assert addresses(run(c, text)) == ["ref://1"]
    for text in (" fixit" + " " * 195 + "#1", "#1" + " " * 195 + "fixit "):
        assert dict(run(c, text).counts) == {"excluded_pattern": 1}


def test_an_html_comment_hides_its_references_and_ends_as_html_ends_it() -> None:
    c = closing(line_start=False)
    res = run(c, "Closes #1 <!-- Fixes #2\n--> resolves #3")
    assert addresses(res) == ["github://o/r/issues/1", "github://o/r/issues/3"]
    assert res.counts["excluded_comment"] == 1
    assert len(run(closing(html_comments=False), "<!--\nCloses #12\n-->").matches) == 1


@pytest.mark.parametrize(
    "text",
    [
        "<!--\nCloses #12",  # nothing ends the comment
        "`<!--`\nCloses #12\n-->",
        "```\n<!--\n```\nCloses #12\n-->",
    ],
)
def test_an_unended_comment_or_one_opened_in_code_hides_nothing(text: str) -> None:
    assert addresses(run(closing(), text)) == ["github://o/r/issues/12"]


@pytest.mark.parametrize(
    ("c", "text", "address"),
    [
        (closing(), "<!--\n```\n-->\nCloses #12", "github://o/r/issues/12"),
        (
            rr.compile(rr.default_rule("url_references")),
            "<!-- ` --> see https://github.com/o/r/issues/1 `x`",
            "github://o/r/issues/1",
        ),
    ],
)
def test_a_fence_or_backtick_inside_a_comment_hides_nothing_past_its_end(
    c: rr.Compiled, text: str, address: str
) -> None:
    assert addresses(run(c, text)) == [address]


def test_a_backtick_run_with_a_backtick_after_it_is_a_code_span_not_a_fence() -> None:
    text = "```a``` b\nCloses #12"
    assert addresses(run(closing(), text)) == ["github://o/r/issues/12"]
    assert rr.code_spans(rr.prepare(text)) == [(2, 5)]


def test_an_unclosed_fence_excludes_to_the_end_of_the_text() -> None:
    res = run(closing(), "Closes #1\n```\ncode\nCloses #2\n\nCloses #3")
    assert addresses(res) == ["github://o/r/issues/1"]
    assert res.counts["excluded_code"] == 2


def test_a_fence_closes_only_on_its_own_character_and_length() -> None:
    text = "~~~~\n```\nCloses #1\n~~~\nCloses #2\n~~~~\nCloses #3"
    res = run(closing(), text)
    assert addresses(res) == ["github://o/r/issues/3"]
    assert res.counts["excluded_code"] == 2


def test_spans_count_characters_not_bytes() -> None:
    text = "🙂 é\nCloses #12"
    (m,) = run(closing(), text).matches
    assert text[m.span[0] : m.span[1]] == "Closes #12"
    assert m.text == "Closes #12"


def test_a_lone_surrogate_reads_as_one_question_mark() -> None:
    # JSON can carry a lone surrogate, which UTF-8 cannot hold; one character for one keeps
    # every offset, through the group read, the negation window and a negative pattern.
    text = "\ud800 closes #12 \udc00\nnot closes #13"
    p = rr.prepare(text)
    assert p.text == "? closes #12 ?\nnot closes #13"
    c = closing(line_start=False, negative_patterns=["#12 [?]x"])
    res = rr.match(c, p, CONTAINER, rr.Budget(500, 2_000))
    assert [(m.span, m.text) for m in res.matches] == [((2, 12), "closes #12")]
    assert dict(res.counts) == {"matched": 1, "excluded_negation": 1, "range_unchecked": 1}


def test_a_pattern_with_a_lone_surrogate_is_refused_at_its_position() -> None:
    # The model refuses one; a rule built by copy skips the model, and RE2 cannot read it.
    r = rule(r"#(?P<value>\d+)").model_copy(update={"pattern": "#\ud800(?P<value>\\d+)"})
    detail = refusal(r)
    assert (detail["reason"], detail["position"]) == ("pattern_invalid", 1)
    assert "refused" not in detail
    assert detail["message"] == (
        "extractor 'sample' pattern: pattern holds a lone surrogate (half of a UTF-16 pair, "
        "which UTF-8 cannot encode) at position 1"
    )


def test_a_negation_term_with_a_lone_surrogate_is_refused() -> None:
    window = rr.NegationWindow(terms=["not"], window_chars=24).model_copy(
        update={"terms": ["not", "\udc00x"]}
    )
    exclusions = rr.Exclusions().model_copy(update={"negation_window": window})
    detail = refusal(rule(r"#(?P<value>\d+)").model_copy(update={"exclusions": exclusions}))
    assert (detail["reason"], detail["field"]) == (
        "pattern_invalid",
        "extractor 'sample' negation window term 1",
    )


@pytest.mark.parametrize(
    ("pattern", "found"),
    [(r"(?P<value>.)", "é漢🙂"), (r"(?P<value>[^a])", "é漢🙂"), (r"(?P<value>\pL)", "é漢")],
)
def test_a_capture_is_whole_characters_in_any_script(pattern: str, found: str) -> None:
    res = run(rr.compile(rule(pattern)), "é漢🙂")
    assert [(m.span, m.address) for m in res.matches] == [
        ((i, i + 1), f"ref://{ch}") for i, ch in enumerate(found)
    ]


def test_a_reference_in_another_container_is_accepted_with_its_range_unchecked() -> None:
    ctx = rr.MatchContext(container={"owner": "o", "repo": "r"}, highest_known=100)
    res = run(closing(), "- fixes other/repo#900", ctx)
    assert addresses(res) == ["github://other/repo/issues/900"]
    assert res.counts["range_unchecked"] == 1


@pytest.mark.parametrize(
    ("text", "highest", "outcome"),
    [
        ("Closes #12", 100, "accepted"),
        ("Closes #600", 100, "accepted"),
        ("Closes #900", 100, "out_of_range"),
        ("Closes o/R#900", 100, "out_of_range"),  # names the item's own container
        ("Closes #900", None, "range_unchecked"),
        ("Closes #0", 100, "invalid"),
    ],
)
def test_the_range_validator(text: str, highest: int | None, outcome: str) -> None:
    ctx = rr.MatchContext(container={"owner": "o", "repo": "r"}, highest_known=highest)
    res = run(closing(), text, ctx)
    if outcome in ("accepted", "range_unchecked"):
        assert len(res.matches) == 1
        assert res.counts["range_unchecked"] == (outcome == "range_unchecked")
    else:
        assert res.matches == []
        assert dict(res.counts) == {outcome: 1}
        assert res.dropped == 1


def test_a_range_floor_refuses_numbers_below_it() -> None:
    r = rule(
        r"#(?P<value>\d+)",
        validators=[{"type": "range", "capture": "value", "min": 10}],
    )
    res = run(rr.compile(r), "#9 #10")
    assert addresses(res) == ["ref://10"]
    assert res.counts["invalid"] == 1


# ---- validators ----


def test_a_known_set_miss_yields_nothing_and_counts_invalid() -> None:
    r = rule(
        r"\b(?P<value>[A-Za-z]+)-\d+",
        validators=[{"type": "known_set", "capture": "value", "values": ["ACME", "Ops"]}],
    )
    res = run(rr.compile(r), "acme-1 OPS-2 other-3")
    assert addresses(res) == ["ref://acme", "ref://OPS"]
    assert res.counts["invalid"] == 1
    assert [m.captures for m in res.sample] == [{"value": "other"}]


def test_a_case_sensitive_known_set_compares_the_value_as_written() -> None:
    r = rule(
        r"\b(?P<value>[A-Za-z]+)-\d+",
        validators=[
            {"type": "known_set", "capture": "value", "values": ["ACME"], "case_sensitive": True}
        ],
    )
    res = run(rr.compile(r), "acme-1 ACME-2")
    assert addresses(res) == ["ref://ACME"]
    assert res.counts["invalid"] == 1


@pytest.mark.parametrize(
    ("algorithm", "valid", "invalid"),
    [
        ("luhn", "4539578763621486", "4539578763621487"),
        ("mod97", "GB82WEST12345698765432", "GB82WEST12345698765431"),
        ("mod11", "0306406152", "0306406153"),
        ("mod11", "080442957X", "0804429579"),
    ],
)
def test_a_checksum_failure_yields_nothing_and_counts_invalid(
    algorithm: str, valid: str, invalid: str
) -> None:
    r = rule(
        r"\bid:(?P<value>[0-9A-Z]+)",
        validators=[{"type": "checksum", "capture": "value", "algorithm": algorithm}],
    )
    res = run(rr.compile(r), f"id:{valid} id:{invalid}")
    assert addresses(res) == [f"ref://{valid}"]
    assert res.counts["invalid"] == 1


def test_validators_run_in_order_and_the_first_failure_wins() -> None:
    r = rule(
        r"#(?P<value>\d+)",
        validators=[
            {"type": "known_set", "capture": "value", "values": ["1", "2"]},
            {"type": "checksum", "capture": "value", "algorithm": "luhn"},
        ],
    )
    res = run(rr.compile(r), "#3 #2")
    assert addresses(res) == []
    assert res.counts["invalid"] == 2


# ---- the address template ----


def test_a_missing_field_without_context_is_unknown_container() -> None:
    r = rule(r"(?:(?P<owner>\w+)/)?#(?P<number>\d+)", "ref://{owner}/{number}")
    res = run(rr.compile(r), "#5 acme/#6")
    assert addresses(res) == ["ref://acme/6"]
    assert res.counts["unknown_container"] == 1


def test_a_bare_reference_takes_the_items_container_fields() -> None:
    r = rule(
        r"(?:(?P<owner>\w+)/)?#(?P<number>\d+)",
        "ref://{owner}/{number}",
        address={"context": "container"},
    )
    c = rr.compile(r, context_fields=FIELDS)
    res = run(c, "#5 acme/#6")
    assert [(m.address, m.bare, m.container) for m in res.matches] == [
        ("ref://o/5", True, "o"),
        ("ref://acme/6", False, "acme"),
    ]
    assert dict(run(c, "#5", rr.MatchContext()).counts) == {"unknown_container": 1}


@pytest.mark.parametrize("value", ["a b", "a\tb", "a{b", "a}b", "a\u200bb"])
def test_a_value_with_a_blank_brace_or_control_character_is_template_invalid(
    value: str,
) -> None:
    r = rule(r"name=(?P<value>[^;]+);")
    res = run(rr.compile(r), f"name={value};")
    assert res.matches == []
    assert dict(res.counts) == {"template_invalid": 1}


def test_an_address_past_the_stored_bound_is_template_invalid() -> None:
    r = rule(r"name=(?P<value>[a-z]+);", "ref://" + "x" * 400 + "/{value}/{value}/{value}")
    res = run(rr.compile(r), "name=" + "a" * 600 + ";")
    assert dict(res.counts) == {"template_invalid": 1}


def test_lower_applies_to_the_named_fields_before_the_template() -> None:
    r = rule(
        r"(?P<owner>\w+)/(?P<value>\w+)", "ref://{owner}/{value}", address={"lower": ["owner"]}
    )
    assert addresses(run(rr.compile(r), "Acme/Widgets")) == ["ref://acme/Widgets"]


def test_validators_read_a_lower_cased_field_as_the_address_holds_it() -> None:
    r = rule(
        r"(?:(?P<owner>\w+)/)?#(?P<value>\d+)",
        "ref://{owner}/{value}",
        address={"context": "container", "lower": ["owner"]},
        validators=[
            {"type": "known_set", "capture": "owner", "values": ["acme"], "case_sensitive": True}
        ],
    )
    ctx = rr.MatchContext(container={"owner": "Acme"})
    res = run(rr.compile(r, context_fields=frozenset({"owner"})), "#1 Acme/#2", ctx)
    assert addresses(res) == ["ref://acme/1", "ref://acme/2"]


def test_a_suffixed_group_fills_its_field_and_the_first_non_empty_wins() -> None:
    r = rule(r"(?:a:(?P<value>\w+)|b:(?P<value_1>\w+)|c:(?P<value_9>\w+))")
    res = run(rr.compile(r), "a:x b:y c:z")
    assert addresses(res) == ["ref://x", "ref://y", "ref://z"]
    assert [m.captures for m in res.matches] == [{"value": "x"}, {"value": "y"}, {"value": "z"}]


# ---- outputs, repeats and budgets ----


def test_mention_and_key_values_are_the_capture_casefolded() -> None:
    r = rr.ReferenceRule.model_validate(
        {
            "id": "codes",
            "pattern": r"\berror (?P<code>E[0-9]+)",
            "address": {"template": "codes://{code}", "context": "none"},
            "output": [
                {"type": "mention", "entity_kind": "error_code", "capture": "code"},
                {"type": "key", "kind": "error_code", "capture": "code"},
            ],
        }
    )
    res = run(rr.compile(r), "an error E42 again")
    (m,) = res.matches
    assert m.address == "codes://E42"
    assert m.outputs == (
        rr.OutputHit("mention", entity_kind="error_code", value="e42"),
        rr.OutputHit("key", kind="error_code", value="e42"),
    )
    assert res.mentions == res.keys == [m]
    assert res.links == []


def test_a_mention_of_a_group_the_match_left_empty_drops_it_as_invalid() -> None:
    r = rr.ReferenceRule.model_validate(
        {
            "id": "assigned",
            "pattern": r"#(?P<value>\d+)(?:@(?P<who>\w+))?",
            "address": {"template": "ref://{value}", "context": "none"},
            "output": [
                {"type": "link", "relation": "references"},
                {"type": "mention", "entity_kind": "person", "capture": "who"},
            ],
        }
    )
    res = run(rr.compile(r), "#5 and #6@Ada")
    (m,) = res.matches
    assert (m.address, m.outputs[1]) == (
        "ref://6",
        rr.OutputHit("mention", entity_kind="person", value="ada"),
    )
    assert dict(res.counts) == {"invalid": 1, "matched": 1}
    assert [(d.text, d.outcome) for d in res.sample] == [("#5", "invalid")]


def test_repeats_of_one_reference_count_once() -> None:
    res = run(closing(), "Closes #12\nFixes #12\n- resolves o/r#12")
    assert addresses(res) == ["github://o/r/issues/12"]
    assert dict(res.counts) == {"matched": 1, "repeated": 2, "range_unchecked": 1}


def test_range_unchecked_counts_accepted_matches_alone() -> None:
    # A repeat, a capped match and one a later validator drops are no accepted match.
    r = rule(
        r"#(?P<value>\d+)",
        validators=[
            {"type": "range", "capture": "value"},
            {"type": "range", "capture": "value", "margin": 0},
            {"type": "known_set", "capture": "value", "values": ["1", "2", "3"]},
        ],
    )
    res = run(rr.compile(r), "#1 #1 #2 #9 #3", budget=rr.Budget(2, 2_000))
    assert addresses(res) == ["ref://1", "ref://2"]
    assert dict(res.counts) == {
        "matched": 2,
        "repeated": 1,
        "invalid": 1,
        "capped": 1,
        "range_unchecked": 2,
    }


def test_distinct_references_past_the_limit_are_capped() -> None:
    text = " ".join(f"#{i}" for i in range(1, 601))
    budget = rr.Budget(500, 2_000)
    res = run(rr.compile(rule(r"#(?P<value>\d+)")), text, budget=budget)
    assert len(res.matches) == 500
    assert res.counts["capped"] == 100
    assert res.dropped == 100
    assert budget.limit == 0
    assert res.sample[0].outcome == "capped"
    assert res.sample[0].address == "ref://501"
    assert not res.saturated


def test_the_scan_budget_stops_the_scan_and_marks_it_saturated() -> None:
    text = " ".join(f"#{i}" for i in range(1, 3_001))
    budget = rr.Budget(500, 2_000)
    res = run(rr.compile(rule(r"#(?P<value>\d+)")), text, budget=budget)
    assert res.saturated
    assert budget.scan_max == 0
    assert (res.counts["matched"], res.counts["capped"]) == (500, 1_500)


def test_the_rules_of_one_item_share_its_budget() -> None:
    p = rr.prepare("#1 #2 #3 x1 x2")
    budget = rr.Budget(3, 2_000)
    first = rr.match(rr.compile(rule(r"#(?P<value>\d)")), p, CONTAINER, budget)
    second = rr.match(rr.compile(rule(r"x(?P<value>\d)", "x://{value}")), p, CONTAINER, budget)
    assert (len(first.matches), len(second.matches), second.counts["capped"]) == (3, 0, 2)


def test_budget_for_item_reads_at_least_the_scan_floor() -> None:
    assert rr.Budget.for_item(500) == rr.Budget(500, 2_000)
    assert rr.Budget.for_item(5_000) == rr.Budget(5_000, 10_000)


def test_a_candidate_longer_than_the_match_bound_is_too_long() -> None:
    r = rule(r"(?P<value>a+)")
    res = run(rr.compile(r), "a" * (rr.MATCH_CHARS_MAX + 1) + " " + "a" * 5)
    assert addresses(res) == ["ref://aaaaa"]
    assert res.counts["too_long"] == 1
    assert res.dropped == 1


def test_the_sample_keeps_the_first_candidates_not_accepted() -> None:
    text = "```\n" + "Closes #1\n" * 30 + "```"
    res = run(closing(), text)
    assert res.counts["excluded_code"] == 30
    assert len(res.sample) == rr.SAMPLE_MAX
    assert {m.outcome for m in res.sample} == {"excluded_code"}


def test_a_negative_pattern_on_the_line_excludes_the_match() -> None:
    r = rule(
        r"#(?P<value>\d+)",
        exclusions={"negative_patterns": [r"(?i)\bfixture\b", "do-not-link"]},
    )
    res = run(rr.compile(r), "#1 in a Fixture\n#2 do-not-link\n#3 kept")
    assert addresses(res) == ["ref://3"]
    assert res.counts["excluded_pattern"] == 2


def test_a_negative_pattern_caret_is_the_text_start_unless_multiline() -> None:
    text = "skip #1\nskip #2\nkeep #3"
    first = rr.compile(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": ["^skip"]}))
    assert addresses(run(first, text)) == ["ref://2", "ref://3"]
    every = rr.compile(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": ["(?m)^skip"]}))
    assert addresses(run(every, text)) == ["ref://3"]


# ---- structure ----


def test_past_the_quote_scan_bound_every_candidate_is_excluded() -> None:
    quotes = "> q\n" * (rr.EXCLUSION_SPANS_MAX + 1)
    res = run(closing(), "Closes #1\n" + quotes + "Closes #2")
    assert addresses(res) == ["github://o/r/issues/1"]
    assert res.counts["excluded_saturated"] == 1


@pytest.mark.parametrize("marks", ["`x` ", "<!---->"])
@pytest.mark.parametrize(
    "excludes", [{}, {"fenced_code": False}, {"html_comments": False}], ids=str
)
def test_code_and_comments_share_one_scan_bound(marks: str, excludes: dict[str, bool]) -> None:
    # Each decides where the other opens, so past the bound neither is known.
    text = "Closes #1\n" + marks * rr.EXCLUSION_SPANS_MAX + "\nCloses #2\n`y`\nCloses #3"
    res = run(closing(**excludes), text)
    assert addresses(res) == ["github://o/r/issues/1", "github://o/r/issues/2"]
    assert res.counts["excluded_saturated"] == 1
    assert len(run(closing(fenced_code=False, html_comments=False), text).matches) == 3


def test_a_rule_without_structure_exclusions_reads_past_the_bound() -> None:
    quotes = "> q\n" * (rr.EXCLUSION_SPANS_MAX + 1)
    res = run(closing(quotes=False), "Closes #1\n" + quotes + "Closes #2")
    assert len(res.matches) == 2


def test_code_comment_and_quote_spans() -> None:
    p = rr.prepare("a `b` c\n```\nd\n```\n> e\n`f`")
    assert rr.code_spans(p) == [(2, 5), (8, 17), (22, 25)]
    assert rr.quote_spans(p) == [(18, 21)]
    assert rr.comment_spans(rr.prepare("a <!-- b --> `<!--` <!--> <!-- c")) == [(2, 12), (20, 25)]


def test_section_spans_run_to_the_next_heading_of_the_same_or_a_higher_level() -> None:
    text = (
        "# Title\nintro\n## Changes ##\nCloses #1\n### Detail\nCloses #2\n"
        "```\n# not a heading\n```\nCloses #3\n## Notes\nCloses #4\n# changes\nCloses #5"
    )
    p = rr.prepare(text)
    spans = rr.section_spans(p, [" CHANGES "])
    assert [text[s:e].strip().splitlines()[-1] for s, e in spans] == ["Closes #3", "Closes #5"]
    res = rr.match(
        closing(),
        p,
        rr.MatchContext(container=CONTAINER.container, within=spans[0]),
        rr.Budget(500, 2_000),
    )
    assert addresses(res) == [f"github://o/r/issues/{n}" for n in (1, 2, 3)]
    assert rr.section_spans(p, ["missing"]) == []


def test_a_section_of_text_with_wide_characters_reads_its_own_references() -> None:
    text = "## Änderungen 🙂\nCloses #1 é\n## Notes\nCloses #2"
    p = rr.prepare(text)
    (within,) = rr.section_spans(p, ["änderungen 🙂"])
    res = rr.match(
        closing(), p, rr.MatchContext(CONTAINER.container, within=within), rr.Budget(500, 2_000)
    )
    assert [(m.address, text[m.span[0] : m.span[1]]) for m in res.matches] == [
        ("github://o/r/issues/1", "Closes #1")
    ]


def test_a_heading_keeps_a_hash_no_blank_precedes() -> None:
    p = rr.prepare("## Using C#\nCloses #1\n## Notes ##\nCloses #2")
    assert len(rr.section_spans(p, ["Using C#"])) == 1
    assert len(rr.section_spans(p, ["notes"])) == 1
    assert rr.section_spans(p, ["Using C"]) == []


def test_an_indented_long_or_empty_heading_ends_the_section_before_it() -> None:
    # Each ATX heading as CommonMark reads one: up to three spaces of indent, a title of
    # any length, or none.
    long = "x" * 130
    for heading in ("   ## Other", f"## {long}", "##"):
        text = f"## Changes\nCloses #1\n{heading}\nCloses #5"
        (span,) = rr.section_spans(rr.prepare(text), ["changes"])
        assert text[span[0] : span[1]].strip() == "Closes #1"
    p = rr.prepare(f"   ## Changes\nCloses #1\n## {long}\nCloses #5")
    assert len(rr.section_spans(p, ["changes"])) == len(rr.section_spans(p, [long])) == 1
    # Four spaces make a code block, and a run of seven or a word after the run no heading.
    text = "## Changes\n    ## Other\n####### Other\n##Other\nCloses #1"
    (span,) = rr.section_spans(rr.prepare(text), ["changes"])
    assert span[1] == len(text)
    # An empty heading names no section, a blank name included.
    assert rr.section_spans(rr.prepare("##\nCloses #1"), [" "]) == []


def test_nested_sections_of_one_name_merge() -> None:
    text = "## Notes\na\n### Notes\nb\n## Other\nc"
    spans = rr.section_spans(rr.prepare(text), ["notes"])
    assert len(spans) == 1
    assert text[spans[0][0] : spans[0][1]].split() == ["a", "###", "Notes", "b"]


# ---- compile ----


@pytest.mark.parametrize(
    ("pattern", "position", "refused"),
    [(r"(a)\1", 3, r"\1"), (r"(?<=a)b", 0, "(?<="), ("ab(?=c)", 2, "(?=")],
)
@pytest.mark.parametrize("line_start", [False, True])
def test_a_construct_re2_lacks_is_refused_at_its_position(
    pattern: str, position: int, refused: str, line_start: bool
) -> None:
    detail = refusal(rule(pattern, "ref://x", exclusions={"line_start": line_start}))
    assert detail["code"] == "VALIDATION_FAILED"
    assert (detail["reason"], detail["position"], detail["refused"]) == (
        "pattern_invalid",
        position,
        refused,
    )
    assert detail["field"] == "extractor 'sample' pattern"
    assert detail["message"].startswith("extractor 'sample' pattern: pattern is not a valid RE2")
    assert detail["message"].endswith(f"at position {position}")


def test_a_fragment_the_line_start_prefix_also_holds_is_placed_in_the_callers_pattern() -> None:
    # The prefix holds a `*` of its own; the position is the caller's.
    detail = refusal(rule("x|*a", "ref://x", exclusions={"line_start": True}))
    assert (detail["position"], detail["refused"]) == (2, "*")


@pytest.mark.parametrize("line_start", [False, True])
def test_a_pattern_re2_refuses_alone_is_refused_whatever_wraps_it(line_start: bool) -> None:
    # Wrapped for line anchoring, `x)|(y` would compile, its `(y)` unanchored; `x\` would
    # escape the wrapper's closing parenthesis.
    detail = refusal(rule("x)|(y", "ref://x", exclusions={"line_start": line_start}))
    assert (detail["reason"], detail["refused"], detail["position"]) == (
        "pattern_invalid",
        "x)|(y",
        0,
    )
    assert "(unexpected ): x)|(y)" in detail["message"]
    detail = refusal(rule("x\\", "ref://x", exclusions={"line_start": line_start}))
    assert detail["reason"] == "pattern_invalid"
    assert "(trailing \\)" in detail["message"]


@pytest.mark.parametrize("line_start", [False, True])
def test_a_pattern_ending_inside_a_literal_means_what_it_means_alone(line_start: bool) -> None:
    # RE2 reads `\Qx` to the pattern's end; the wrapper's parenthesis stays outside it.
    c = rr.compile(rule(r"(?P<value>\d+)\Qx)", exclusions={"line_start": line_start}))
    assert addresses(run(c, "12x)\n13x")) == ["ref://12"]


def test_negative_patterns_ending_inside_a_literal_join() -> None:
    c = rr.compile(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": [r"\Qa", r"b\Q"]}))
    assert addresses(run(c, "a #1\nb #2\nc #3")) == ["ref://3"]


@pytest.mark.parametrize("pattern", [r"(?P<value>x*)", r"\b", r"\B", r"(?m)^", "x|"])
def test_a_pattern_that_matches_empty_text_is_refused(pattern: str) -> None:
    detail = refusal(rule(pattern, "ref://x"))
    assert detail["reason"] == "pattern_invalid"
    assert "matches empty text" in detail["message"]


def test_a_pattern_past_the_memory_bound_is_too_large() -> None:
    detail = refusal(rule(r"\pL{1000}", "ref://x"))
    assert detail["reason"] == "pattern_too_large"
    assert detail["message"] == (
        "extractor 'sample' pattern: compiles past RE2's memory bound of 8 MiB; "
        "shorten it or split it into two rules"
    )
    assert "position" not in detail


@pytest.mark.parametrize("pattern", ["(pattern too large", "(pattern too large|x"])
def test_a_pattern_quoting_the_memory_bounds_words_is_refused_as_re2_refuses_it(
    pattern: str,
) -> None:
    # RE2 quotes the whole pattern after an unclosed parenthesis.
    detail = refusal(rule(pattern, "ref://x"))
    assert (detail["reason"], detail["refused"], detail["position"]) == (
        "pattern_invalid",
        pattern,
        0,
    )
    assert f"(missing ): {pattern})" in detail["message"]


def test_a_pattern_past_the_program_bound_is_too_large() -> None:
    detail = refusal(rule(r"\pL{40}\pN{40}", "ref://x"))
    assert detail["reason"] == "pattern_too_large"
    assert detail["message"].endswith(
        f"the most is {rr.PROGRAM_SIZE_MAX}; shorten it or split it into two rules"
    )


def test_any_pattern_a_profile_carries_holds_the_program_bound() -> None:
    with pytest.raises(ValidationError) as caught:
        rr.compile_pattern(r"\pL{40}\pN{40}", where="container pattern")
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["field"]) == ("pattern_too_large", "container pattern")
    assert detail["message"].endswith(f"the most is {rr.PROGRAM_SIZE_MAX}; shorten it")


@pytest.mark.parametrize("line_start", [False, True])
def test_a_byte_escape_is_refused_at_its_position(line_start: bool) -> None:
    # `\C` matches one byte of a character's UTF-8: a capture could split the character.
    detail = refusal(rule(r"(?P<value>\C)+", exclusions={"line_start": line_start}))
    assert (detail["reason"], detail["refused"], detail["position"]) == (
        "pattern_invalid",
        r"\C",
        10,
    )
    assert detail["message"] == (
        r"extractor 'sample' pattern: \C at position 10 matches one byte, which can split a "
        "character; use . to match one character"
    )


@pytest.mark.parametrize("pattern", [r"(?P<value>\\C)", r"(?P<value>\QC\C\E)", r"(?P<value>\pC)"])
def test_a_literal_c_after_a_backslash_is_no_byte_escape(pattern: str) -> None:
    assert rr.compile(rule(pattern)).groups == {"value"}


def test_a_byte_escape_in_a_negative_pattern_is_refused() -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": ["ok", r"a\C"]}))
    assert (detail["field"], detail["refused"], detail["position"]) == (
        "extractor 'sample' negative pattern 1",
        r"\C",
        1,
    )


def test_a_negative_pattern_past_the_program_bound_is_too_large() -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": [r"\pL{4}"]}))
    assert (detail["reason"], detail["field"]) == (
        "pattern_too_large",
        "extractor 'sample' negative pattern 0",
    )
    assert detail["message"].endswith(f"the most is {rr.PROGRAM_SIZE_MAX}; shorten it")


def test_a_negative_pattern_past_the_memory_bound_is_told_to_shorten() -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": [r"\pL{1000}"]}))
    assert (detail["reason"], detail["field"]) == (
        "pattern_too_large",
        "extractor 'sample' negative pattern 0",
    )
    assert detail["message"].endswith("memory bound of 8 MiB; shorten it")


def test_a_negation_window_past_the_program_bound_is_too_large() -> None:
    # The window's word-boundary classes take about 2,700 instructions, and each Greek
    # letter compiles to a class of its cases in two-byte UTF-8.
    letters = "αβγδεζηθικλμνξοπρστυφχψω"
    terms = [(letters[i:] + letters)[:32] for i in range(len(letters))]
    window = {"terms": terms, "window_chars": 24}
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negation_window": window}))
    assert (detail["reason"], detail["field"]) == (
        "pattern_too_large",
        "extractor 'sample' negation window",
    )
    assert detail["message"].endswith("use fewer or shorter terms")


def test_negative_patterns_past_the_program_bound_together_are_too_large() -> None:
    # Each is within the bound alone; their alternation, searched per candidate, is not.
    r = rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": [r"\pL{2}", r"a\pL{2}"]})
    detail = refusal(r)
    assert (detail["reason"], detail["field"]) == (
        "pattern_too_large",
        "extractor 'sample' negative patterns",
    )
    assert detail["message"].endswith("shorten or drop one of them")


def test_a_group_name_used_twice_is_refused() -> None:
    detail = refusal(rule(r"(?P<value>a)|(?P<value>b)"))
    assert detail["reason"] == "pattern_invalid"
    assert "value_1" in detail["message"]


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("ref://{owner}", "{owner} is not a group of the pattern"),
        ("ref://{value", "unmatched brace"),
        ("ref://value}", "unmatched brace"),
        ("ref://{{value}}", "unmatched brace"),
        ("ref://{Value}", "is not a field name"),
        ("ref://{}", "is not a field name"),
        (" ref://{value}", "surrounding blanks"),
        ("ref://\t{value}", "control character"),
    ],
)
def test_a_template_the_pattern_cannot_fill_is_refused(template: str, message: str) -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", template))
    assert detail["reason"] == "template_field"
    assert detail["field"] == "extractor 'sample' address template"
    assert message in detail["message"]


def test_a_container_field_fills_the_template_only_with_container_context() -> None:
    r = rule(r"#(?P<value>\d+)", "ref://{owner}/{value}", address={"context": "container"})
    assert rr.compile(r, context_fields=FIELDS).fields == ("owner", "value")
    assert refusal(r, context_fields=frozenset({"repo"}))["message"].endswith(
        "{owner} is not a group of the pattern or a container field"
    )
    none = r.model_copy(update={"address": r.address.model_copy(update={"context": "none"})})
    assert refusal(none, context_fields=FIELDS)["message"].endswith(
        "{owner} is not a group of the pattern"
    )


@pytest.mark.parametrize(
    ("body", "field", "message"),
    [
        (
            {"address": {"lower": ["owner"]}},
            "extractor 'sample' address lower",
            "{owner} is not a field of the template",
        ),
        (
            {"validators": [{"type": "range", "capture": "number"}]},
            "extractor 'sample' validator 0",
            "{number} is not a group of the pattern",
        ),
        (
            {"output": [{"type": "key", "kind": "number", "capture": "number"}]},
            "extractor 'sample' output 0",
            "{number} is not a group of the pattern",
        ),
    ],
)
def test_every_named_capture_must_be_a_group_or_a_template_field(
    body: dict[str, Any], field: str, message: str
) -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", **body))
    assert (detail["reason"], detail["field"]) == ("template_field", field)
    assert detail["message"] == f"{field}: {message}"


def test_lower_and_captures_name_only_what_the_template_fills() -> None:
    # A group the template leaves out is never lower-cased, and a container field it
    # leaves out is never filled.
    lowered = rule(r"(?P<owner>\w+)#(?P<value>\d+)", address={"lower": ["owner"]})
    assert refusal(lowered)["message"].endswith("{owner} is not a field of the template")
    validated = rule(
        r"#(?P<value>\d+)",
        address={"context": "container"},
        validators=[{"type": "known_set", "capture": "owner", "values": ["o"]}],
    )
    detail = refusal(validated, context_fields=FIELDS)
    assert (detail["field"], detail["message"]) == (
        "extractor 'sample' validator 0",
        "extractor 'sample' validator 0: "
        "{owner} is neither a group of the pattern nor a field of the template",
    )
    templated = rule(
        r"#(?P<value>\d+)",
        "ref://{owner}/{value}",
        address={"context": "container", "lower": ["owner"]},
        validators=[{"type": "known_set", "capture": "owner", "values": ["o"]}],
    )
    assert rr.compile(templated, context_fields=FIELDS).lower == ("owner",)


def test_a_negative_pattern_naming_a_group_is_refused() -> None:
    patterns = ["ok", r"(?:skip)", r"(skip)", r"(?P<why>skip)|(?P<why>hold)"]
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": patterns}))
    assert (detail["reason"], detail["field"]) == (
        "pattern_invalid",
        "extractor 'sample' negative pattern 3",
    )
    assert detail["message"].endswith("names group why, which nothing fills; write it (?:...)")


def test_a_negative_pattern_re2_refuses_is_named() -> None:
    detail = refusal(rule(r"#(?P<value>\d+)", exclusions={"negative_patterns": ["ok", r"(\w)\1"]}))
    assert detail["field"] == "extractor 'sample' negative pattern 1"
    assert detail["position"] == 4


def test_the_digest_follows_the_rules_canonical_json() -> None:
    r = rule(r"#(?P<value>\d+)")
    c = rr.compile(r)
    assert len(c.digest) == 16
    assert c.digest == rr.compile(rr.ReferenceRule.model_validate_json(r.model_dump_json())).digest
    assert c.digest != rr.compile(r.model_copy(update={"version": 2})).digest


def test_a_field_written_at_its_default_leaves_the_digest_alone() -> None:
    bare = rule(r"#(?P<value>\d+)")
    explicit = rr.ReferenceRule.model_validate(
        {
            **json.loads(bare.model_dump_json()),
            "version": 1,
            "case_sensitive": True,
            "applies_to": {"fields": ["title", "body"]},
            "exclusions": {"fenced_code": True, "negative_patterns": []},
        }
    )
    assert rr.canonical_json(explicit) == rr.canonical_json(bare)
    assert json.loads(rr.canonical_json(bare)) == {
        "id": "sample",
        "pattern": r"#(?P<value>\d+)",
        "address": {"template": "ref://{value}", "context": "none"},
        "output": [{"type": "link", "relation": "references"}],
    }
    assert rr.compile(explicit).digest == rr.compile(bare).digest


def test_compiled_json_caches_by_the_canonical_json() -> None:
    r = rule(r"#(?P<value>\d+)")
    one = rr.compiled_json(rr.canonical_json(r), frozenset())
    assert rr.compiled_json(rr.canonical_json(r), frozenset()) is one
    assert one.digest == rr.compile(r).digest


def test_a_named_group_pattern_finds_its_candidates_without_groups() -> None:
    c = closing()
    assert c.regex.groups == 6
    assert c.finder.NumberOfCapturingGroups() == 0


# ---- profile samples ----


def _sample_rules(sample: dict[str, Any]) -> list[rr.ReferenceRule]:
    return [
        rr.default_rule(e["default"]) if "default" in e else rr.ReferenceRule.model_validate(e)
        for e in sample["profile"]["extractors"]
    ]


@pytest.mark.parametrize("path", sorted(SAMPLES.glob("*.json")), ids=lambda p: p.stem)
def test_each_profile_sample_links_what_it_expects(path: Path) -> None:
    sample = json.loads(path.read_text(encoding="utf-8"))
    ctx = rr.MatchContext(container=sample["container"], highest_known=sample.get("highest_known"))
    compiled = [
        rr.compile(r, context_fields=frozenset(ctx.container)) for r in _sample_rules(sample)
    ]
    for case in sample["cases"]:
        p = rr.prepare(case["text"])
        budget = rr.Budget.for_item(500)
        got = [
            [c.rule.id, m.address] for c in compiled for m in rr.match(c, p, ctx, budget).matches
        ]
        assert got == case["expect"], case["text"]
