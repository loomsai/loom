"""`docs/guides/without-the-dashboard.md` against the code: its table has a row for every
entry of the dashboard's navigation and names every command family that has a view,
every command, flag, operation, field and SDK method the page names exists, and its
worklist sample is what `loom worklist` prints. Every page under `docs/features/`,
`docs/guides/`, `docs/operations/` and `docs/architecture/` is read for its commands,
flags, operations and fields too, and a feature page names the commands of the view or
the operations it describes. Each check reads a page and returns its faults, so the last
case can hand it a wrong line."""

from __future__ import annotations

import argparse
import functools
import importlib
import itertools
import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import loom
import pytest
from loom import cli, cli_fields, cli_memory, cli_worklist

from server.memory.domain.worklist import KINDS
from server.operations.dashboard import NOT_IN_DASHBOARD
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit._docs_tables import code_spans, ops_in, section, table
from tests.unit.cli_commands import parsed
from tests.unit.markdown_links import FENCE

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/guides/without-the-dashboard.md"
SIDEBAR = ROOT / "frontend/src/layout/Sidebar.tsx"
TREE = json.loads((ROOT / "tests/unit/snapshots/cli_tree.json").read_text(encoding="utf-8"))
HEADING = "## Dashboard view → command and SDK call"
VIEW, COMMAND, SDK = COLUMNS = [
    "Dashboard",
    "Command, or operation for `loom call`",
    "SDK (`agent = loom.Agent(org, namespace, name)`)",
]
# The feature pages that describe a view's dashboard path or an operation a command
# reads, each with the commands it names.
VIEW_COMMANDS = {
    "docs/features/regression-suites.md": ("loom suites",),
    "docs/features/runs.md": (
        "loom runs list",
        "loom runs grade",
        "loom runs retract-credit",
        "loom history revisions",
        "loom history compare",
    ),
    "docs/features/tasks-and-decisions.md": ("loom tasks",),
    "docs/features/memory/conflicts-and-refusal.md": (
        "loom definitions",
        "loom guardrails never-save",
        "loom memory consolidate",
        "loom memory consolidations",
    ),
    "docs/features/memory/procedures-and-learnings.md": ("loom learnings",),
    "docs/features/namespaces-and-sharing.md": (
        "loom copy-rule save",
        "loom copy-rule runs",
        "loom namespace take-up",
        "loom namespace tune",
    ),
    "docs/features/memory/writing.md": ("loom proposals reopen",),
    "docs/features/knowledge.md": (
        "loom docs search",
        "loom knowledge source inspect",
        "loom knowledge source push",
        "loom knowledge source check",
        "loom reports list",
    ),
    "docs/features/memory/extraction.md": (
        "loom memory extractions",
        "loom guardrails rules",
        "loom guardrails rules clear",
    ),
    "docs/features/memory/history-and-provenance.md": (
        "loom stewardship",
        "loom reports file",
        "loom history restore",
    ),
    "docs/features/memory/retention-and-erasure.md": ("loom memory health",),
}
# The pages whose console lines are parsed: the guide and the pages that describe a
# view's dashboard path.
PAGES = [
    GUIDE,
    ROOT / "docs/features/regression-suites.md",
    ROOT / "docs/features/runs.md",
    ROOT / "docs/features/tasks-and-decisions.md",
    ROOT / "docs/features/memory/conflicts-and-refusal.md",
    ROOT / "docs/features/memory/procedures-and-learnings.md",
]
# Every page read for its commands, flags, operations and fields.
DOCS_PAGES = [
    page
    for folder in ("features", "guides", "operations", "architecture")
    for page in sorted((ROOT / "docs" / folder).rglob("*.md"))
]
# The design pages that describe a command or a flag the build lacks, each with the
# faults it raises. An entry no page raises is built: remove it.
NOT_BUILT = {
    "docs/architecture/assistant.md": {
        "loom ch-setup --rotate-analysis-key: no flag --rotate-analysis-key",
    },
    "docs/architecture/authority-migration.md": {
        "loom authority migrate --apply: no flag --apply",
        "loom authority migrate --abort: no flag --abort",
    },
    "docs/architecture/failure-and-recovery.md": {
        "loom authority migrate --apply: no flag --apply",
    },
    "docs/architecture/document-sources.md": {
        "loom knowledge source add|update|list --namespace <ns> --link <url>...: no flag --link",
        "loom connection list|disconnect: no command 'connection'",
        "loom knowledge mirror erase --all: no command 'mirror'",
    },
}
WORKLIST = "## What waits for a decision"
# The command whose answer the worklist sample prints, with its namespace.
WORKLIST_NAMESPACE = "support"
WORKLIST_COMMAND = f"$ loom worklist --namespace {WORKLIST_NAMESPACE}"

