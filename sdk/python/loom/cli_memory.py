"""`loom memory`: write, read and search one namespace's memories, change many at once from
a preview file, make a scoped memory apply everywhere, read and settle user corrections,
read a namespace's memory health, copy a memory into another namespace, and print what a
memory rests on.

  loom memory set deploy-window "Fridays after 16:00" tags=ops
  loom memory get deploy-window
  loom memory search "deploy window" top_k:=5

`loom memory set`, `get` and `search` are `loom call memory.set`, `memory.get` and
`memory.search`: the same `name=value` fields and options, the namespace `--namespace`
names or else the token's default as the server names it, and the operation's answer as
JSON (`loom memory search --help` prints the operation's reference). A first word with
no `=` is the key (`set`: the key, then the value) or the query; a value or query that
holds `=` is sent as `value=...` or `query=...`.

`loom memory apply` previews one change over a set of memories, saves the rows that
would change as a plan file, and applies exactly that file
(`loom memory apply --help`).

`loom memory consolidate` previews the merges of one agent's near-duplicate memories
to a file, and merges the clusters named by their hash
(`loom memory consolidate --help`).

`loom memory apply-everywhere` makes a memory kept for one session, branch or person
apply everywhere, or undoes that (`loom memory apply-everywhere --help`).

`loom memory user-corrections` lists the turns where you corrected a coding agent,
dismisses one, and has a declined offer made again (`loom memory user-corrections --help`).

`loom memory health`, `consolidations` and `extractions` print a namespace's health
report or its out-of-date memories, its consolidation runs and its deferred extraction
batches (`loom memory health --help`).

`loom memory copy` copies one memory into another namespace (`loom memory copy --help`).

`loom memory chain` prints what a memory rests on, or what rests on it, one sentence per
edge (`loom memory chain --help`).

What the server did not apply or could not read is printed on standard error after the
output; with `--json`, only when standard output does not hold the answer, which carries
both.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loom import cli_apply_everywhere, cli_memory_chain, cli_memory_health, cli_user_corrections
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _line, _session, _session_options
from loom.cli_output import print_notes, printed_command, session_words
from loom.errors import NETWORK_ERROR_CODE, BackendUnavailable, Overloaded

APPLY_DOC = """`loom memory apply`: preview one change over a set of memories, save the rows that
would change as a plan file, and apply exactly that file.

  loom memory apply --namespace team --agent bot --tag old --pinned no --verified no \\
      --action expire --expire-ttl-seconds 86400 --reason "old notes" --out plan.jsonl
  loom memory apply --namespace team --from plan.jsonl --apply

The preview form (no `--from`) sends `memory.apply` as a dry run: the server selects the
rows and writes nothing. The first line printed is the totals: how many rows match and
how many of them are pinned, verified (attested for their current content) or carry file
rules. Then one line a row: its status, its key, its marks in brackets, for a `demote`
row its confidence before and after, and, for a refused or failed row, why. No memory's
text is printed. It needs `--agent`, `--action`, `--reason` and one target:

- the selecting flags, at least one: `--tag` (repeat it: every tag named), `--any-tag`
  (repeat it: one of the tags named), `--type`, `--key-prefix`, `--created-before`,
  `--created-after`, `--confidence-lte`, `--source-trace`. The flags given all hold. The
  narrowing flags `--pinned`, `--verified` and `--has-files` take `yes` or `no`: `no`
  leaves the rows that carry the mark out, `yes` keeps only them, and a flag left out
  tests nothing. They select nothing alone;
- `--key`, repeated for each memory, at most 500;
- `--query`, the memories a search finds, with `--min-score` for the least similarity.

`--limit` caps the rows of a filter or a query (default 100, at most 1000); when more
match, the totals line says so and the totals cover the rows listed.

The action's block: `--expire-ttl-seconds` or `--expire-until` for `expire`; `--spec`
with a JSON object for `lock`, `label` and `demote`, and for `expire` in place of its
two flags; `delete` takes none.

`--out FILE` also writes the plan: JSON lines in UTF-8, replacing a file of that name.
The first line is the head: `plan`, `preview_id` (an id drawn for this preview), `org`,
`namespace`, `agent`, `user_id`, `session_id`, `action`, `reason` and the action's
block. Each line after it is one row that would apply: `memory_key`, `version` as
decimal text, and the marks `pinned`, `verified` and `has_files`, which are for the
reader. The file holds no memory's text. Delete a row's line to leave that memory as it
is.

The apply form (`--from FILE`, `-` for standard input) takes the action, the identity,
the reason and the rows from the file, so it takes no other such flag. `--namespace`,
and `--org` or the token's org, must be the file's. Without `--apply` it prints what it
would send and sends nothing. With `--apply` it sends one `memory.apply` that names the
file's rows, each at its version: a row written, pinned, verified or locked since the
preview is refused, not written over. The same file sends the same request, so a
second run within the server's idempotency window prints the first answer, and a later
one reports the rows already changed as refused or unchanged. A new preview is a new
file and a new request, even over rows that did not change.

`--apply` sends a plan file only: the command writes nothing it did not read from one.
`--json` prints the operation's answer and nothing else; with `--from` and no `--apply`
it prints the request `--apply` would send.

Exit 0 when a preview was printed, when `--from` printed what it would send, and when
`--apply` changed every row or left it unchanged. Exit 1 when `--apply` answers a row
refused or failed, when the call is refused or does not answer, and when the flags or
the plan file are refused before a request.
"""

CONSOLIDATE_DOC = """`loom memory consolidate`: preview the merges of one agent's near-duplicate
memories to a file, then merge the clusters named by their hash.

  loom memory consolidate --namespace team --agent bot --out clusters.json
  loom memory consolidate --namespace team --agent bot --out clusters.json \\
      --limit 1000 --similarity-threshold 0.9
  loom memory consolidate --namespace team --agent bot --apply clusters.json
  loom memory consolidate --namespace team --agent bot --apply clusters.json --only <hash>

