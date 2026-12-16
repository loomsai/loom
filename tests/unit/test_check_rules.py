"""`check_rules`: the document check's codes, its sample cursor and paging, how a
repository's closed marks fold into its flag precision, and how sizes are measured.
CH-free."""

from __future__ import annotations

import base64
import json

import pytest

from server.knowledge.domain.check_rules import (
    CODES,
    CURSOR_CHARS_MAX,
    PRECISION_MIN_CLOSED,
    CursorError,
    PartCount,
    Place,
    decode_cursor,
    encode_cursor,
    low_buckets,
    page,
    precision,
    remedy_for,
    sizes,
)
from server.knowledge.domain.sections import DocSection


def _part(
    how: str,
    closed: int,
    *,
    state: str = "changed",
    channel: str = "frontmatter",
    change_kind: str = "body",
    def_kind: str = "leaf",
    closer: str = "person",
    format_only: int = 0,
) -> PartCount:
    return PartCount(channel, state, change_kind, def_kind, how, closer, format_only, closed)


def test_a_cursor_round_trips() -> None:
    key = ("guide/ä.md", 12)
    cursor = encode_cursor("document_link_broken", 1, key)
    assert cursor is not None and "=" not in cursor and len(cursor) <= CURSOR_CHARS_MAX
    assert decode_cursor(cursor, code="document_link_broken", version=1) == key


def test_a_cursor_of_another_code_or_rule_version_is_refused() -> None:
    cursor = encode_cursor("anchor_broken", 1, ("a.md", "k")) or ""
    with pytest.raises(CursorError):
        decode_cursor(cursor, code="derived_from_gone", version=1)
    with pytest.raises(CursorError):
        decode_cursor(cursor, code="anchor_broken", version=2)


@pytest.mark.parametrize(
    "body",
    [
        "not base64 at all!",
        base64.urlsafe_b64encode(b"\xff\xfe").decode(),
        base64.urlsafe_b64encode(b'{"code": 1}').decode(),
        base64.urlsafe_b64encode(json.dumps(["anchor_broken", 1, [True]]).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps(["anchor_broken", 1, [[1]]]).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps(["anchor_broken", 1, ["a", -1]]).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps(["anchor_broken", 1, ["a", 2**32]]).encode()).decode(),
    ],
)
def test_a_tampered_cursor_is_refused(body: str) -> None:
    with pytest.raises(CursorError):
        decode_cursor(body, code="anchor_broken", version=1)


def test_a_key_too_long_for_the_bound_has_no_cursor() -> None:
    """A cut key would resume at or before the page it ends, so none is served; an
    address of 3,000 UTF-8 bytes beside the longest rest of a key still has a cursor."""
    edge = "00000000-0000-4000-8000-000000000001"
    assert encode_cursor("derived_from_gone", 1, ("ä" * 1_500, edge)) is not None
    assert encode_cursor("derived_from_gone", 1, ("ä" * 1_600, edge)) is None
    assert encode_cursor("document_link_broken", 1, ("d" * 4_000, 1)) is None


def test_page_lists_in_key_order_and_says_more_remain() -> None:
    places = [Place(f"{c}.md", (f"{c}.md", 0), "") for c in "dbca"]
    listed, last = page(places, limit=3)
    assert [p.source_uri for p in listed] == ["a.md", "b.md", "c.md"] and last == ("c.md", 0)
    assert page(places, limit=4)[1] is None
    assert page(places, limit=0) == ([], None)


def _grouped(*groups: int) -> list[Place]:
    return [Place(f"d{i}.md", (g, f"d{i}.md", "k"), "", group=g) for i, g in enumerate(groups)]


