"""`loom identity reindex [--org ORG]`: reconcile the router's email-to-org index with this
cell's accounts and email grants, as the daily `identity_index_reconcile` worker does
(server/identity/app/identity_reindex.py). Run it on every cell after an import, and to
rotate the router's lookup keys before `loom router identity check-key`. It reads the
cell's stores and writes only the router's index."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from server.cli._ch import reads, run_connected


def register_identity_cli(sub: Any) -> None:
    p = sub.add_parser("identity", help="The router's email-to-org index for this cell.")
    isub = p.add_subparsers(dest="identity_cmd", required=True)
    reindex = isub.add_parser(
        "reindex",
        help="Write every account's and email grant's row of the router's email-to-org "
        "index for this cell's orgs, and delete the rows nothing names any more.",
    )
    reindex.add_argument("--org", default="", help="Only this org (default: every org)")
    reindex.set_defaults(func=_cmd_reindex)


def _cmd_reindex(args: argparse.Namespace) -> int:
    from server.auth import identity_index, sso_links, tenancy
    from server.identity.app import identity_reindex

    if not identity_index.on():
        print(
            "the email-to-org index lives in the router: set LOOM_CELL, LOOM_CELL_ROUTER_URL "
            "and LOOM_CELL_ROUTER_TOKEN",
            file=sys.stderr,
        )
        return 2

    async def _run(_ch: Any) -> int:
        await sso_links.require_copied()  # it would post each linked account unverified
        orgs = [args.org] if args.org else [org async for org in identity_reindex.cell_orgs()]
        failed = 0
        async with tenancy.router_client() as client:
            for org in orgs:
                try:
                    removed = await identity_reindex.reconcile_org(org, client)
                except Exception as e:  # noqa: BLE001 — one org's failure stops no other
                    failed += 1
                    print(f"{org}: not reconciled: {e}", file=sys.stderr)
                    continue
                print(f"{org}: reconciled, {removed} stale rows deleted")
        return 1 if failed else 0

    if args.org:
        return run_connected(_run, orgs=(args.org,))
    return run_connected(
        _run, org_free=reads("reads every org's accounts; writes only the router's index")
    )