# A navigation entry: its `id`, then its `label`.
_LABEL = re.compile(r'\{\s*id:\s*"[^"]+",\s*label:\s*"([^"]+)"')
# A printed command: a line of a code block, with or without its prompt, or a code span
# that starts with `loom `.
_PRINTED = re.compile(r"(?:^[ \t]*(?:\$ )?|`)loom ([^`\n]*)", re.MULTILINE)
# The shell words that end a command.
_END = {"|", ">", ">>", "<", ";", "&&", "\\"}
_NAME = re.compile(r"[a-z][a-z0-9-]*")
# A word that stands for several subcommands, such as `accept|reject`.
_NAMES = re.compile(rf"{_NAME.pattern}(?:\|{_NAME.pattern})+")
_FLAG = re.compile(r"--?[A-Za-z][\w-]*")
_FIELD = re.compile(r"([A-Za-z_][\w.]*):?=")
_SDK_NAME = re.compile(r"agent((?:\.\w+)+)(\.\*)?")
_SDK_MODULE = re.compile(r"(loom\.\w+)\.(\w+)")
_SDK_METHOD = re.compile(r"\.(\w+)\(")
# The first line `loom worklist` prints for a kind: its name, its total and, for the
# kinds that count them, its changed upstream keys or its open conflicts.
_KIND_HEAD = re.compile(
    r"(\w+): (at least )?(\d+) waiting"
    r"(?: (?:on (?:at least )?(\d+) changed upstreams?|in (\d+) conflicts?))?, settled by .*"
)

# The command families with no dashboard view, each with the reason.
_NO_VIEW = {
    "instructions": "renders a checkout's instruction file; it calls no operation",
    "git-hook": "installs a hook in a checkout; it calls no operation",
    "rename-plan": "its operation has no dashboard control",
    "pr": "its operation has no dashboard control",
    "parity": "replays recorded reads against a server and checks thresholds; no page shows a replay",
}
# The operation of each family whose reason is that it has no dashboard control.
_NO_VIEW_OPS = {"rename-plan": "code.rename_plan", "pr": "decision.pr_block"}


def _text(page: Path) -> str:
    """The page, each command that continues on the next line joined into one line."""
    return re.sub(r"\\\n[ \t]*", "", page.read_text(encoding="utf-8"))


def _rows(page: Path) -> list[dict[str, str]]:
    """The rows of the page's table of views; none for a page without it."""
    held = f"\n{HEADING}\n" in page.read_text(encoding="utf-8")
    return table(page, HEADING, COLUMNS) if held else []


def _words(command: str) -> list[str]:
    """The words of a command after `loom`, up to a comment, a pipe or a redirect."""
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        words = command.split()
    end = next((n for n, word in enumerate(words) if word in _END), len(words))
    return words[:end]


def _printed(page: Path) -> list[list[str]]:
    """The words of every command the page prints."""
    return [_words(found) for found in _PRINTED.findall(_text(page))]


def _calls(page: Path) -> list[tuple[str, list[str]]]:
    """Each `loom call` line of the page as its target and the words after it."""
    return [
        (words[1], words[2:]) for words in _printed(page) if words[0:1] == ["call"] and words[1:]
    ]


def _calls_in_spans(page: Path) -> list[tuple[str, list[str]]]:
    """Each span of the table's second column that is an operation followed by its
    fields, such as `memory.get_by_id include_reviews:=true`, as `_calls` gives a line."""
    spans = [_words(span) for row in _rows(page) for span in code_spans(row[COMMAND])]
    return [(words[0], words[1:]) for words in spans if words[1:] and ops_in(f"`{words[0]}`")]


@functools.cache
def _sdk_parser() -> argparse.ArgumentParser:
    """The SDK's parser, built once: the checks only read it."""
    return cli.build_parser("loom")


