"""`loom history revisions` and `loom history compare`: the revisions of one memory,
document or skill that reads were served, with the runs that read each, and two of
those revisions compared by their runs.

  loom history revisions deploy_window --namespace team
  loom history revisions doc://runbook --namespace team --kind document \\
      --since 2030-01-01 --limit 20 --run-namespace alice-home
  loom history revisions --namespace team --report 5f0c2d1e
  loom history compare deploy_window 1893488400000000000 1893574800000000000 \\
      --namespace team
  loom history compare deploy_window 1893488400000000000 1893574800000000000 \\
      --namespace team task_set.model=m-large task_set.agent=support

`loom history revisions KEY` reads `run.revision_runs`. KEY is a memory key, or with
`--kind` a document's source URI or a skill's name. `--report ID` names a problem report
in place of KEY: the listing is the one for the memory key or document the report is
about. The window is the 30 days up to now unless `--since` and `--until` name another,
no longer than the server keeps read receipts (190 days by default).

After the item's kind and key, one line a revision, the most recently served first: its
versions joined by `+`, the reads that served it, the runs that read it, those runs by
grade (`pass`, `fail`, `ungraded`), and when it was first and last served. `by content`
is a revision the record holds by its content alone, and `not recorded` holds the reads
whose revision was not recorded: neither has a version, so neither can be compared.

`elsewhere` counts the runs with no row in the namespaces read, and `ambiguous` the runs
that rows of two or more of them hold: neither takes a grade. `--run-namespace NS` names
a namespace that holds such rows and may be repeated (`@me` is the end user's personal
collection). You must be able to read each one, else the server refuses the call.

With `--report`, `reported` marks the revision the report names and `resolved here` the
revision that resolved it. A version no listed revision holds, or two hold, marks none:
the last line says in words what the report names.

`loom history compare KEY BASELINE COMPARED` reads `run.compare_revisions`. BASELINE and
COMPARED are each one version of a revision, copied from a line of `loom history
revisions`; a revision with several versions is named by any one. One line a side: its
versions, its runs, those runs by grade, and the share of its graded runs that passed
with the bounds of its 95% interval. Then one line for each of agent, environment, model
and consumer whose values differ between the sides: each side's values with the runs
that hold each, `(none recorded)` for the runs that recorded none.

The runs counted are narrowed by field tokens after the arguments, each written with
`task_set.` before the field's name: `task_set.agent=`, `task_set.environment=`,
`task_set.model=` and `task_set.consumer=`. A token given again adds a value, and an
empty value (`task_set.model=`) takes the runs that recorded none. `loom call
run.compare_revisions --help` lists the fields.

The comparison is an association, not a cause: the runs of the two sides differ in more
than the revision they were served. The command subtracts nothing and ranks no side.

`--json` prints the operation's answer instead.

Exit 0 when a listing was printed, an empty one included, or a comparison was. Exit 1
when the report opens no item, the record holds no read of a named version, or the
server refused the call. Exit 2 for a usage error, before any request.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from loom import cli_output
from loom.cli_curator import _count, _line, _session_options
from loom.cli_fields import FieldError, with_flags
from loom.cli_output import notes
from loom.cli_reports import _given, _scope
from loom.cli_runs import _call

REVISIONS_OP = "run.revision_runs"
COMPARE_OP = "run.compare_revisions"
ACTIONS = ("revisions", "compare")
KINDS = ("memory", "document", "skill")

# One version of a revision, as the op takes it: ASCII digits, sent as text.
_VERSION = re.compile(r"[0-9]{1,20}")
_GRADES = ("pass", "fail", "ungraded")
# The task-set fields the token grammar takes bare for any op, as the call's own identity.
_IDENTITY_FIELDS = ("agent", "consumer")
_SIDES = ("baseline", "compared")


class _Usage(Exception):
    """A usage error, as the text after the command's name."""


