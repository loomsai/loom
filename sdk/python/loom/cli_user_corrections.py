"""`loom memory user-corrections`: list the turns where you corrected a coding agent, as
session captures recorded them, dismiss one, or have a declined offer made again.

  loom memory user-corrections list --namespace team
  loom memory user-corrections list --namespace team --all --weeks 4
  loom memory user-corrections dismiss 3f9c0d1e2b4a59687c8d9e0f1a2b3c4d --namespace team
  loom memory user-corrections dismiss package_manager --namespace team
  loom memory user-corrections undecline package_manager --namespace team

`list` prints the namespace's totals over `--weeks` ISO weeks (this one included, at
most 12), then your own corrections, newest first. `--all` lists every author's for an
admin of the namespace; anyone else gets the totals only. `--dismissed` also lists the
dismissed ones.

`dismiss` takes an event id (32 hex characters, as `list` prints it) or a memory key, for
the corrections of that memory a session was served. A dismissed correction no longer
marks its memory, counts toward an offer or counts in the rate. An admin of the namespace
may dismiss anyone's. Exit status: 0 dismissed, 1 when none of yours matched.

`undecline` takes the subject or the offer id of an offer you declined; it is offered
again at a later session start. Exit status: 0 undeclined, 1 when no declined offer
matched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_output import print_notes

OP_PREFIX = "memory.user_corrections"
EVENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
TOTALS_ONLY = (
    "A correction is private to its author and the namespace's admins: totals only. "
    "Your own: leave out --all."
)


def add_parser(commands: Any) -> None:
    p = commands.add_parser(
        "user-corrections",
        help="list, dismiss and undecline user corrections",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="corrections_command", required=True)
    listing = actions.add_parser("list", help="the namespace's totals and your corrections")
    listing.add_argument(
        "--all", action="store_true", help="every author's, for an admin of the namespace"
    )
    listing.add_argument(
        "--weeks",
        type=int,
        choices=range(1, 13),
        default=12,
        metavar="N",
        help="ISO weeks back, 1-12 (default 12)",
    )
    listing.add_argument("--dismissed", action="store_true", help="also the dismissed ones")
    dismiss = actions.add_parser("dismiss", help="dismiss a correction, or a memory's")
    dismiss.add_argument("target", metavar="EVENT_ID|MEMORY_KEY")
    undecline = actions.add_parser("undecline", help="have a declined offer made again")
    undecline.add_argument("target", metavar="SUBJECT|OFFER_ID")
    for action in (listing, dismiss, undecline):
        action.add_argument("--namespace", required=True, help="the namespace they are in")
        action.add_argument("--json", action="store_true", help="print the operation's answer")
        _session_options(action)


def _event_line(event: dict[str, Any]) -> str:
    parts = [
        f"  {str(event.get('observed_at', ''))[:10]}",
        _line(event.get("event_id", "")),
        f"{_line(event.get('subject', ''))}: {_line(event.get('claim', ''))} -> "
        f"{_line(event.get('instruction', ''))}",
    ]
    if event.get("memory_key"):
        parts.append(f"[memory {_line(event['memory_key'])}]")
    if event.get("dismissed"):
        parts.append("[dismissed]")
    return "  ".join(parts)


def _listed(answer: dict[str, Any], args: argparse.Namespace) -> list[str]:
    counting = "counted" if answer.get("counting") else "not counted"
    lines = [
        f"{_line(args.namespace)}: {answer.get('corrections', 0)} corrections in "
        f"{answer.get('turns', 0)} user turns over {args.weeks} weeks (user corrections "
        f"{counting} here)"
    ]
    events = answer.get("events") or []
    if answer.get("shown") == "totals":
        lines.append(TOTALS_ONLY)
    elif not events:
        lines.append("No corrections listed.")
    lines.extend(_event_line(e) for e in events)
    return lines


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    async with _session(args, base_url) as agent:
        scope = {"org": agent.org, "namespace": args.namespace}
        command = args.corrections_command
        if command == "list":
            body: dict[str, Any] = {
                **scope,
                "scope": "all" if args.all else "mine",
                "weeks": args.weeks,
                "include_dismissed": args.dismissed,
                "limit": 200,
            }
        elif command == "dismiss":
            field = "event_id" if EVENT_ID_RE.match(args.target) else "memory_key"
            body = {**scope, field: args.target}
        else:
            body = {**scope, "subject": args.target}
        answer: dict[str, Any] = await agent.call(f"{OP_PREFIX}.{command}", body)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    target, where = _line(getattr(args, "target", "")), _line(args.namespace)
    if command == "list":
        if not args.json:
            print("\n".join(_listed(answer, args)))
            print_notes(answer)
        return 0
    if command == "dismiss":
        done = int(answer.get("dismissed") or 0)
        message = (
            f"dismissed {done}" if done else f"no user correction {target} of yours in {where}"
        )
    else:
        done = int(answer.get("undeclined") or 0)
        message = f"undeclined {done}" if done else f"no declined offer for {target} in {where}"
    if not args.json:
        print(message)
        print_notes(answer)
    return 0 if done else 1


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory user-corrections`; a request that fails raises, as every
    command's does."""
    return asyncio.run(_run(args, base_url))
