"""The pages that describe the residue census name only the fields `Substrate` has.

`server/erasure/store/census.py` declares one `Substrate` per table the census counts. A
page that names a field the dataclass lacks sends a contributor to a `TypeError` at import,
or shifts every positional argument after it by one. The field names come from the
dataclass. CH-free.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from server.erasure.store.census import Substrate
from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]
FIELDS = frozenset(f.name for f in dataclasses.fields(Substrate))
PAGES = sorted(ROOT / p for p in tracked("docs", ".claude") if p.endswith(".md"))
ADDING_A_TABLE = ROOT / "docs" / "development" / "adding-a-table.md"

# A list item or a table row starts a block, as a blank line does.
_BLOCK_START = re.compile(r"\s*(?:[-*]|\d+\.|\|)\s")
# The class, not the Agent Substrate integration the integration pages describe.
_MENTION = re.compile(r"Substrate\(|`Substrate`")
_CENSUS = re.compile(r"census|Substrate\(|`Substrate`", re.I)
# What the pages said of the census when `Substrate` had a `live` field.
_LIVE = re.compile(r"live predicate|live rows? in (?:the )?scope")
_CALL = re.compile(r"Substrate\(([^)]*)\)")
_FIELD_BULLET = re.compile(r"[-*] `(\w+)`")
_ERASURE_SECTION = re.compile(
    r"^## [^\n]*Classify the table for erasure\n(.*?)(?=^## )", re.M | re.S
)


def _blocks(text: str) -> list[str]:
    """Paragraphs, list items and table rows, each joined onto one line so that a
    wrapped sentence is judged whole."""
    blocks: list[list[str]] = []
    start = True
    for line in text.splitlines():
        if not line.strip():
            start = True
            continue
        if start or _BLOCK_START.match(line):
            blocks.append([])
        blocks[-1].append(line.strip())
        start = False
    return [" ".join(b) for b in blocks]


def _named(args: str) -> set[str]:
    """The field names in a `Substrate(...)` argument list: `...` is skipped and
    `name=value` reads as `name`."""
    return {n for a in args.split(",") if (n := a.partition("=")[0].strip()).isidentifier()}


def _page_blocks() -> list[tuple[str, str]]:
    return [
        (str(page.relative_to(ROOT)), block)
        for page in PAGES
        for block in _blocks(page.read_text(encoding="utf-8"))
    ]


def test_every_substrate_call_on_a_page_names_fields_the_dataclass_has() -> None:
    unknown = sorted(
        (page, name)
        for page, block in _page_blocks()
        for args in _CALL.findall(block)
        for name in _named(args) - FIELDS
    )
    assert not unknown, f"not fields of Substrate (server/erasure/store/census.py): {unknown}"


def test_no_page_gives_a_substrate_final_or_the_census_a_live_predicate() -> None:
    """`final` is an argument of a step's `count_then_mutate`, and the census counts every
    row in scope, a tombstoned one too."""
    stale = [
        (page, block)
        for page, block in _page_blocks()
        if (_MENTION.search(block) and "final=" in block)
        or (_CENSUS.search(block) and _LIVE.search(block))
    ]
    assert not stale, stale


def test_adding_a_table_names_every_substrate_field_and_no_other() -> None:
    """The erasure section names each field in its `Substrate(...)` call or in a bullet
    that opens with it, so a field added to or removed from the dataclass shows here."""
    section = _ERASURE_SECTION.search(ADDING_A_TABLE.read_text(encoding="utf-8"))
    assert section, "adding-a-table.md has no 'Classify the table for erasure' section"
    named: set[str] = set()
    for block in _blocks(section.group(1)):
        for args in _CALL.findall(block):
            named |= _named(args)
        if bullet := _FIELD_BULLET.match(block):
            named.add(bullet.group(1))
    assert named == FIELDS, {
        "not fields": sorted(named - FIELDS),
        "unnamed": sorted(FIELDS - named),
    }
