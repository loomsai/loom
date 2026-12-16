"""`loom tasks`: list the tasks of an inbox or the ones you posted, read one, and accept,
complete, dismiss or reassign it.

  loom tasks list --namespace support --inbox support-reviews
  loom tasks list --namespace support --posted-by-me --status done --status failed
  loom tasks list --namespace support --inbox support-reviews kinds=namespace_reminder
  loom tasks show <task_id> --namespace support --history
  loom tasks accept <task_id> --namespace support --priority 2
  loom tasks complete <task_id> --namespace support --outcome '{"issue_url": "https://..."}'
  loom tasks dismiss <task_id> --namespace support --reason "Read on Monday."
  loom tasks reassign <task_id> --namespace support --to billing --reason "Billing owns it."
  loom tasks inboxes --namespace support --everywhere

`--namespace` is the namespace you act from: the server checks your role on it, and
then checks you on the namespace that owns the task's inbox. `list`, `show` and
`inboxes` need the viewer role. `accept`, `complete`, `dismiss` and `reassign` need the
writer role on the namespace that owns the task's inbox; anyone else is answered as for
a task that does not exist. The poster of a task may not accept it.

`list` prints one line a task, in the order `task.list` serves them (by priority, then
oldest first): its id, its status (`blocked on <who>` when a blocked task names who must
act), its inbox, its deadline (`-` for none), how long ago it was posted and its title.
It names an inbox (`--inbox`) or lists the tasks you posted anywhere in the org
(`--posted-by-me`). It prints the unfinished tasks (triage, todo, in_progress, blocked
and deferred) unless `--status`, which repeats, or `--all` says otherwise. Every other
field of the op is written `name=value` after the flags, as `loom call` writes them
(`kinds=namespace_reminder`, `owner=<agent>`, `newest_first=true`), and
`loom call task.list --help` lists them. A field a flag set is not given again as
`name=value`, and `inbox`, `posted_by` and `owner` are not given together with
`posted_by_me`, which lists your posts whatever they say. A last line says when more
match than were listed.

`show` prints one task: its status and reason, its title, kind, inbox, priority and
disclosure, who posted it and who changed it last, the claim of a task in progress, its
dates, its brief and its outcome, and with `--history` one line an event, oldest first.
A weekly reminder (kind `namespace_reminder`) prints its brief as lines: the week and
the namespace, the counts of what waits, the accounts that should act and the address of
the page that lists the items. The counts are those of the moment the reminder was
posted. A reminder is closed with `dismiss`; it is not completed or reassigned.

`accept` moves a task in triage to todo, with a priority (`--priority`) and a note
(`--note`) when given.

`complete` finishes a task as done. It reads the task, claims a todo task for a day and
completes it with the fence of that claim. A task already in progress, also one an agent
holds, is completed with the fence read, and the line printed names the holder.
`--outcome` is the result as a JSON object: as text, as `@file` or as `@-` for standard
input. `--note` is free text. When another claimant takes the task between the calls,
nothing is completed, nothing is sent again and the command says so. When the call that
completes fails after this run's claim, the command says to run it again: a refused call
leaves the task in progress under that claim, and a call that got no answer may have
completed it.

`dismiss` closes a task in any unfinished status as `wont_do`, with `--reason`; this is
how a weekly reminder is closed. `reassign` cancels a task and posts its copy to another
inbox (`--to`), with `--reason`, and prints both.

`inboxes` lists the inboxes the namespace owns, and with `--everywhere` also the inboxes
of the org you may post to. With `--everywhere` the operation reads the org's inboxes in
name order up to `--limit` (its own default when not given) and keeps yours among them,
so an org with more inboxes than that lists only some: raise `--limit`.

Every write is sent at once and prints the new state. `--json` prints the operation's
answer: for `complete` the answer of the call that completes, and for `show --history`
the task's answer with the events under `events`.

Exit 0 when a listing was printed, also an empty one, when a task was printed and when a
write was made. Exit 1 when no task you can read has the id, when another claimant took
the task, and when the server refused the call or the call failed. Exit 2 for a usage
error, before any request.

Posting a task is `loom call task.create`, registering an inbox is
`loom call inbox.register` and its poster rules are `loom call inbox.policy_set`;
`loom call --list task.` lists every other move of a task.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from loom import cli_fields, cli_output
from loom.cli_curator import _count, _line, _plural, _session, _session_options
from loom.cli_proposals import _age
from loom.errors import LoomError

LIST_OP = "task.list"
GET_OP = "task.get"
HISTORY_OP = "task.history"
ACCEPT_OP = "task.accept"
CLAIM_OP = "task.claim"
COMPLETE_OP = "task.complete"
WONT_DO_OP = "task.wont_do"
REASSIGN_OP = "task.reassign"
INBOXES_OP = "inbox.list"

# Every status of a task, in the server's order.
STATUSES = (
    "triage",
    "todo",
    "in_progress",
    "blocked",
    "deferred",
    "done",
    "wont_do",
    "failed",
    "cancelled",
)
# The statuses of an unfinished task: what `list` prints unless told otherwise.
OPEN_STATUSES = ("triage", "todo", "in_progress", "blocked", "deferred")
# The lease of a person's claim, the dashboard's: a day, the longest the op takes.
PERSON_LEASE_SECONDS = 86_400
# The most events `task.history` serves in one call.
HISTORY_LIMIT = 1000
# The columns the text of `list` prints, so the op's statement reads no brief.
LIST_FIELDS = ("task_id", "status", "blocked_on", "inbox", "title", "deadline", "created_at")
# The kind of a weekly reminder, whose brief `show` prints as lines.
REMINDER_KIND = "namespace_reminder"
# The two `waiting` keys of a reminder's brief that print as one line: the number of
# sources with withheld copies and the time the first copy is deleted, in epoch seconds.
SOURCES_WITHHELD = "sources_withheld"
SOURCES_DELETE_AT = "sources_delete_at"
# The refusals that say another claimant holds the task: of the claim, and of a write
# whose fence is no longer the task's.
LOST_FENCE = ("TASK_ALREADY_CLAIMED", "TASK_FENCE_STALE")

_NOT_CLAIMABLE = "TASK_NOT_CLAIMABLE"
_NOT_FOUND = "no task you can read has this id"
_NO_UNFINISHED = "No unfinished task matches the filters; --all lists the finished ones too."
_NO_TASK = "No task matches the filters."
_MORE = "more match than were listed: narrow the filters or raise --limit"
_NO_INBOX = "No inbox is owned by this namespace; --everywhere lists the ones you may post to."
_NO_INBOX_ANYWHERE = "No inbox is owned by this namespace or takes your posts."
_OUTCOME_USAGE = """--outcome is a JSON object, such as '{"issue_url": "https://..."}'"""
# The facts of a task `show` prints only when the task holds them: label, field.
_WHEN_SET = (
    ("due", "deadline"),
    ("not before", "not_before"),
    ("resumes", "resume_at"),
    ("parent", "parent_task_id"),
    ("origin", "origin"),
)


def _subcommand(actions: Any, name: str, help: str) -> argparse.ArgumentParser:
    """One subcommand with the options every one takes."""
    p: argparse.ArgumentParser = actions.add_parser(
        name,
        help=help,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--namespace",
        required=True,
        metavar="NS",
        help="the namespace you act from; the server checks your role on it",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    return p


def _task_id(p: argparse.ArgumentParser) -> None:
    p.add_argument("task_id", metavar="TASK_ID", help="the task's id")


def _list_parser(actions: Any) -> None:
    p = _subcommand(actions, "list", "the tasks of an inbox or the ones you posted, one line each")
    p.set_defaults(tokens_op=LIST_OP)
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--inbox", metavar="NAME", help="list the tasks of this inbox")
    which.add_argument(
        "--posted-by-me", action="store_true", help="list the tasks you posted, in any inbox"
    )
    statuses = p.add_mutually_exclusive_group()
    statuses.add_argument(
        "--status",
        action="append",
        choices=STATUSES,
        help="list only the tasks in this status (repeatable; default: the unfinished ones)",
    )
    statuses.add_argument("--all", action="store_true", help="list the finished tasks too")
    p.add_argument(
        "--limit", type=int, metavar="N", help="list at most N (default: the operation's)"
    )


def _show_parser(actions: Any) -> None:
    p = _subcommand(actions, "show", "one task, a weekly reminder with its counts as lines")
    _task_id(p)
    p.add_argument("--history", action="store_true", help="also print the task's events")


def _accept_parser(actions: Any) -> None:
    p = _subcommand(actions, "accept", "move a task in triage to todo")
    _task_id(p)
    p.add_argument(
        "--priority", type=int, choices=(1, 2, 3, 4), help="the priority to accept it with"
    )
    p.add_argument("--note", metavar="TEXT", help="free text stored with the event")


def _complete_parser(actions: Any) -> None:
    p = _subcommand(actions, "complete", "finish a task as done, claiming it first when needed")
    _task_id(p)
    p.add_argument(
        "--outcome",
        metavar="JSON",
        help="the result as a JSON object; @file reads it from a file, @- from standard input",
    )
    p.add_argument("--note", metavar="TEXT", help="free text stored with the event")


def _dismiss_parser(actions: Any) -> None:
    p = _subcommand(actions, "dismiss", "close a task as wont_do, with a reason")
    _task_id(p)
    p.add_argument("--reason", required=True, metavar="TEXT", help="why, stored with the task")


def _reassign_parser(actions: Any) -> None:
    p = _subcommand(actions, "reassign", "cancel a task and post its copy to another inbox")
    _task_id(p)
    p.add_argument(
        "--to", dest="to_inbox", required=True, metavar="INBOX", help="the inbox that takes it"
    )
    p.add_argument("--reason", required=True, metavar="TEXT", help="why, stored with both tasks")


def _inboxes_parser(actions: Any) -> None:
    p = _subcommand(actions, "inboxes", "the inboxes a namespace owns, one line each")
    p.add_argument(
        "--everywhere",
        action="store_true",
        help="also list the inboxes of the org you may post to",
    )
    p.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="read at most N inboxes in name order, with --everywhere of the whole org "
        "(default: the operation's)",
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "tasks",
        help="list the tasks of an inbox or the ones you posted, read, accept, complete, "
        "dismiss or reassign one",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    _list_parser(actions)
    _show_parser(actions)
    _accept_parser(actions)
    _complete_parser(actions)
    _dismiss_parser(actions)
    _reassign_parser(actions)
    _inboxes_parser(actions)


def _given(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The fields a flag was given for: one left at its parser default is not sent."""
    return {
        name: value for name, value in fields.items() if value is not None and value is not False
    }


