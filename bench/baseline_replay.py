"""Parity replay, coverage and retrieval phases: a baseline search system's recorded queries
replayed against a loaded Loom deployment under read-only tokens, from the SDK package's one
implementation (`loom.parity`). No ClickHouse access and no model call.

    PYTHONPATH=$PWD .venv/bin/python bench/baseline_replay.py --recording r.jsonl \\
        --map m.csv --server "$LOOM_BASE_URL" --principal-token bot=env:BOT_TOKEN \\
        --out /tmp/parity

Each `--principal-token LABEL=env:VAR` names the variable holding the viewer token the
recording's principal LABEL replays under; `default` names the token of unlabelled queries
(else the variable `--token-env` names), and `reference` a token whose reads measure reach
loss. Every token is checked read-only through `/v1/whoami` before any query. The report
goes to `--out` as `parity-report.json` and `parity-report.md`. Exit codes: 0 every gate
passed; 1 a gate failed, or the run was refused or not answered; 2 bad flags or input; 130
interrupted, with the report so far written and marked incomplete. The method:
docs/benchmarks/running.md, "Parity replay".
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
try:
    from loom.parity import replay
except ModuleNotFoundError:  # a checkout without the SDK installed
    sys.path.insert(0, str(ROOT / "sdk" / "python"))
    from loom.parity import replay


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    replay.add_arguments(ap)
    ap.add_argument(
        "--token-env",
        default="LOOM_API_KEY",
        help="the variable holding the default token (default LOOM_API_KEY)",
    )
    args = ap.parse_args(argv)
    base_url = args.server or os.environ.get("LOOM_BASE_URL")
    if not base_url:
        ap.error("name the server with --server or LOOM_BASE_URL")
    default_token = os.environ.get(args.token_env) or None
    return asyncio.run(replay.run(args, base_url=base_url, default_token=default_token))


if __name__ == "__main__":
    raise SystemExit(main())
