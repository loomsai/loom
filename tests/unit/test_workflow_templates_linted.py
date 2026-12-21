"""The workflow lint job reads every template `integrations/README.md` lists it for.

A template is a workflow file users copy into their own repository. The job's first call
reads `.github/workflows/` alone, so a template is linted only where the job names its path.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from tests.unit._docs_tables import cells

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "integrations" / "README.md"
LINT_JOB = ROOT / ".github" / "workflows" / "workflow-lint.yml"

# The Path cell links the integration's folder; the Install cell names the file to copy.
FOLDER = re.compile(r"\[`([^`/]+)/`\]")
COPIED = re.compile(r"copy `([^`]+)` to `\.github/workflows/`")


def linted_templates() -> list[str]:
    """The template of each row whose Tests cell lists the workflow lint, as a repository path."""
    rows = [cells(line) for line in README.read_text().splitlines() if line.startswith("|")]
    path, install, tests = (rows[0].index(name) for name in ("Path", "Install", "Tests"))
    templates = []
    for row in rows[2:]:
        if "actionlint" not in row[tests]:
            continue
        folder = FOLDER.search(row[path])
        copied = COPIED.search(row[install])
        assert folder and copied, f"a row lists the workflow lint and names no template: {row}"
        templates.append(f"integrations/{folder.group(1)}/{copied.group(1)}")
    return templates


def lint_commands() -> str:
    """The lint workflow without its comment lines: a path only a comment names is not read."""
    lines = LINT_JOB.read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_every_template_the_table_lists_as_linted_is_read_by_the_lint_job() -> None:
    """Fails for a template the table lists the workflow lint for and the job names nowhere."""
    templates = linted_templates()
    assert templates, "no row of integrations/README.md lists the workflow lint"
    commands = lint_commands()
    assert [template for template in templates if template not in commands] == []


def test_a_bar_written_inside_a_cell_keeps_the_row_under_its_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `\\|` in a cell is a bar of its text, so the Tests cell after it is still read."""
    page = tmp_path / "README.md"
    page.write_text(
        "| Path | Lifecycle events | Install | Tests |\n"
        "| --- | --- | --- | --- |\n"
        "| [`made-up/`](made-up/README.md) | push \\| pull request "
        "| copy `made-up.yml` to `.github/workflows/` | `actionlint` |\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "README", page)
    assert linted_templates() == ["integrations/made-up/made-up.yml"]
