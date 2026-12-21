"""`loom memory chain`: print what a memory rests on, or what rests on it, one sentence per
edge.

  loom memory chain hyp:ledger-latency
  loom memory chain dec:ledger-locks --impact --depth 2
  loom memory chain req:audit-trail --both --namespace team --json

Without a flag it reads why: what the memory rests on and the evidence for and against it.
`--impact` reads what rests on it, `--both` reads each. `--depth` is how many edges to
follow from the memory, 1 to 4 (default 3).

Each edge prints as one sentence, newest first, each end with its kind and status. Then,
under `suggested (not accepted)`, the links and kinds suggested about the memories shown,
which are no part of the chain; then how many linked rows the chain reached that you cannot
read or that do not exist (deleted, or linked before anyone wrote them), counted and never
named; then `(cut: the chain is longer than this answer)` when the walk stopped short. A
memory with no links prints `no links`, or `no links to rows you can read` when every row it
links with is one of those.

Exit status: 0 on an answer, 1 when the key holds no memory you can read or the server
refused, 2 on bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_output import print_notes
from loom.errors import NotFound

OP = "memory.chain"
SUGGESTED = "suggested (not accepted)"
CUT = "(cut: the chain is longer than this answer)"


def add_parser(commands: Any) -> None:
    p = commands.add_parser(
        "chain",
        help="print what a memory rests on, or what rests on it, one sentence per edge",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("key", help="the memory's key")
    side = p.add_mutually_exclusive_group()
    side.add_argument(
        "--impact",
        dest="direction",
        action="store_const",
        const="impact",
        default="why",
        help="what rests on it, in place of what it rests on",
    )
    side.add_argument(
        "--both",
        dest="direction",
        action="store_const",
        const="both",
        help="what it rests on and what rests on it",
    )
    p.add_argument(
        "--depth",
        type=int,
        choices=range(1, 5),
        default=3,
        metavar="N",
        help="edges to follow from it, 1-4 (default 3)",
    )
    p.add_argument("--namespace", default="", help="its namespace (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def render(out: Mapping[str, Any]) -> list[str]:
    """The answer's lines: each edge's sentence in the answer's order (newest first), the
    suggestions under their header, the count of rows not shown, and the cut line."""
    lines = [_line(e.get("sentence", "")) for e in out.get("edges") or []]
    suggested = [_line(s.get("sentence", "")) for s in out.get("suggested") or []]
    hidden = int(out.get("not_shown") or 0)
    if not lines and not suggested:
        lines.append("no links to rows you can read" if hidden else "no links")
    if suggested:
        if lines:
            lines.append("")
        lines += [SUGGESTED, *suggested]
    if hidden:
        # `not_shown` counts keys the caller cannot read and keys with no live row alike.
        lines.append(
            f"{hidden} linked row you cannot read or that does not exist"
            if hidden == 1
            else f"{hidden} linked rows you cannot read or that do not exist"
        )
    if out.get("cut"):
        lines.append(CUT)
    return lines


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        body = {"memory_key": args.key, "direction": args.direction, "depth": args.depth}
        out: dict[str, Any] = await agent.call(OP, body)
    return out


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory chain`: 1 when the key holds no memory the caller can read; any
    other refusal raises, as every command's does."""
    try:
        out = asyncio.run(_read(args, base_url))
    except NotFound as e:
        # A server that does not serve the op answers 404 too, without the op's code.
        if e.code != "NOT_FOUND":
            raise
        print(f"{_line(args.key)}: not found", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print("\n".join(render(out)))
        print_notes(out)
    return 0
