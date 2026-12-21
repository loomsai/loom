"""`loom erasure suppressions list` and `remove`: the words speaker erasures keep out of a
namespace's later syncs, and letting one person's words back in.

  loom erasure suppressions list --namespace eng [--email ana@acme.com] [--limit N] [--cursor C]
  loom erasure suppressions remove sx_41a2c9e0b7d1 --namespace eng --confirm sx_41a2c9e0b7d1

`list` prints two lines per entry: its full id (what `remove` and `--confirm` take), the
day it was written and what it kept out, then the identifiers it holds as counts, the
reference, the erasure and who asked for it. `--email` lists only that person's entry
(Loom matches the email's hash). When more entries follow, the last line is the command
that lists the next page, with its `--cursor`. `remove` asks for the id at a terminal;
elsewhere it needs `--confirm`. Documents already rewritten stay as they are. Needs admin
on the namespace.
Exit 0 on an answer, 1 when the server refuses, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from loom import cli_output, cli_text
from loom.cli_curator import _line, _session, _session_options
from loom.cli_erasure_saga import person_text
from loom.errors import LoomError, NotFound

DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200
_SEP: Final = "  "
_DOT: Final = " · "


def add_parsers(cmds: Any) -> None:
    p = cmds.add_parser(
        "suppressions",
        help="the words speaker erasures keep out of later syncs (namespace admins)",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="suppressions_cmd", required=True)
    listing = sub.add_parser("list", help="the namespace's entries, newest first")
    listing.add_argument("--namespace", required=True, help="the namespace")
    listing.add_argument("--email", default="", help="only the entry of the person with this email")
    listing.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"entries, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT})",
    )
    listing.add_argument("--cursor", metavar="C", help="the next page, as the last one printed it")
    listing.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(listing)
    remove = sub.add_parser("remove", help="let later syncs write this person's turns again")
    remove.add_argument("entry_id", metavar="ID", help="the entry id, as list prints it")
    remove.add_argument("--namespace", required=True, help="the namespace")
    remove.add_argument(
        "--confirm", metavar="ID", help="the entry id again, to remove without the prompt"
    )
    _session_options(remove)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _day(value: object) -> str:
    return str(value)[:10] if value else ""


def entry_lines(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """Two lines per entry: the fields a reader splits on two spaces (the full id, the
    day it was written, what it kept out), then, indented, the identifiers it holds, the
    reference, the erasure and its requester."""
    out: list[str] = []
    for e in entries:
        kept = (
            f"{_plural(int(e.get('turns_dropped') or 0), 'turn', 'turns')} kept out of "
            f"{_plural(int(e.get('documents_dropped') or 0), 'document', 'documents')}"
        )
        if comments := int(e.get("comments_dropped") or 0):
            kept += f" and {_plural(comments, 'comment', 'comments')} out of change history"
        if last := _day(e.get("last_dropped_at")):
            kept += f", last {last}"
        out.append(_SEP.join([_line(e.get("entry_id")), _day(e.get("created_at")), kept]))
        tail = [person_text(e.get("identifiers") or {})]
        if e.get("reference"):
            tail.append(_line(e.get("reference")))
        tail.append(f"erasure {_line(e.get('erasure_id'))}")
        if requester := str(e.get("requester") or ""):
            tail.append(f"requested by {_line(cli_text.actor_text(requester))}")
        out.append("    " + _DOT.join(tail))
    return out


def _refused(e: LoomError) -> int:
    message = str(e.detail.get("message") or e)
    print(f"loom erasure: {e.code}: {_line(message)}", file=sys.stderr)
    return 1


async def _list(args: argparse.Namespace, base_url: str | None) -> Any:
    from loom.erasure import ErasureClient

    async with _session(args, base_url) as agent:
        return await ErasureClient(agent).suppressions_list(
            namespace=args.namespace, person_email=args.email, limit=args.limit, cursor=args.cursor
        )


async def _remove(args: argparse.Namespace, base_url: str | None, confirm: str) -> Any:
    from loom.erasure import ErasureClient

    async with _session(args, base_url) as agent:
        return await ErasureClient(agent).suppressions_remove(
            namespace=args.namespace, entry_id=args.entry_id, confirm=confirm
        )


def run_list(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure suppressions list`."""
    if not 1 <= args.limit <= MAX_LIMIT:
        print(f"loom erasure: --limit takes 1 to {MAX_LIMIT}", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_list(args, base_url))
    except LoomError as e:
        return _refused(e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    entries = answer.get("entries") or []
    if not entries:
        ns = _line(args.namespace)
        if args.cursor:
            print("No more entries.")
        elif args.email:
            print(f"No entry in {ns} matches this email.")
        else:
            print(f"No words are kept out in {ns}.")
        cli_output.print_notes(answer)
        return 0
    lines = entry_lines(entries)
    if cursor := answer.get("next_cursor"):
        lines.append(f"More: {_next_page(args, str(cursor))}")
    print("\n".join(lines))
    cli_output.print_notes(answer)
    return 0


def _next_page(args: argparse.Namespace, cursor: str) -> str:
    """The `list` command of `args` with `cursor`: the typed words as typed, the cursor
    (the server's text) quoted and escaped."""
    words = ["loom", "erasure", "suppressions", "list"]
    words += cli_output.option("--namespace", args.namespace)
    if args.email:
        words += cli_output.option("--email", args.email)
    if args.limit != DEFAULT_LIMIT:
        words += ["--limit", str(args.limit)]
    return cli_output.typed_command(
        words, cli_output.session_words(args), cli_output.option("--cursor", cursor)
    )


def _confirmation(args: argparse.Namespace) -> str | None:
    """The id to send as `confirm`: `--confirm`, or what the person typed at a terminal;
    None when nothing can confirm (no `--confirm` off a terminal)."""
    if args.confirm is not None:
        return str(args.confirm)
    if not sys.stdin.isatty():
        return None
    try:
        return input(f"Type {args.entry_id} to confirm: ").strip()
    except EOFError:
        return ""


def run_remove(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure suppressions remove`."""
    confirm = _confirmation(args)
    if confirm is None:
        print("loom erasure: remove needs --confirm ID", file=sys.stderr)
        return 2
    if args.confirm is None and confirm != args.entry_id:
        print("Nothing was removed.")
        return 1
    try:
        answer = asyncio.run(_remove(args, base_url, confirm))
    except NotFound:
        print(
            f"loom erasure: no entry {_line(args.entry_id)} in {_line(args.namespace)}",
            file=sys.stderr,
        )
        return 1
    except LoomError as e:
        return _refused(e)
    if not answer.get("removed"):
        print(f"Entry {_line(args.entry_id)} was already removed.")
    else:
        print(_line(answer.get("returns") or ""))
    cli_output.print_notes(answer)
    return 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    if args.suppressions_cmd == "list":
        return run_list(args, base_url)
    return run_remove(args, base_url)


__all__ = ["add_parsers", "entry_lines", "run", "run_list", "run_remove"]
