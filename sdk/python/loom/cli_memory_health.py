"""`loom memory health`, `consolidations` and `extractions`: print a namespace's memory
health report or its out-of-date memories, its consolidation runs and its deferred
extraction batches.

  loom memory health --namespace team
  loom memory health --namespace team --window-days 90 top_k=20
  loom memory health --namespace team --out-of-date
  loom memory consolidations --namespace team --limit 100
  loom memory extractions --namespace team --status failed
  loom memory extractions --namespace team queue_id=<id>

`health` prints the report of `memory.health`, which covers every agent and user of the
namespace. Its rows count the live memories: `recalled`, the ones with a recall credit
or an agent's read in the window; `used` and `harmed`, the ones a run reported as used
and as relied on when it ended badly; `silent`, the ones not recalled in the window, and
`silent whole window`, the silent ones older than it; the ones that expire within 7
days; `conflicted`, the ones in a conflict; `out of date`; and `saved outside Loom`, the
share of the coding agents' saves that went to the agent's own memory and not to Loom,
over the sessions closed in the window. Then come the live and recalled counts of each
memory type and the most recalled keys. A row the server did not count is left out.
`--json` carries the rest of the answer: the age buckets, the stored size and the user
corrections of each week, which `loom memory user-corrections list` prints as one total.

`health --out-of-date` lists the memories that name a PR or issue as unfinished that has
since merged or closed, newest event first, at most 50. It reads no window. Under each
memory are two commands: `read it` prints the memory, and `still true` attests the text
of that read once its `content_sha256` stands in place of `<content_sha256>`, which
takes the label off. The list counts only repositories you may read, and names each one
whose checks are off or partial.

`consolidations` prints one line for each merge run, newest first: when it ran, its
status (`written`, `skipped` or `failed`), how many memories it merged, the key and the
id of the memory it wrote, and why it failed, was skipped or left a merged memory live.

`extractions` prints one line for each deferred extraction batch of every agent, newest
first: when it was queued, its status, its id, its agent with its user and session, its
attempts, its messages, the memories written and the first line of its last error. The
last line counts the listed batches that wait and that failed.

`health` and `extractions` take any other field of their operation as `name=value`
after the flags: `loom call memory.health --help` and
`loom call memory.extraction_status --help` list the fields. A field is set by a flag or
by a token, never both, and the namespace by `--namespace` alone.

The fields a server did not apply and the parts of an answer that could not be read are
printed on standard error, after the text. `--json` prints the operation's answer and
nothing else.

Exit 0 when a report or a list was printed, an empty one included. Exit 1 when the
out-of-date list was not computed, because the server is a release behind or could not
read the events, with `--json` too, and when the call is refused or does not answer.
Exit 2 when a flag or a field is refused before a request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from loom import cli_output
from loom.cli_curator import _count, _line, _plural, _session, _session_options
from loom.cli_fields import FieldError, with_flags
from loom.cli_output import _entries, notes

HEALTH_OP = "memory.health"
RUNS_OP = "consolidations.list"
BATCHES_OP = "memory.extraction_status"
COMMANDS = ("health", "consolidations", "extractions")
# The states of a batch `--status` takes, in the order a batch moves through them.
STATUSES = ("pending", "running", "held", "done", "failed")
# The rows a list asks for when no limit is given: sent, so the last line can say when
# the list is as long as it.
PAGE = 50
BEHIND = (
    "this server is a release behind and cannot list out-of-date memories yet. "
    "Try again after the upgrade."
)
UNREAD = "the out-of-date memories could not be read; try again"
# The start of the server's note when it could not read the events.
_EVENTS_UNREAD = "memory.health: events_unread"
SIGN = (
    "Read a memory before you sign it: `still true` attests the text of that read, named "
    "by its content_sha256, and the label goes. One that no longer holds is rewritten "
    "(memory.update_by_id) or deleted (memory.delete)."
)
UNCHECKED = "not every repository is checked"
# The id a run serves when it wrote no memory.
_NIL_ID = "00000000-0000-0000-0000-000000000000"
# The width the labels of the report's rows are padded to: the longest label's.
_LABEL = len("silent whole window")
# The values of an identity field that select nothing.
_ANY = (None, "", "-")


def _parser(commands: Any, name: str, summary: str) -> argparse.ArgumentParser:
    p: argparse.ArgumentParser = commands.add_parser(
        name,
        help=summary,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, help="the namespace to read")
    return p


def add_parsers(commands: Any) -> None:
    """Register `health`, `consolidations` and `extractions` under `loom memory`."""
    health = _parser(
        commands,
        "health",
        "print a namespace's memory health report, or with --out-of-date its out-of-date memories",
    )
    health.add_argument(
        "--window-days",
        type=int,
        metavar="N",
        help="count a memory as silent when it was not recalled in N days (1 to 3650; default 30)",
    )
    health.add_argument(
        "--out-of-date",
        action="store_true",
        help="list the memories that name a PR or issue as unfinished that has since merged "
        "or closed",
    )
    health.set_defaults(tokens_op=HEALTH_OP)
    runs = _parser(
        commands, "consolidations", "list a namespace's consolidation runs, newest first"
    )
    runs.add_argument(
        "--limit", type=int, metavar="N", help="at most N runs (1 to 500; default 50)"
    )
    batches = _parser(
        commands, "extractions", "list a namespace's deferred extraction batches, newest first"
    )
    batches.add_argument("--status", choices=STATUSES, help="only batches in this state")
    batches.add_argument(
        "--limit", type=int, metavar="N", help="at most N batches (1 to 500; default 50)"
    )
    batches.set_defaults(tokens_op=BATCHES_OP)
    for p in (health, runs, batches):
        p.add_argument("--json", action="store_true", help="print the operation's answer")
        _session_options(p)


def _rows(value: object) -> list[Mapping[str, Any]]:
    """The objects of a list the answer holds; none for anything else."""
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _part(answer: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """The object the answer holds under `name`; an empty one for anything else."""
    part = answer.get(name)
    return part if isinstance(part, Mapping) else {}


def _percent(part: object, whole: int = 1) -> str:
    """`part` of `whole` as a whole percentage; 0% of nothing."""
    number = part if isinstance(part, int | float) else 0
    return f"{round(100 * number / whole) if whole else 0}%"


def _flagged(staleness: Mapping[str, Any]) -> str:
    """How many memories are out of date, with `+` when the count is a lower bound."""
    bound = "+" if staleness.get("event_flagged_lower_bound") is True else ""
    return f"{_count(staleness.get('event_flagged'))}{bound}"


def _out_of_date(staleness: Mapping[str, Any]) -> str | None:
    """The value of the report's `out of date` row; None when the answer names no
    repository, so nothing says whether a memory was checked."""
    coverage = _rows(staleness.get("event_coverage"))
    if not coverage:
        return None
    if _count(staleness.get("event_flagged")):
        return f"{_flagged(staleness)}  (--out-of-date lists them)"
    if any(entry.get("state") != "on" for entry in coverage):
        return f"{_flagged(staleness)}  ({UNCHECKED}: --out-of-date says which)"
    return _flagged(staleness)


def _type_lines(types: list[Mapping[str, Any]]) -> list[str]:
    if not types:
        return []
    names = [_line(row.get("memory_type", "")) for row in types]
    width = max(map(len, names))
    return [
        "by type",
        *(
            f"  {name.ljust(width)}  {_count(row.get('live'))} live, "
            f"{_count(row.get('recalled'))} recalled"
            for name, row in zip(names, types, strict=True)
        ),
    ]


def _top_lines(top: list[Mapping[str, Any]]) -> list[str]:
    if not top:
        return []
    return [
        "most recalled",
        *(
            f"  {_line(row.get('memory_key', ''))}  {_line(row.get('memory_type', ''))}  "
            f"recalled {_count(row.get('recall_count'))}, used {_count(row.get('used_count'))}, "
            f"harmed {_count(row.get('harm_count'))}, "
            f"last {_line(row.get('last_recalled_at') or '-')}"
            for row in top
        ),
    ]


def render_health(answer: Mapping[str, Any], namespace: str) -> list[str]:
    """The report as lines: the counts, then each memory type and the most recalled
    keys. A row whose count the answer does not hold is left out, not printed as 0."""
    live = _count(answer.get("live"))
    window = _plural(_count(answer.get("silent_after_days")), "day")
    staleness = _part(answer, "staleness")
    recalled, older = _count(answer.get("recalled_ever")), _count(answer.get("silent_older"))
    rows = [
        ("recalled", f"{recalled} ({_percent(recalled, live)})"),
        ("used", str(_count(answer.get("used_ever")))),
        ("harmed", str(_count(answer.get("harmed_ever")))),
        (
            "silent",
            f"{_count(answer.get('silent'))} ({_percent(answer.get('silent_share'))})  "
            f"not recalled in {window}",
        ),
        (
            "silent whole window",
            f"{older} ({_percent(older, live)})  older than {window} and not recalled in them",
        ),
        ("expiring in 7 days", str(_count(staleness.get("expiring_7d")))),
    ]
    if isinstance(answer.get("conflicted"), int | float):
        rows.append(("conflicted", str(_count(answer["conflicted"]))))
    if (stale := _out_of_date(staleness)) is not None:
        rows.append(("out of date", stale))
    writes = _part(answer, "store_writes")
    if isinstance(writes.get("native_share"), int | float):
        sessions = _plural(_count(writes.get("sessions")), "session")
        share = _percent(writes["native_share"])
        rows.append(("saved outside Loom", f"{share} of the coding agents' saves, over {sessions}"))
    noun = "memory" if live == 1 else "memories"
    return [
        f"{_line(namespace)}: {live} live {noun}, window {window}",
        *(f"  {label.ljust(_LABEL)}  {value}" for label, value in rows),
        *_type_lines(_rows(answer.get("by_type"))),
        *_top_lines(_rows(answer.get("top_recalled"))),
    ]


def _not_listed(answer: Mapping[str, Any]) -> str:
    """Why the answer holds no out-of-date list, "" when it holds one. A server that did
    not apply `events_only` and one that could not read the events both leave the event
    fields at their defaults, which is not an empty list."""
    if "events_only" in _entries(answer, "ignored_args"):
        return BEHIND
    unread = (
        isinstance(entry, str) and entry.startswith(_EVENTS_UNREAD)
        for entry in _entries(answer, "degraded")
    )
    return UNREAD if any(unread) else ""


def _read_where(args: argparse.Namespace, body: Mapping[str, Any]) -> list[str]:
    """The options that make a printed command read where the list was read: the org the
    body names, and the server and the profile when the person gave one."""
    org = body.get("org")
    return cli_output.session_words(args, org=str(org) if org else None)


def _stale_lines(row: Mapping[str, Any], where: Sequence[str]) -> list[str]:
    """One out-of-date memory: its key, the event and its writer, then the command that
    reads it and the one that attests it, each ending with the options of `where`. The
    hash is a placeholder: an attestation names the content of a read the person made."""
    named = f"memory_id={row.get('memory_id', '')}"
    read = cli_output.shell_command(["loom", "call", "memory.get_by_id", named], where)
    # Text after the command's words: a shell quote would change the placeholder.
    sign = cli_output.shell_command(["loom", "call", "memory.verify", named], ())
    sign += f" if_match_sha256=<content_sha256>{cli_output.session_tail(where)}"
    return [
        f"{_line(row.get('memory_key', ''))}  {_line(row.get('phrase', ''))}  "
        f"by {_line(row.get('by') or '-')}",
        _line(f"  read it:     {read}"),
        _line(f"  still true:  {sign}"),
    ]


def render_out_of_date(
    answer: Mapping[str, Any], args: argparse.Namespace, body: Mapping[str, Any]
) -> list[str]:
    """The out-of-date list as lines, from the answer's `staleness` alone: each memory
    with its two commands, then the repositories that are not checked. With no memory,
    one sentence that says whether anything was checked. `body` names the org the
    commands read."""
    staleness = _part(answer, "staleness")
    stale = _rows(staleness.get("event_flagged_rows"))
    coverage = _rows(staleness.get("event_coverage"))
    unchecked = [f"  {_line(c.get('line', ''))}" for c in coverage if c.get("state") != "on"]
    namespace = _line(args.namespace)
    if not stale and not coverage:
        return [f"No memory in {namespace} names a PR or issue in a repository you can read."]
    if not stale and not unchecked:
        return [f"No memory in {namespace} is out of date."]
    if not stale:
        return [f"No memory in {namespace} was found out of date, and {UNCHECKED}:", *unchecked]
    head = f"{_flagged(staleness)} out of date in {namespace}"
    if _count(staleness.get("event_flagged")) > len(stale):
        head += f", showing the newest {len(stale)}"
    where = _read_where(args, body)
    return [
        head,
        *(line for row in stale for line in _stale_lines(row, where)),
        *([f"{UNCHECKED}:", *unchecked] if unchecked else []),
        SIGN,
    ]


def _total(count: int, words: str, limit: object) -> str:
    """The last line of a list: `words`, and, for a list as long as the limit sent,
    that it holds the newest rows and how to read more."""
    return f"the newest {words}; --limit N lists up to 500" if count == limit else words


def _run_line(run: Mapping[str, Any]) -> str:
    line = (
        f"{_line(run.get('ran_at', ''))}  {_line(run.get('status', ''))}  "
        f"{_count(run.get('cluster_size'))} memories"
    )
    if key := run.get("output_memory_key"):
        line += f" -> {_line(key)}"
        if (written := run.get("output_memory_id")) and written != _NIL_ID:
            line += f"  {_line(written)}"
    if reason := run.get("failure_reason"):
        line += f": {_line(reason)}"
    return line


def render_runs(answer: Mapping[str, Any], namespace: str, limit: int) -> list[str]:
    """One line a consolidation run, in the answer's order, then how many."""
    runs = _rows(answer.get("rows"))
    if not runs:
        return [f"No consolidation has run in {_line(namespace)}."]
    return [*map(_run_line, runs), _total(len(runs), _plural(len(runs), "run"), limit)]