def _subcommands(node: Any) -> dict[str, Any]:
    """The subcommands of a parser: the SDK's own, or a node of the command tree, where
    `aliases_of` names the command each alias stands for."""
    if isinstance(node, argparse.ArgumentParser):
        return {
            name: child
            for action in node._actions
            if isinstance(action, argparse._SubParsersAction)
            for name, child in action.choices.items()
        }
    found: dict[str, Any] = {}
    for argument in node["arguments"]:
        named = argument.get("subcommands") or {}
        by_prog = {child["prog"]: child for child in named.values()}
        found |= named
        found |= {
            alias: by_prog[prog] for alias, prog in (argument.get("aliases_of") or {}).items()
        }
    return found


def _options(node: Any) -> set[str]:
    """The option strings of a parser of either kind."""
    if isinstance(node, argparse.ArgumentParser):
        return {option for action in node._actions for option in action.option_strings}
    return {option for argument in node["arguments"] for option in argument["option_strings"]}


def _walk(words: list[str]) -> tuple[list[Any], list[str], str | None]:
    """The parsers `words` end at, the words after them, and the name that is no
    subcommand, if one is. An SDK command is read in the SDK's parser, any other in the
    command tree. An `a|b` word ends the walk at the parser of each of its parts.
    `loom memory get|set|search` is walked as the `loom call` it runs."""
    words = cli_memory.as_call(words) or words
    nodes: list[Any] = [_sdk_parser() if words[:1] and words[0] in cli.COMMANDS else TREE]
    rest = list(words)
    while rest and len(nodes) == 1 and (children := _subcommands(nodes[0])):
        parts = rest[0].split("|") if _NAMES.fullmatch(rest[0]) else [rest[0]]
        if all(part in children for part in parts):
            nodes, rest = [children[part] for part in parts], rest[1:]
        elif all(_NAME.fullmatch(part) for part in parts):
            return nodes, rest, next(part for part in parts if part not in children)
        else:
            break
    return nodes, rest, None


def _unknown_flags(nodes: list[Any], words: list[str]) -> list[str]:
    """The words that have the form of a flag, up to any `=`, and are no option of one
    of the parsers. Every command takes `--help`."""
    flags = [word.split("=")[0] for word in words]
    known = set.intersection(*map(_options, nodes)) | {"--help", "-h"}
    return [flag for flag in flags if _FLAG.fullmatch(flag) and flag not in known]


def _labels() -> list[str]:
    """The label of every entry of the dashboard's navigation."""
    return _LABEL.findall(SIDEBAR.read_text(encoding="utf-8"))


def navigation_faults(page: Path) -> list[str]:
    """The navigation labels with no row: a first cell is the label, or starts with it
    followed by `:` or ` (`."""
    cells = [row[VIEW] for row in _rows(page)]
    return [
        label
        for label in _labels()
        if not any(cell == label or cell.startswith((f"{label}:", f"{label} (")) for cell in cells)
    ]


def _families_named(page: Path) -> set[str]:
    """The second word of every `loom ` span of the table's second column."""
    spans = [span.split() for row in _rows(page) for span in code_spans(row[COMMAND])]
    return {words[1] for words in spans if words[0] == "loom" and words[1:]}


def family_faults(page: Path) -> list[str]:
    """The command families with a view that no row names."""
    named = _families_named(page)
    return [name for name, _ in cli.FAMILIES if name not in named and name not in _NO_VIEW]


def command_faults(page: Path) -> list[str]:
    """The printed commands that name no command."""
    return [
        f"loom {' '.join(words)}: no command {unknown!r}"
        for words in _printed(page)
        if (unknown := _walk(words)[2])
    ]


def flag_faults(page: Path) -> list[str]:
    """The flags a printed command does not take, and in a table cell the flags of a
    `--` span that the last command printed before it does not take; a `--` span with no
    command before it is one fault."""
    faults: list[str] = []
    for words in _printed(page):
        nodes, rest, unknown = _walk(words)
        if not unknown:
            faults += [f"loom {' '.join(words)}: no flag {f}" for f in _unknown_flags(nodes, rest)]
    for row in _rows(page):
        for cell in row.values():
            last: list[Any] | None = None
            for span in code_spans(cell):
                if span.startswith("loom "):
                    last = _walk(_words(span.removeprefix("loom ")))[0]
                elif span.startswith("--"):
                    lacking = [span] if last is None else _unknown_flags(last, _words(span))
                    faults += [
                        f"{row[VIEW]}: {flag} is no flag of the command before it"
                        for flag in lacking
                    ]
    return faults


