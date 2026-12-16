"""`loom org-usage recount --org <org>`: count one org's live memories and knowledge
sources under the Postgres authority with no time bound, and correct its usage counters
(docs/architecture/org-quotas.md). For an org whose recount the `org_usage_recount`
worker stopped at `LOOM_ORG_USAGE_RECOUNT_TIMEOUT_S`; run it off-peak, since its
snapshot holds back the Postgres vacuum horizon while it runs."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from server.cli._ch import run_connected


def add_parser(sub: Any) -> None:
    usage = sub.add_parser("org-usage", help="Each org's usage counters under Postgres.")
    usub = usage.add_subparsers(dest="org_usage_cmd", required=True)
    p = usub.add_parser(
        "recount",
        help="Count one org's live memories and sources with no time bound and correct "
        "its usage counters; the org's limit is checked from then on.",
    )
    p.add_argument("--org", required=True)
    p.set_defaults(func=_cmd_recount)


def _cmd_recount(args: argparse.Namespace) -> int:
    from server.core import org_quota, pg, usage_counts

    if not pg.enabled():
        print("org usage counters are kept under the Postgres authority only", file=sys.stderr)
        return 2

    async def _run(ch: Any) -> int:
        age_s = await usage_counts.older_build(ch)
        margin = usage_counts.older_build_margin_s()
        if age_s < margin:
            print(
                "a process of a build that keeps no usage counts beat less than "
                f"{margin:.0f} s ago; recount once every replica runs this build and "
                "that time has passed",
                file=sys.stderr,
            )
            return 1
        for unit in org_quota.COUNTED_UNITS:
            drift = await usage_counts.recount(args.org, unit, timeout_s=0)
            if drift is None:
                print(f"{unit}: another recount of {args.org} runs; try again later")
                return 1
            print(f"{unit}: counted, corrected by {drift}")
        return 0

    return run_connected(_run, orgs=(args.org,))