def _mapping(value: object) -> Mapping[str, Any]:
    """`value` when it is an object; an empty one for anything else."""
    return value if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    """`value` when it is text; "" for anything else."""
    return value if isinstance(value, str) else ""


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    """Rows as lines: cells joined by two spaces, each column but the last as wide as its
    widest cell."""
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    widths[-1] = 0
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _status(task: Mapping[str, Any]) -> str:
    """A task's status; `blocked on <who>` for a blocked task that names who must act."""
    if task.get("status") == "blocked" and task.get("blocked_on"):
        return f"blocked on {_line(task['blocked_on'])}"
    return _line(task.get("status") or "-")


def render_list(answer: Mapping[str, Any], *, unfinished: bool) -> str:
    """The listing as lines, one a task in the answer's order, then a line when more
    match than were listed. `unfinished` says the command chose the statuses itself."""
    rows = [row for row in answer.get("tasks") or [] if isinstance(row, Mapping)]
    if rows:
        lines = _table(
            [
                (
                    _line(row.get("task_id") or "-"),
                    _status(row),
                    _line(row.get("inbox") or "-"),
                    _line(row.get("deadline") or "-"),
                    _age(row.get("created_at")),
                    _line(row.get("title") or "-"),
                )
                for row in rows
            ]
        )
    else:
        lines = [_NO_UNFINISHED if unfinished else _NO_TASK]
    if answer.get("truncated"):
        lines.append(_MORE)
    return "\n".join(lines)


