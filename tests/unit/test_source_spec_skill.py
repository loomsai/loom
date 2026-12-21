"""The plugins' `loom-source-spec` skill: the example mapping its reference gives passes
the worker's offline checks, every `loom-source-sync` command it names is one the worker
parses, and its description fits the listing a host keeps of every installed skill."""

from __future__ import annotations

import argparse
import importlib
import re
import shlex
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "integrations" / "claude-code-plugin" / "skills" / "loom-source-spec"
# The worker package is not installed beside the server's unit tests: it is imported from
# its directory, and needs nothing the server's environment lacks.
_WORKER = ROOT / "source_worker"
# A command in a code span, or a line of a fenced block.
_COMMAND = re.compile(r"`(loom-source-sync[^`]*)`|^(loom-source-sync .*)$", re.MULTILINE)
# Codex lists every installed skill's description inside one character budget.
DESCRIPTION_MAX = 400


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    monkeypatch.syspath_prepend(str(_WORKER))
    return (
        importlib.import_module("loom_source_worker.spec_check"),
        importlib.import_module("loom_source_worker.sync_main"),
    )


def test_the_reference_example_passes_the_offline_checks(
    worker: tuple[ModuleType, ModuleType],
) -> None:
    """Fails when the example a draft follows is one `spec-check` refuses."""
    spec_check, _ = worker
    (example,) = re.findall(r"```json\n(.*?)```", (SKILL / "reference.md").read_text(), re.DOTALL)
    assert spec_check.check_mapping(example.encode())[1] == []


def test_every_command_the_skill_names_parses(worker: tuple[ModuleType, ModuleType]) -> None:
    """Fails when the skill names a subcommand the worker lacks, or runs one with
    arguments its parser refuses."""
    _, sync_main = worker
    parser = sync_main.parser()
    (subcommands,) = (a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    text = "".join((SKILL / name).read_text() for name in ("SKILL.md", "reference.md"))
    commands = [shlex.split(span or line)[1:] for span, line in _COMMAND.findall(text)]
    assert ["spec-check", "mapping.json"] in commands
    for words in commands:
        if words and not words[0].startswith("-"):
            assert words[0] in subcommands.choices, words
        if len(words) > 1:
            parser.parse_args(words)


def test_the_description_fits_a_hosts_skill_listing() -> None:
    front = (SKILL / "SKILL.md").read_text().split("\n---\n", 1)[0].removeprefix("---\n")
    assert len(yaml.safe_load(front)["description"]) < DESCRIPTION_MAX