def _batch_line(batch: Mapping[str, Any]) -> str:
    who = _line(batch.get("agent", ""))
    for word, field in (("user", "user_id"), ("session", "session_id")):
        if batch.get(field) not in _ANY:
            who += f", {word} {_line(batch[field])}"
    line = (
        f"{_line(batch.get('enqueued_at') or '-')}  {_line(batch.get('status', ''))}  "
        f"{_line(batch.get('queue_id', ''))}  {who}  attempts {_count(batch.get('attempts'))}, "
        f"{_plural(_count(batch.get('message_count')), 'message')}, "
        f"{_count(batch.get('written'))} written"
    )
    # An error is its label and kind on the first line; what follows is not printed.
    error = str(batch.get("last_error") or "").splitlines()
    return f"{line}: {_line(error[0])}" if error else line


def _narrowed(body: Mapping[str, Any]) -> bool:
    """Whether the body asks for less than every batch of the namespace: one state, one
    batch, one user or session, or one agent."""
    return bool(
        body.get("status")
        or body.get("queue_id")
        or body.get("user_id") not in _ANY
        or body.get("session_id") not in _ANY
        or body.get("agent") not in ("", "*")
    )


def render_batches(answer: Mapping[str, Any], namespace: str, body: Mapping[str, Any]) -> list[str]:
    """One line an extraction batch, in the answer's order, then how many and, of them,
    how many wait and how many failed."""
    batches = _rows(answer.get("batches"))
    if not batches and _narrowed(body):
        return ["No extraction batch matches."]
    if not batches:
        return [f"No transcript was queued for extraction in {_line(namespace)}."]
    count = "1 batch" if len(batches) == 1 else f"{len(batches)} batches"
    words = (
        f"{count}: {_count(answer.get('pending'))} waiting, {_count(answer.get('failed'))} failed"
    )
    return [*map(_batch_line, batches), _total(len(batches), words, body.get("limit"))]