def _fact(label: str, value: object) -> str:
    """One labelled line of `show`, its value on one terminal line."""
    return f"  {label:<14}{_line(value)}"


def _when(at: object) -> str:
    """A time as served, with how long ago it was."""
    return f"{at or '-'} ({_age(at)} ago)"


def _object_lines(label: str, held: object) -> list[str]:
    """A brief or an outcome: the label, then one line a key in the object's order. A
    text prints as it is, its further lines indented under the first; any other value
    prints as JSON. Nothing for an object with no key."""
    lines = []
    for key, value in _mapping(held).items():
        if isinstance(value, str):
            first, *rest = value.splitlines() or [""]
        else:
            first = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
            rest = []
        lines.append(f"    {_line(key)}: {_line(first)}")
        lines += [f"      {_line(row)}" for row in rest]
    return [f"  {label}", *lines] if lines else []


def _count_lines(counts: Mapping[str, Any], skip: Sequence[str]) -> list[str]:
    """`<key>: <n>` for each count above zero, in the object's order, the key written
    with a space for each `_`; the keys of `skip` left out."""
    return [
        f"{_line(key).replace('_', ' ')}: {_count(n)}"
        for key, n in counts.items()
        if key not in skip and _count(n) > 0
    ]


def _deletion(at: object) -> str:
    """What the sources line adds for the time the first withheld copy is deleted, in
    epoch seconds; "" for a value that names no time."""
    if isinstance(at, bool) or not isinstance(at, int | float) or not at > 0:
        return ""
    try:
        due = datetime.fromtimestamp(at, UTC)
    except (OverflowError, OSError, ValueError):
        return ""
    return f", first deletion due {due:%Y-%m-%d %H:%M} UTC"


