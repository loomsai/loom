"""Each documented `claude plugin eval` command selects the cases of one skill.

The evals README and the skill-eval page give the commands to run after a skill
change. A filter that matches no case ends the run with "No eval cases found", so
the check graded nothing. This applies the selection rule the tool documents
(https://code.claude.com/docs/en/plugin-evals#eval-suite-reference) to the case
files on disk:

- a case is a directory under `evals/` that holds a `prompt.md` or a `case.yaml`;
  the directory that groups cases is not part of a case's name;
- the name is the `name` field (`prompt.md` front matter over `case.yaml`), or the
  case directory's name when neither sets one;
- `--case <glob>` keeps a case whose whole name the glob matches;
- `--tag <tags...>` keeps a case that carries any of the given tags.

A skill's cases are those that carry its tag: the cases its directory groups, and a
case of another skill that grades its text too.

Each case also names a scaffold script in its `case.yaml`, which a run executes
only with `--scaffold`
(https://code.claude.com/docs/en/plugin-evals#seed-the-workspace-or-conversation):
without the flag a session starts with no saved credential and no file, so the
documented commands carry it.
"""

from __future__ import annotations

import os
import re
import shlex
from fnmatch import fnmatchcase
from itertools import takewhile
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
EVALS = ROOT / "integrations" / "claude-code-plugin" / "evals"
PAGES = ("integrations/claude-code-plugin/evals/README.md", "docs/benchmarks/skill-eval.md")
# The script every case's scaffold script sources.
SESSION_SCRIPT = EVALS / "session.sh"
_SOURCED = re.compile(r'^source "\$\(dirname "\$\{BASH_SOURCE\[0\]\}"\)/(\S+)"$', re.MULTILINE)
_FENCED = re.compile(r"^```[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


class Case(NamedTuple):
    skill: str  # the directory that groups the case
    name: str
    tags: frozenset[str]


def _fields(case_dir: Path) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    case_yaml = case_dir / "case.yaml"
    if case_yaml.is_file():
        fields.update(yaml.safe_load(case_yaml.read_text(encoding="utf-8")) or {})
    prompt = case_dir / "prompt.md"
    if prompt.is_file():
        front_matter = _FRONT_MATTER.match(prompt.read_text(encoding="utf-8"))
        if front_matter:
            fields.update(yaml.safe_load(front_matter.group(1)) or {})
    return fields


def _case_dirs() -> list[Path]:
    return sorted({p.parent for kind in ("prompt.md", "case.yaml") for p in EVALS.rglob(kind)})


def _cases() -> list[Case]:
    cases = []
    for case_dir in _case_dirs():
        fields = _fields(case_dir)
        cases.append(
            Case(
                skill=case_dir.parent.name,
                name=fields.get("name") or case_dir.name,
                tags=frozenset(fields.get("tags") or ()),
            )
        )
    return cases


def _commands(page: str) -> list[list[str]]:
    """Every `claude plugin eval` command in the page's code blocks, as arguments."""
    text = (ROOT / page).read_text(encoding="utf-8")
    return [
        shlex.split(line)
        for block in _FENCED.findall(text)
        for line in block.replace("\\\n", " ").splitlines()
        if line.startswith("claude plugin eval ")
    ]


def _selected(argv: list[str], cases: list[Case]) -> list[Case]:
    globs = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "--case"]
    tags: set[str] = set()
    for i, arg in enumerate(argv):
        if arg == "--tag":  # takes a list: every value up to the next option
            tags.update(takewhile(lambda value: not value.startswith("-"), argv[i + 1 :]))
    return [
        case
        for case in cases
        if (not globs or any(fnmatchcase(case.name, glob) for glob in globs))
        and (not tags or case.tags & tags)
    ]


@pytest.mark.parametrize("page", PAGES)
def test_documented_eval_command_selects_exactly_one_skills_cases(page: str) -> None:
    """A command that selects nothing, cases of two skills, or only some of a
    skill's cases fails: the check a skill change asks for would skip a case."""
    cases = _cases()
    commands = _commands(page)
    assert commands, f"{page} has no `claude plugin eval` command in a code block"
    problems = []
    for argv in commands:
        shown = " ".join(argv[3:])
        selected = _selected(argv, cases)
        shared = sorted(frozenset.intersection(*(c.tags for c in selected))) if selected else []
        if not selected:
            problems.append(f"`{shown}` selects no case")
        elif not shared:
            problems.append(f"`{shown}` selects cases of {sorted({c.skill for c in selected})}")
        else:
            missed = sorted(c.name for c in cases if shared[0] in c.tags and c not in selected)
            if missed:
                problems.append(f"`{shown}` leaves out {missed} of {shared[0]}")
    assert not problems, f"{page}: " + "; ".join(problems)


def test_every_case_carries_its_directorys_tag() -> None:
    """A case without its own skill's tag is left out of that skill's command."""
    untagged = sorted(f"{c.skill}/{c.name}" for c in _cases() if c.skill not in c.tags)
    assert not untagged, f"cases without their directory's tag: {untagged}"


@pytest.mark.parametrize("page", PAGES)
def test_documented_eval_command_runs_the_scaffold_scripts(page: str) -> None:
    """A command without `--scaffold` fails: the run skips every case's script, so
    the session reads the hooks' no-credential notice and the alert case's file is
    not in the workspace."""
    bare = [" ".join(argv[3:]) for argv in _commands(page) if "--scaffold" not in argv]
    assert not bare, f"{page}: commands without --scaffold: {bare}"


@pytest.mark.parametrize("case_dir", _case_dirs(), ids=lambda path: path.name)
def test_every_case_names_an_executable_scaffold_script_that_sources_the_shared_one(
    case_dir: Path,
) -> None:
    """A case with no `case.yaml`, a script that is missing or not executable, or
    one that does not source the shared script fails: its session would start
    without the saved credential, or where a server answers."""
    case_yaml = case_dir / "case.yaml"
    assert case_yaml.is_file(), f"{case_dir.name} has no case.yaml"
    declared = yaml.safe_load(case_yaml.read_text(encoding="utf-8"))
    assert declared["schema_version"] == "1.1"
    # `prompt.md` front matter overrides this name, so the two agree.
    assert declared["name"] == _fields(case_dir)["name"]
    script = case_dir / declared["context"]["scaffold_script"]
    assert script.parent == case_dir and script.is_file(), f"{script} is not in the case directory"
    assert os.access(script, os.X_OK), f"{script} is not executable"
    sourced = _SOURCED.findall(script.read_text(encoding="utf-8"))
    assert SESSION_SCRIPT.is_file()
    assert [(case_dir / path).resolve() for path in sourced] == [SESSION_SCRIPT], script
