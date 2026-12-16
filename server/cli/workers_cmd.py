"""`loom workers status`: each background worker's state, its last pass and what the pass
counted, over a running server's `GET /v1/admin/workers.status`, as the token's principal
(a platform administrator). The state is the server's: the command computes none. Under
the worker that retires the copies of document sources it prints what the newest stored
pass counted and the reading of its passes over 28 days."""

from __future__ import annotations

import argparse
import json
import sys
from http import HTTPStatus
from typing import Any

from server.cli._client import (
    add_client_options,
    connect,
    detail_line,
    get_json,
    not_signed_in,
    refused_for_agent,
)

ROUTE = "/v1/admin/workers.status"
# The worker whose entry carries `counts` and `counts_28d`.
RETIRE_WORKER = "knowledge_source_retire"
# The worker whose entry carries one row per repository it follows.
ANCHOR_WORKER = "code_doc_anchors"
# The states `--failing` lists, beside a worker the server gave no state.
FAILING_STATES = ("degraded", "stalled")
# The counts of a worker's last stored pass, in the order they print.
COUNTED = (
    "items_done",
    "items_planned",
    "rows_written",
    "llm_calls",
    "spent_usd",
    "partial_failures",
)
NO_STATE = "state unknown"
NO_STATE_NOTE = (
    f"{NO_STATE}: the server answered no state (a server one release behind answers none)"
)


def register_workers_cli(sub: Any) -> None:
    p = sub.add_parser("workers", help="The background workers of a running server.")
    wsub = p.add_subparsers(dest="workers_command", required=True)
    p_status = wsub.add_parser(
        "status",
        help="Print each worker's state, its last pass and what the pass counted, and under "
        "the retirement of source copies its reading over 28 days "
        f"(GET {ROUTE}; platform administrator).",
    )
    p_status.add_argument("--worker", default=None, help="Print this worker alone")
    p_status.add_argument(
        "--failing",
        action="store_true",
        help="Print only the workers that are degraded or stalled, and those the server "
        "gave no state for",
    )
    p_status.add_argument("--json", action="store_true", help="Print the route's answer as JSON")
    add_client_options(p_status)
    p_status.set_defaults(func=_cmd_status)