`--out FILE` sends `memory.consolidate` as a dry run: one model call for each cluster of
near-duplicates found, and nothing is written to memory. The answer is written to FILE
unchanged, replacing a file of that name. The file holds memory text, so only its owner
can read it. One line is printed for each cluster: its hash, how many memories it merges
and the key the merged memory takes; then the totals. The preview reads the agent's
200 newest memories that are at least an hour old and clusters them at a similarity of
0.85; `--limit`, `--min-age-seconds` and `--similarity-threshold` change that.

`--apply FILE` alone prints the file's clusters and sends nothing. With `--only HASH`,
repeated for each cluster and at most 50, it sends those clusters to
`memory.consolidate_apply`, which writes each as previewed with no model call. A cluster
the server did not reach in one call is sent again, until none is left or a call reaches
none of the clusters it was sent. One line is printed for each cluster: its status and
why, its hash, the key that holds the merged memory and how many memories were retired;
then the counts. The command has no form that merges every cluster.

A hash binds the namespace, the agent and the user id of its preview: pass the same
`--agent` and `--user-id` to both forms. `--user-id` defaults to `-`, the agent's
memories that belong to no user.

`--json` prints the operation's answer and nothing else: the preview's, the file's with
`--apply` alone, or each chosen cluster's result.

Exit 0 when a preview was written, when `--apply` listed a file, and when every chosen
cluster is `applied` or `already_applied`. Exit 1 when a chosen cluster was skipped or
failed, when another merge of the same memories is being applied, when the preview
carries no hashes, and when the file, a hash or a flag of the other form is refused
before a request.
"""

OP = "memory.apply"
ACTIONS = ("delete", "expire", "lock", "label", "demote")
# The operation's own bounds on a `keys` and a `rows` target.
MAX_KEYS = 500
MAX_ROWS = 1000
# The flag of each selecting predicate, in the order the help names them.
_SELECTING = (
    ("--tag", "tag", "tags_all"),
    ("--any-tag", "any_tag", "tags_any"),
    ("--type", "type", "memory_type"),
    ("--key-prefix", "key_prefix", "key_prefix"),
    ("--created-before", "created_before", "created_before"),
    ("--created-after", "created_after", "created_after"),
    ("--confidence-lte", "confidence_lte", "confidence_lte"),
    ("--source-trace", "source_trace", "source_trace"),
)
# Each mark of a row: its field, which is also its predicate, and its word in a row's
# brackets.
_MARKS = (("pinned", "pinned"), ("verified", "verified"), ("has_files", "files"))
# The flags `--from` takes none of: what the plan file carries, and the preview's row
# cap and output file.
_FROM_THE_FILE = (
    "agent",
    "action",
    "reason",
    "limit",
    "out",
    "key",
    "query",
    "min_score",
    "user_id",
    "session_id",
    "expire_ttl_seconds",
    "expire_until",
    "spec",
    *(dest for _, dest, _ in _SELECTING),
    *(name for name, _ in _MARKS),
)
ONE_TARGET = "name one target: --key, the filter flags, or --query"
APPLY_NEEDS_FROM = (
    "--apply sends a plan file: preview with --out <file>, then run --from <file> --apply"
)
FROM_ALONE = (
    "--from takes the action, the identity, the reason and the rows from the file: name no other"
)
NO_VERSIONS = "this server's preview carries no versions: a plan cannot be written"
NO_ANSWER = (
    "the call did not answer; run the same command again: it sends the same request, "
    "and rows already changed are reported, not changed twice"
)
EMPTY_PLAN = "the plan holds no row: nothing to send"
# The preview sends its request, so it says what was not written, not what was not sent.
SAVE_HINT = "dry run: nothing was written; add --out <file> to save the plan"


def _limit(text: str) -> int:
    """`--limit`: the row cap of one call, inside the operation's bounds."""
    try:
        limit = int(text)
    except ValueError:
        limit = 0
    if not 1 <= limit <= 1000:
        raise argparse.ArgumentTypeError("takes a whole number from 1 to 1000")
    return limit


def _score(text: str) -> float:
    """`--min-score` and `--similarity-threshold`: a similarity, inside the operation's
    bounds."""
    try:
        score = float(text)
    except ValueError:
        score = -1.0
    if not 0 <= score <= 1:
        raise argparse.ArgumentTypeError("takes a number from 0 to 1")
    return score


def _target_flags(apply: argparse.ArgumentParser) -> None:
    """The flags of the three kinds of target and the row cap."""
    apply.add_argument(
        "--key", action="append", metavar="MEMORY_KEY", help="this memory (repeat: at most 500)"
    )
    apply.add_argument("--query", metavar="TEXT", help="the memories a search for TEXT finds")
    apply.add_argument(
        "--min-score", type=_score, metavar="X", help="with --query: similarity at least X (0..1)"
    )
    apply.add_argument(
        "--tag", action="append", metavar="T", help="rows with this tag (repeat: every tag)"
    )
    apply.add_argument(
        "--any-tag", action="append", metavar="T", help="rows with one of these tags (repeat)"
    )
    apply.add_argument("--type", metavar="MEMORY_TYPE", help="rows of this memory type")
    apply.add_argument("--key-prefix", metavar="P", help="rows whose key starts with P")
    apply.add_argument("--created-before", metavar="TIME", help="rows created before TIME")
    apply.add_argument("--created-after", metavar="TIME", help="rows created at or after TIME")
    apply.add_argument(
        "--confidence-lte", type=float, metavar="X", help="rows whose confidence is at most X"
    )
    apply.add_argument("--source-trace", metavar="TEXT", help="rows with this source trace")
    for flag, what in (
        ("--pinned", "pinned rows"),
        ("--verified", "rows verified for their current content"),
        ("--has-files", "rows that carry file rules"),
    ):
        apply.add_argument(
            flag,
            choices=("yes", "no"),
            help=f"yes: only {what}; no: leave them out (default: not tested)",
        )
    apply.add_argument(
        "--limit",
        type=_limit,
        metavar="N",
        help="at most N rows of a filter or a query (default 100)",
    )