def operation_faults(page: Path) -> list[str]:
    """The `loom call` targets and, in the second column, the operation spans and the
    operations of the spans that give one its fields, that are not registered
    operations."""
    named = [target for target, _ in _calls(page) if not target.startswith(("/", "-", "<"))]
    named += [op for row in _rows(page) for op in ops_in(row[COMMAND])]
    named += [op for op, _ in _calls_in_spans(page)]
    return [f"{op}: not an operation" for op in named if op not in OPERATIONS_BY_NAME]


def field_faults(page: Path) -> list[str]:
    """The `name=` and `name:=` words of a `loom call <op>` line, or of a span of the
    second column that opens with an operation, that are no field of the operation."""
    faults: list[str] = []
    for target, rest in _calls(page) + _calls_in_spans(page):
        if target not in OPERATIONS_BY_NAME:
            continue
        fields = {form.field for form in cli_fields.forms(target)} | set(cli_fields.ANY_OP_KEYS)
        names = [found.group(1) for word in rest if (found := _FIELD.match(word))]
        faults += [
            f"{target}: no field {name!r}"
            for name in names
            if name not in fields and name.split(".")[0] not in fields
        ]
    return faults


def _reached(start: Any, names: list[str]) -> Any:
    """The object `names` lead to from `start`; `AttributeError` when one is missing."""
    return functools.reduce(getattr, names, start)


def sdk_faults(page: Path) -> list[str]:
    """The Python names of the third column that do not exist: `agent.<client>.<method>`
    and `agent.client.<group>.<method>` on an agent built without a server,
    `loom.<module>.<function>`, and a `.method(` span on the object the last full name
    of its cell reached. `agent.<client>.*` needs the client only."""
    agent = loom.Agent("o", "n", "a", base_url="http://loom.test", api_key="k", auto_run=False)
    faults: list[str] = []
    for row in _rows(page):
        holder: Any = None
        for span in code_spans(row[SDK]):
            try:
                if found := _SDK_NAME.match(span):
                    names = found.group(1).split(".")[1:]
                    _reached(agent, names)
                    holder = _reached(agent, names if found.group(2) else names[:-1])
                elif found := _SDK_MODULE.match(span):
                    holder = importlib.import_module(found.group(1))
                    getattr(holder, found.group(2))
                elif found := _SDK_METHOD.match(span):
                    getattr(holder, found.group(1))
            except (AttributeError, ImportError):
                faults.append(f"{row[VIEW]}: {span} does not exist")
    return faults


def console_faults(page: Path) -> list[str]:
    """The lines of a code block that run an SDK command other than `loom call` and
    that its parser refuses."""
    faults: list[str] = []
    for block in FENCE.finditer(_text(page)):
        for line in block.group(0).splitlines():
            if not line.startswith(("loom ", "$ loom ")):
                continue
            words = _words(line.split("loom ", 1)[1])
            if not words or words[0] not in cli.COMMANDS or words[0] == "call":
                continue
            try:
                parsed(shlex.join(["loom", *words]))
            except SystemExit as stop:
                # `--help` exits 0 after it prints: the parser took the line.
                if stop.code:
                    faults.append(f"{line}: refused by the parser")
    return faults


def _worklist_sample(page: Path) -> str:
    """What the page's sample of `loom worklist` printed: the lines from its command to
    the next one, or to the end of its block."""
    printed = section(page, WORKLIST).split(f"\n{WORKLIST_COMMAND}\n", 1)[1]
    return re.split(r"\n(?:\$ |```)", printed, maxsplit=1)[0]


def worklist_faults(page: Path) -> list[str]:
    """How the page's worklist sample differs from what `loom worklist` prints for an
    answer that holds every kind as it is declared, with the sample's own counts: 0 for
    a kind it prints no header for, which its nothing-waiting line counts."""
    sample = _worklist_sample(page)
    lines = sample.splitlines()
    heads = {found.group(1): found for line in lines if (found := _KIND_HEAD.fullmatch(line))}
    if unknown := sorted(set(heads) - {kind.kind for kind in KINDS}):
        return [f"the sample names kinds the server does not declare: {unknown}"]
    answered = [
        {
            "kind": kind.kind,
            "total": int(found.group(3)) if found else 0,
            "capped": bool(found and found.group(2)),
            "groups_total": int(found.group(4)) if found and found.group(4) else None,
            "open_conflicts": int(found.group(5)) if found and found.group(5) else None,
            "reason": kind.reason,
            "settle_op": kind.settle_op,
            "settle_role": kind.settle_role,
        }
        for kind in KINDS
        for found in [heads.get(kind.kind)]
    ]
    printed = cli_worklist.render({"kinds": answered}, None, ["loom"], WORKLIST_NAMESPACE, [])
    return [
        f"line {n}: the sample has {mine!r} where the command prints {theirs!r}"
        for n, (mine, theirs) in enumerate(
            itertools.zip_longest(sample.splitlines(), printed.splitlines()), 1
        )
        if mine != theirs
    ]