def _scope(args: argparse.Namespace) -> dict[str, Any]:
    """The scope the flags name: the namespace, and the org when `--org` was given. Held
    as flags, so no token names another."""
    return {"namespace": args.namespace, **({"org": args.org} if args.org else {})}


def _given(**fields: Any) -> dict[str, Any]:
    """The fields a flag was given for: one left at its parser default is not sent."""
    return {name: value for name, value in fields.items() if value is not None}


def _request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The op a command calls and the body its flags and tokens make. Raises
    `FieldError` for a field set by a flag and by a token."""
    if args.memory_command == "consolidations":
        # The op has no other field its handler reads, so the command takes no token.
        return RUNS_OP, {"limit": PAGE if args.limit is None else args.limit}
    if args.memory_command == "health":
        window, listing = args.window_days, args.out_of_date or None
        flags = _scope(args) | _given(silent_after_days=window, events_only=listing)
        return HEALTH_OP, with_flags(flags, args.token_fields)
    flags = _scope(args) | _given(status=args.status, limit=args.limit)
    body = with_flags(flags, args.token_fields)
    # The session's own agent name would keep the list to the batches of that agent.
    body.setdefault("agent", "*")
    body.setdefault("limit", PAGE)
    return BATCHES_OP, body


def _lines(
    args: argparse.Namespace, answer: Mapping[str, Any], body: Mapping[str, Any]
) -> list[str]:
    """The text of a command's answer."""
    if args.memory_command == "consolidations":
        return render_runs(answer, args.namespace, body["limit"])
    if args.memory_command == "extractions":
        return render_batches(answer, args.namespace, body)
    # The flag and the token ask for the same list.
    if body.get("events_only") is True:
        return render_out_of_date(answer, args, body)
    return render_health(answer, args.namespace)


async def _call(
    args: argparse.Namespace, base_url: str | None, op: str, body: Mapping[str, Any]
) -> dict[str, Any]:
    """The answer of one call of `op` with the stored session."""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(op, body)
        return answer


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory health`, `consolidations` or `extractions`. A field set by a flag
    and by a token is exit 2 before any request; a request that fails raises, as every
    command's does."""
    command = args.memory_command
    try:
        op, body = _request(args)
    except FieldError as e:
        print(f"loom memory {command}: {e}", file=sys.stderr)
        return 2
    answer = asyncio.run(_call(args, base_url, op, body))
    # A list the server did not compute is not an empty one: none of it is printed.
    asked = op == HEALTH_OP and body.get("events_only") is True
    failure = _not_listed(answer) if asked else ""
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif not failure:
        print("\n".join(_lines(args, answer, body)))
    # After the text, and on standard error: a script reads the text alone.
    sys.stdout.flush()
    if failure:
        print(f"loom memory {command}: {failure}", file=sys.stderr)
    # With `--json` the answer printed holds its own notes.
    for note in [] if args.json else notes(answer):
        print(note, file=sys.stderr)
    return 1 if failure else 0
