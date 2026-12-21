"""Reading the tables of a documentation page, for the tests that hold a page to the code:
a section's text, a row's cells, a table's rows by column, the code spans and operations
of a cell, the TypeScript method of an operation, and what a documented `loom ...` command
stands for."""

from __future__ import annotations

import functools
import itertools
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TS_OPS = ROOT / "sdk" / "typescript" / "src" / "generated" / "ops.ts"

_OP = re.compile(r"[a-z_]+(\.[a-z_]+)+")
_PATH_WORD = re.compile(r"[a-z][a-z-]*(\|[a-z][a-z-]*)*")


def section(page: Path, heading: str) -> str:
    """The text under `heading`, up to the next heading of its level or above."""
    level = heading.split(" ", 1)[0]
    body = page.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    return re.split(rf"\n#{{1,{len(level)}}} ", body, maxsplit=1)[0]


def cells(row: str) -> list[str]:
    """The cells of a table row. A `|` ends a cell wherever it stands, in a code span
    too; `\\|` is a literal bar."""
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", row)[1:-1]]


def table(page: Path, heading: str, columns: list[str]) -> list[dict[str, str]]:
    """The rows of the first table under `heading`, by column; its header must be
    `columns`. `\\|` inside a cell is a literal bar."""
    lines: list[str] = []
    for line in section(page, heading).splitlines():
        if line.startswith("|"):
            lines.append(line)
        elif lines:
            break
    rows = [cells(line) for line in lines]
    assert rows and rows[0] == columns, f"{page.name} {heading}: header {rows[:1]}"
    return [dict(zip(columns, row, strict=True)) for row in rows[2:]]


def code_spans(cell: str) -> list[str]:
    """The text of each code span in `cell`."""
    return re.findall(r"`([^`]+)`", cell)


def ops_in(cell: str) -> list[str]:
    """The operations a cell names in code spans, in order."""
    return [span for span in code_spans(cell) if _OP.fullmatch(span)]


@functools.cache
def ts_methods() -> dict[str, str]:
    """The method of each operation in the generated TypeScript op table."""
    return dict(re.findall(r'name: "([^"]+)", group: "\w+", method: "(\w+)"', TS_OPS.read_text()))


def cli_help(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    """What `loom <argv> --help` prints, for a command that exists. `loom call --help`
    returns from `main`; every other command's help exits the process."""
    from loom import cli

    capsys.readouterr()
    try:
        code: object = cli.main([*argv, "--help"])
    except SystemExit as exit_:
        code = exit_.code
    assert code == 0, f"loom {' '.join(argv)} is not a command"
    return capsys.readouterr().out


def cli_commands(line: str) -> list[tuple[list[str], list[str]]]:
    """Each command a documented `loom ...` line stands for, as the words that name it
    and the flags it passes. The path is the leading words that name commands, up to a
    word that starts with `-`, `<` or `[` or holds `:`, `/` or `=`; an `a|b` word is two
    commands. `loom call <op>` names the op as its second word."""
    words = line.split()[1:]
    flags = [word.strip("[]") for word in words if word.strip("[").startswith("--")]
    if words[:1] == ["call"]:
        return [(words[:2], flags)]
    path: list[list[str]] = []
    for word in words:
        if word.startswith(("-", "<", "[")) or any(c in word for c in ":/="):
            break
        if not _PATH_WORD.fullmatch(word):
            break
        path.append(word.split("|"))
    return [(list(names), flags) for names in itertools.product(*path)]
