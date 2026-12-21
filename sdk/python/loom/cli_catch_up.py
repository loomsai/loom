"""`loom catch-up`: what merged in an area of a repository since you last caught up there:
the merged pull requests that touched a folder, a file or a symbol's definition files,
oldest first and grouped by module, with the runs behind each.

  loom catch-up src/billing/
  loom catch-up src/billing/rounding.py --since 2026-11-01
  loom catch-up Invoice.total --kind symbol --repo github.com/acme/api
  loom catch-up / --no-remember

SCOPE is a folder, a file or a symbol. `--kind` says which; without it a trailing `/`
or a folder of the checkout reads as a folder (`/` is the whole repository), an existing
file or a name holding a `/` as a file, and any other name as a symbol. In a checkout the
repository is the checkout's origin and a path is read from the current directory.
Outside a checkout, with `--namespace` and no `--repo`, or with a `--repo` the command
does not read as the checkout, `--repo` or `--namespace` (a code namespace, such as a
release branch's) names the repository and a path is sent as given.

The list starts after your last catch-up here, else 30 days back; `--since` names a
date, a date and time, a commit, or the token a long list prints for the rest. At your
terminal the command remembers the newest pull request listed, so the next run starts
after it; a position past it, kept by an earlier run, stays. In an agent's shell (Claude
Code, Codex, a run of the Loom plugins, a workload agent) or with its output piped it
remembers nothing. `--remember` and `--no-remember` decide either way.

Each pull request is printed under its module with its stored review brief's headline,
the runs linked to it that you read in full, and those whose presence you see (by
default as a maintainer of the repository), with their checks and "Details hidden" (the
linked runs past the server's bounds are counted), its decisions and its runs' checks. Any other run
is not shown or counted. A part of the answer that could not be read is named on
standard error.
`--json` prints the server's answer as served.

Exit 0 for every answer, an empty one included. Exit 2 when the command could not run:
a path outside the checkout, no repository named outside a checkout, a refusal of the
server, a server out of reach, or a server that does not serve `code.catch_up`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from loom import _checkout
from loom.cli_curator import _session_options
from loom.cli_docs import EXIT_FAILED, _escaped, line
from loom.cli_output import print_note_lines, print_notes
from loom.cli_person import (
    TEXT,
    day_text,
    person_at_terminal,
    person_session,
    refused,
    require_op,
)
from loom.cli_why import runs_lines
from loom.errors import LoomError

OP = "code.catch_up"
Kind = Literal["path", "prefix", "symbol"]
# How the first line names the scope read, so a guessed kind is visible.
_SCOPE_WORDS: Mapping[str, str] = {"prefix": "folder", "path": "file", "symbol": "symbol"}
# What standard error says when a position asked for was not kept, by the answer's cause.
NOT_REMEMBERED: Mapping[str, str] = {
    "receipts_off": "Not remembered: read receipts are off on this deployment",
    "replicas_behind": (
        "Not remembered: Loom could not confirm the position yet; run again in a minute"
    ),
    "already_past": (
        "Not remembered: your last catch-up here is past the newest pull request listed"
    ),
    "write_failed": "Not remembered: the cursor could not be written; run again",
}


def _limit(text: str) -> int:
    value = int(text) if text.isdigit() else 0
    if not 1 <= value <= 200:
        raise argparse.ArgumentTypeError(f"a number from 1 to 200, got {text!r}")
    return value


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "catch-up",
        help="list what merged in a folder, file or symbol since your last catch-up there",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("scope", metavar="SCOPE", help="a folder, a file or a symbol")
    p.add_argument(
        "--kind",
        choices=("path", "prefix", "symbol"),
        help="what SCOPE is: path (a file), prefix (a folder) or symbol (default: guessed)",
    )
    p.add_argument(
        "--since",
        default="last",
        help="last (your last catch-up; the default), a date (YYYY-MM-DD), a date and time, "
        "a commit, or the token a long list prints",
    )
    p.add_argument("--until", default="", help="a date, a date and time or a commit (default: now)")
    p.add_argument(
        "--repo",
        type=_checkout.without_user_info,
        help="the repository: owner/name, host/owner/name, a remote URL or a code namespace "
        "(default: the checkout's origin)",
    )
    p.add_argument(
        "--remember",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="keep the newest pull request listed as your position (default: only at your "
        "terminal, outside an agent's shell)",
    )
    p.add_argument(
        "--limit",
        type=_limit,
        default=100,
        metavar="N",
        help="at most N pull requests, the oldest first, 1 to 200 (default 100)",
    )
    p.add_argument(
        "--namespace", metavar="NS", help="the code namespace to read, such as a release branch's"
    )
    p.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(p)


@dataclass(frozen=True, slots=True)
class _Ask:
    """What one `loom catch-up` sends, and how the scope was read."""

    kind: Kind
    scope: str
    repo: str
    remember: bool
    # A file guessed outside a checkout: an empty answer says how to read it as a folder.
    guessed_path: bool = False


def _usage(message: str) -> int:
    print(_escaped(f"loom catch-up: {message}"), file=sys.stderr)
    return EXIT_FAILED


def guess_kind(scope: str, *, in_checkout: bool) -> Kind:
    """What SCOPE names without `--kind`: a folder for a trailing `/` or a folder of the
    checkout, a file for an existing one or a name holding a `/`, else a symbol."""
    if scope.endswith("/"):
        return "prefix"
    if in_checkout and os.path.isdir(scope):
        return "prefix"
    if os.path.isfile(scope) or "/" in scope:
        return "path"
    return "symbol"


def _in_repository(checkout: _checkout.Checkout, kind: Kind, scope: str) -> str:
    """A path or folder given from the current directory as one from the checkout's root
    (`/` for the root); ValueError for one outside the checkout."""
    if kind == "prefix" and (
        scope == "/" or os.path.realpath(scope) == os.path.realpath(checkout.root)
    ):
        return "/"
    rel = _checkout.relative_path(checkout, scope)
    return f"{rel}/" if kind == "prefix" else rel


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom catch-up`; its exit code."""
    scope, repo = args.scope.strip(), args.repo or ""
    if not scope:
        return _usage("name a folder, a file or a symbol")
    checkout = _checkout.find()
    in_checkout = checkout is not None and _checkout.reads_checkout(checkout, repo, args.namespace)
    kind: Kind = args.kind or guess_kind(scope, in_checkout=in_checkout)
    try:
        if checkout is not None and in_checkout:
            if kind != "symbol":
                scope = _in_repository(checkout, kind, scope)
            # what the checkout's origin sends, never the `--repo` that names it
            repo = _checkout.checkout_sent(checkout)
        else:
            repo = _checkout.repo_sent(repo)
    except ValueError as e:
        return _usage(str(e))
    if not repo and not args.namespace:
        return _usage(_checkout.no_repository(checkout))
    remember = person_at_terminal() if args.remember is None else bool(args.remember)
    guessed = args.kind is None and kind == "path" and not in_checkout
    ask = _Ask(kind, scope, repo, remember, guessed_path=guessed)
    return asyncio.run(_run(args, base_url, ask))


