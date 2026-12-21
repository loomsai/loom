"""`loom sources held`: the credential-shaped values a source's documents hold aside,
listed, and one released or purged (knowledge.source.held).

  loom sources held --namespace eng --name wiki
  loom sources held --namespace eng --name wiki --release 0123456789abcdef01234567
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final, TextIO

from loom import cli_docs, cli_output
from loom.cli_curator import _line
from loom.cli_docs import CLI_TEXT, docs_session
from loom.cli_output import utc_minute
from loom.cli_source_rules import EXIT_OK, EXIT_REFUSED, EXIT_USAGE, _say
from loom.errors import LoomError, NotFound

HELD: Final = "knowledge.source.held"

HELD_HELP: Final = """\
The values a source's documents hold aside under the `hold` secret policy
(knowledge.source.held): each with its item id, kind, document and when it was held, and a
preview that shows the value's placeholder and masks every other credential. --release ID
puts the value back into its document's text, which is then embedded and searchable;
--purge ID replaces it with a mask and deletes the document's earlier versions and the
value for good. Without --confirm ID the command prints what it would act on, then asks
at a terminal; elsewhere it prints the command that confirms and changes nothing. Needs a
namespace admin. Exit 0 when the list printed or the value was released or purged; 1 when
the server refused, the change was not confirmed, or the server did not answer; 2 for
flags that do not go together.

  loom sources held --namespace eng --name wiki
  loom sources held --namespace eng --name wiki --release 0123456789abcdef01234567
  loom sources held --namespace eng --name wiki --purge 0123456789abcdef01234567 \\
      --confirm 0123456789abcdef01234567
"""
_PURGE_WARNING: Final = "Earlier versions of this document are deleted for good."
_CONFIRM_ALONE: Final = "loom sources held: --confirm goes with --release or --purge"


def add_parser(cmds: Any, common: Any) -> None:
    """`loom sources held`, under `loom sources`."""
    held = cmds.add_parser(
        "held",
        help="list a source's held values; release or purge one",
        description=HELD_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common(held)
    which = held.add_mutually_exclusive_group()
    which.add_argument(
        "--release", metavar="ID", default="", help="put this held value back into its text"
    )
    which.add_argument(
        "--purge",
        metavar="ID",
        default="",
        help="mask this held value and delete its document's earlier versions for good",
    )
    held.add_argument(
        "--confirm", metavar="ID", default="", help="the item id again, to apply the change"
    )


# ---------------------------------------------------------------- words


def item_line(item: Mapping[str, Any]) -> str:
    """One held item on one line: id, kind, document, when it was held, its preview."""
    document = item.get("title") or item.get("source_uri") or ""
    return (
        f"{_line(item.get('item_id', ''))}  {_line(item.get('kind', ''))}  {_line(document)}"
        f"  held {utc_minute(item.get('held_at'))}  {_line(item.get('preview', ''))}"
    )


def describe_lines(detail: Mapping[str, Any]) -> list[str]:
    """What an unconfirmed release or purge would act on, from its refusal's detail."""
    action = str(detail.get("action") or "")
    document = detail.get("document") or detail.get("source_uri") or ""
    lines = [
        f"{'Purge' if action == 'purge' else 'Release'} the {_line(detail.get('kind', ''))} "
        f"value held {utc_minute(detail.get('held_at'))} in {_line(document)} "
        f"(source {_line(detail.get('source', ''))})."
    ]
    if action == "purge":
        lines.append(_PURGE_WARNING)
    return lines


def answer_line(answer: Mapping[str, Any]) -> str:
    """A release's or a purge's answer in words."""
    state = "Purged" if answer.get("state") == "purged" else "Released"
    if answer.get("rewritten"):
        return f"{state} as revision {answer.get('revision')}."
    return f"{state}; the next write of this document applies it."


