"""`loom docs covering`: the document sections that describe a file or a symbol of a
repository, nearest first, with the stored session.

  loom docs covering <path> [--repo R] [--in NS ...] [--limit N] [--json]
  loom docs covering --symbol <name> [--repo R] [--in NS ...] [--limit N] [--json]
  loom docs covering --changed [<base>] [--repo R] [--json]

A section covers code through a `paths:` frontmatter glob, a `<!-- loom:covers ... -->`
line or a backticked name. Each row says where the section is, the anchor that ties it to
the code, its mark when the code changed since, and why coding sessions' file hooks do not
offer it when they do not. `--repo` defaults to the repository of this checkout's origin
remote. A path that exists here is read from the checkout's root. `--changed` checks every
tracked file the branch changes against <base> (default: the trunk, `origin/HEAD`),
committed, staged or modified, a new file once added: run it before opening a pull
request; with --json it prints each file's path beside its answer. `--in` reads these
namespaces or collections too.

Exit 0 when it printed the sections, none included, and 2 when it could not run: a usage
error, a repository this server does not know or you cannot read, a refusal of the
server, or a server that does not support knowledge.covering.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from loom import _checkout
from loom.cli_docs import (
    CLI_TEXT,
    EXIT_FAILED,
    EXIT_OK,
    REPO_HELP,
    Stop,
    add_command,
    line,
    refuse_not_applied,
    say,
    sent_reference,
    warn,
)
from loom.cli_output import print_notes, session_words, shell_command
from loom.errors import NotFound

if TYPE_CHECKING:
    from loom.agent import Agent

OP = "knowledge.covering"
LIMIT_MAX = 50  # the op's bound on `limit`
LIMIT_DEFAULT = 10
CHANGED_FILES_MAX = 200  # files `--changed` checks
CHANGED_CALLS = 8  # `--changed` calls in flight at once
DIFF_TIMEOUT_S = 10.0  # the branch's diff reads the working tree
INDENT = "   "  # a row's lines after its first


def add_covering_parser(actions: Any, common: argparse.ArgumentParser) -> None:
    p = add_command(
        actions,
        common,
        "covering",
        "list the document sections that describe a file or a symbol, nearest first",
        description=__doc__,
    )
    p.add_argument("path", nargs="?", help="a file's path, from the repository root or here")
    p.add_argument("--symbol", metavar="NAME", help="a qualified name, or <path>#<name>")
    p.add_argument(
        "--changed",
        nargs="?",
        const="",
        metavar="BASE",
        help="every file the branch changes against BASE (default: the trunk)",
    )
    p.add_argument(
        "--repo",
        type=_checkout.without_user_info,
        help=f"{REPO_HELP} (default: the repository of this checkout's origin)",
    )
    p.add_argument(
        "--in",
        dest="namespaces",
        nargs="+",
        action="extend",
        metavar="NS",
        help="also read these namespaces or collections (after the other arguments)",
    )
    p.add_argument(
        "--limit",
        type=_limit,
        default=LIMIT_DEFAULT,
        metavar="N",
        help=f"list at most N sections a file (1-{LIMIT_MAX}, default {LIMIT_DEFAULT})",
    )


def _limit(text: str) -> int:
    value = int(text)
    if not 1 <= value <= LIMIT_MAX:
        raise argparse.ArgumentTypeError(f"expected a number from 1 to {LIMIT_MAX}")
    return value


async def run_covering(args: argparse.Namespace, agent: Agent) -> int:
    """The covering sections of the path, the symbol or each changed file."""
    named = [args.path is not None, args.symbol is not None, args.changed is not None]
    if sum(named) != 1:
        warn("cli.covering_usage")
        return EXIT_FAILED
    repo = sent_reference(args.repo or _checkout.origin_repo(), cmd="covering")
    if not repo:
        warn("cli.repo_needed", cmd="covering")
        return EXIT_FAILED
    if args.changed is not None:
        return await _run_changed(args, agent, repo)
    query = {"symbol": args.symbol} if args.symbol is not None else {"path": _repo_path(args.path)}
    answer = await _covering(agent, args, repo, query)
    unknown = _unknown(answer)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        if unknown:
            print(line(answer["checked"].get("note") or ""))
        else:
            _print_answer(answer, args, query)
        print_notes(answer)
    return EXIT_FAILED if unknown else EXIT_OK


def _repo_path(path: str) -> str:
    """`path` from the checkout's root when it names a file or folder here; as written
    otherwise."""
    root = _checkout.toplevel()
    if root is None or not os.path.exists(path):
        return path
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(root))
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return path
    return rel.replace(os.sep, "/")


async def _covering(
    agent: Agent, args: argparse.Namespace, repo: str, query: Mapping[str, str]
) -> dict[str, Any]:
    body: dict[str, Any] = {**query, "repo": repo, "limit": args.limit}
    if args.namespaces:
        body["namespaces"] = args.namespaces
    try:
        return await agent.call(OP, body)
    except NotFound as e:
        # A server without the op answers its route's plain 404, which names no code.
        if e.detail.get("code"):
            raise
        raise Stop(refuse_not_applied([OP], what="listed")) from e


def _unknown(answer: Mapping[str, Any]) -> bool:
    """Whether the server does not know the repository, or the caller cannot read it."""
    return (answer.get("checked") or {}).get("reason") == "unknown"


def _print_answer(
    answer: Mapping[str, Any],
    args: argparse.Namespace,
    query: Mapping[str, str],
    *,
    checked: bool = True,
) -> None:
    """One file's or symbol's header, its repository's check state (unless `checked` is
    false: `--changed` prints it once), then its rows and, when more sections cover it,
    the command that lists them, or under the largest --limit how many were listed."""
    named = query.get("path") or query.get("symbol") or ""
    total = int(answer.get("total") or 0)
    rows = answer.get("rows") or []
    repo = answer.get("code_namespace") or answer.get("repo") or ""
    key = "cli.covering_header.one" if total == 1 else "cli.covering_header.many"
    say(key, path=named, repo=repo, n=total)
    if checked and (note := (answer.get("checked") or {}).get("note")):
        print(line(note))
    _print_rows(rows)
    if total <= len(rows):
        return
    if args.limit < LIMIT_MAX:
        say("cli.covering_more", n=total - len(rows), cmd=_more_command(args, query))
    else:
        say("cli.covering_nearest", n=len(rows), total=total)


def _print_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    for n, row in enumerate(rows, 1):
        anchor = row.get("anchor") or {}
        mark = row.get("mark")
        label = CLI_TEXT.get(f"cli.label.{mark.get('trust')}") if mark else None
        where = f"{n}. {row.get('location', '')}  {_anchor_phrase(anchor)}"
        print(line(f"{where} ({anchor.get('channel', '')})" + (f" {label}" if label else "")))
        if mark and (note := mark.get("note")):
            print(line(INDENT + note))
        if row.get("in_hook") is False:
            why = str(row.get("not_in_hook") or "")
            reason = CLI_TEXT.get(f"cli.covering_reason.{why}", why.replace("_", " "))
            print(line(INDENT + CLI_TEXT["cli.covering_not_in_hook"].format(reason=reason)))


def _anchor_phrase(anchor: Mapping[str, Any]) -> str:
    """How a row names its anchor: the symbol it describes, else what it covers."""
    kind = anchor.get("kind")
    if kind == "symbol":
        name = anchor.get("name") or str(anchor.get("declared") or "").rpartition("#")[2]
        return CLI_TEXT["cli.covering_anchor.symbol"].format(name=name)
    if kind == "file":
        return CLI_TEXT["cli.covering_anchor.file"].format(path=anchor.get("path", ""))
    return CLI_TEXT["cli.covering_anchor.glob"].format(declared=anchor.get("declared", ""))


def _more_command(args: argparse.Namespace, query: Mapping[str, str]) -> str:
    """The command that lists every row of the file or symbol in the scope and from the
    server just listed, as one shell line; a `--repo` as it was sent."""
    argv = ["loom", "docs", "covering"]
    argv += ["--symbol", query["symbol"]] if "symbol" in query else [query["path"]]
    repo = _checkout.repo_sent(args.repo or "")
    for flag, value in (("--repo", repo), ("--namespace", args.namespace)):
        if value:
            argv += [flag, value]
    after = [word for ns in args.namespaces or [] for word in ("--in", ns)]
    return shell_command(argv, session_words(args), [*after, "--limit", str(LIMIT_MAX)])


async def _run_changed(args: argparse.Namespace, agent: Agent, repo: str) -> int:
    """The covering sections of each file the branch changes against the base, files with
    none counted at the end."""
    root = _checkout.toplevel()
    if root is None:
        warn("cli.covering_changed_no_checkout")
        return EXIT_FAILED
    base = args.changed or _checkout.trunk_ref(root)
    files = _changed_files(root, base)
    if files is None:
        warn("cli.covering_changed_failed", base=base)
        return EXIT_FAILED
    checked, left = files[:CHANGED_FILES_MAX], max(len(files) - CHANGED_FILES_MAX, 0)
    answers = await _changed_answers(agent, args, repo, checked)
    unknown = bool(answers) and _unknown(answers[0])
    if args.json:
        listed = [{"path": p, "answer": a} for p, a in zip(checked, answers, strict=False)]
        print(json.dumps({"files": listed, "left_out": left}, indent=2, default=str))
        return EXIT_FAILED if unknown else EXIT_OK
    if not files:
        say("cli.covering_changed_none", base=base)
        return EXIT_OK
    note = (answers[0].get("checked") or {}).get("note")
    if unknown:
        print(line(note or ""))
        print_notes(*answers)
        return EXIT_FAILED
    if note:
        print(line(note))
    for path, answer in zip(checked, answers, strict=True):
        if answer.get("rows"):
            _print_answer(answer, args, {"path": path}, checked=False)
    if left:
        say("cli.covering_changed_cut", n=left)
    empty = sum(1 for a in answers if not a.get("rows"))
    say("cli.covering_none.one" if empty == 1 else "cli.covering_none.many", m=empty)
    print_notes(*answers)
    return EXIT_OK


async def _changed_answers(
    agent: Agent, args: argparse.Namespace, repo: str, paths: Sequence[str]
) -> list[dict[str, Any]]:
    """knowledge.covering's answer for each of `paths`, CHANGED_CALLS at most in flight;
    the first's alone when it names a repository the server does not know, as every other
    answer would."""
    if not paths:
        return []
    gate = asyncio.Semaphore(CHANGED_CALLS)

    async def one(path: str) -> dict[str, Any]:
        async with gate:
            return await _covering(agent, args, repo, {"path": path})

    first = await one(paths[0])
    if _unknown(first):
        return [first]
    return [first, *await asyncio.gather(*(one(p) for p in paths[1:]))]


def _changed_files(root: str, base: str) -> list[str] | None:
    """The tracked files the branch changes against `base`, committed, staged or
    modified, renames as a delete and an add; None when git cannot tell."""
    if base.startswith("-"):  # git would read it as an option
        return None
    fork = _checkout.git(["merge-base", base, "HEAD"], root, timeout=DIFF_TIMEOUT_S)
    if not fork:
        return None
    out = _checkout.git(
        ["diff", "--name-only", "-z", "--no-renames", fork, "--"], root, timeout=DIFF_TIMEOUT_S
    )
    return None if out is None else [p for p in out.split("\0") if p]