def _should_act(brief: Mapping[str, Any]) -> list[str]:
    """The accounts a reminder names, each with its number of items, then how many more
    it counted; nothing when it names none."""
    responsible = brief.get("responsible")
    named = [
        entry
        for entry in (responsible if isinstance(responsible, list) else [])
        if isinstance(entry, Mapping) and _text(entry.get("account"))
    ]
    if not named:
        return []
    lines = ["should act"]
    lines += [
        f"  {_line(entry['account'])}  {_plural(_count(entry.get('items')), 'item')}"
        for entry in named
    ]
    more = _count(brief.get("more_accounts"))
    return [*lines, f"  and {more} more"] if more > 0 else lines


def reminder_lines(brief: object) -> list[str]:
    """A weekly reminder's brief as lines, each safe to print: the week and the
    namespace, the server's sentence, one line a count above zero (the stewardship
    states, the items nobody can act on, what else waits, the sources with withheld
    copies), the accounts that should act and the address of the page that lists the
    items. A part that is missing or of another type reads as empty."""
    held = _mapping(brief)
    stewardship, waiting = _mapping(held.get("stewardship")), _mapping(held.get("waiting"))
    week, namespace = _text(held.get("week")), _text(held.get("namespace"))
    about = f"week {_line(week or '-')}, about {_line(namespace or '-')}"
    lines = [f"{about}; counted when it was posted"]
    if _text(held.get("objective")):
        lines.append(_line(held["objective"]))
    counts = _count_lines(stewardship, ("nobody_to_act",))
    nobody = _count(stewardship.get("nobody_to_act"))
    if nobody > 0:
        counts.append(f"nobody to act: {nobody}")
    counts += _count_lines(waiting, (SOURCES_WITHHELD, SOURCES_DELETE_AT))
    withheld = _count(waiting.get(SOURCES_WITHHELD))
    if withheld > 0:
        due = _deletion(waiting.get(SOURCES_DELETE_AT))
        counts.append(f"sources with withheld copies: {withheld}{due}")
    lines += counts or ["no count"]
    lines += _should_act(held)
    if _text(held.get("url")):
        lines.append(_line(held["url"]))
    return lines


def render_task(task: Mapping[str, Any]) -> list[str]:
    """One task as lines: its id, then one line a fact, the facts a task may lack only
    when it holds them, then its brief (a weekly reminder's as its counts) and its
    outcome."""
    reason = f": {task['reason']}" if task.get("reason") else ""
    poster = task.get("from_subject") or task.get("from_agent") or "-"
    actor = f" by {task['last_actor']}" if task.get("last_actor") else ""
    owned = f"{task.get('inbox') or '-'}, owned by namespace {task.get('namespace') or '-'}"
    lines = [
        _line(task.get("task_id") or "-"),
        _fact("status", f"{_status(task)}{reason}"),
        _fact("title", task.get("title") or "-"),
        _fact("kind", task.get("kind") or "-"),
        _fact("inbox", owned),
        _fact("priority", task.get("priority", "-")),
        _fact("disclosure", task.get("disclosure") or "-"),
        _fact("posted", f"{_when(task.get('created_at'))} by {poster}"),
        _fact("last change", f"{_when(task.get('updated_at'))}{actor}"),
    ]
    if task.get("status") == "in_progress":
        lease = f"lease until {task.get('lease_until') or '-'}"
        claim = f"fence {task.get('fence', '-')}, attempt {task.get('attempt', '-')}"
        lines.append(_fact("owner", f"{task.get('owner') or '-'}, {lease}, {claim}"))
    lines += [_fact(label, task[name]) for label, name in _WHEN_SET if task.get(name)]
    if task.get("kind") == REMINDER_KIND:
        first, *rest = reminder_lines(task.get("brief"))
        lines += [_fact("reminder", first), *(f"    {row}" for row in rest)]
    else:
        lines += _object_lines("brief", task.get("brief"))
    return lines + _object_lines("outcome", task.get("outcome"))


