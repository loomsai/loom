"""The pages of the knowledge factory example against the server's registries: each row
of a table that says where a call of the example is made on the other surfaces, and the
guide's list of the preview ops the example calls."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from server.operations.reach import op_reach
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import hidden_from_mcp
from tests.knowledge_factory_example import EXAMPLE, load_example, siblings

ROOT = EXAMPLE.parents[3]
GUIDE = ROOT / "docs/guides/knowledge-factory-workflow.md"
PAGES = (GUIDE, ROOT / "docs/guides/knowledge-factory-cases.md")
# The line a surfaces table follows, and its columns.
TITLE = "On each surface:"
COLUMNS = ["Operation", "MCP", "SDK", "CLI", "Dashboard"]
OP = re.compile(r"`([a-z_]+(?:\.[a-z_]+)+)`")
NONE = re.compile(r"none: \S.*")


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def surface_tables(text: str) -> list[list[dict[str, str]]]:
    """Each table of `text` that follows the title line: its rows, by column."""
    lines = text.splitlines()
    tables: list[list[dict[str, str]]] = []
    for at, line in enumerate(lines):
        if line.strip() != TITLE:
            continue
        table = []
        for following in lines[at + 1 :]:
            if following.startswith("|"):
                table.append(following)
            elif following.strip() or table:
                break
        assert cells(table[0]) == COLUMNS, table[:1]
        tables.append([dict(zip(COLUMNS, cells(row), strict=True)) for row in table[2:]])
    return tables


def surface_rows(text: str) -> list[dict[str, str]]:
    """The rows of every table of `text` that follows the title line, by column."""
    return [row for table in surface_tables(text) for row in table]


def commands(tree: dict[str, Any]) -> set[str]:
    """Every command of the `loom` command line, as it is typed."""
    found = {str(tree["prog"])}
    for argument in tree["arguments"]:
        for sub in (argument.get("subcommands") or {}).values():
            found |= commands(sub)
    return found


def test_every_surface_table_row_agrees_with_the_registries() -> None:
    typed = commands(json.loads((ROOT / "tests/unit/snapshots/cli_tree.json").read_text()))
    assert "loom call" in typed
    rows = [row for page in PAGES for row in surface_rows(page.read_text())]
    # A test that loops over no row would pass without checking anything.
    assert rows
    for row in rows:
        named = OP.search(row["Operation"])
        assert named and named.group(1) in OPERATIONS_BY_NAME, row["Operation"]
        op = named.group(1)
        # The fields the row says the example sends are request fields of the op.
        fields = set(re.findall(r"`([a-z_]+)`", row["Operation"].partition(" with ")[2]))
        assert fields <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        for column, cell in row.items():
            # A surface that does not reach the op says why.
            assert cell and (not cell.startswith("none") or NONE.fullmatch(cell)), (op, column)
        if "`loom_op`" in row["MCP"]:
            assert not hidden_from_mcp(op, code_upload_tools=False), op
        command = re.search(r"`(loom [^`]+)`", row["CLI"])
        if command:
            words = command.group(1)
            # `loom call <op>`, or a command of the tree with its arguments after it.
            generic = words == f"loom call {op}"
            assert generic or any(words == c or words.startswith(c + " ") for c in typed - {"loom"})
            assert generic or not words.startswith("loom call "), op
        if re.search(r"`/[a-z_/]*`", row["Dashboard"]):
            assert "dashboard" in op_reach(op), op
        # The generated method: the op's words after its group, joined by `_`.
        method = op.partition(".")[2].replace(".", "_")
        assert f".{method}(" in row["SDK"] or row["SDK"].startswith("none"), op


def fields_of(rows: list[dict[str, str]]) -> dict[str, list[str]]:
    """Each op of `rows`, with the fields its row names."""
    listed: dict[str, list[str]] = {}
    for row in rows:
        op, _, fields = row["Operation"].partition(" with ")
        listed[op.strip("`")] = sorted(re.findall(r"`([a-z_0-9]+)`", fields))
    return listed


def listed_in(text: str) -> dict[str, list[str]]:
    """Each op of the surface tables of `text`, with the fields its row names."""
    return fields_of(surface_rows(text))


def section(page: Path, heading: str) -> str:
    """The text of `page` from the line `heading` up to the next heading of its level."""
    lines = page.read_text().splitlines()
    start = lines.index(heading)
    level = heading.split(" ")[0] + " "
    rest = lines[start + 1 :]
    end = next((n for n, line in enumerate(rest) if line.startswith(level)), len(rest))
    return "\n".join(rest[:end])


def case_modules(kf: Any) -> list[str]:
    """The files that hold a case's stages or one of its opt-in stages, each once: an
    opt-in stage held in the module of its case is in that module's table."""
    cases = kf.CASES.values()
    held = [case.module for case in cases if case.module]
    stages = [file_name for case in cases for _, _, file_name in case.opt_in]
    return held + [file_name for file_name in stages if file_name not in held]