def test_a_page_of_groups_never_splits_one() -> None:
    """Fails when a group of near duplicates is cut across two pages, or a first group
    larger than a page is not listed whole."""
    places = _grouped(1, 1, 2, 2, 2, 3)
    listed, last = page(places, limit=4, whole_groups=True)
    assert [p.group for p in listed] == [1, 1] and last == (1, "d1.md", "k")
    rest = [p for p in places if p.key > (last or ())]
    listed, last = page(rest, limit=4, whole_groups=True)
    assert [p.group for p in listed] == [2, 2, 2, 3] and last is None
    # a first group larger than the page is listed alone, whole
    listed, last = page(_grouped(1, 1, 1, 2), limit=2, whole_groups=True)
    assert [p.group for p in listed] == [1, 1, 1] and last == (1, "d2.md", "k")
    # a page that ends on a group's last place keeps it
    listed, last = page(_grouped(1, 1, 2), limit=2, whole_groups=True)
    assert [p.group for p in listed] == [1, 1] and last == (1, "d1.md", "k")
    # without whole_groups the page cuts by count
    assert len(page(places, limit=4)[0]) == 4


def _section(start: int, end: int) -> DocSection:
    return DocSection("k", (), 0, 1, start, end, "h")


def test_sizes_are_utf8_bytes_of_the_text_and_of_each_section() -> None:
    text = "# Ä\n\nnaïve 日本\n# B\n\nx\ud800"
    total, each = sizes(text, [_section(0, 14), _section(14, len(text))])
    assert total == len(text.encode("utf-8", "surrogatepass"))
    assert each == [len(text[:14].encode()), len(text[14:].encode("utf-8", "surrogatepass"))]
    assert each[1] == len(b"# B\n\nx") + 3  # a lone surrogate is 3 bytes


def test_returned_parts_are_reported_outside_the_ratio() -> None:
    """300 parts confirmed after the code returned to the text leave the ratio alone."""
    base = [_part("text_changed", 6), _part("confirmed", 6)]
    before = precision(base)
    after = precision([*base, _part("confirmed", 300, state="returned")])
    for key, b in before.buckets.items():
        assert (after.buckets[key].precision(), after.buckets[key].low()) == (
            b.precision(),
            b.low(),
        )
    assert after.bucket("channel", "frontmatter").returned == 300
    assert after.confirms == before.confirms + 300


def test_moved_parts_are_reported_apart_and_never_low() -> None:
    fold = precision([_part("confirmed", 40, state="moved")])
    assert fold.bucket("state", "moved").by_confirm == 40
    assert ("channel", "frontmatter") not in fold.buckets and low_buckets(fold) == []


def test_text_anchor_and_section_removed_closes_are_true_flags() -> None:
    fold = precision(
        [
            _part("text_changed", 4),
            _part("anchor_changed", 3),
            _part("section_removed", 3, state="missing"),
            # a text change of no visible word is counted apart
            _part("text_changed", 5, format_only=5),
        ]
    )
    b = fold.bucket("channel", "frontmatter")
    assert (b.by_text, b.by_confirm, b.format_only) == (10, 0, 5) and b.precision() == 1.0


def test_confirm_and_auto_off_closes_are_false_flags() -> None:
    fold = precision([_part("confirmed", 6), _part("auto_anchors_off", 4, channel="automatic")])
    assert fold.bucket("channel", "frontmatter").by_confirm == 6
    assert fold.bucket("channel", "automatic").by_confirm == 4
    assert fold.confirms == 10


def test_replaced_and_deleted_closes_stay_outside_the_ratio() -> None:
    fold = precision(
        [
            _part("replaced", 50),
            _part("deleted", 50),
            # a removed section over a changed part is not a fix of the change
            _part("section_removed", 50),
            _part("text_changed", 10),
        ]
    )
    b = fold.bucket("channel", "frontmatter")
    assert (b.other, b.judged(), b.precision()) == (150, 10, 1.0)


def test_unattended_cli_confirms_count_with_agents() -> None:
    """A person confirming through the CLI without a terminal is stored as an agent
    (`marks.closer_of`); the confirm shares count it there."""
    fold = precision([_part("confirmed", 3, closer="agent"), _part("confirmed", 2)])
    assert (fold.confirms, fold.by_agent, fold.by_person) == (5, 3, 2)


def test_a_kind_under_ten_closes_reports_no_precision() -> None:
    fold = precision([_part("confirmed", PRECISION_MIN_CLOSED - 1)])
    b = fold.bucket("channel", "frontmatter")
    assert b.precision() is None and not b.low() and low_buckets(fold) == []