def _item_options(p: argparse.ArgumentParser) -> None:
    """The flags both commands take."""
    p.add_argument("--namespace", required=True, metavar="NS", help="the item's namespace")
    p.add_argument("--kind", choices=KINDS, help="what KEY names (default: memory)")
    p.add_argument("--since", metavar="TIME", help="start of the window (default: 30 days back)")
    p.add_argument("--until", metavar="TIME", help="end of the window, exclusive (default: now)")
    p.add_argument(
        "--run-namespace",
        dest="run_namespaces",
        action="append",
        metavar="NS",
        help="also read run rows in this namespace; repeatable, "
        "@me is the end user's personal collection",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def add_parsers(actions: Any) -> None:
    """The `revisions` and `compare` commands of `loom history`."""
    revisions = actions.add_parser(
        "revisions",
        help="the revisions of one item that reads were served, with the runs that read each",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    revisions.add_argument(
        "key",
        metavar="KEY",
        nargs="?",
        help="the memory key, the document's source URI or the skill's name",
    )
    revisions.add_argument(
        "--report",
        dest="report_id",
        metavar="ID",
        help="a problem report in place of KEY: list the item the report is about",
    )
    revisions.add_argument(
        "--limit", type=int, metavar="N", help="revisions listed, 1 to 50 (default: 10)"
    )
    _item_options(revisions)
    compare = actions.add_parser(
        "compare",
        help="two served revisions of one item compared by the runs each was served",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    compare.add_argument(
        "key", metavar="KEY", help="the memory key, the document's source URI or the skill's name"
    )
    compare.add_argument("baseline", metavar="BASELINE", help="one version of the baseline")
    compare.add_argument(
        "compared", metavar="COMPARED", help="one version of the revision compared against it"
    )
    _item_options(compare)
    # The task set is typed as tokens of the op: `task_set.model=m-large`.
    compare.set_defaults(tokens_op=COMPARE_OP)


def _grade_cells(grades: object) -> list[str]:
    held = grades if isinstance(grades, Mapping) else {}
    return [f"{grade} {_count(held.get(grade))}" for grade in _GRADES]


def _versions(entry: Mapping[str, Any]) -> list[str]:
    return [str(version) for version in entry.get("versions") or []]


def _marked(
    answer: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]
) -> tuple[int | None, int | None]:
    """Where the listed entries hold the revision the answer's report names and the one
    that resolved it; None for one no entry holds, and for a version two entries hold.
    The op ties a report to a revision by content before version and says so in the
    entry's `reports`, which only an administrator's answer carries."""
    report = answer.get("report")
    if not isinstance(report, Mapping):
        return None, None

    def holds(version: object) -> int | None:
        held = [at for at, entry in enumerate(entries) if version and version in _versions(entry)]
        return held[0] if len(held) == 1 else None

    tied = [
        at
        for at, entry in enumerate(entries)
        if report.get("report_id") in ((entry.get("reports") or {}).get("ids") or [])
    ]
    reported = tied[0] if tied else holds(report.get("target_version"))
    return reported, holds(report.get("resolution_revision"))


def _revision_line(entry: Mapping[str, Any], marks: Sequence[str]) -> str:
    """One served revision on one line."""
    if entry.get("revision_recorded") is False:
        name = "not recorded"
    else:
        name = "+".join(_versions(entry)) or "by content"
    # The runs that take no grade; with the three grades they sum to `runs`.
    outside = {"elsewhere": entry.get("runs_elsewhere"), "ambiguous": entry.get("runs_ambiguous")}
    cells = [
        name,
        f"reads {_count(entry.get('receipts'))}",
        f"runs {_count(entry.get('runs'))}",
        *_grade_cells(entry.get("grades")),
        *(f"{word} {runs}" for word, runs in outside.items() if _count(runs) > 0),
        f"served {entry.get('first_served_at') or ''} to {entry.get('last_served_at') or ''}",
        *marks,
    ]
    return _line("  ".join(cells))


def render_served(
    answer: Mapping[str, Any], namespace: str, session: Sequence[str] = ()
) -> list[str]:
    """The lines of a `run.revision_runs` answer: the item, one line a revision, what the
    listing leaves out, the command that compares two, and the op's statement last. An
    answer that lists no revision is its statement alone. The command ends with
    `session`, the session options the run was given."""
    entries = [e for e in answer.get("revisions") or [] if isinstance(e, Mapping)]
    statement = _line(answer.get("statement") or "")
    if not entries:
        return [statement]
    kind, key = str(answer.get("kind") or ""), str(answer.get("key") or "")
    reported, resolved = _marked(answer, entries)
    lines = [f"{_line(kind)}  {_line(key)}"]
    for at, entry in enumerate(entries):
        marks = (("reported", reported), ("resolved here", resolved))
        lines.append(_revision_line(entry, [mark for mark, where in marks if where == at]))
    total = answer.get("revisions_total", 0)
    more = _count(total) - len(entries)
    if total is None:
        lines.append(
            "more revisions were served in this window than one read takes: name a shorter "
            "window with --since and --until"
        )
    elif more > 0:
        lines.append(
            f"{more} more revision{' was' if more == 1 else 's were'} served in this window: "
            "raise --limit (at most 50), or name an earlier --until"
        )
    if sum(bool(entry.get("comparable")) for entry in entries) >= 2:
        words = ["loom", "history", "compare", key, "BASELINE", "COMPARED"]
        words += ["--namespace", namespace]
        if kind not in ("", "memory"):
            words += ["--kind", kind]
        lines.append(f"compare two: {cli_output.printed_command(words, session)}")
    return [*lines, statement]


def _side_line(name: str, side: Mapping[str, Any]) -> str:
    """One side of a comparison on one line; the share and its bounds as served."""
    share, interval = side.get("pass_share"), side.get("pass_share_interval")
    last = "no pass share" if share is None else f"pass share {share}"
    if share is not None and interval:
        last += f" ({interval.get('low')} to {interval.get('high')})"
    cells = [
        name,
        "+".join(_versions(side)),
        f"runs {_count(side.get('runs'))}",
        *_grade_cells(side.get("grades")),
        last,
    ]
    return _line("  ".join(cells))


def _values(side: Mapping[str, Any], field: str) -> str:
    """The values one side's runs hold for `field`, each with its runs."""
    held = (side.get("values") or {}).get(field) or {}
    shown = [
        f"{entry.get('value') or '(none recorded)'} {_count(entry.get('runs'))}"
        for entry in held.get("top") or []
    ]
    if _count(held.get("other")) > 0:
        shown.append(f"other {held['other']}")
    return ", ".join(shown)


def render_comparison(answer: Mapping[str, Any]) -> list[str]:
    """The lines of a `run.compare_revisions` answer that holds both sides: the item,
    one line a side, which side has no pass share, one line a field the op says differs,
    then the op's statement and its note. Every number is the op's."""
    sides = {name: answer.get(name) or {} for name in _SIDES}
    lines = [
        f"{_line(answer.get('kind') or '')}  {_line(answer.get('key') or '')}",
        *(_side_line(name, side) for name, side in sides.items()),
    ]
    ungraded = [name for name, side in sides.items() if side.get("pass_share") is None]
    if ungraded:
        both = len(ungraded) == len(sides)
        why = "neither side has a graded run" if both else f"{ungraded[0]} has no graded run"
        lines.append(f"no pass share to compare: {why}")
    for field in answer.get("differs") or []:
        held = "  ".join(f"{name}: {_values(side, field)}" for name, side in sides.items())
        lines.append(_line(f"differs in {field}  {held}"))
    return [*lines, _line(answer.get("statement") or ""), _line(answer.get("note") or "")]


def _print(
    args: argparse.Namespace,
    answer: Mapping[str, Any],
    lines: Sequence[str],
    refused: Sequence[str],
) -> int:
    """Print one answer and return the exit code: with `--json` the answer unchanged,
    else `lines`. Then, on standard error, the lines of an answer that exits 1 and, in
    text mode, the answer's notes, which a `--json` answer holds itself."""
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif lines:
        print("\n".join(lines))
    sys.stdout.flush()
    for line in [*refused, *([] if args.json else notes(answer))]:
        print(line, file=sys.stderr)
    return 1 if refused else 0


def _revisions(args: argparse.Namespace, base_url: str | None) -> int:
    # The op takes the item by its key or a report by its id, never both.
    if not args.key and not args.report_id:
        raise _Usage("name the item by KEY, or a report by --report")
    if args.report_id and (args.key or args.kind):
        raise _Usage("name the item by KEY and --kind, or a report by --report, not both")
    names = ("key", "kind", "report_id", "since", "until", "limit", "run_namespaces")
    body = _given({name: getattr(args, name) for name in names})
    answer = _call(args, base_url, REVISIONS_OP, body)
    if answer.get("reason"):
        # The report opens no item: the op's sentence says which way.
        said = f"loom history revisions: {_line(answer.get('statement') or '')}"
        return _print(args, answer, [], [said])
    session = cli_output.session_words(args)
    return _print(args, answer, render_served(answer, args.namespace, session), [])


def _compare_body(args: argparse.Namespace) -> dict[str, Any]:
    """The body of the comparison, from the flags and the tokens. Raises for what the
    command refuses before any request."""
    if not all(_VERSION.fullmatch(version) for version in (args.baseline, args.compared)):
        # With one version missing, a token typed after it stands in the version's place.
        raise _Usage(
            "BASELINE and COMPARED are versions of 1 to 20 digits, as a line of loom "
            "history revisions prints them"
        )
    for name in _IDENTITY_FIELDS:
        if name in args.token_fields:
            # Sent bare it names the call's own identity and narrows nothing.
            raise _Usage(f"{name} is a field of the task set here: write task_set.{name}=<value>")
    flags = {
        **_scope(args),
        "key": args.key,
        "baseline": args.baseline,
        "compared": args.compared,
        "kind": args.kind,
        "since": args.since,
        "until": args.until,
        "run_namespaces": args.run_namespaces,
    }
    return with_flags(_given(flags), args.token_fields)


def _compare(args: argparse.Namespace, base_url: str | None) -> int:
    body = _compare_body(args)
    answer = _call(args, base_url, COMPARE_OP, body)
    if answer.get("found"):
        return _print(args, answer, render_comparison(answer), [])
    # The record holds no read of a named version.
    listing = ["loom", "history", "revisions", args.key, "--namespace", args.namespace]
    if body.get("kind"):
        listing += ["--kind", str(body["kind"])]
    refused = [
        f"loom history compare: {_line(answer.get('statement') or '')}",
        "  list the versions with: "
        + cli_output.printed_command(listing, cli_output.session_words(args)),
    ]
    return _print(args, answer, [], refused)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history revisions` or `loom history compare`. A usage error is exit 2
    before any request; a request the server refuses raises, as every command's does."""
    try:
        return (_revisions if args.action == "revisions" else _compare)(args, base_url)
    except (_Usage, FieldError) as e:
        print(f"loom history {args.action}: {e}", file=sys.stderr)
        return 2
