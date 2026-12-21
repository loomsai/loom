"""`loom docs from-code`: draft a document of a directory, a file or a tree of modules from
the code index, held as a draft until a person publishes it.

  loom docs from-code [<path>] [--repo R] [--tree] [--resume CURSOR] [--namespace NS]
                      [--again] [--replace-edits] [--json]

Every fact line cites a line of the repository at its indexed head, checked before the
write. The draft goes in the repository's trunk code namespace, where a maintainer
publishes it, unless --namespace names a namespace you write. `--repo` defaults to the
repository of this checkout's origin remote. `--tree` drafts one document per module under
the path, 10 a call, then an index page; run the printed command to go on. A document whose
inputs did not change since its last draft is not written again.

Exit 0 when the call answered, whatever it drafted, and 2 when it could not run: a usage
error, a refusal of the server, or a server that does not draft documents from code.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from loom import _checkout
from loom.cli_docs import (
    CLI_TEXT,
    EXIT_FAILED,
    EXIT_OK,
    REPO_HELP,
    add_command,
    line,
    say,
    sent_reference,
    warn,
)
from loom.cli_output import ignored_line, print_note_lines, session_words, shell_command
from loom.errors import NotFound

if TYPE_CHECKING:
    from loom.agent import Agent

OP = "code.draft_doc"
# The server's `draft_doc.PURPOSE_WORDS`; tests/unit/test_cli_docs_text.py compares them.
PURPOSE_WORDS: Mapping[str, str] = {
    "docstring": "purpose from the docstring",
    "readme": "purpose from README",
    "model": "purpose from a model",
    "none": "no purpose found",
}
# The drafts caps a `stopped` names (`knowledge.domain.drafts`).
DRAFTS_MAX: Mapping[str, int] = {"author_drafts_max": 20, "namespace_drafts_max": 100}
LABEL_WIDTH = 10
ID_CHARS = 8  # `loom docs diff` and `publish` take a draft id's first 8 characters
INDEX_PREFIX = "code-doc-index:"
ADDRESS_PREFIXES = ("code-doc:", INDEX_PREFIX)


def add_parser(actions: Any, common: argparse.ArgumentParser) -> None:
    p = add_command(
        actions,
        common,
        "from-code",
        "draft a document of a directory or file from the code index (a person publishes it)",
        description=__doc__,
    )
    p.add_argument(
        "path", nargs="?", default=".", help="a directory or file of the repository; . is the root"
    )
    p.add_argument(
        "--repo",
        type=_checkout.without_user_info,
        help=f"{REPO_HELP} (default: the repository of this checkout's origin)",
    )
    p.add_argument(
        "--tree", action="store_true", help="one document per module under PATH, 10 a call"
    )
    p.add_argument(
        "--resume", metavar="CURSOR", help="continue a --tree run from the cursor it printed"
    )
    p.add_argument(
        "--again",
        action="store_true",
        help="draft even what a person rejected at the same inputs",
    )
    p.add_argument(
        "--replace-edits",
        action="store_true",
        help="draft over a published document people edited",
    )


async def run_from_code(args: argparse.Namespace, agent: Agent) -> int:
    """Draft the path's document, or the next modules of its tree, and print each row."""
    repo = sent_reference(args.repo or _checkout.origin_repo(), cmd="from-code")
    if not repo:
        warn("cli.repo_needed", cmd="from-code")
        return EXIT_FAILED
    body: dict[str, Any] = {
        "repo": repo,
        "path": args.path,
        "tree": args.tree,
        # '' is the repository's trunk, never the token's default namespace
        "namespace": args.namespace or "",
        "cursor": args.resume,
        "again": args.again,
        "replace_edits": args.replace_edits,
    }
    try:
        answer = await agent.call(OP, body)
    except NotFound as e:
        # A server without the op answers its route's plain 404, which names no code.
        if e.detail.get("code"):
            raise
        warn("cli.from_code.not_served")
        return EXIT_FAILED
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return EXIT_OK
    rows = answer.get("documents") or []
    if args.tree:
        _print_rows(rows)
        _print_end(args, answer, repo)
    elif rows:
        _print_one(
            rows[0],
            str(answer.get("namespace") or ""),
            repo_label=str(answer.get("repo") or ""),
            in_trunk=_in_trunk(rows[0]),
        )
    for code in answer.get("degraded") or []:
        key = f"cli.from_code.degraded.{code}"
        if key in CLI_TEXT:
            say(key)
        else:  # a newer server's code
            say("cli.from_code.degraded.other", code=code)
    # The degraded parts were worded above: of the notes, only the fields not applied.
    if ignored := ignored_line(answer):
        print_note_lines([ignored])
    return EXIT_OK


def _in_trunk(row: Mapping[str, Any]) -> bool:
    """Whether a row was written to the repository's trunk: there its address is its path
    (`/` the root); anywhere else the repository, `repo:<id>/` or `<host>/<owner>/<name>/`,
    comes before the path."""
    uri = str(row.get("source_uri") or "")
    rest = next((uri[len(p) :] for p in ADDRESS_PREFIXES if uri.startswith(p)), uri)
    return rest == (str(row.get("path") or "") or "/")