def _cmd_status(args: argparse.Namespace) -> int:
    token, source = connect(args)
    if refused_for_agent(source):
        return 2
    status, out = get_json(f"{args.server_url.rstrip('/')}{ROUTE}", token)
    if status == 0:
        print(f"workers.status → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return 1
    if status != HTTPStatus.OK:
        try:
            phrase = HTTPStatus(status).phrase
        except ValueError:
            phrase = ""
        detail = out.get("detail")
        # A string detail here is another server's page (a proxy's), never printed.
        line = detail_line(status, phrase, None if isinstance(detail, str) else detail)
        print(f"workers.status → {line}", file=sys.stderr)
        if status == HTTPStatus.UNAUTHORIZED and not token:
            print(not_signed_in(args), file=sys.stderr)
        return 1
    found = out.get("workers")
    workers: dict[str, Any] = found if isinstance(found, dict) else {}
    if args.worker is not None:
        if args.worker not in workers:
            print(f"unknown worker: {args.worker}", file=sys.stderr)
            return 1
        workers = {args.worker: workers[args.worker]}
    if args.failing:
        workers = {name: row for name, row in workers.items() if _is_failing(row)}
    if args.json:
        print(json.dumps({**out, "workers": workers}, indent=2, sort_keys=True))
        return 0
    _print_workers(workers, failing=args.failing)
    return 0


def _print_workers(workers: dict[str, Any], *, failing: bool) -> None:
    """The lines of each worker, by name; then, once and on standard error, why a worker
    printed no state."""
    if failing and not workers:
        print("no worker is degraded or stalled")
    stateless = False
    for name in sorted(workers):
        row = workers[name] if isinstance(workers[name], dict) else {}
        stateless = stateless or _state(row) is None
        for line in worker_lines(name, row):
            print(line)
    if stateless:
        print(NO_STATE_NOTE, file=sys.stderr)


def _state(row: Any) -> str | None:
    """The state the server answered for the worker; None when it answered none."""
    state = row.get("state") if isinstance(row, dict) else None
    return state if isinstance(state, str) and state else None


def _is_failing(row: Any) -> bool:
    """Whether `--failing` lists the worker: its own state is degraded or stalled, or the
    server answered none, which the command cannot read as healthy."""
    state = _state(row)
    return state is None or state in FAILING_STATES


def worker_lines(name: str, row: dict[str, Any]) -> list[str]:
    """The worker's state as the server answered it, with its last run and pass status;
    under it, each only when it has something to say: why it is off, its failure streak,
    its last error, what the last stored pass counted, the pass outcome's numbers and
    flags (for the retirement worker its two readings in words), and for the document
    anchor worker one line per repository."""
    line = f"{name}: {_state(row) or NO_STATE}"
    if row.get("last_run_at"):
        line += f", last run {row['last_run_at']}"
    if row.get("last_pass_status"):
        line += f", pass {row['last_pass_status']}"
    under = [_disabled_line(row), _streak_line(row), _error_line(row), _counted_line(row)]
    if name == RETIRE_WORKER:
        under += count_lines(row)
    else:
        under.append(_outcome_line(row))
    if name == ANCHOR_WORKER:
        under += [repository_line(r) for r in row.get("repositories") or []]
    return [line, *(f"  {text}" for text in under if text)]


def _disabled_line(row: dict[str, Any]) -> str:
    """Why the worker is off: the reason and its sentence, or the one that is set."""
    return ": ".join(str(row[k]) for k in ("disabled_reason", "disabled_detail") if row.get(k))


def _streak_line(row: dict[str, Any]) -> str:
    streak = row.get("consecutive_failures")
    if isinstance(streak, bool) or not isinstance(streak, int) or streak <= 0:
        return ""
    return f"failures in a row: {streak}"


def _error_line(row: dict[str, Any]) -> str:
    """The last error on one line, led by its kind unless the text starts with it."""
    text = " ".join(str(row.get("last_error") or "").split())
    kind = str(row.get("last_error_kind") or "")
    if kind and not text.startswith(kind):
        text = f"{kind}: {text}" if text else kind
    return f"last error: {text}" if text else ""


def _counted_line(row: dict[str, Any]) -> str:
    """The counts of the last stored pass that are a number other than 0."""
    counted = {key: row.get(key) for key in COUNTED}
    return _pairs("counted", {k: v for k, v in counted.items() if not isinstance(v, bool)})


def _outcome_line(row: dict[str, Any]) -> str:
    """The numbers and true flags of the last pass's outcome, by key: the JSON object in
    `detail` for a stored pass, `last_outcome` for a pass this process reported. A
    `detail` cut at its limit is no JSON object and prints nothing; an outcome's strings,
    which can name an org, are never printed."""
    outcome: Any = row.get("last_outcome")
    if row.get("source") == "store":
        try:
            outcome = json.loads(str(row.get("detail") or ""))
        except ValueError:
            return ""
    if not isinstance(outcome, dict):
        return ""
    return _pairs("outcome", {key: outcome[key] for key in sorted(outcome)})


def _pairs(label: str, values: dict[str, Any]) -> str:
    """`label: key value, …` for each number other than 0 and each flag that is true; ""
    when there is none."""
    shown = []
    for key, value in values.items():
        # A flag before a number: bool is an int.
        if value is True:
            shown.append(f"{key} true")
        elif isinstance(value, int | float) and not isinstance(value, bool):
            number = round(value, 6) if isinstance(value, float) else value
            if number:
                shown.append(f"{key} {number}")
    return f"{label}: {', '.join(shown)}" if shown else ""


def repository_line(r: dict[str, Any]) -> str:
    """One repository under the document anchor worker: its last pass and its lag."""
    state = str(r.get("state") or "never ran")
    line = f"{r.get('org')}/{r.get('code_namespace')}: {state}"
    if r.get("gate"):
        line += f", gate {r['gate']}"
    if r.get("lag_s"):
        line += f", {r['lag_s']} s behind"
    if r.get("baselined_at_head"):
        line += f", {r['baselined_at_head']} baselines taken at the head"
    if r.get("skipped_reason"):
        line += f" ({r['skipped_reason']})"
    if r.get("error"):
        line += f": {r['error']}"
    return (
        line
        + f"; {r.get('raised_24h', 0)} marks raised, {r.get('cleared_24h', 0)} cleared in a day"
    )


def count_lines(row: dict[str, Any]) -> list[str]:
    """The sentences for `counts` and `counts_28d` of the retirement worker's entry."""
    counts, reading = row.get("counts"), row.get("counts_28d")
    lines = []
    if isinstance(counts, dict):
        lines.append(
            f"last pass: {_n(counts, 'expired_silent')} expired (worker stopped), "
            f"{_n(counts, 'expired_waiting')} expired (waiting for a person), "
            f"{_n(counts, 'silent_over_day')} not verified for over a day"
        )
    if isinstance(reading, dict):
        since = f" since {reading['first_pass_at']}" if reading.get("first_pass_at") else ""
        lines.append(
            f"last {_n(reading, 'days')} days: at most {_n(reading, 'silent_over_day_max')} not "
            f"verified for over a day in one pass; {_n(reading, 'expired_silent')} and "
            f"{_n(reading, 'expired_waiting')} expired; {_n(reading, 'passes')} passes{since}"
        )
    return lines or ["no counts recorded"]


def _n(counts: dict[str, Any], key: str) -> int:
    value = counts.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