def held_command(
    namespace: str, name: str, args: argparse.Namespace, action: str, item_id: str
) -> str:
    """The `loom sources held` command that confirms the change, as printed."""
    words = ["loom", "sources", "held", "--namespace", namespace, "--name", name]
    flags = [f"--{action}", item_id, "--confirm", item_id]
    return cli_output.printed_command([*words, *flags], cli_output.session_words(args))


def refusal_lines(e: LoomError) -> list[str]:
    return [f"loom sources held: {e.code}: {_line(e.detail.get('message') or e)}"]


def _refused(args: argparse.Namespace, e: LoomError, lines: Sequence[str], out: TextIO) -> int:
    """A refusal, exit 1: `lines` in words to `out`, and with `--json` its code and the
    server's detail on standard output."""
    if args.json:
        print(json.dumps({"code": e.code, **e.detail}, indent=2, default=str))
    _say(out, lines)
    return EXIT_REFUSED


def _asked(prompt: str) -> bool:
    """Whether the person at the terminal said yes; the prompt goes to standard error, so
    `--json` keeps standard output for the answer."""
    with contextlib.redirect_stdout(sys.stderr):
        return cli_docs.confirm_on_terminal(prompt)


# ---------------------------------------------------------------- the calls


async def _list(args: argparse.Namespace, agent: Any, out: TextIO) -> int:
    """Every page of the list, followed by `next_cursor`: one line per item, or with
    `--json` one array of every item."""
    answers: list[Mapping[str, Any]] = []
    items: list[Mapping[str, Any]] = []
    cursor = ""
    while True:
        body: dict[str, Any] = {"name": args.name}
        if cursor:
            body["cursor"] = cursor
        answer = await agent.call(HELD, body)
        answers.append(answer)
        items += answer.get("items") or []
        cursor = str(answer.get("next_cursor") or "")
        if not cursor:
            break
    if args.json:
        print(json.dumps(items, indent=2, default=str))
    else:
        _say(out, [item_line(i) for i in items] or ["No held values."])
    cli_output.print_notes(*answers)
    return EXIT_OK


async def _decide(args: argparse.Namespace, agent: Any, namespace: str, out: TextIO) -> int:
    """A release or a purge: sent as confirmed, else unconfirmed, its refusal described and
    confirmed at a terminal or printed as the command that confirms."""
    action = "release" if args.release else "purge"
    item_id = args.release or args.purge
    body: dict[str, Any] = {"name": args.name, "action": action, "item_id": item_id}
    try:
        answer = await agent.call(HELD, {**body, "confirm": args.confirm} if args.confirm else body)
    except LoomError as e:
        if e.code != "CONFIRM_REQUIRED":
            raise
        _say(out, describe_lines(e.detail))
        if not _asked(f"{action.capitalize()} this value? [y/N] "):
            if cli_docs.on_terminal():
                return _refused(args, e, ["Nothing was changed."], out)
            apply = held_command(namespace, args.name, args, action, item_id)
            return _refused(args, e, ["Nothing was changed. Confirm it with:", f"  {apply}"], out)
        answer = await agent.call(HELD, {**body, "confirm": item_id})
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    _say(out, [answer_line(answer)])
    cli_output.print_notes(answer)
    return EXIT_OK


async def _held(args: argparse.Namespace, base_url: str | None) -> int:
    out = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the answer
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        try:
            if args.release or args.purge:
                return await _decide(args, agent, namespace, out)
            return await _list(args, agent, out)
        except NotFound as e:
            if not e.detail.get("code"):  # a server a release behind: no route for the op
                print(
                    CLI_TEXT["cli.not_supported"].format(field=HELD, what="changed"),
                    file=sys.stderr,
                )
                return EXIT_REFUSED
            return _refused(args, e, refusal_lines(e), sys.stderr)
        except LoomError as e:
            return _refused(args, e, refusal_lines(e), sys.stderr)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom sources held`."""
    if args.confirm and not (args.release or args.purge):
        print(_CONFIRM_ALONE, file=sys.stderr)
        return EXIT_USAGE
    return asyncio.run(_held(args, base_url))