def _history_lines(events: Sequence[Any]) -> list[str]:
    """The events of a task as lines under `history`, in the answer's order: the time,
    the event, the status it moved the task to (`-` for none), who made it, then its
    reason and its note."""
    rows = []
    for event in events:
        if not isinstance(event, Mapping):
            continue
        moved = event.get("to_status") != event.get("from_status")
        said = "; ".join(_line(event[name]) for name in ("reason", "note") if event.get(name))
        rows.append(
            (
                _line(event.get("ts") or "-"),
                _line(event.get("event") or "-"),
                _line((event.get("to_status") if moved else "") or "-"),
                _line(event.get("actor") or event.get("agent") or "-"),
                said,
            )
        )
    if not rows:
        return ["  history", "    no event"]
    return ["  history", *(f"    {row}" for row in _table(rows))]


def _state_line(task: object, was: str = "") -> str:
    """The state a write left a task in: its status, id and inbox, `was` (what the write
    replaced), then its title."""
    held = _mapping(task)
    where = f"{_line(held.get('task_id') or '-')} in {_line(held.get('inbox') or '-')}"
    return f"{_status(held)}: {where}{was}  {_line(held.get('title') or '-')}"


def render_inboxes(answer: Mapping[str, Any], *, everywhere: bool) -> str:
    """The inboxes as lines, one each in the answer's order: its name, the agent and the
    namespace that own it, and the first line of its description."""
    rows = [row for row in answer.get("inboxes") or [] if isinstance(row, Mapping)]
    if not rows:
        return _NO_INBOX_ANYWHERE if everywhere else _NO_INBOX
    return "\n".join(
        _table(
            [
                (
                    _line(row.get("inbox") or "-"),
                    f"agent {_line(row.get('owner_agent') or '-')}",
                    f"namespace {_line(row.get('owner_namespace') or '-')}",
                    _line(next(iter(_text(row.get("description")).splitlines()), "")),
                )
                for row in rows
            ]
        )
    )


def _print(
    args: argparse.Namespace, answer: Mapping[str, Any], text: str, *more: Mapping[str, Any]
) -> int:
    """Print what a command answers and exit 0: with `--json` `answer` unchanged; else
    `text`, then on standard error what the server did not apply and what is missing, for
    `answer` and for each answer of `more`."""
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    print(text)
    # After the text, and on standard error: a script reads the text alone.
    sys.stdout.flush()
    for read in (answer, *more):
        for note in cli_output.notes(read):
            print(note, file=sys.stderr)
    return 0


def _call(
    args: argparse.Namespace, base_url: str | None, op: str, body: Mapping[str, Any]
) -> dict[str, Any]:
    """The answer of one call of `op` with the stored session."""

    async def go() -> dict[str, Any]:
        async with _session(args, base_url) as agent:
            answer: dict[str, Any] = await agent.call(op, body)
            return answer

    return asyncio.run(go())