def test_the_cases_page_lists_every_op_of_a_module_with_the_fields_it_sends() -> None:
    kf = load_example()
    # The modules of the cases and of their opt-in stages: the page of the cases lists
    # no other module's ops.
    modules = case_modules(kf)
    assert len(modules) > 1 and kf.MCP_MODULE not in modules
    # One table per module, the cases first and then their opt-in stages: two modules
    # can send different fields of one op, so each table is read against its module.
    tables = [fields_of(rows) for rows in surface_tables(PAGES[1].read_text())]
    # `namespace` is the collection's name, which every call sends as its identity.
    listed = [
        {op: [f for f in fields if f != "namespace"] for op, fields in table.items()}
        for table in tables
    ]
    sent = [
        {op: sorted(fields) for op, fields in load_example(name).NEEDS.items()} for name in modules
    ]
    assert listed == sent


def test_the_guide_lists_every_op_of_the_mcp_stage_with_the_fields_it_sends() -> None:
    kf = load_example()
    needs = load_example(kf.MCP_MODULE).NEEDS
    over_mcp = section(GUIDE, "## Over MCP")
    assert listed_in(over_mcp) == {op: sorted(fields) for op, fields in needs.items()}
    # Every module beside the entry is a case's, an opt-in stage's, the MCP stage's or
    # the agent mode's, so each is on a page.
    modules = {*case_modules(kf), kf.MCP_MODULE, kf.AGENT_MODULE}
    assert {path.name for path in siblings()} == modules
    # The search goes through its own tool and every other op through `loom_op`.
    for row in surface_rows(over_mcp):
        op = row["Operation"].partition(" with ")[0].strip("`")
        assert row["MCP"] == ("`loom_search`" if op == "search.query" else "`loom_op`"), op


def test_the_guide_lists_every_op_of_the_agent_mode_with_the_fields_it_sends() -> None:
    kf = load_example()
    needs = load_example(kf.AGENT_MODULE).NEEDS
    with_a_command = section(GUIDE, "## With an agent command")
    assert listed_in(with_a_command) == {op: sorted(fields) for op, fields in needs.items()}
    # The audit log is not served over MCP, and an agent searches through its own tool.
    for row in surface_rows(with_a_command):
        op = row["Operation"].partition(" with ")[0].strip("`")
        assert row["MCP"].startswith("none: ") == (op in ("audit.list", "memory.search")), op


def test_a_section_ends_at_the_next_heading_of_its_level(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text("# A\n\n## One\n\nfirst\n\n### Deeper\n\nsecond\n\n## Two\n\nthird\n")
    assert section(page, "## One") == "\nfirst\n\n### Deeper\n\nsecond\n"
    assert section(page, "## Two") == "\nthird"


def test_the_guides_preview_ops_are_the_union_of_every_modules_needs() -> None:
    needs = set(load_example().NEEDS)
    for path in siblings():
        needs |= set(getattr(load_example(path.name), "NEEDS", {}))
    experimental = {op for op in needs if OPERATIONS_BY_NAME[op].maturity == "experimental"}
    line = next(ln for ln in GUIDE.read_text().splitlines() if "marked `experimental`" in ln)
    assert set(OP.findall(line)) == experimental


def test_a_surface_row_is_read_by_its_columns() -> None:
    page = "\n".join(
        [
            "Some words.",
            "",
            TITLE,
            "",
            "| Operation | MCP | SDK | CLI | Dashboard |",
            "| --- | --- | --- | --- | --- |",
            "| `a.b` with `c` | `loom_op` | `x.b(...)` | `loom call a.b` | none: no page |",
            "",
            "| Another | table |",
        ]
    )
    assert surface_rows(page) == [
        {
            "Operation": "`a.b` with `c`",
            "MCP": "`loom_op`",
            "SDK": "`x.b(...)`",
            "CLI": "`loom call a.b`",
            "Dashboard": "none: no page",
        }
    ]
    assert surface_rows("| Operation | MCP |\n| --- | --- |\n| `a.b` | `loom_op` |") == []
    assert NONE.fullmatch("none: no page") and not NONE.fullmatch("none")
