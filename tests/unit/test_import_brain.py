"""import-brain markdown parsers: MEMORY.md -> HOT profile sections,
memory/contexts/*.md -> WARM knowledge docs."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest

from server.cli.import_brain import (
    _brain_context_docs,
    _brain_sections,
    _brain_slug,
    _cmd_import_brain,
)
from tests.unit.cli_notes import NOTED, recall_answers, run_notes_of


def test_sections_split_by_h2_with_overview() -> None:
    md = "top preamble\n\n## Task Context\nfacts here\n\n## Active Context\nstubs\n"
    secs = dict(_brain_sections(md))
    assert secs["overview"].startswith("top preamble")
    assert "facts here" in secs["task-context"]
    assert "stubs" in secs["active-context"]


def test_h3_does_not_split() -> None:
    md = "## A\nbody\n### sub\nmore\n"
    secs = _brain_sections(md)
    assert len(secs) == 1 and "more" in secs[0][1]


def test_empty_sections_dropped_and_slug() -> None:
    assert _brain_sections("## Empty\n\n## Real\nx") == [("real", "## Real\nx")]
    assert _brain_slug("Worker Fleet v6!!") == "worker-fleet-v6"


def test_context_docs_reads_md_only() -> None:
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "memory", "contexts"))
        cdir = os.path.join(d, "memory", "contexts")
        open(os.path.join(cdir, "a.md"), "w").write("alpha body")
        open(os.path.join(cdir, "b.txt"), "w").write("ignored")
        open(os.path.join(cdir, "empty.md"), "w").write("   ")
        docs = _brain_context_docs(cdir)
        assert docs == [("contexts/a.md", "a", "alpha body")]


def test_missing_contexts_dir_is_empty() -> None:
    assert _brain_context_docs("/nonexistent/xyz") == []


def test_an_import_over_http_ends_with_the_notes_of_its_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import over `--base-url` whose three answers (two sections and one
    context document) name a field the server did not apply and a part it could not read
    ends with its count line alone, when a run without a note prints a line more, when
    the notes change standard output or the exit code, or when a dry run, which sends
    nothing, prints a note."""
    (tmp_path / "MEMORY.md").write_text("## Task Context\nfacts\n\n## Active Context\nstubs\n")
    contexts = tmp_path / "memory" / "contexts"
    contexts.mkdir(parents=True)
    (contexts / "a.md").write_text("alpha body")
    args = argparse.Namespace(
        dir=str(tmp_path), org="o", namespace="n", agent="brain", dry_run=False, token="T"
    )
    args.base_url = "http://loom.test"
    keys: dict[str, Any] = {}
    answered = recall_answers(monkeypatch, keys)
    assert _cmd_import_brain(args) == 0
    plain = capsys.readouterr()
    keys.update(NOTED)
    answered.clear()
    assert _cmd_import_brain(args) == 0
    noted = capsys.readouterr()
    assert plain.err == "" and noted.out == plain.out
    assert noted.out.splitlines()[-1] == "import-brain: wrote 3 item(s), 0 failed"
    assert len(answered) == 3 and noted.err == run_notes_of(answered)

    answered.clear()
    args.dry_run = True
    assert _cmd_import_brain(args) == 0
    assert answered == [] and capsys.readouterr().err == ""