def _found(answer: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The task of a `task.get` answer; None when it holds none."""
    task = answer.get("task")
    return task if answer.get("found") and isinstance(task, Mapping) else None


def _missing(args: argparse.Namespace) -> int:
    """The one line for an id that is not found and for one the caller may not read:
    the op answers both the same."""
    print(f"loom tasks {args.action}: {_NOT_FOUND}", file=sys.stderr)
    return 1


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    flags = {
        "namespace": args.namespace,
        "org": args.org or None,
        "inbox": args.inbox,
        "posted_by_me": args.posted_by_me,
        "statuses": args.status,
        "limit": args.limit,
    }
    body = cli_fields.with_flags(_given(flags), args.token_fields)
    # With posted_by_me the op lists the caller's posts and ignores these three.
    if body.get("posted_by_me"):
        if body.get("inbox"):
            raise cli_fields.FieldError("inbox and posted_by_me are both set; give one")
        for name in ("posted_by", "owner"):
            if body.get(name):
                raise cli_fields.FieldError(
                    f"{name} filters the tasks of an inbox and posted_by_me ignores it; "
                    f"drop {name} or name an inbox"
                )
    # The op orders by priority, then oldest first: with every status an inbox with
    # history would list its oldest finished tasks first.
    unfinished = "statuses" not in body and not args.all
    if unfinished:
        body["statuses"] = list(OPEN_STATUSES)
    if not args.json:
        body.setdefault("fields", list(LIST_FIELDS))
    answer = _call(args, base_url, LIST_OP, body)
    return _print(args, answer, render_list(answer, unfinished=unfinished))


async def _read(
    args: argparse.Namespace, base_url: str | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The `task.get` answer and, with `--history`, the `task.history` answer of a task
    that was found, in one session."""
    async with _session(args, base_url) as agent:
        got: dict[str, Any] = await agent.call(GET_OP, {"task_id": args.task_id})
        if not args.history or _found(got) is None:
            return got, None
        asked = {"task_id": args.task_id, "limit": HISTORY_LIMIT}
        history: dict[str, Any] = await agent.call(HISTORY_OP, asked)
        return got, history


def _show(args: argparse.Namespace, base_url: str | None) -> int:
    got, history = asyncio.run(_read(args, base_url))
    task = _found(got)
    if task is None:
        return _missing(args)
    lines = render_task(task)
    if history is None:
        return _print(args, got, "\n".join(lines))
    listed = history.get("events")
    events = listed if isinstance(listed, list) else []
    code = _print(
        args, {**got, "events": events}, "\n".join(lines + _history_lines(events)), history
    )
    if len(events) >= HISTORY_LIMIT:
        # The answer has no field that says it was cut.
        print(
            f"loom tasks show: the first {HISTORY_LIMIT} events are listed; the task may have more",
            file=sys.stderr,
        )
    return code


def _accept(args: argparse.Namespace, base_url: str | None) -> int:
    body = _given({"task_id": args.task_id, "priority": args.priority, "note": args.note})
    answer = _call(args, base_url, ACCEPT_OP, body)
    return _print(args, answer, _state_line(answer.get("task")))


def _fence(task: object) -> int | None:
    """The fence `task` holds; None when it holds none."""
    fence = _mapping(task).get("fence")
    return fence if isinstance(fence, int) and not isinstance(fence, bool) else None


def _taken(args: argparse.Namespace, e: LoomError) -> None:
    """Say that another claimant holds the task, with its name when the refusal has it."""
    owner = e.detail.get("owner")
    who = f" ({_line(owner)})" if owner else ""
    show = ["loom", "tasks", "show", args.task_id, "--namespace", args.namespace]
    print(
        f"loom tasks complete: the task was taken by another claimant{who} before it could be "
        "completed; nothing was completed. Run "
        f'"{cli_output.printed_command(show, cli_output.session_words(args))}" '
        "to see who holds it.",
        file=sys.stderr,
    )


async def _claim(agent: Any, args: argparse.Namespace, task: Mapping[str, Any]) -> int | None:
    """Claim the task read for a day: the fence the claim answered, or None when another
    claimant won it. Any status but `in_progress` is sent: the server decides which it
    claims, and its refusal is raised."""
    asked = {"task_id": args.task_id, "lease_seconds": PERSON_LEASE_SECONDS}
    try:
        held = await agent.call(CLAIM_OP, asked)
    except LoomError as e:
        if e.code in LOST_FENCE:
            _taken(args, e)
            return None
        if e.code == _NOT_CLAIMABLE and task.get("kind") == REMINDER_KIND:
            # The refusal names `task.unblock`, and an unblocked reminder is one an
            # agent's pull claims.
            dismiss = ["loom", "tasks", "dismiss", args.task_id, "--namespace", args.namespace]
            dismiss += ["--reason", "TEXT"]
            print(
                "loom tasks complete: a weekly reminder is not completed; close it with "
                f'"{cli_output.printed_command(dismiss, cli_output.session_words(args))}"',
                file=sys.stderr,
            )
        raise
    fence = _fence(_mapping(held).get("task"))
    if fence is None:
        # The task is now in progress under this run's claim, and its next read holds
        # the fence.
        raise ValueError(
            "the claim's answer holds no fence; run the command again to complete the task"
        )
    return fence


async def _claim_then_complete(
    args: argparse.Namespace, base_url: str | None, outcome: Mapping[str, Any] | None
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
    """The task as read and the answer of `task.complete`, in one session: no task when
    none the caller can read has the id, and no answer when another claimant holds the
    task. Neither case is sent again."""
    async with _session(args, base_url) as agent:
        task = _found(await agent.call(GET_OP, {"task_id": args.task_id}))
        if task is None:
            return None, None
        claimed = task.get("status") != "in_progress"
        if claimed:
            fence = await _claim(agent, args, task)
            if fence is None:
                return task, None
        else:
            fence = _fence(task)
            if fence is None:
                # No fence is guessed: without the one read, no complete is sent.
                raise ValueError("the task read holds no fence; nothing was completed")
        # Agent `-` is the owner side: it completes a task another agent holds, and the
        # fence still has to be the current one.
        body = {"task_id": args.task_id, "fence": fence, "agent": "-"}
        body |= _given({"outcome": outcome, "note": args.note})
        try:
            answer: dict[str, Any] = await agent.call(COMPLETE_OP, body)
        except LoomError as e:
            if e.code in LOST_FENCE:
                _taken(args, e)
                return task, None
            if claimed:
                # A call that got no answer may have completed the task, so the line
                # does not say that it was not.
                print(
                    "loom tasks complete: this run claimed the task and the call that "
                    "completes it failed; run the command again to complete it",
                    file=sys.stderr,
                )
            raise
        return task, answer


def _complete(args: argparse.Namespace, base_url: str | None) -> int:
    outcome = None
    if args.outcome is not None:
        # Read before any request, as the field's JSON token is: text, @file or @-.
        try:
            outcome = cli_fields.build_body(COMPLETE_OP, [f"outcome:={args.outcome}"])["outcome"]
        except cli_fields.FieldError as e:
            print(f"loom tasks complete: {e}", file=sys.stderr)
        if not isinstance(outcome, dict):
            print(f"loom tasks complete: {_OUTCOME_USAGE}", file=sys.stderr)
            return 2
    task, answer = asyncio.run(_claim_then_complete(args, base_url, outcome))
    if task is None:
        return _missing(args)
    if answer is None:
        return 1
    holder = f", held by {_line(task['owner'])}" if task.get("owner") else ""
    was = f" (was {_line(task.get('status') or '-')}{holder})"
    return _print(args, answer, _state_line(answer.get("task"), was))


def _dismiss(args: argparse.Namespace, base_url: str | None) -> int:
    # One call: the op closes a task in any unfinished status and drops the lease of one
    # in progress, so a blocked reminder needs no claim and no fence.
    body = {"task_id": args.task_id, "reason": args.reason}
    answer = _call(args, base_url, WONT_DO_OP, body)
    return _print(args, answer, _state_line(answer.get("task")))


def _reassign(args: argparse.Namespace, base_url: str | None) -> int:
    body = {"task_id": args.task_id, "to_inbox": args.to_inbox, "reason": args.reason}
    answer = _call(args, base_url, REASSIGN_OP, body)
    moved = [_state_line(answer.get("task")), _state_line(answer.get("replacement"))]
    return _print(args, answer, "\n".join(moved))


def _inboxes(args: argparse.Namespace, base_url: str | None) -> int:
    body = _given({"mine_everywhere": args.everywhere, "limit": args.limit})
    answer = _call(args, base_url, INBOXES_OP, body)
    return _print(args, answer, render_inboxes(answer, everywhere=args.everywhere))


_RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], int]] = {
    "list": _list,
    "show": _show,
    "accept": _accept,
    "complete": _complete,
    "dismiss": _dismiss,
    "reassign": _reassign,
    "inboxes": _inboxes,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom tasks <action>`. A field named by a flag and by a token, and an inbox,
    poster or owner given together with `posted_by_me`, are exit 2 before any request; a
    request that fails raises, as every command's does."""
    try:
        return _RUNNERS[args.action](args, base_url)
    except cli_fields.FieldError as e:
        print(f"loom tasks {args.action}: {e}", file=sys.stderr)
        return 2
