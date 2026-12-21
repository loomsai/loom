"""The `Check …` lines agent text prints for a meeting decision's open check flags, and the
cut that never leaves a decision's line without them.

These fail when a name and its near-term flag print as two lines, when a line formats an
offset of its own instead of the served one, when a reviewed flag still prints, or when a
section or pack cut keeps a flagged decision's line and drops its check lines.
"""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from server.memory.domain.check_flags import check_line, check_lines
from server.memory.domain.context_layout import _trim, item_safe_cut

AT = "12:34 into the recording"


def words(category: str, text: str, suggestion: str = "") -> NS:
    return NS(category=category, text=text, suggestion=suggestion)


def served(category: str, text: str, **over: object) -> dict[str, object]:
    return {
        "category": category,
        "text": text,
        "suggestion": "",
        "reviewed": False,
        "offset_text": AT,
        **over,
    }


def test_a_number_prints_where_to_listen_as_given() -> None:
    assert check_line([words("number", "18")], AT) == f"Check the number 18 at {AT}"
    later = "0:05 into recording 2 of 2"
    assert check_line([words("number", "18")], later) == f"Check the number 18 at {later}"


def test_a_name_with_a_near_term_flag_is_one_line_naming_the_term() -> None:
    line = check_line([words("name", "Russia"), words("term_near", "Russia", "Rusk")], AT)
    assert line == f"Check the name Russia at {AT}, it may be Rusk"


def test_a_lone_near_term_reads_as_a_term() -> None:
    line = check_line([words("term_near", "rust", "Rusk")], AT)
    assert line == f"Check the term rust at {AT}, it may be Rusk"


def test_a_marker_offset_and_no_offset() -> None:
    meet = "12:34 into the meeting"
    assert check_line([words("term", "HPA")], meet) == f"Check the term HPA at {meet}"
    assert check_line([words("name", "Ana  Ruiz")], "") == "Check the name Ana Ruiz"


def test_check_lines_groups_by_text_and_prints_no_reviewed_flag() -> None:
    flags = [
        served("number", "18%"),
        served("name", "Russia"),
        served("term_near", "russia", suggestion="Rusk", offset_text="0:05 into recording 2"),
        served("term", "HPA", reviewed=True),
    ]
    assert check_lines(flags) == [
        f"Check the number 18% at {AT}",
        f"Check the name Russia at {AT}, it may be Rusk",
    ]
    # Served models read the same as their JSON objects.
    assert check_lines([NS(**f) for f in flags]) == check_lines(flags)
    assert check_lines([{**f, "reviewed": True} for f in flags]) == []
    assert check_lines(()) == []


ITEM_A = "- [ns/d0 by=ana] we chose clickhouse"
ITEM_B = "- [ns/d1 by=ben] roll out in Russia at 18%\n  continued value"
CHECK_1 = f"Check the number 18% at {AT}"
CHECK_2 = f"Check the name Russia at {AT}, it may be Rusk"
SECTION = "\n".join(["legend line", ITEM_A, ITEM_B, CHECK_1, CHECK_2, "- [ns/d2 by=cy] last"])


@pytest.mark.parametrize(
    ("where", "cut_at", "expected"),
    [
        ("before the flagged item's line", SECTION.index(ITEM_A) + 5, None),
        ("inside the flagged item's line", SECTION.index(ITEM_B) + 10, "item"),
        ("inside its continuation line", SECTION.index("continued") + 3, "item"),
        ("inside its first check line", SECTION.index(CHECK_1) + 7, "item"),
        ("inside its second check line", SECTION.index(CHECK_2) + 30, "item"),
        ("after its check lines", SECTION.index("- [ns/d2") + 4, None),
    ],
)
def test_item_safe_cut_moves_a_cut_in_a_flagged_item_to_its_start(
    where: str, cut_at: int, expected: str | None
) -> None:
    cut = item_safe_cut(SECTION, cut_at)
    assert cut == (SECTION.index(ITEM_B) if expected == "item" else cut_at), where


def test_item_safe_cut_keeps_an_unflagged_items_cut_and_an_end_cut() -> None:
    plain = "\n".join([ITEM_A, "- [ns/d1 by=ben] a long line", "  with more"])
    assert item_safe_cut(plain, plain.index("long")) == plain.index("long")
    assert item_safe_cut(plain, len(plain)) == len(plain)
    # Right after the last check line's end, nothing is lost.
    end = SECTION.index(CHECK_2) + len(CHECK_2)
    assert item_safe_cut(SECTION, end) == end


def test_item_safe_cut_reads_check_lines_indented_under_an_evidence_item() -> None:
    text = "\n".join(["- [d1] the item", f"  {CHECK_1}", f"  {CHECK_2}"])
    assert item_safe_cut(text, text.index(CHECK_2) + 5) == 0


def test_trim_never_leaves_a_flagged_line_without_its_check_lines() -> None:
    for budget in range(len(SECTION.split(ITEM_B)[0]) + 20, len(SECTION)):
        out, cut = _trim(SECTION, budget)
        assert cut
        lines = out.splitlines()
        if any(line.startswith("- [ns/d1") for line in lines):
            assert CHECK_1 in lines and CHECK_2 in lines, budget
        assert ITEM_A in lines, budget


def test_a_category_this_build_does_not_name_reads_as_a_word_and_a_cut_keeps_it() -> None:
    line = check_line([words("unit", "MB")], AT)
    assert line == f"Check the word MB at {AT}"
    text = "\n".join([ITEM_A, ITEM_B, line, "- [ns/d2 by=cy] last"])
    assert item_safe_cut(text, text.index(line) + 12) == text.index(ITEM_B)
