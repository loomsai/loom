"""The content class a document's windows are sized by: from its discussion kind, its
format, its file name, its media type and its text's head, with CJK text taking the
smaller of its own window and its structural class's."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.knowledge.domain.content_class import (
    CJK_SHARE,
    CONTENT_CLASSES,
    SAMPLE_CHARS,
    ContentClass,
    cjk_share,
    content_class,
    structural_class,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "windows"
EVEN: dict[ContentClass, int] = dict.fromkeys(CONTENT_CLASSES, 400)


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("fixture", "shape", "expected"),
    [
        ("prose.md", {"name": "guide.md"}, "prose"),
        ("code.py.txt", {"name": "inventory.py"}, "code"),
        ("rows.json", {"name": "orders.json"}, "tables"),
        ("rows.csv", {"name": "orders.csv"}, "tables"),
        ("thread.md", {"kind": "chat"}, "chat"),
        ("meeting.md", {"kind": "meeting"}, "transcript"),
        ("cjk.md", {"name": "guide.md"}, "cjk"),
    ],
)
def test_each_fixture_takes_its_class(fixture: str, shape: dict[str, str], expected: str) -> None:
    assert content_class(_text(fixture), budgets=EVEN, **shape) == expected


def test_the_mixed_script_table_takes_the_class_with_the_smaller_window() -> None:
    text = _text("mixed.md")
    assert CJK_SHARE <= cjk_share(text) < 0.5
    assert structural_class(text) == "tables"
    assert content_class(text, budgets={**EVEN, "cjk": 300}) == "cjk"
    assert content_class(text, budgets={**EVEN, "tables": 300}) == "tables"
    # A tie keeps the structural class.
    assert content_class(text, budgets=EVEN) == "tables"


def test_the_discussion_kind_wins_over_the_format_and_the_text() -> None:
    rows = _text("rows.csv")
    assert content_class(rows, budgets=EVEN, name="orders.csv", kind="chat") == "chat"
    assert content_class(rows, budgets=EVEN, kind="meeting") == "transcript"
    # A kind that is no discussion leaves the text to judge.
    assert content_class(rows, budgets=EVEN, kind="other") == "tables"


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ({"name": "queries/report.sql"}, "code"),
        ({"name": "pyproject.toml"}, "code"),
        ({"name": "src/app.TS"}, "code"),
        ({"name": "deploy/values.yaml"}, "code"),
        ({"mime_type": "text/x-python"}, "code"),
        ({"mime_type": "application/javascript; charset=utf-8"}, "code"),
        ({"mime_type": "text/x-markdown"}, "prose"),
        ({"name": "notes.md"}, "prose"),
        ({"name": "Makefile"}, "prose"),
        ({"name": "sheet.xlsx"}, "tables"),
        ({"name": "events.parquet"}, "tables"),
        # A legacy Office name has no format to judge by: its text decides.
        ({"name": "old.doc"}, "prose"),
    ],
)
def test_a_name_or_a_media_type_names_the_class(shape: dict[str, str], expected: str) -> None:
    assert structural_class("Plain words in a sentence.", **shape) == expected


@pytest.mark.parametrize(
    "text",
    [
        "| a | b |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |\n",
        "a\tb\tc\n1\t2\t3\n4\t5\t6\n",
        "id,name,qty\n1,bolt,4\n2,nut,9\n",
        '{"orders": [{"id": 1}, {"id": 2}]}',
        "[1, 2, 3]",
    ],
)
def test_text_mostly_of_rows_or_json_is_tables(text: str) -> None:
    assert structural_class(text) == "tables"


# Tab-indented source: 6 of its 10 lines sit two or more tabs deep.
GO = (
    "func f(xs []int) {\n\tfor _, x := range xs {\n\t\tif x > 0 {\n\t\t\ta(x)\n"
    "\t\t\tb(x)\n\t\t\tc(x)\n\t\t\td(x)\n\t\t}\n\t}\n}\n"
)


def test_a_file_declared_as_code_is_code_whatever_its_lines_look_like() -> None:
    assert structural_class(GO, name="f.go") == "code"
    assert structural_class("id,name,qty\n1,bolt,4\n2,nut,9\n", name="seed.sql") == "code"


def test_indentation_tabs_make_no_table_row() -> None:
    assert structural_class(GO) == "prose"


def test_csv_sent_as_plain_text_is_tables() -> None:
    assert content_class(_text("rows.csv"), budgets=EVEN, mime_type="text/plain") == "tables"


def test_a_few_rows_in_prose_leave_it_prose() -> None:
    text = "One line of prose.\nAnother line, with a comma.\n| a | b |\nA third line.\nA fourth.\n"
    assert structural_class(text) == "prose"


def test_text_below_the_cjk_share_keeps_its_class() -> None:
    text = "A long English sentence about the reading room hours, " * 4 + "阅览室"
    assert cjk_share(text) < CJK_SHARE
    assert content_class(text, budgets=EVEN) == "prose"
    assert cjk_share("12345 !?") == 0.0


def test_only_the_head_is_judged() -> None:
    head = ("word " * (SAMPLE_CHARS // 5 + 1))[:SAMPLE_CHARS]
    assert content_class(head + "阅览室" * 10_000, budgets=EVEN) == "prose"
    assert content_class("阅览室" * 10_000 + head, budgets=EVEN) == "cjk"


def test_hangul_and_kana_count_as_cjk() -> None:
    assert cjk_share("열람실 안내") == 1.0
    assert cjk_share("ご案内") == 1.0


def test_one_line_of_commas_is_no_table() -> None:
    assert structural_class("Bolts, nuts, washers, hinges and brackets, all in aisle A.") == "prose"
