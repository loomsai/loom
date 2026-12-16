"""Hidden sheets and slides: their text is read, and every block of it is marked
`attrs.hidden`, the rows a search returns as well as the heading."""

from __future__ import annotations

from loom_extractor import extract
from server.knowledge.domain.extract import parse_artifact
from tests.fixtures.office_files import pptx, slide, sp
from tests.fixtures.xlsx_files import cell, sheet, workbook


def test_a_hidden_sheets_heading_rows_and_table_are_marked_hidden() -> None:
    shown = sheet(
        {1: [cell("A1", "Region", t="inlineStr")], 2: [cell("A2", "EMEA", t="inlineStr")]}
    )
    rows = {1: [cell("A1", "Note", t="inlineStr")]}
    rows |= {n: [cell(f"A{n}", f"row {n}", t="inlineStr")] for n in range(2, 26)}
    header_only = sheet({1: [cell("A1", "Lonely", t="inlineStr")]})
    book = workbook(
        [("Sales", shown), ("Notes", sheet(rows)), ("Empty", header_only)],
        hidden=("Notes", "Empty"),
    )
    a = extract(book, "book.xlsx")
    by_sheet: dict[str, list[tuple[str, dict[str, object]]]] = {}
    for b in a.blocks:
        by_sheet.setdefault(b.locator.sheet, []).append((b.type, b.attrs))
    assert by_sheet["Sales"] == [("heading", {}), ("paragraph", {"table_id": "t0"})]
    # 24 rows make two blocks of rows, each marked, as the header-only sheet's one block is
    assert by_sheet["Notes"] == [
        ("heading", {"hidden": True}),
        ("paragraph", {"table_id": "t1", "hidden": True}),
        ("paragraph", {"table_id": "t1", "hidden": True}),
    ]
    assert by_sheet["Empty"] == [
        ("heading", {"hidden": True}),
        ("paragraph", {"table_id": "t2", "hidden": True}),
    ]
    assert [t.attrs for t in a.tables] == [{}, {"hidden": True}, {"hidden": True}]
    assert a.parser_version.startswith("3+python")
    read = parse_artifact(a.to_json(), fmt="xlsx", max_bytes=1 << 22)
    assert [b.attrs for b in read.blocks] == [b.attrs for b in a.blocks]


def test_a_hidden_slides_blocks_are_marked_as_before() -> None:
    deck = pptx(
        [
            slide(sp("Shown", "title") + sp("body")),
            slide(sp("Kept", "title") + sp("aside"), ' show="0"'),
        ]
    )
    a = extract(deck, "deck.pptx")
    assert [(b.text, b.attrs) for b in a.blocks] == [
        ("Shown", {}),
        ("body", {}),
        ("Kept", {"hidden": True}),
        ("aside", {"hidden": True}),
    ]
    assert "hidden_checked" not in a.attrs  # a deck's hidden slides are labelled, not hidden text