def view_command_faults(page: Path, commands: tuple[str, ...]) -> list[str]:
    """The commands of `commands` that no printed command of the page starts with."""
    printed = [" ".join(["loom", *words]) for words in _printed(page)]
    return [
        command
        for command in commands
        if not any(line == command or line.startswith(f"{command} ") for line in printed)
    ]


def test_every_navigation_entry_has_a_row() -> None:
    labels = _labels()
    # A change to how the navigation is declared must not leave this case reading nothing.
    assert len(labels) >= 20
    assert {"Memories", "Orgs", "Instance transfers"} <= set(labels)
    assert not navigation_faults(GUIDE)


def test_every_command_family_is_named_in_the_table() -> None:
    assert not family_faults(GUIDE)
    families = {name for name, _ in cli.FAMILIES}
    stale = [name for name in _NO_VIEW if name in _families_named(GUIDE) or name not in families]
    assert not stale, stale
    assert set(_NO_VIEW_OPS) <= set(_NO_VIEW)
    assert set(_NO_VIEW_OPS.values()) <= set(NOT_IN_DASHBOARD)


def _faults_by_page(check: Callable[[Path], list[str]]) -> dict[str, set[str]]:
    """The faults `check` finds on each docs page that has one, by the page's path."""
    found = {str(page.relative_to(ROOT)): set(check(page)) for page in DOCS_PAGES}
    return {page: faults for page, faults in found.items() if faults}


def _not_built(kind: str) -> dict[str, set[str]]:
    """The faults of `kind` (`command` or `flag`) the design pages raise, by page."""
    held = {
        page: {fault for fault in faults if f": no {kind} " in fault}
        for page, faults in NOT_BUILT.items()
    }
    return {page: faults for page, faults in held.items() if faults}


_DIFFERS = (
    "a fault `NOT_BUILT` lacks is a wrong line of its page; "
    "an entry of `NOT_BUILT` its page no longer raises is built: remove it"
)


def test_every_printed_command_is_a_command() -> None:
    # A page read for nothing would pass: the pages print commands, the guide the most.
    assert len(_printed(GUIDE)) > 140
    assert sum(len(_printed(page)) for page in DOCS_PAGES) > 1500
    assert _faults_by_page(command_faults) == _not_built("command"), _DIFFERS


def test_every_printed_flag_is_a_flag_of_its_command() -> None:
    assert _faults_by_page(flag_faults) == _not_built("flag"), _DIFFERS


def test_every_operation_named_is_registered() -> None:
    assert not _faults_by_page(operation_faults)


def test_every_loom_call_field_is_a_field_of_its_operation() -> None:
    targets = [target for page in DOCS_PAGES for target, _ in _calls(page)]
    assert sum(target in OPERATIONS_BY_NAME for target in targets) > 200
    assert not _faults_by_page(field_faults)


def test_every_sdk_method_named_exists() -> None:
    assert not sdk_faults(GUIDE)


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_every_console_line_of_an_sdk_command_parses(page: Path) -> None:
    assert not console_faults(page)


def test_the_worklist_sample_reads_as_the_command_prints_it() -> None:
    assert not worklist_faults(GUIDE)


@pytest.mark.parametrize(("page", "commands"), VIEW_COMMANDS.items(), ids=VIEW_COMMANDS)
def test_each_feature_page_names_the_commands_of_its_view(
    page: str, commands: tuple[str, ...]
) -> None:
    assert not view_command_faults(ROOT / page, commands)