def _publisher(repo_label: str, namespace: str, *, in_trunk: bool) -> str:
    return f"a maintainer of {repo_label}" if in_trunk else f"a writer of {namespace}"


def _print_one(row: Mapping[str, Any], namespace: str, *, repo_label: str, in_trunk: bool) -> None:
    """A draft as four lines: what was drafted, who publishes it, and the commands that
    review and publish it; an unchanged document whose draft still waits as its row, who
    publishes it and the review command; any other as its row."""
    uri, draft_id = str(row.get("source_uri") or ""), str(row.get("draft_id") or "")
    short = draft_id[:ID_CHARS]
    held = {"publisher": _publisher(repo_label, namespace, in_trunk=in_trunk)}
    if row.get("outcome") == "draft":
        say(
            "cli.from_code.one",
            uri=uri,
            namespace=namespace,
            id=short,
            facts=row.get("facts", 0),
            checked=row.get("citations_checked", 0),
            dropped=row.get("citations_dropped", 0),
            purpose=_purpose(row),
        )
        say("cli.from_code.held", **held)
        say("cli.from_code.review", id=short, namespace=namespace, uri=uri)
        say("cli.from_code.publish", id=short, namespace=namespace, uri=uri)
        return
    _print_rows([row])
    if row.get("outcome") == "unchanged" and draft_id:
        say("cli.from_code.held", **held)
        say("cli.from_code.review", id=short, namespace=namespace, uri=uri)


def _print_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    """One line a document: its outcome, its address and what to know of it, the details
    in one column."""
    width = max((len(str(r.get("source_uri") or "")) for r in rows), default=0) + 2
    for r in rows:
        outcome = str(r.get("outcome") or "")
        # A newer server's outcome prints as its own word
        label = CLI_TEXT.get(f"cli.from_code.label.{outcome}", outcome)
        head = f"{label:<{LABEL_WIDTH}} {r.get('source_uri') or ''}"
        text = CLI_TEXT["cli.from_code.row"].format(
            head=head.ljust(LABEL_WIDTH + 1 + width), detail=_detail(r)
        )
        print(line(text.rstrip()))


def _detail(row: Mapping[str, Any]) -> str:
    outcome = row.get("outcome")
    if outcome == "skipped":
        rejected = row.get("rejected") or {}
        return CLI_TEXT["cli.from_code.detail.skipped"].format(
            by=rejected.get("by", ""),
            date=str(rejected.get("at") or "")[:10],
            note=rejected.get("note", ""),
            command=row.get("command", ""),
        )
    if outcome == "edited_since_draft":
        return CLI_TEXT["cli.from_code.detail.edited"].format(command=row.get("command", ""))
    if outcome != "draft":
        return ""
    if str(row.get("source_uri") or "").startswith(INDEX_PREFIX):
        return CLI_TEXT["cli.from_code.detail.index"]
    text = CLI_TEXT["cli.from_code.detail.draft"].format(
        facts=row.get("facts", 0), purpose=_purpose(row)
    )
    cost = float(row.get("cost_usd") or 0)
    return text + (
        CLI_TEXT["cli.from_code.detail.cost"].format(cost=f"{cost:.3f}") if cost > 0 else ""
    )


def _purpose(row: Mapping[str, Any]) -> str:
    return PURPOSE_WORDS.get(str(row.get("purpose_from") or ""), PURPOSE_WORDS["none"])


def _print_end(args: argparse.Namespace, answer: Mapping[str, Any], repo: str) -> None:
    """Why a tree call stopped and the command that goes on, or how many modules are left
    and that command; nothing once the index page was considered. The command names the
    repository as it was sent (`repo`) and repeats the `--namespace` given, which the
    cursor is bound to, and `--again` and `--replace-edits`, which the rest of the tree
    and its index page are drafted with."""
    cursor = answer.get("next_cursor")
    if not cursor:
        return
    namespace = str(answer.get("namespace") or "")
    words = ["loom", "docs", "from-code", args.path, "--tree", "--repo", repo]
    if args.namespace:
        words += ["--namespace", args.namespace]
    if args.again:
        words.append("--again")
    if args.replace_edits:
        words.append("--replace-edits")
    command = shell_command(words, session_words(args), ["--resume", str(cursor)])
    stopped = str(answer.get("stopped") or "")
    if stopped:
        key = f"cli.from_code.stopped.{stopped}"
        if key in CLI_TEXT:
            say(key, n=DRAFTS_MAX[stopped], namespace=namespace)
        say("cli.from_code.stopped_then", namespace=namespace, command=command)
    elif remaining := int(answer.get("remaining") or 0):
        more = "+" if answer.get("remaining_lower_bound") else ""
        say("cli.from_code.left", n=f"{remaining:,}{more}", command=command)
    else:
        say("cli.from_code.index_left", command=command)
