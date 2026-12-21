"""`docs/reference/cli.md` against the command tree: the generated table lists the Python
SDK's subcommands with their flags, and the hand-written part names commands that exist,
gives the `loom call` grammar once and states the rule of a printed command with its
exceptions. The help texts the table and the page repeat are held here too."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import loom.__main__
from loom import cli as sdk_cli
from loom import cli_docs, cli_docs_files

from scripts.codegen import docs_reference as gen
from server.cli import login
from server.cli._client import SERVER_PLACEHOLDER
from server.cli.login import SDK_COMMANDS
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit._docs_tables import table
from tests.unit.markdown_links import FENCE, HEADING, anchors
from tests.unit.test_knowledge_factory_surfaces import commands, section
from tests.unit.test_sdk_cli_declaration import _LOCAL, _NO_SESSION

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/reference/cli.md"
TREE = json.loads((ROOT / "tests/unit/snapshots/cli_tree.json").read_text(encoding="utf-8"))
FIELDS_LINK = re.compile(r"\[fields\]\(#([a-z-]+)\) of `([^`]+)`")
COLUMNS = ["Command", "Summary", "Arguments and flags"]
SERVER_HOST = "`loom knowledge` runs on the server host"


def _rows() -> dict[str, dict[str, str]]:
    """Each row of the generated table by its command."""
    return {row["Command"].strip("`"): row for row in table(PAGE, "## Commands", COLUMNS)}


def _hand_written() -> str:
    """The page without its generated table and its fenced blocks."""
    return FENCE.sub("", gen.REGION.sub("", PAGE.read_text(encoding="utf-8")))


def _collapsed(text: str | None) -> str:
    return " ".join((text or "").split())


def _parsers(parser: argparse.ArgumentParser) -> list[argparse.ArgumentParser]:
    """`parser` and every parser under it."""
    found = [parser]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in dict.fromkeys(action.choices.values()):
                found += _parsers(child)
    return found


def test_the_table_lists_sdk_subcommands_with_their_flags() -> None:
    rows = _rows()
    flags = {command: row["Arguments and flags"] for command, row in rows.items()}
    assert "`--diff`" in flags["loom history versions"]
    assert "`<rule_id>`" in flags["loom copy-rule run"]
    assert "`--apply`" in flags["loom copy-rule run"]
    assert "loom memory user-corrections list" in rows
    assert "`<EVENT_ID|MEMORY_KEY>`" in flags["loom memory user-corrections dismiss"]
    assert "`<target>`" in flags["loom call"]
    assert "--help" not in flags["loom call"]
    assert "`loom reports`" in rows["loom report"]["Summary"]
    for command in ("loom down", "loom claim-release"):
        assert "`--yes`" in flags[command]
        assert "`-y`" not in flags[command]


def test_every_row_has_three_cells() -> None:
    """`table` raises for a row that does not split into the three columns."""
    assert _rows()


def test_the_sdk_commands_are_the_first_rows() -> None:
    """The page says the SDK's commands are the first rows, from `loom login`, as
    `loom --help` lists them first."""
    top_level = next(
        list(argument["subcommands"])
        for argument in TREE["arguments"]
        if argument.get("subcommands")
    )
    assert top_level[: len(SDK_COMMANDS)] == list(SDK_COMMANDS)
    assert top_level[0] == "login"


def test_every_fields_link_names_a_registered_op_and_a_heading() -> None:
    links = FIELDS_LINK.findall(section(PAGE, "## Commands"))
    assert links
    assert {anchor for anchor, _ in links} == {"operation-fields"}
    assert "operation-fields" in anchors(PAGE)
    unknown = sorted({op for _, op in links} - set(OPERATIONS_BY_NAME))
    assert not unknown, unknown


def test_the_page_names_only_commands_that_exist() -> None:
    typed = commands(TREE) - {"loom"}
    spans = [_collapsed(span) for span in re.findall(r"`([^`]+)`", _hand_written())]
    named = [s for s in spans if s.startswith("loom ") and not s.split()[1].startswith("<")]
    assert named
    # A command of the tree, alone, with its arguments after it, or as the subject of an
    # error line (`loom call: <message>`).
    unknown = [
        s for s in named if not any(s == c or s.startswith((c + " ", c + ":")) for c in typed)
    ]
    assert not unknown, unknown
    page = PAGE.read_text(encoding="utf-8")
    for gone in ("entity-edges-invalidate-junk", "repair-value-bytes", "runs on the server host"):
        assert gone not in page, gone


def test_the_call_grammar_is_written_once() -> None:
    page = PAGE.read_text(encoding="utf-8")
    assert HEADING.findall(FENCE.sub("", page)).count("Operation fields") == 1
    calling = section(PAGE, "## Calling an operation")
    for words in ("name:=json", "name=@", "--data", "loom call <op> --help", "loom call --list"):
        assert words in calling, words
    assert "key:=json" not in page.replace(calling, "")


def test_the_printed_command_rule_names_its_exceptions() -> None:
    paragraphs = [
        _collapsed(p)
        for p in section(PAGE, "## Conventions").split("\n\n")
        if p.startswith("**A printed command")
    ]
    assert len(paragraphs) == 1
    (rule,) = paragraphs
    for words in (
        "`--org`",
        "`--server`",
        "`--profile`",
        "user:password@",
        SERVER_PLACEHOLDER,
        "`loom login`",
        "`loom call --list`",
    ):
        assert words in rule, words
    # A command that runs on this machine takes no session option: the rule names each.
    family = {module.__name__.rpartition(".")[2]: name for name, module in sdk_cli.FAMILIES}
    local = {family[row.partition(".")[0]] for row, why in _NO_SESSION.items() if why == _LOCAL}
    assert local
    for name in sorted(local):
        assert f"`loom {name}" in rule, name


def test_no_help_says_loom_knowledge_runs_on_the_server_host() -> None:
    texts = {
        "SDK_COMMANDS['docs']": SDK_COMMANDS["docs"],
        "loom.cli_docs": cli_docs.__doc__,
        "loom.cli_docs_files": cli_docs_files.__doc__,
        "loom --help": sdk_cli.build_parser("loom").format_help(),
    }
    for where, text in texts.items():
        assert SERVER_HOST not in _collapsed(text), where
        assert "in the server package" in _collapsed(text), where


def test_both_command_lists_name_every_command() -> None:
    for module in (sdk_cli, login):
        listed = re.match(r"`loom ([^`]+)`", module.__doc__ or "")
        assert listed, module.__name__
        names = [name.strip() for name in listed.group(1).split("|")]
        assert names == list(sdk_cli.COMMANDS), module.__name__
    runner = loom.__main__.__doc__ or ""
    assert "<command>" in runner
    assert "|" not in runner


# The commands that read no stored session, so each states a default of its own: a
# sign-in, and a replay that goes only to a server it was named.
_OWN_SERVER_DEFAULT = ("loom login", "loom parity run")


def test_every_server_option_states_one_default() -> None:
    helps: dict[str, list[str]] = {}
    for parser in _parsers(sdk_cli.build_parser("loom")):
        for action in parser._actions:
            if "--server" in action.option_strings and parser.prog not in _OWN_SERVER_DEFAULT:
                helps.setdefault(action.help or "", []).append(parser.prog)
    assert len(helps) == 1, {text: progs[:3] for text, progs in helps.items()}
    (text,) = helps
    assert "LOOM_BASE_URL" in text
    assert "`loom login`" in text
