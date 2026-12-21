"""`loom knowledge source inspect|check`: one stored source read
(`knowledge.source.inspect`) or probed now (`knowledge.source.check`), as the token's
principal. Each prints the answer's own field names as text, or the answer whole with
`--json`. `inspect` names on standard error, in both forms, a held retirement and the
files a required regression suite holds, as `list` does. The text form names on
standard error the fields the server did not apply and what the answer is missing.
`check` exits 0 only for an answer that says the source was reached. The server, the
token and every refusal are `server.cli.knowledge_source._call`'s."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Collection
from typing import Any

from server.cli.knowledge_source import (
    _NO_NOTICE,
    CONFIRM_CHANNELS,
    _again,
    _call,
    _common,
    _governance_lines,
    _held_lines,
    _one_line,
    _suite_held_lines,
)
from server.core.hashing import sha256_text

# not a setting: the rows of a list the text form prints; `--json` prints every row.
SHOWN_ROWS = 50
SETTLE_UNREAD = (
    "Not to be read? Remove the app from the channel (it leaves this list after two syncs, "
    "nothing read), or add an exclude pattern."
)
# The most documents `knowledge.source.inspect` answers: `DOCUMENTS_LIMIT` of
# `server.knowledge.store.sources`. A test holds the two equal: importing the store here
# would load it at every start of `loom`.
DOCUMENTS_ANSWERED = 200

# The objects of an inspect answer printed as a block, in the order they print:
# `store_check` is a recording source's Zoom check (to an admin), `time_precision_counts`
# counts the source's transcripts and chats by how precisely their turns are placed (a line
# a precision, none for 0), `cascade` and `decisions` the decisions mined from its
# documents, and the last two, to an admin, its declared upstream rate and its budget.
INSPECT_BLOCKS = (
    "access_rule",
    "follow",
    "sync",
    "effective_retention",
    "store_check",
    "assignment",
    "worker",
    "time_precision_counts",
    "cascade",
    "decisions",
    "rate_budget",
    "rate",
)
# The lists printed a row a line, in the order they print: the list's name, the block
# that holds it ("" for the answer itself) and the cells of a row, tab-separated. A
# section with no cell prints each row whole.
INSPECT_SECTIONS = (
    ("items", "", ()),
    (
        "channels",
        "",
        (
            "id",
            "name",
            "status",
            "read_from",
            "read_floor",
            "oldest_seen",
            "beyond_api_window",
            "follow",
        ),
    ),
    ("resources", "worker", ()),
    ("documents", "", ("source_uri", "title", "ingested_at", "time_precision", "item_time")),
    ("exclusions", "", ("source_uri", "title")),
    ("pending_changes", "", ("id", "cause", "deletes_at", "documents")),
    ("rules", "", ("rule_id", "kind", "note", "removed", "pending_change")),
)
CHECK_SECTIONS = (("sample", "", ()), ("channels", "", ("id", "name", "status")))
# The transport's keys of an answer, never a line of the source: `_call` words them on
# standard error after the text.
NOTE_KEYS = ("ignored_args", "did_you_mean", "degraded")
# Never a line of the text form: the mark of private source text, which `_call` words on
# standard error, and for `inspect` the config, which says what the items say.
INSPECT_UNPRINTED = ("config", "mirrored", "deferred_deletions", "retirements", *NOTE_KEYS)
CHECK_UNPRINTED = ("mirrored", *NOTE_KEYS)
# The block whose `false` prints no line: `silent` is false for every source that is not
# silent, the empty block of a caller without the source's details included.
SYNC = "sync"
# The fields whose `false` prints no line either: `retention_unreadable` is false for
# every source whose retention settings Loom reads.
QUIET_WHEN_FALSE = ("retention_unreadable",)
# A recording source's own fields: every other kind answers them false, so they print only
# for a recording source, where `no` says its links are off or it does not follow the store.
RECORDING_ONLY = ("recording_links", "follow_store")
# The count of `sync` whose 0 is an answer: a withheld source that holds no copy. One
# that is not withheld answers null.
COUNTED_AT_ZERO = "copies_withheld"
# not a setting: the hex characters of a digest the retirements block prints
DIGEST_SHOWN = 8

_INSPECT_HELP = (
    "Print one source: its settings, who reads its copies, its sync state, its "
    "assignment, its items and documents, its exclusion list, its transcripts' turn "
    "times, its mined decisions and, to an admin of its namespace, its recent "
    "retirements, its declared upstream rate and its budget (knowledge.source.inspect). "
    "A value that is empty or "
    "0 prints no line. A list prints "
    f"its first {SHOWN_ROWS} rows and how many more the answer holds; --json prints the "
    f"answer whole. The answer holds at most the {DOCUMENTS_ANSWERED} documents ingested "
    "last, and none for a worker source: an assigned source's uri_prefix starts the "
    "address of every copy."
)
_CHECK_HELP = (
    "Probe a stored source now with its own credential or its owner's connection and "
    "print what the probe found; nothing is written (knowledge.source.check). Exit 0 only "
    "when the source was reached: 1 when it was not, or when the server refused or did "
    "not answer; 2 when the command line is wrong."
)


def register_knowledge_source_inspect_cli(ssub: Any) -> None:
    for name, text, func in (
        ("inspect", _INSPECT_HELP, _cmd_inspect),
        ("check", _CHECK_HELP, _cmd_check),
    ):
        parser = ssub.add_parser(name, help=text, description=text)
        _common(parser)
        parser.add_argument("--name", required=True, help="The source's name in the namespace")
        parser.add_argument("--json", action="store_true", help="Print the answer as JSON")
        parser.set_defaults(func=func)


def _worded(value: Any, block: str, key: str) -> str:
    """How a value of an answer prints, '' for one that prints no line: yes or no, a
    number, text on one line (`_one_line`), a list of text joined by commas, an object
    as JSON. Nothing for an empty text, list or object, null, 0 and any other list; in
    `sync` and for QUIET_WHEN_FALSE nothing for `false` either, and 0 for the withheld
    count."""
    if value is True:
        return "yes"
    if value is False:
        return "" if block == SYNC or key in QUIET_WHEN_FALSE else "no"
    if isinstance(value, int | float):
        return str(value) if value or (block == SYNC and key == COUNTED_AT_ZERO) else ""
    if isinstance(value, str):
        return _one_line(value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True) if value else ""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ", ".join(_one_line(item) for item in value)
    return ""


def _pairs(held: dict[str, Any], block: str, unprinted: Collection[str]) -> list[str]:
    """`<key>: <value>` for each key of `held` that prints, in the answer's own order, so
    a field this build does not name shows as the server sent it."""
    lines = []
    for key, value in held.items():
        if key not in unprinted and (text := _worded(value, block, key)):
            lines.append(f"{_one_line(str(key))}: {text}")
    return lines


def _row(row: Any, cells: tuple[str, ...]) -> str:
    """A row of a section on one line: its cells joined by tabs with the trailing empty
    ones dropped, or, for a section with no cell, a text as it is and any other row as
    JSON."""
    if not cells:
        return _one_line(row) if isinstance(row, str) else json.dumps(row, sort_keys=True)
    values = [_one_line(str(row.get(cell) or "")) for cell in cells]
    while values and not values[-1]:
        values.pop()
    return "\t".join(values)


def _section(name: str, held: list[Any], cells: tuple[str, ...]) -> list[str]:
    """A list's header with its count, its first `SHOWN_ROWS` rows and how many more it
    holds; no line for a list with no row. A row of a section with cells that is not an
    object is neither printed nor counted. `documents` at the op's bound says the source
    may hold more than the answer."""
    rows = [row for row in held if not cells or isinstance(row, dict)]
    if not rows:
        return []
    lines = [f"{name}: {len(rows)}", *(f"  {_row(row, cells)}" for row in rows[:SHOWN_ROWS])]
    if len(rows) > SHOWN_ROWS:
        lines.append(f"  and {len(rows) - SHOWN_ROWS} more")
    if name == "documents" and len(rows) >= DOCUMENTS_ANSWERED:
        lines.append(
            f"  the answer holds the {DOCUMENTS_ANSWERED} ingested last; the source may hold more"
        )
    return lines


def _text(
    out: dict[str, Any],
    blocks: tuple[str, ...],
    sections: tuple[tuple[str, str, tuple[str, ...]], ...],
    unprinted: tuple[str, ...],
) -> list[str]:
    """An answer in words: its own keys, then each block that prints a line under its
    header, then each section that holds a row."""
    listed = {name for name, block, _ in sections if not block}
    lines = _pairs(out, "", {*blocks, *listed, *unprinted})
    for block in blocks:
        held = out.get(block)
        if not isinstance(held, dict):
            continue
        inner = _pairs(held, block, {name for name, holder, _ in sections if holder == block})
        if inner:
            lines += [f"{block}:", *(f"  {line}" for line in inner)]
    for name, block, cells in sections:
        holder = out.get(block) if block else out
        rows = holder.get(name) if isinstance(holder, dict) else None
        lines += _section(name, rows if isinstance(rows, list) else [], cells)
    return lines


def _cmd_inspect(args: argparse.Namespace) -> int:
    def waiting(out: dict[str, Any]) -> list[str]:
        # The lines `list` prints for a source, worded once.
        listed = {"sources": [out]}
        return (
            _held_lines(args, listed)
            + _suite_held_lines(args, listed)
            + _governance_lines(args, listed)
            + _waiting_lines(args, out)
        )

    def show(out: dict[str, Any]) -> None:
        recording = out.get("kind") == "recording"
        unprinted = INSPECT_UNPRINTED if recording else (*INSPECT_UNPRINTED, *RECORDING_ONLY)
        for line in _text(out, INSPECT_BLOCKS, INSPECT_SECTIONS, unprinted):
            print(line)
        for line in _deferred(out) + _retirements(out):
            print(line)
        for line in waiting(out):
            print(line, file=sys.stderr)

    body = {"name": args.name}
    if args.json:
        return _call(args, "knowledge.source.inspect", body, notes=waiting)
    return _call(args, "knowledge.source.inspect", body, show=show)


def _waiting_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """A Slack follow item's channels waiting for their notice, a line each for the first
    CONFIRM_CHANNELS (one confirm run's ids) and how many more, then the command that
    confirms those once the notice is posted in each, with the SHA-256 of the notice the
    answer holds, and how to settle a channel without reading it. A source with more
    waiting channels is confirmed over several runs, each printed by the next inspect."""
    waiting = [
        c
        for c in out.get("channels") or ()
        if isinstance(c, dict) and c.get("follow") == "pending_notice"
    ]
    if not waiting:
        return []
    shown = waiting[:CONFIRM_CHANNELS]
    lines = [
        f"#{_one_line(str(c.get('name') or ''))} ({_one_line(str(c.get('id') or ''))}) waits "
        f"for its notice since {_one_line(str(c.get('pending_since') or ''))}"
        for c in shown
    ]
    if len(waiting) > CONFIRM_CHANNELS:
        lines.append(f"and {len(waiting) - CONFIRM_CHANNELS} more")
    notice = str(out.get("notice") or "")
    if notice:
        ids = [word for c in shown for word in ("--confirm-channel", str(c.get("id") or ""))]
        command = _again(
            args, "update", ["--name", args.name], [*ids, "--notice-sha256", sha256_text(notice)]
        )
        lines.append(f"Post the notice in each, then run: {command}")
    else:
        lines.append(_NO_NOTICE)
    return [*lines, SETTLE_UNREAD]


def _deferred(out: dict[str, Any]) -> list[str]:
    """`deferred_deletions: 3` and a line per cause in words, for an admin's answer."""
    held = out.get("deferred_deletions")
    if not isinstance(held, dict):
        return []
    counts = {str(k): n for k, n in held.items() if type(n) is int and n > 0}
    if not counts:
        return []
    from server.knowledge.domain.hold_causes import cause_words

    kind = str(out.get("kind") or "")
    return [
        f"deferred_deletions: {sum(counts.values())}",
        *(f"  {cause_words(cause, kind)}\t{n}" for cause, n in sorted(counts.items())),
    ]


def _retirements(out: dict[str, Any]) -> list[str]:
    """An admin's retirements block: a line per mechanism (`-` for records that name
    none) and cause, the cause in words, with its count and newest time, then the newest
    listing decision with the first DIGEST_SHOWN characters of each digest (`profile -`
    for a source with no profile). Nothing for an answer that holds none."""
    held = out.get("retirements")
    if not isinstance(held, dict):
        return []
    from server.knowledge.domain.hold_causes import cause_words

    kind = str(out.get("kind") or "")
    counts = [c for c in held.get("counts") or () if isinstance(c, dict)]
    lines = [f"retirements ({held.get('days')} days):"]
    lines += [
        "  "
        + "\t".join(
            (
                _one_line(str(c.get("mechanism") or "-")),
                _one_line(cause_words(str(c.get("cause") or ""), kind)),
                str(c.get("count") or 0),
                f"last {_one_line(str(c.get('last_at') or ''))}",
            )
        )
        for c in counts
    ] or ["  none"]
    last = held.get("last_listing")
    if isinstance(last, dict):
        digest = _one_line(str(last.get("listing_digest") or ""))[:DIGEST_SHOWN]
        profile = _one_line(str(last.get("profile_digest") or ""))[:DIGEST_SHOWN] or "-"
        lines.append(
            f"last listing: {_one_line(str(last.get('at') or ''))},"
            f" {last.get('listing_count') or 0} items listed, digest {digest},"
            f" profile {profile}, {last.get('retired') or 0} retired"
        )
    return lines


def _cmd_check(args: argparse.Namespace) -> int:
    answered: dict[str, Any] = {}

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        for line in _text(out, (), CHECK_SECTIONS, CHECK_UNPRINTED):
            print(line)

    def keep(out: dict[str, Any]) -> list[str]:
        answered.update(out)
        return []

    body = {"name": args.name}
    if args.json:
        code = _call(args, "knowledge.source.check", body, notes=keep)
    else:
        code = _call(args, "knowledge.source.check", body, show=show)
    # An answer that does not say the source was reached is a failed probe.
    return 1 if code == 0 and answered.get("reachable") is not True else code


__all__ = ["register_knowledge_source_inspect_cli"]