# The operations `loom memory <verb>` calls as `loom call memory.<verb>` (`as_call`): what
# each does, and the fields its first words with no `=` fill, in order.
CALLED: dict[str, tuple[str, tuple[str, ...]]] = {
    "set": ("write one memory: KEY VALUE [name=value ...]", ("memory_key", "value")),
    "get": ("read one memory: KEY [name=value ...]", ("memory_key",)),
    "search": ("search memories: QUERY [name=value ...]", ("query",)),
}


def as_call(words: list[str]) -> list[str] | None:
    """`loom memory <verb> ...` as the `loom call memory.<verb> ...` it runs, each leading
    word with no `=` that is no option filling the verb's next field (`CALLED`). None for
    any other command."""
    if words[:1] != ["memory"] or len(words) < 2 or words[1] not in CALLED:
        return None
    rest = words[2:]
    filled = []
    for name in CALLED[words[1]][1]:
        if not rest or "=" in rest[0] or rest[0].startswith("-"):
            break
        filled.append(f"{name}={rest.pop(0)}")
    return ["call", f"memory.{words[1]}", *filled, *rest]


def add_parser(sub: Any) -> None:
    summary = "preview one change over a set of memories to a plan file, or apply a plan file"
    p = sub.add_parser(
        "memory",
        help=f"write, read and search memories (`loom memory set|get|search`); {summary}; "
        "preview merges of near-duplicates, or merge the clusters named; "
        "make a scoped memory apply everywhere; list, dismiss and undecline user corrections; "
        "print a namespace's health report, consolidation runs and extraction batches; copy "
        "a memory into another namespace; print what a memory rests on",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = p.add_subparsers(dest="memory_command", required=True)
    for verb, (does, _fields) in CALLED.items():
        # Listed here; `loom.cli.main` runs each as `loom call memory.<verb>` (`as_call`).
        commands.add_parser(verb, help=f"{does} (`loom call memory.{verb}`)", add_help=False)
    _consolidate_parser(commands)
    cli_apply_everywhere.add_parser(commands)
    cli_user_corrections.add_parser(commands)
    cli_memory_chain.add_parser(commands)
    cli_memory_health.add_parsers(commands)
    _copy_parser(commands)
    apply = commands.add_parser(
        "apply",
        help=summary,
        description=APPLY_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    apply.add_argument("--namespace", required=True, help="the namespace that holds the memories")
    apply.add_argument("--agent", help="the agent whose memories to select")
    apply.add_argument("--action", choices=ACTIONS, help="what to do to each row")
    apply.add_argument("--reason", help="why; stored with a lock or an expiry")
    _target_flags(apply)
    apply.add_argument(
        "--expire-ttl-seconds", type=int, metavar="N", help="for expire: expire in N seconds"
    )
    apply.add_argument("--expire-until", metavar="TIME", help="for expire: expire at TIME")
    apply.add_argument(
        "--spec",
        metavar="JSON",
        help="the block of lock, label or demote as a JSON object; for expire, in place of "
        "its two flags",
    )
    apply.add_argument("--user-id", help="the end user whose memories to select (default: none)")
    apply.add_argument("--session-id", help="the session whose memories to select (default: none)")
    apply.add_argument(
        "--out", metavar="FILE", help="also write the rows that would apply to FILE, as a plan"
    )
    apply.add_argument(
        "--from",
        dest="plan",
        metavar="FILE",
        help="the plan to apply (`-` reads standard input), in place of every flag it carries",
    )
    apply.add_argument("--json", action="store_true", help="print the operation's answer")
    add_apply_flags(
        apply,
        sends="with --from: send the plan's rows, each at its version",
        dry_run="ask the server which rows the target selects and write nothing; with "
        "--from, print what --apply would send and send nothing",
    )
    _session_options(apply)


def _target(args: argparse.Namespace) -> dict[str, Any]:
    """The one target the flags name; a command that names none, two kinds, or a
    narrowing flag with no selecting flag fails here, before a request."""
    given = {name: getattr(args, dest) for _, dest, name in _SELECTING}
    selected = {name: value for name, value in given.items() if value not in (None, [], "")}
    narrowing = {
        name: getattr(args, name) == "yes" for name, _ in _MARKS if getattr(args, name) is not None
    }
    kinds = (bool(args.key), bool(selected or narrowing), bool(args.query))
    if sum(kinds) != 1 or (narrowing and not selected):
        raise ValueError(ONE_TARGET)
    if args.min_score is not None and not args.query:
        raise ValueError("--min-score applies to --query")
    if args.key:
        if args.limit is not None:
            raise ValueError("--limit applies to the filter flags and --query")
        if len(args.key) > MAX_KEYS:
            raise ValueError(f"--key names at most {MAX_KEYS} memories")
        return {"keys": args.key}
    if args.query:
        scored = {} if args.min_score is None else {"min_score": args.min_score}
        return {"search": {"query": args.query, **scored}}
    return {"filter": {**selected, **narrowing}}


def _block(args: argparse.Namespace) -> dict[str, Any] | None:
    """The action's block, None for `delete`; an action with no usable block fails here,
    before a request."""
    spec: dict[str, Any] | None = None
    if args.spec is not None:
        try:
            given = json.loads(args.spec)
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise ValueError("--spec takes a JSON object")
        spec = given
    expire = {"ttl_seconds": args.expire_ttl_seconds, "until": args.expire_until}
    expire = {name: value for name, value in expire.items() if value is not None}
    if args.action != "expire":
        if expire:
            raise ValueError("--expire-ttl-seconds and --expire-until apply to --action expire")
        if args.action == "delete":
            if spec is not None:
                raise ValueError("--action delete takes no --spec")
            return None
        if spec is None:
            raise ValueError(f"--action {args.action} needs --spec with its block as JSON")
        return spec
    if len(expire) == 2:
        raise ValueError("pass one of --expire-ttl-seconds and --expire-until, not both")
    if spec is not None and expire:
        raise ValueError("--spec replaces --expire-ttl-seconds and --expire-until: pass one form")
    if spec is None and not expire:
        raise ValueError("--action expire needs --expire-ttl-seconds, --expire-until or --spec")
    return expire if spec is None else spec


def body(args: argparse.Namespace) -> dict[str, Any]:
    """The dry run the preview form sends."""
    for flag in ("agent", "action", "reason"):
        if not getattr(args, flag):
            raise ValueError(f"a preview needs --{flag}")
    target = _target(args)
    out: dict[str, Any] = {
        "agent": args.agent,
        "target": target,
        "action": args.action,
        "reason": args.reason,
        "dry_run": True,
    }
    if "keys" not in target:
        out["limit"] = args.limit or 100
    block = _block(args)
    if block is not None:
        out[args.action] = block
    return out


def plan_text(
    args: argparse.Namespace, org: str, request: Mapping[str, Any], answer: Mapping[str, Any]
) -> tuple[str, int]:
    """The plan file of a preview and how many rows it holds: the head, then each row
    the preview answered as `would_apply`, in the answer's order, at its `version_text`.
    Raises ValueError when such a row carries none."""
    head: dict[str, Any] = {
        "plan": OP,
        # Drawn for each preview: the apply's idempotency key is the hash of the file, so
        # a second preview of rows that did not change is another request.
        "preview_id": uuid.uuid4().hex,
        "org": org,
        "namespace": args.namespace,
        "agent": request["agent"],
        "user_id": args.user_id or "-",
        "session_id": args.session_id or "-",
        "action": request["action"],
        "reason": request["reason"],
    }
    if request["action"] in request:
        head[request["action"]] = request[request["action"]]
    lines = [head]
    for row in answer.get("rows") or []:
        if not isinstance(row, Mapping) or row.get("status") != "would_apply":
            continue
        if not row.get("version_text"):
            raise ValueError(NO_VERSIONS)
        marks = {field: bool(row.get(field)) for field, _ in _MARKS}
        lines.append({"memory_key": row["memory_key"], "version": row["version_text"], **marks})
    text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    return text, len(lines) - 1


def _head(where: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a plan's head line that are sent; raises ValueError that starts
    with `where` and says what the line lacks."""
    if entry.get("plan") != OP:
        raise ValueError(f'{where}: not a plan\'s head: it has no "plan": "{OP}"')
    required = ("org", "namespace", "agent", "action", "reason")
    for name in required:
        if not (isinstance(entry.get(name), str) and entry[name]):
            raise ValueError(f"{where}: the head has no `{name}`")
    head = {name: entry[name] for name in required}
    for name in ("user_id", "session_id"):
        value = entry.get(name, "-")
        if not isinstance(value, str):
            raise ValueError(f"{where}: the head's `{name}` is not text")
        head[name] = value or "-"
    action = head["action"]
    if action not in ACTIONS:
        raise ValueError(f"{where}: the head's action is not one of {', '.join(ACTIONS)}")
    if action != "delete":
        if not isinstance(entry.get(action), dict):
            raise ValueError(f"{where}: the head has no `{action}` block")
        head[action] = entry[action]
    return head


def read_plan(name: str, data: bytes) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The head and the rows of a plan file, each row {"memory_key", "version"}. Raises
    ValueError that names the file, and the line at fault, for a file that is not a
    plan or holds more rows than one call takes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{name} is not UTF-8 text") from None
    head: dict[str, Any] | None = None
    rows: dict[str, str] = {}
    # A line ends at a line feed only: JSON takes U+0085, U+2028 and U+2029, where
    # `str.splitlines` also breaks, unescaped inside a key.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        where = f"{name}, line {number}"
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: not a JSON object")
        if head is None:
            head = _head(where, entry)
            continue
        key, version = entry.get("memory_key"), entry.get("version")
        if not (isinstance(key, str) and key):
            raise ValueError(f"{where}: a row needs a `memory_key` as text")
        if not (isinstance(version, str) and version.isascii() and version.isdigit()):
            raise ValueError(f"{where}: a row's `version` is decimal digits in a string")
        if key in rows:
            raise ValueError(f"{where}: its key is on an earlier line")
        rows[key] = version
    if head is None:
        raise ValueError(f"{name} has no head line")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"{name} holds {len(rows)} rows: a plan holds at most {MAX_ROWS}")
    return head, [{"memory_key": key, "version": version} for key, version in rows.items()]


def plan_body(head: Mapping[str, Any], rows: list[dict[str, str]]) -> dict[str, Any]:
    """The one call of `--from FILE --apply`: the head's agent, action, block and reason
    over the file's rows."""
    out: dict[str, Any] = {
        "agent": head["agent"],
        "target": {"rows": rows},
        "action": head["action"],
        "reason": head["reason"],
        "dry_run": False,
    }
    if head["action"] in head:
        out[head["action"]] = head[head["action"]]
    return out


def _row_line(row: Mapping[str, Any]) -> str:
    """One row: its status, its key, its marks in brackets, its confidence before and
    after when the row states both as numbers (a `demote` row does), and why it was
    refused or failed. A key and a detail are their writer's text, printed on one line."""
    marks = [word for field, word in _MARKS if row.get(field)]
    line = f"  {_line(row.get('status'))} {_line(row.get('memory_key'))}"
    if marks:
        line += f" [{', '.join(marks)}]"
    before, after = row.get("confidence"), row.get("confidence_after")
    # A bool is an int in Python and is not a confidence.
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (before, after)):
        line += f" confidence {before:.2f} -> {after:.2f}"
    return line + (f": {_line(row['detail'])}" if row.get("detail") else "")


def _row_lines(answer: Mapping[str, Any]) -> list[str]:
    return [_row_line(row) for row in answer.get("rows") or [] if isinstance(row, Mapping)]


def render(answer: Mapping[str, Any], limit: int) -> list[str]:
    """A preview's answer as lines: the totals, then each row."""
    matched = _line(answer.get("matched", 0))
    protected = answer.get("protected")
    if isinstance(protected, Mapping):
        head = (
            f"{matched} match: {_line(protected.get('pinned', 0))} pinned, "
            f"{_line(protected.get('verified', 0))} verified, "
            f"{_line(protected.get('has_files', 0))} with file rules"
        )
    else:
        # No totals means the marks are not stated, not that no row carries one.
        head = f"{matched} match; this server does not mark protected rows"
    if answer.get("truncated"):
        head += f"; more match than --limit {limit}"
    return [head, *_row_lines(answer)]


def render_written(answer: Mapping[str, Any]) -> list[str]:
    """What an enforcing call did, as lines: each row, then the counts."""
    counts = (("applied", "applied"), ("refused", "refused"), ("unchanged", "noop"))
    did = ", ".join(f"{word} {_line(answer.get(field, 0))}" for word, field in counts)
    return [*_row_lines(answer), f"{did}, failed {_line(answer.get('failed', 0))}"]


def would_send(org: str, head: Mapping[str, Any], rows: list[dict[str, str]]) -> list[str]:
    """What `--from FILE --apply` would send, as lines; the head and the keys are the
    file's text, printed on one line each."""
    first = (
        f"would send: {_line(head['action'])} of {len(rows)} rows in "
        f"{_line(org)}/{_line(head['namespace'])} as agent {_line(head['agent'])} "
        f"(user {_line(head['user_id'])}, session {_line(head['session_id'])}); "
        f"reason: {_line(head['reason'])}"
    )
    return [first, *(f"  {_line(r['memory_key'])} @ {_line(r['version'])}" for r in rows)]


async def _preview(
    args: argparse.Namespace, base_url: str | None, request: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """The dry run's answer and the org it was sent under."""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(
            OP, request, user_id=args.user_id, session_id=args.session_id
        )
        return answer, agent.org


def _run_preview(args: argparse.Namespace, base_url: str | None) -> int:
    """The preview form: one dry run, printed, and with `--out` saved as a plan."""
    if not args.dry_run:
        raise ValueError(APPLY_NEEDS_FROM)
    if args.out == "-":
        raise ValueError("--out takes a file name: the preview's lines go to standard output")
    request = body(args)
    answer, org = asyncio.run(_preview(args, base_url, request))
    lines = render(answer, request.get("limit", 0))
    if args.out is None:
        lines.append(SAVE_HINT)
    else:
        text, count = plan_text(args, org, request, answer)
        Path(args.out).write_bytes(text.encode("utf-8"))
        lines.append(f"wrote {count} rows to {_line(args.out)}")
        apply = ["loom", "memory", "apply", "--namespace", args.namespace]
        apply += ["--from", args.out, "--apply"]
        lines.append(
            "dry run: nothing was written; apply this plan with "
            f"`{printed_command(apply, session_words(args))}`"
        )
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print("\n".join(lines))
        print_notes(answer)
    return 0


async def _apply(args: argparse.Namespace, base_url: str | None, name: str, data: bytes) -> int:
    """The apply form over a plan file's bytes: every check, then what would be sent or,
    with `--apply`, the one call and what it did."""
    head, rows = read_plan(name, data)
    async with _session(args, base_url) as agent:
        theirs, ours = (head["org"], head["namespace"]), (agent.org, args.namespace)
        if theirs != ours:
            raise ValueError(
                f"this plan is for {_line(theirs[0])}/{_line(theirs[1])}, "
                f"not {_line(ours[0])}/{_line(ours[1])}"
            )
        if not rows:
            # With --json, standard output holds JSON or nothing.
            print(EMPTY_PLAN, file=sys.stderr if args.json else sys.stdout)
            return 0
        request = plan_body(head, rows)
        if args.dry_run:
            if args.json:
                print(json.dumps(request, indent=2))
                print(APPLY_HINT, file=sys.stderr)
            else:
                print("\n".join([*would_send(agent.org, head, rows), APPLY_HINT]))
            return 0
        try:
            answer: dict[str, Any] = await agent.call(
                OP,
                request,
                user_id=head["user_id"],
                session_id=head["session_id"],
                # The same file is the same request; an edited file is another.
                idempotency_key=f"plan-{hashlib.sha256(data).hexdigest()}",
            )
        except BackendUnavailable as e:
            if e.code != NETWORK_ERROR_CODE:
                raise
            # The server may have changed rows: the rerun's answer says which.
            print(f"loom memory: {NO_ANSWER}", file=sys.stderr)
            raise
    lines = render_written(answer)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print("\n".join(lines))
        print_notes(answer)
    return 1 if answer.get("refused") or answer.get("failed") else 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory apply`, `consolidate`, `apply-everywhere`, `user-corrections`,
    `chain`, `copy` or one of the readers of `cli_memory_health`; a request that fails
    raises, as every command's does."""
    if args.memory_command in cli_memory_health.COMMANDS:
        return cli_memory_health.run(args, base_url)
    if args.memory_command == "copy":
        return _run_copy(args, base_url)
    if args.memory_command == "consolidate":
        return _run_consolidate(args, base_url)
    if args.memory_command == "apply-everywhere":
        return cli_apply_everywhere.run(args, base_url)
    if args.memory_command == "user-corrections":
        return cli_user_corrections.run(args, base_url)
    if args.memory_command == "chain":
        return cli_memory_chain.run(args, base_url)
    if args.plan is None:
        return _run_preview(args, base_url)
    if any(getattr(args, dest) not in (None, []) for dest in _FROM_THE_FILE):
        raise ValueError(FROM_ALONE)
    if args.plan == "-":
        name, data = "standard input", sys.stdin.buffer.read()
    else:
        name, data = args.plan, Path(args.plan).read_bytes()
    return asyncio.run(_apply(args, base_url, name, data))


# --- `loom memory copy` ---

COPY_OP = "memory.copy_to"
COPY_DOC = """`loom memory copy`: write a live copy of one memory into another namespace now,
with no review. A copy rule (`loom copy-rule`) proposes memories for review instead.

  loom memory copy deploy/runbook --namespace team --to ops
  loom memory copy deploy/runbook --namespace team --to ops --as ops/runbook \\
      --reason "ops runs deploys"

KEY names the memory in `--namespace`, and `--to` the namespace the copy is written into,
under `--as` (default: KEY). The command posts `memory.copy_to`, which needs viewer on the
source and writer on the target. The copy is a new memory that names its source, which is
left as it was; a later change to the source does not reach the copy. `--agent` names the
source's writer, without it the one written last is copied; `--user-id` and `--session-id`
narrow it. `--reason` is kept in the audit row as its hash and length.

`--json` prints the operation's answer.

Exit codes: 0 when the copy was written, 1 when the server refused the call (404
`NOT_FOUND` when the namespace holds no live memory KEY), 2 for a usage error.
"""


def _copy_parser(commands: Any) -> None:
    p = commands.add_parser(
        "copy",
        help="write a live copy of a memory into another namespace now, with no review",
        description=COPY_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("key", metavar="KEY", help="the memory's key")
    p.add_argument("--namespace", required=True, help="the namespace that holds it")
    p.add_argument("--to", required=True, metavar="NS", help="the namespace to copy it into")
    p.add_argument("--as", dest="target_key", metavar="KEY", help="the copy's key (default: KEY)")
    p.add_argument("--reason", help="why; the audit row keeps its hash and length")
    p.add_argument("--agent", help="the source's writer agent (default: the one written last)")
    p.add_argument("--user-id", help="the source's end user (default: none)")
    p.add_argument("--session-id", help="the source's session (default: none)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def _run_copy(args: argparse.Namespace, base_url: str | None) -> int:
    given = {
        "from_user_id": args.user_id,
        "from_session_id": args.session_id,
        "target_key": args.target_key,
        "rationale": args.reason,
    }
    body = {
        "from_namespace": args.namespace,
        "memory_key": args.key,
        "to_namespace": args.to,
        "from_agent": args.agent or "*",
        **{k: v for k, v in given.items() if v is not None},
    }

    async def go() -> dict[str, Any]:
        async with _session(args, base_url) as agent:
            answer: dict[str, Any] = await agent.call(COPY_OP, {"from_org": agent.org, **body})
            return answer

    answer = asyncio.run(go())
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    print(
        f"Copied {_line(args.key)} from {_line(args.namespace)} to "
        f"{_line(answer.get('target_namespace'))} as {_line(answer.get('target_key'))} "
        f"(memory {_line(answer.get('target_memory_id'))})."
    )
    print_notes(answer)
    return 0


# --- `loom memory consolidate` ---

# The most clusters one `memory.consolidate_apply` takes.
MAX_CLUSTERS = 50
# A preview makes one model call for each cluster; an apply ends inside the server's claim.
PREVIEW_TIMEOUT_S = 600.0
APPLY_TIMEOUT_S = 120.0
PREVIEW_COST = (
    "Previewing: one model call for each cluster of near-duplicates found. "
    "Nothing is written to memory."
)
NO_HASHES = "This server's preview carries no hashes, so nothing can be applied from it"
FILE_WITHOUT_HASHES = "the file comes from a server without hashes: preview again"
NOTHING_SENT = "Nothing was sent; name the clusters to merge with --only <hash>"
HASH_BINDS = (
    "A hash binds the namespace, agent and user id of its preview: pass the same ones, "
    "or preview again."
)
NOT_REACHED_HINT = "Run the command again with the clusters not reached."
# The start of the server's refusal while another apply holds the identity's claim.
CLAIM_HELD = "another merge of these memories is being applied"
# What a member of a cluster is sent back as: its text stays in the file.
_MEMBER_FIELDS = ("memory_key", "memory_id", "content_sha256")
# The fields of a dry run a flag of the preview sets, each sent only when given.
_PREVIEW_FIELDS = ("limit", "min_age_seconds", "similarity_threshold")
PREVIEW_FLAGS_ALONE = (
    "--limit, --min-age-seconds and --similarity-threshold are flags of the preview: "
    "use them with --out"
)


def _consolidate_parser(commands: Any) -> None:
    merge = commands.add_parser(
        "consolidate",
        help="preview the merges of an agent's near-duplicates to a file, or merge the "
        "clusters named by hash",
        description=CONSOLIDATE_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    merge.add_argument("--namespace", required=True, help="the namespace that holds the memories")
    merge.add_argument("--agent", required=True, help="the agent whose memories to merge")
    merge.add_argument(
        "--user-id",
        default="-",
        help="the end user whose memories to merge (default: -, those of no user)",
    )
    form = merge.add_mutually_exclusive_group(required=True)
    form.add_argument(
        "--out", metavar="FILE", help="preview the merges and write the answer to FILE"
    )
    form.add_argument(
        "--apply",
        dest="clusters",
        metavar="FILE",
        help="the preview to merge clusters of; with no --only, list them and send nothing",
    )
    merge.add_argument(
        "--only",
        action="append",
        metavar="HASH",
        help="with --apply: merge this cluster, by its full hash (repeat: at most 50)",
    )
    merge.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="with --out: cluster the agent's N newest memories (10 to 1000; default 200)",
    )
    merge.add_argument(
        "--min-age-seconds",
        type=int,
        metavar="N",
        help="with --out: leave out memories written in the last N seconds (default 3600)",
    )
    merge.add_argument(
        "--similarity-threshold",
        type=_score,
        metavar="X",
        help="with --out: the similarity at which two memories may cluster (0 to 1; default 0.85)",
    )
    merge.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(merge)


def _write_owner_only(path: str, text: str) -> None:
    """Replace `path` with `text`, readable and writable by its owner alone."""
    target = Path(path)
    # A file of that name is removed first: opening it would keep its mode.
    target.unlink(missing_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)


def _clusters(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = answer.get("consolidated")
    return [c for c in found if isinstance(c, Mapping)] if isinstance(found, list) else []


def _cluster_lines(clusters: list[Mapping[str, Any]]) -> list[str]:
    """One line a previewed cluster: the hash `--only` takes, its size and its key."""
    return [
        f"{_line(c.get('cluster_hash'))}  {_line(c.get('cluster_size', 0))} memories -> "
        f"{_line(c.get('canonical_key'))}"
        for c in clusters
    ]


def _preview_totals(answer: Mapping[str, Any]) -> str:
    """The last line of a preview: what was previewed and what could not be merged."""
    examined = _line(answer.get("examined", 0))
    clusters = _clusters(answer)
    if not clusters and not answer.get("clusters_found"):
        return f"No near-duplicates among {examined} memories."
    line = (
        f"{len(clusters)} clusters previewed from {examined} memories; "
        f"{_line(answer.get('clusters_failed', 0))} could not be merged"
    )
    if answer.get("clusters_refused_lossy"):
        line += f" ({_line(answer['clusters_refused_lossy'])} because the merge lost a detail)"
    if answer.get("clusters_checks_required"):
        line += (
            f"; {_line(answer['clusters_checks_required'])} left alone because a required "
            "regression suite covers a key"
        )
    return line


def _preview_options(args: argparse.Namespace) -> dict[str, Any]:
    """The fields of the dry run whose flag was given; a flag left out sends nothing, so
    the default is the operation's."""
    given = ((name, getattr(args, name)) for name in _PREVIEW_FIELDS)
    return {name: value for name, value in given if value is not None}


async def _consolidate_preview(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(
            "memory.consolidate",
            {"agent": args.agent, "dry_run": True, **_preview_options(args)},
            user_id=args.user_id,
            timeout_s=PREVIEW_TIMEOUT_S,
        )
        return answer


def _run_consolidate_preview(args: argparse.Namespace, base_url: str | None) -> int:
    """`--out FILE`: one dry run, written to the file as answered and printed."""
    if args.only:
        raise ValueError("--only names clusters of --apply <file>")
    # Checked before the model calls are paid for. The write replaces a symbolic link
    # with the file, so the folder it needs is the link's, not its target's.
    folder = Path(args.out).parent
    if not folder.is_dir():
        raise ValueError(f"--out: the folder of {_line(args.out)} does not exist")
    if Path(args.out).is_dir() or not os.access(folder, os.W_OK | os.X_OK):
        raise ValueError(f"--out: {_line(args.out)} cannot be written")
    print(PREVIEW_COST, file=sys.stderr)
    answer = asyncio.run(_consolidate_preview(args, base_url))
    _write_owner_only(args.out, json.dumps(answer, indent=2, ensure_ascii=False) + "\n")
    clusters = _clusters(answer)
    if any(not c.get("cluster_hash") for c in clusters):
        # Nothing of the answer is printed here, so its notes are, in both modes.
        print_notes(answer)
        print(f"loom memory: {NO_HASHES}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print("\n".join([*_cluster_lines(clusters), _preview_totals(answer)]))
        print_notes(answer)
    return 0


def read_clusters(name: str) -> tuple[dict[str, Any], dict[str, Mapping[str, Any]]]:
    """A cluster file's answer and its clusters by hash. Raises ValueError that names
    the file when it is not a preview's answer or a cluster in it has no hash."""
    try:
        answer = json.loads(Path(name).read_bytes().decode("utf-8"))
    except ValueError:  # bytes that are not UTF-8 raise one too
        raise ValueError(f"{name} is not JSON") from None
    found = answer.get("consolidated") if isinstance(answer, dict) else None
    if not isinstance(found, list):
        raise ValueError(f"{name} is not a preview: it has no `consolidated` list")
    by_hash: dict[str, Mapping[str, Any]] = {}
    for cluster in found:
        if not isinstance(cluster, dict):
            raise ValueError(f"{name} is not a preview: a cluster in it is not an object")
        if not (isinstance(cluster.get("cluster_hash"), str) and cluster["cluster_hash"]):
            raise ValueError(f"{name}: {FILE_WITHOUT_HASHES}")
        by_hash[cluster["cluster_hash"]] = cluster
    return answer, by_hash


def _chosen(
    name: str, by_hash: Mapping[str, Mapping[str, Any]], only: list[str]
) -> list[dict[str, Any]]:
    """The clusters `--only` names, each once and in the order named, as
    `memory.consolidate_apply` takes them. Raises ValueError for a hash the file does
    not hold and for more clusters than one call takes."""
    hashes = list(dict.fromkeys(only))
    for given in hashes:
        if given not in by_hash:
            raise ValueError(f"{name} holds no cluster {_line(given)}")
    if len(hashes) > MAX_CLUSTERS:
        raise ValueError(f"at most {MAX_CLUSTERS} clusters in one call: run again with the rest")
    out = []
    for given in hashes:
        cluster = by_hash[given]
        members = cluster.get("members")
        out.append(
            {
                "cluster_hash": given,
                "canonical_key": cluster.get("canonical_key"),
                "canonical_value": cluster.get("canonical_value"),
                "members": [
                    {field: m.get(field) for field in _MEMBER_FIELDS}
                    for m in (members if isinstance(members, list) else [])
                    if isinstance(m, Mapping)
                ],
            }
        )
    return out


def _not_reached(result: Mapping[str, Any]) -> bool:
    return result.get("status") == "skipped" and result.get("reason") == "not_reached"


async def _send_chosen(
    args: argparse.Namespace,
    base_url: str | None,
    chosen: list[dict[str, Any]],
    results: dict[str, Mapping[str, Any]],
    answers: list[Mapping[str, Any]],
) -> None:
    """Send the chosen clusters, put each one's answer in `results` by its hash and each
    call's answer in `answers`. The clusters a call did not reach are sent again, until
    none is left or a call reaches none of the clusters it was sent."""
    left = chosen
    async with _session(args, base_url) as agent:
        while left:
            answer = await agent.call(
                "memory.consolidate_apply",
                {"agent": args.agent, "clusters": left},
                user_id=args.user_id,
                timeout_s=APPLY_TIMEOUT_S,
                # One attempt: a held claim is reported at once, with its wait.
                retry={"max_attempts": 1},
            )
            answers.append(answer)
            answered = [r for r in answer.get("clusters") or [] if isinstance(r, Mapping)]
            results.update({str(r.get("cluster_hash")): r for r in answered})
            waiting = {str(r.get("cluster_hash")) for r in answered if _not_reached(r)}
            if len(waiting) == len(left):
                return
            left = [c for c in left if c["cluster_hash"] in waiting]
            if left:
                them = "it" if len(left) == 1 else "them"
                print(
                    f"{len(left)} cluster{'' if len(left) == 1 else 's'} not reached in this "
                    f"call: sending {them} again",
                    file=sys.stderr,
                )


def _result_lines(
    chosen: list[dict[str, Any]], results: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """One line for each chosen cluster that has an answer, in the order named, then the
    counts and what to do about the clusters left. A cluster with no summary is named
    by the key it was previewed under."""
    lines, counts = [], {"applied": 0, "already_applied": 0, "skipped": 0, "failed": 0}
    answered = [(c, results[c["cluster_hash"]]) for c in chosen if c["cluster_hash"] in results]
    for cluster, result in answered:
        status, reason = str(result.get("status")), result.get("reason")
        if status in counts:
            counts[status] += 1
        key = result.get("canonical_key") or cluster["canonical_key"]
        lines.append(
            f"{_line(status)}{f' ({_line(reason)})' if reason else ''}: "
            f"{_line(cluster['cluster_hash'])} -> {_line(key)}, "
            f"{len(result.get('retired_keys') or [])} retired"
        )
    lines.append(
        f"applied {counts['applied']}, already applied {counts['already_applied']}, "
        f"skipped {counts['skipped']}, failed {counts['failed']}"
    )
    reasons = {(r.get("status"), r.get("reason")) for _, r in answered}
    if len(answered) == len(chosen) and reasons == {("skipped", "changed")}:
        lines.append(HASH_BINDS)
    if any(_not_reached(r) for _, r in answered):
        lines.append(NOT_REACHED_HINT)
    return lines


def _print_results(
    args: argparse.Namespace,
    chosen: list[dict[str, Any]],
    results: Mapping[str, Mapping[str, Any]],
    answers: list[Mapping[str, Any]],
) -> None:
    """What the calls answered, in the order named, then the notes of those calls, which
    the object `--json` prints does not hold; nothing when none answered."""
    if results and args.json:
        ordered = [results[c["cluster_hash"]] for c in chosen if c["cluster_hash"] in results]
        print(json.dumps({"clusters": ordered}, indent=2, default=str))
    elif results:
        print("\n".join(_result_lines(chosen, results)))
    print_notes(*answers)


def _run_consolidate(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory consolidate`: the preview, the list of a file, or the merge of
    the clusters `--only` names."""
    if args.clusters is None:
        return _run_consolidate_preview(args, base_url)
    # An apply writes each cluster as previewed: refused before the file is read.
    if _preview_options(args):
        raise ValueError(PREVIEW_FLAGS_ALONE)
    answer, by_hash = read_clusters(args.clusters)
    if not args.only:
        if args.json:
            print(json.dumps(answer, indent=2, default=str))
            print(NOTHING_SENT, file=sys.stderr)
        else:
            print("\n".join([*_cluster_lines(list(by_hash.values())), NOTHING_SENT]))
        return 0
    chosen = _chosen(args.clusters, by_hash, args.only)
    results: dict[str, Mapping[str, Any]] = {}
    answers: list[Mapping[str, Any]] = []
    busy: Overloaded | None = None
    try:
        asyncio.run(_send_chosen(args, base_url, chosen, results, answers))
    except Overloaded as e:
        busy = e
    finally:
        # Also when a call fails after another answered: what was merged is printed.
        _print_results(args, chosen, results, answers)
    if busy is not None:
        held = CLAIM_HELD in str(busy.detail.get("message", ""))
        what = CLAIM_HELD if held else "the server is busy"
        print(f"loom memory: {what}; retry in {busy.retry_after_s:g} s", file=sys.stderr)
        return 1
    merged = [results.get(c["cluster_hash"], {}).get("status") for c in chosen]
    return 0 if all(status in ("applied", "already_applied") for status in merged) else 1