async def _run(args: argparse.Namespace, base_url: str | None, ask: _Ask) -> int:
    try:
        # The read names the namespace it asks; the session takes no default.
        async with person_session(args, base_url, defaults_namespace=False, plane=True) as agent:
            if (code := await require_op(agent, "catch-up", OP)) is not None:
                return code
            answer = await agent.code.catch_up(
                **{ask.kind: ask.scope},
                repo=ask.repo,
                since=args.since,
                until=args.until,
                remember=ask.remember,
                limit=args.limit,
                namespace=args.namespace or "",
            )
    except LoomError as e:
        return refused("catch-up", e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        for text in render(answer, ask, since=args.since):
            print(line(text))
        print_note_lines(f"degraded: {_escaped(c)}" for c in answer.get("causes") or [])
        print_notes(answer)
    cause = str(answer.get("remember_cause") or "")
    if ask.remember and cause in NOT_REMEMBERED:
        print(NOT_REMEMBERED[cause], file=sys.stderr)
    return 0


def heading(answer: Mapping[str, Any], ask: _Ask, *, since: str = "") -> str:
    """The first line: where the list starts and the scope it read."""
    scope = f"{_SCOPE_WORDS[ask.kind]} {ask.scope}"
    at = day_text(answer.get("since_at"))
    resolved = answer.get("since_resolved")
    if resolved == "receipt":
        return f"Since {at} (your last catch-up), {scope}"
    if resolved == "commit":
        return f"Since commit {since[:7]} ({at}), {scope}"
    if resolved == "date":
        return f"Since {at}, {scope}"
    if (answer.get("coverage") or {}).get("receipts") == "off":
        why = "catch-up positions are not saved on this deployment"
    else:
        why = "no catch-up of yours is still saved here"
    return f"Since {at}, the last 30 days ({why}), {scope}"


def render(answer: Mapping[str, Any], ask: _Ask, *, since: str = "") -> list[str]:
    """The answer as lines: the heading, then each module with its pull requests, then
    how to read the rest of a long list and the position kept; the sentence of a
    repository not indexed or of PR history off instead."""
    coverage = answer.get("coverage") or {}
    if not coverage.get("indexed"):
        return [TEXT["repo_not_indexed"]]
    if coverage.get("pr_history") == "off":
        return [TEXT["pr_history_off"]]
    out = [heading(answer, ask, since=since)]
    groups = [g for g in answer.get("groups") or [] if isinstance(g, Mapping)]
    prs = [pr for g in groups for pr in g.get("prs") or [] if isinstance(pr, Mapping)]
    if not prs:
        out.append(f"Nothing merged here since {day_text(answer.get('since_at'))}")
        if ask.guessed_path:
            out.append(f"Read as the file {ask.scope}; pass --kind prefix for a folder.")
        return out
    runs_read = "runs_unread" not in (answer.get("causes") or ())
    for group in groups:
        out.append(str(group.get("module") or ""))
        for pr in group.get("prs") or []:
            out.extend(_pr_lines(pr, runs_read=runs_read))
    if answer.get("truncated"):
        out.append(
            f"Showing the oldest {len(prs)} PRs: run again with --since "
            f"{answer.get('next_since')} for the rest"
        )
    if answer.get("remembered"):
        newest = max(prs, key=lambda pr: (str(pr.get("merged_at")), int(pr["pr_number"])))
        out.append(f"Marked as caught up to PR #{newest['pr_number']}.")
    return out


def _pr_lines(pr: Mapping[str, Any], *, runs_read: bool) -> list[str]:
    """One pull request's lines. It counts the runs the answer's bounds left out; without
    runs and none left out it says no readable run is linked, unless the answer's runs
    could not be read (`runs_read` false): standard error names why."""
    merged = day_text(pr.get("merged_at"))
    when = f", merged {merged}" if merged else ""
    out = [f"  #{pr.get('pr_number')} {pr.get('title') or ''} ({pr.get('author') or '-'}{when})"]
    if pr.get("url"):
        out.append(f"    {pr['url']}")
    if pr.get("headline"):
        out.append(f"    {pr['headline']}")
    runs = [r for r in pr.get("runs") or [] if isinstance(r, Mapping)]
    out.extend(f"  {text}" for text in runs_lines(runs))
    if left_out := int(pr.get("runs_left_out") or 0):
        are = "linked run is" if left_out == 1 else "linked runs are"
        out.append(f"    {left_out} more {are} not listed")
    elif not runs and runs_read:
        out.append(f"    {TEXT['no_readable_run']}")
    out.extend(_decision_lines(pr.get("decisions") or []))
    checks = pr.get("checks") or {}
    if names := checks.get("names"):
        out.append(
            f"    checks: {checks.get('passed', 0)} passed, {checks.get('failed', 0)} failed "
            f"({', '.join(map(str, names))})"
        )
    return out


def _decision_lines(decisions: Sequence[Mapping[str, Any]]) -> list[str]:
    return [f"    {d.get('kind') or 'decision'}: {d.get('line') or ''}" for d in decisions]