def test_only_channel_and_change_kind_buckets_are_low() -> None:
    fold = precision([_part("confirmed", 20), _part("text_changed", 2)])
    assert {(b.dimension, b.value) for b in low_buckets(fold)} == {
        ("change_kind", "body"),
        ("channel", "frontmatter"),
    }
    # the other dimensions are served, never raised
    assert fold.bucket("state", "changed").low() and fold.bucket("closer", "person").low()
    assert fold.bucket("def_kind", "leaf").low()


def test_each_low_bucket_names_its_switch() -> None:
    assert "auto_anchors: false" in remedy_for("channel", "automatic")
    assert 'body_marks: "label"' in remedy_for("change_kind", "body")
    assert "signature" in remedy_for("change_kind", "signature")
    for channel in ("inline", "frontmatter"):
        assert "explicit" in remedy_for("channel", channel)


def test_the_codes_and_defaults_are_the_prd_lists() -> None:
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.domain import check_rules

    assert CODES == (
        "anchor_broken",
        "anchor_invalid",
        "document_link_broken",
        "derived_from_gone",
        "anchor_precision_low",
        "near_duplicate_sections",
        "document_over_budget",
        "section_over_budget",
    )
    assert check_rules.OWNERS_MEASURED == {"loom", "repository"}
    assert check_rules.BYTES_SINCE_PARSE_VERSION == 6
    budgets = KnowledgeInspectInput(org="o", namespace="n")
    assert (budgets.document_budget_bytes, budgets.section_budget_bytes) == (32_768, 8_192)
    assert check_rules.Budgets() == check_rules.Budgets(32_768, 8_192)
    assert check_rules.INVALID_WARNINGS == {
        "bad_syntax",
        "no_repository_scope",
        "limit_exceeded",
        "repository_unknown",
    }
    assert (check_rules.PRECISION_WINDOW_DAYS, check_rules.PRECISION_LOW) == (30, 0.5)
    assert (
        CURSOR_CHARS_MAX
        == KnowledgeInspectInput.model_fields["sample_cursor"].metadata[0].max_length
    )


def test_the_default_and_checkout_codes_are_codes_of_the_check() -> None:
    from server.knowledge.domain import check_rules

    assert check_rules.LINK_AND_ANCHOR_CODES == (
        "anchor_broken",
        "anchor_invalid",
        "derived_from_gone",
        "document_link_broken",
    )
    assert check_rules.CHECKOUT_CODES == ("anchor_invalid", "anchor_broken", "document_link_broken")
    assert set(check_rules.CHECKOUT_CODES) < set(check_rules.LINK_AND_ANCHOR_CODES) < set(CODES)


@pytest.mark.parametrize(
    ("state", "reason", "muted", "is_broken"),
    [
        ("missing", "", False, True),
        ("unresolved", "ambiguous", False, True),
        ("missing", "", True, False),  # confirmed while missing
        ("pending", "", False, False),  # a name that waits out its window
        ("fresh", "", False, False),
        ("missing", "not_indexed", False, False),
        ("unresolved", "repository_unknown", False, False),  # anchor_invalid's
        ("missing", "no_repository_scope", False, False),
    ],
)
def test_broken_is_the_stored_checks_rule(
    state: str, reason: str, muted: bool, is_broken: bool
) -> None:
    from server.knowledge.domain.check_rules import broken

    row = {"state": state, "reason": reason, "muted_at": "2031-01-01" if muted else None}
    assert broken(row) is is_broken


@pytest.mark.parametrize(
    "path",
    [
        "/docs/a.md",
        "docs/../a.md",
        "docs//a.md",
        "./a.md",
        "docs/.",
        "a\\b.md",
        "a\nb.md",
        "a\x85b.md",
        "a\u2028b.md",
        "a\ud800b.md",
    ],
)
def test_a_path_not_from_the_repository_root_has_a_problem(path: str) -> None:
    from server.knowledge.domain.check_rules import repo_path_problem

    assert repo_path_problem(path).startswith("repo_path ")


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/a b/c.md",
        "docs/..x.md",
        "é/ü.md",
        "docs/a\u00a0b.md",
        "docs/\u0915\u094d\u200d\u0937.md",
    ],
)
def test_a_path_from_the_repository_root_has_none(path: str) -> None:
    from server.knowledge.domain.check_rules import repo_path_problem

    assert repo_path_problem(path) == ""
