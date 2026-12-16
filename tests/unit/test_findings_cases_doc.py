"""The page's table of labelled cases agrees with the cases the integration test builds.

The cases are read from the integration module's text, so this needs no server and does
not import a module that reads the integration environment.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from server.identity.app.namespace_audit import FINDING_CODES
from server.identity.app.namespace_validate import _CONTRACT

ROOT = Path(__file__).resolve().parents[2]
_MODULE = ROOT / "tests" / "integration" / "test_findings_labeled_cases.py"
_PAGE = ROOT / "docs" / "features" / "namespaces-and-sharing.md"
_GUIDE = ROOT / "docs" / "getting-started" / "evaluate.md"
_HEADING = "### Labelled cases"
_NAME = re.compile(r"`([^`]+)`")


def _labelled_cases() -> dict[str, set[str]]:
    """case -> its label set, from the annotated assignment to `CASES`."""
    for node in ast.parse(_MODULE.read_text()).body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "CASES"
        ):
            assert isinstance(node.value, ast.Dict)
            cases: dict[str, set[str]] = {}
            for key, entry in zip(node.value.keys, node.value.values, strict=True):
                assert key is not None and isinstance(entry, ast.Tuple)
                # literal_eval reads both `set()` and a set display.
                cases[ast.literal_eval(key)] = set(ast.literal_eval(entry.elts[1]))
            return cases
    raise AssertionError(f"{_MODULE.name} has no annotated CASES")


def _table() -> tuple[list[str], list[list[str]]]:
    """(header cells, the cells of each case row) of the table under the heading."""
    lines = _PAGE.read_text().splitlines()
    assert _HEADING in lines, f"{_PAGE.name} has no '{_HEADING}'"
    header: list[str] = []
    rows: list[list[str]] = []
    for line in lines[lines.index(_HEADING) + 1 :]:
        if line.startswith("#"):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0] == "Case":
            header = cells
        elif _NAME.fullmatch(cells[0]):
            rows.append(cells)
    return header, rows


def test_the_page_lists_every_labelled_case_with_its_report() -> None:
    cases = _labelled_cases()
    header, rows = _table()
    assert header[2:4] == ["`namespace.audit`", "`namespace.validate`"], header

    assert sorted(row[0].strip("`") for row in rows) == sorted(cases)
    for name, _holds, audit_cell, validate_cell in rows:
        audit, validate = set(_NAME.findall(audit_cell)), set(_NAME.findall(validate_cell))
        assert audit | validate == cases[name.strip("`")], name
        assert audit <= set(FINDING_CODES), (name, audit - set(FINDING_CODES))
        assert validate <= set(_CONTRACT), (name, validate - set(_CONTRACT))

    for label in set().union(*cases.values()):
        assert (label in FINDING_CODES) != (label in _CONTRACT), label


def test_the_evaluation_guide_links_the_labelled_cases() -> None:
    assert "](../features/namespaces-and-sharing.md#labelled-cases)" in _GUIDE.read_text()
