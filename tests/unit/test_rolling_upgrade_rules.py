"""`docs/architecture/rolling-upgrades.md` against itself: every rule stands in the list
under `## The rules`, the list is numbered from 1 with no gap and no number twice, and
every rule ends its sentence. Code and tests cite a rule by its number, and a reader of
the list reaches no rule that stands under another heading. Each check reads a page and
returns its faults, so the last cases can hand it a made-up page.

On this page a line at column 0 that starts with a number and a full stop is a rule. So a
numbered list under another heading, and a wrapped line that starts so, fail the first
check. The ending check reads only the last line of a rule: a rule cut at the end of a
sentence passes it."""

from __future__ import annotations

import io
import itertools
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.unit._docs_tables import section

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/architecture/rolling-upgrades.md"
HEADING = "## The rules"

# The line that starts a rule: its number and a full stop at the start of a line.
_RULE = re.compile(r"^(\d+)\. .*$", re.MULTILINE)
# Where a rule's text stops: the next rule or the next section.
_NEXT = re.compile(r"^(?:\d+\. |## )", re.MULTILINE)


def _rules(text: str) -> list[tuple[int, str, str]]:
    """Each rule of `text` as its number, its first line and its last line that is not
    blank."""
    found = []
    for start in _RULE.finditer(text):
        end = _NEXT.search(text, start.end())
        body = text[start.start() : end.start() if end else len(text)]
        found.append((int(start.group(1)), start.group(0), body.rstrip().rsplit("\n", 1)[-1]))
    return found


def list_faults(page: Path) -> list[str]:
    """The rules that stand outside the list, and the rules of the list whose number is
    not one more than that of the rule before them; the first is rule 1."""
    listed = section(page, HEADING)
    outside = _rules(page.read_text(encoding="utf-8").replace(listed, "", 1))
    faults = [f"outside the list: {first}" for _, first, _ in outside]
    numbers = [0, *(number for number, _, _ in _rules(listed))]
    faults += [
        f"rule {number} follows rule {before}"
        for before, number in itertools.pairwise(numbers)
        if number != before + 1
    ]
    return faults


def ending_faults(page: Path) -> list[str]:
    """The rules whose last line does not end with a full stop."""
    return [
        f"rule {number} ends: {last.strip()}"
        for number, _, last in _rules(page.read_text(encoding="utf-8"))
        if not last.endswith(".")
    ]


def test_every_rule_is_in_the_list_numbered_once_in_order() -> None:
    """Fails when a rule stands under another heading than the list's, when a number of
    the list stands twice or is skipped, or when the list does not start at 1."""
    # A renamed heading or another rule form must not leave this case reading nothing.
    assert len(_rules(section(PAGE, HEADING))) > 500
    assert list_faults(PAGE) == []


def test_every_rule_ends_its_sentence() -> None:
    """Fails when the last line of a rule does not end with a full stop: a merge of two
    changes that both append a rule can cut the last words of the rule above."""
    assert ending_faults(PAGE) == []


def _page(*rules: str, after: str = "") -> str:
    """A page whose list holds `rules`, with `after` under the heading that follows."""
    return f"# A page\n\n{HEADING}\n\n" + "\n".join(rules) + f"\n## What checks them\n\n{after}"


_FIRST = "1. **A first rule** (no migration): N reads it\n   and so does N-1.\n"
_SECOND = "2. **A second rule** (no migration): N writes it.\n"
_CUT = "2. **A second rule** (no migration): the gate does\n"


_UNTITLED = "3. A third rule with no bold title holds."
_CUT_FAULT = "rule 2 ends: 2. **A second rule** (no migration): the gate does"


@pytest.mark.parametrize(
    ("check", "page", "fault"),
    [
        (
            list_faults,
            _page(_FIRST, _SECOND, after="A bullet.\n\n3. **A third rule** holds.\n"),
            "outside the list: 3. **A third rule** holds.",
        ),
        (
            list_faults,
            _page(_FIRST, _SECOND, after=f"{_UNTITLED}\n"),
            f"outside the list: {_UNTITLED}",
        ),
        (list_faults, _page(_FIRST, _SECOND, _SECOND), "rule 2 follows rule 2"),
        (ending_faults, _page(_FIRST, _CUT, after="It checks each rule.\n"), _CUT_FAULT),
        (ending_faults, _page(_FIRST, _CUT, f"{_UNTITLED}\n"), _CUT_FAULT),
    ],
    ids=["misplaced", "misplaced-untitled", "repeated", "cut", "cut-before-untitled"],
)
def test_the_checks_name_a_misplaced_rule_a_repeated_number_and_a_cut_sentence(
    check: Callable[[Path], list[str]], page: str, fault: str, tmp_path: Path
) -> None:
    """Fails when a check finds no fault on a made-up page that holds one, finds another,
    or words it otherwise."""
    made_up = tmp_path / "page.md"
    made_up.write_text(page, encoding="utf-8")
    assert check(made_up) == [fault]


def test_a_page_is_read_as_utf8_whatever_the_default_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check decodes the page with the encoding of the locale: a rule that
    holds a character outside ASCII then matches no text of the list and is reported
    outside it."""
    made_up = tmp_path / "page.md"
    made_up.write_text(_page(_FIRST, "2. **A second rule** (…): N writes it.\n"), encoding="utf-8")
    # What `Path.read_text` reads with when it is given no encoding.
    monkeypatch.setattr(io, "text_encoding", lambda encoding, *_: encoding or "latin-1")
    assert list_faults(made_up) == [] and ending_faults(made_up) == []