def test_a_console_line_that_asks_for_help_is_no_fault(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text("```console\n$ loom reports list --help\n```\n", encoding="utf-8")
    assert not console_faults(page)


def _table(rows: list[tuple[str, str, str]]) -> str:
    """A page that holds the table of views with `rows`."""
    lines = [COLUMNS, ["---"] * 3, *rows]
    return f"\n{HEADING}\n\n" + "".join(f"| {' | '.join(cells)} |\n" for cells in lines)


def test_a_table_span_names_each_flag_its_command_lacks(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    cell = "`loom history versions <key>`, `--dif --dff`"
    page.write_text(_table([("Memories", cell, "")]), encoding="utf-8")
    assert len(flag_faults(page)) == 2


def _all_labels_but_one() -> str:
    return _table([(label, "", "") for label in _labels()[1:]])


def _all_families_but_one() -> str:
    families = [name for name, _ in cli.FAMILIES if name not in _NO_VIEW]
    return _table([("Memories", f"`loom {name}`", "") for name in families[1:]])


def _worklist_sample_of(
    kinds: tuple[Any, ...], reasons: dict[str, str] | None = None, idle: str = ""
) -> str:
    """A page whose worklist sample is what the command prints for `kinds`, each with
    one row waiting, but the kind `idle` names with none, and its own reason, or the one
    `reasons` gives its name."""
    answered = [
        {
            "kind": kind.kind,
            "total": 0 if kind.kind == idle else 1,
            "reason": (reasons or {}).get(kind.kind, kind.reason),
            "settle_op": kind.settle_op,
            "settle_role": kind.settle_role,
        }
        for kind in kinds
    ]
    printed = cli_worklist.render({"kinds": answered}, None, ["loom"], WORKLIST_NAMESPACE, [])
    return f"\n{WORKLIST}\n\n```console\n{WORKLIST_COMMAND}\n{printed}\n```\n"


def _idle_kinds_miscounted() -> str:
    """A sample whose last kind waits on nothing and whose nothing-waiting line counts
    two kinds."""
    sample = _worklist_sample_of(KINDS, idle=KINDS[-1].kind)
    return sample.replace(
        "nothing waiting in the other kind (-v prints it)",
        "nothing waiting in the other 2 kinds (-v prints each)",
    )


def test_a_kind_with_no_header_is_read_as_none_waiting(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(_worklist_sample_of(KINDS, idle=KINDS[-1].kind), encoding="utf-8")
    assert "\nnothing waiting in the other kind (-v prints it)\n" in page.read_text(
        encoding="utf-8"
    )
    assert not worklist_faults(page)


@pytest.mark.parametrize(
    ("check", "page"),
    [
        (command_faults, "`loom reports lst`"),
        (command_faults, "`loom copy-rule pause\\|resum <rule_id>`"),
        (flag_faults, "`loom history versions <key> --dif`"),
        (flag_faults, "`loom proposals accept\\|reject <key> --namespace <ns> --reason x`"),
        (flag_faults, _table([("Memories", "`--apply` writes it", "")])),
        (flag_faults, _table([("Memories", "`loom history versions <key>`, `--diff --dif`", "")])),
        (operation_faults, "`loom call memory.serch query=x`"),
        (field_faults, "`loom call memory.search topk=5`"),
        (field_faults, "```console\n$ loom call memory.set memory_key=x \\\n    key=y\n```\n"),
        (operation_faults, _table([("Memories", "`memory.histroy`", "")])),
        (operation_faults, _table([("Memories", "`memory.get_by_idd include_reviews:=true`", "")])),
        (field_faults, _table([("Memories", "`memory.get_by_id include_review:=true`", "")])),
        (sdk_faults, _table([("Tracker sources", "", "`agent.tracker.source_add(...)`")])),
        (console_faults, "```console\n$ loom reports list\n```\n"),
        (console_faults, '```console\n$ loom memory search "deploy" topk:=5\n```\n'),
        (flag_faults, _table([("Memories", '`loom memory search "<q>"`, `--namespac <ns>`', "")])),
        (navigation_faults, _all_labels_but_one),
        (family_faults, _all_families_but_one),
        (worklist_faults, lambda: _worklist_sample_of(KINDS[:-1])),
        (worklist_faults, lambda: _worklist_sample_of(KINDS, {KINDS[0].kind: "It waits."})),
        (worklist_faults, _idle_kinds_miscounted),
        (functools.partial(view_command_faults, commands=("loom suites",)), "`loom suite list`"),
    ],
)
def test_the_checks_refuse_a_wrong_name(
    check: Callable[[Path], list[str]], page: str | Callable[[], str], tmp_path: Path
) -> None:
    made_up = tmp_path / "page.md"
    made_up.write_text(page if isinstance(page, str) else page(), encoding="utf-8")
    assert len(check(made_up)) == 1
