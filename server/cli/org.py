"""`loom org erase --org <org>`: run a deleted org's deletion again (docs/architecture/
cells.md, "Deleting an org"), with the cell's configuration, or with no router the
deployment's. A request admitted before the org's stop that committed after its count can
leave rows behind; the org_delete job's next pass erases and counts them again. Refused for
an org that is neither deleting nor deleted."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from server.cli._ch import run_connected, writes


def register_org_cli(sub: Any) -> None:
    p = sub.add_parser("org", help="An org's deletion on this cell or deployment.")
    osub = p.add_subparsers(dest="org_command", required=True)
    p_erase = osub.add_parser(
        "erase",
        help="Run a deleted org's deletion again at the next org_delete pass: it erases "
        "and counts the org's rows again, then posts the deletion again.",
    )
    p_erase.add_argument("--org", required=True, help="The deleted org")
    p_erase.set_defaults(func=_cmd_erase)


def _cmd_erase(args: argparse.Namespace) -> int:
    from server.erasure.app import org_delete

    if not org_delete.serves():
        print(
            "loom org erase: this deployment deletes no org (a cell, or with no router "
            "auth on under the ClickHouse authority)",
            file=sys.stderr,
        )
        return 2

    async def _go(_ch: Any) -> str:
        return await org_delete.reopen(args.org)

    try:
        print(run_connected(_go, org_free=writes("reopens a deleted org's deletion record")))
    except ValueError as e:
        print(f"loom org erase: {e}", file=sys.stderr)
        return 2
    return 0
