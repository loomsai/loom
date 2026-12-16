"""Two changes that each add an operation (or an error code) regenerate an SDK file
against their own base. Git merges the two files with no conflict, and the merge is
the file the generator writes for both additions."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import create_model

from scripts.codegen import sdk_rb_gen, sdk_ts_gen
from server.operations import registry
from server.operations.base import Operation
from server.settings.catalog import OP_BUDGETS_P99_MS


def _new_op(name: str, monkeypatch: pytest.MonkeyPatch, like: str = "memory.get") -> Operation:
    """An op the registry does not serve, with input and output models of its own and
    every other trait of the served op `like`."""
    monkeypatch.setitem(OP_BUDGETS_P99_MS, name, 500)
    stem = "".join(part.title() for part in name.replace(".", "_").split("_"))
    return replace(
        registry.OPERATIONS_BY_NAME[like],
        name=name,
        input_model=create_model(f"{stem}Input", org=(str, ...)),
        output_model=create_model(f"{stem}Output", ok=(bool, ...)),
    )


def _merge(tmp_path: Path, base: str, ours: str, theirs: str) -> str:
    """`ours` and `theirs` merged as git merges two branches cut from `base`."""
    for name, text in (("base", base), ("ours", ours), ("theirs", theirs)):
        (tmp_path / name).write_text(text, encoding="utf-8")
    merged = subprocess.run(
        ["git", "merge-file", "-p", "ours", "base", "theirs"],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    # A conflict leaves stderr empty; its hunks are in the merged text.
    conflicts = re.findall(r"^<{7} ours$.*?^>{7} theirs$", merged.stdout, re.M | re.S)
    assert merged.returncode == 0, merged.stderr or "\n".join(conflicts)
    return merged.stdout


@pytest.mark.parametrize(
    "build", [sdk_rb_gen.build_ops, sdk_ts_gen.build], ids=["ruby", "typescript"]
)
def test_two_changes_that_each_add_an_op_merge_into_the_generated_table(
    build: Callable[[], str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the table writes a line that every new op rewrites, such as a count:
    # both changes rewrite it the same way, so git merges them cleanly into a stale line.
    first = _new_op("memory.merge_probe", monkeypatch)
    second = _new_op("task.merge_probe", monkeypatch)
    served = list(registry.ALL_OPERATIONS)

    def table(*added: Operation) -> str:
        monkeypatch.setattr(registry, "ALL_OPERATIONS", [*served, *added])
        return build()

    assert _merge(tmp_path, table(), table(first), table(second)) == table(first, second)


def test_two_changes_that_each_add_a_session_content_op_merge_into_the_ruby_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the Ruby table of session-content ops writes its names on one line:
    # both changes rewrite that line, and git reports a conflict.
    first = _new_op("memory.merge_probe", monkeypatch, like="memory.set")
    second = _new_op("task.merge_probe", monkeypatch, like="memory.set")
    assert first.session_content and second.session_content
    served = list(registry.ALL_OPERATIONS)

    def table(*added: Operation) -> str:
        monkeypatch.setattr(registry, "ALL_OPERATIONS", [*served, *added])
        return sdk_rb_gen.build_ops()

    merged = _merge(tmp_path, table(), table(first), table(second))
    assert merged == table(first, second)
    rows = merged.split("SESSION_CONTENT_OPS = [\n", 1)[1].split("      ].freeze", 1)[0]
    names = [line.strip().rstrip(",").strip('"') for line in rows.splitlines()]
    marked = [op.name for op in served if op.session_content]
    assert names == sorted([*marked, first.name, second.name])


def test_two_changes_that_each_add_an_error_code_merge_into_the_generated_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when errors.rb writes a line that every new code rewrites, such as a count.
    # Made-up codes: reading the server's own takes seconds and changes nothing here.
    served = [(code, code.title(), 0, "") for code in ("ALPHA", "BRAVO", "CHARLIE", "DELTA")]
    first = ("ALPHA_PROBE", "AlphaProbe", 0, "")
    second = ("CHARLIE_PROBE", "CharlieProbe", 0, "")

    def classes(*added: tuple[str, str, int, str]) -> str:
        monkeypatch.setattr(sdk_rb_gen, "error_codes", lambda: sorted([*served, *added]))
        return sdk_rb_gen.build_errors()

    merged = _merge(tmp_path, classes(), classes(first), classes(second))
    assert merged == classes(first, second)
