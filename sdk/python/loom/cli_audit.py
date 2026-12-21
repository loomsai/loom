"""`loom audit document`: whether and why one document was deleted, from the audit log.

  loom audit document https://docs.google.com/document/d/1AbC/edit --namespace legal
  loom audit document 'https://acme.slack.com/archives/C0123ABCD/p1701234567123456' --namespace eng
  loom audit document --source board-calls --day 2026-11-04 --namespace legal

Takes the document's address, or a Drive or Slack link to it. Prints one sentence (the
newest deletion, move, exclusion or restore recorded for it) and then each matching
audit row, newest first. Zoom links cannot be matched to a stored transcript: for a
recording source's transcripts give --source and --day (the meeting's start, a UTC day)
instead, and each transcript of that day deleted for good gets its own sentence, headed
by its meeting time. Needs a namespace admin.

Exit 0 when a row was found; 1 when none was ("No deletion recorded for this document.");
2 on a usage error, or when the server refused the call or does not check documents yet.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from urllib.parse import urlsplit

from loom import cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, EXIT_OK
from loom.cli_docs_deleted import _parsed
from loom.cli_holds import cause_by, cause_words
from loom.cli_output import utc_minute
from loom.cli_person import refused
from loom.cli_sources import TYPE_NOUNS
from loom.cli_text import actor_text
from loom.errors import LoomError, NotAppliedError

REMOVED: Final = "knowledge.document.removed"
DEFERRED: Final = "knowledge.document.deferred"
PURGED: Final = "knowledge.document.purged"
REWRITTEN: Final = "knowledge.document.rewritten"
HOLD_WAIT_FINISHED: Final = "erasure.hold_wait.finished"
EXCLUDE: Final = "knowledge.source.exclude"
RESTORE: Final = "knowledge.restore"
MOVE: Final = "knowledge.move"
# The actor of a source sync's own retirements (server.knowledge.domain.sources).
SYNC_ACTOR: Final = "worker:knowledge-source-sync"
PAGE: Final = 100
MAX_ROWS: Final = 500  # not a setting: five pages hold every row one document collects
MAX_DAY_DOCUMENTS: Final = 100  # the server's cap on one day's transcripts
# A restorable delete's window, from its time (server.knowledge.app.restore).
RESTORE_WINDOW: Final = timedelta(days=89)
NOT_YET: Final = "This server can't check documents yet. Try again after the upgrade."
NONE: Final = "No deletion recorded for this document."
ZOOM_MISS: Final = (
    "Zoom links can't be matched to a stored transcript. Check by meeting day instead: {command}"
)
FIRST_100: Final = "Showing the first 100 transcripts of that day."
# A timeline line's label, by event type; an exclusion and a refused restore read by row.
LABELS: Final[Mapping[str, str]] = {
    REMOVED: "Deleted for good",
    DEFERRED: "Deletion deferred by a legal hold",
    PURGED: "Purged",
    HOLD_WAIT_FINISHED: "Waiting erasure finished",
    "knowledge.delete": "Deleted",
    "knowledge.bulk_delete": "Deleted",
    MOVE: "Moved",
    RESTORE: "Restored",
}
# A rewrite's label, by its cause (server.knowledge.app.speaker_documents).
REWRITE_LABELS: Final[Mapping[str, str]] = {
    "erasure": "Rewritten by a speaker erasure",
    "retention": "Older messages removed for retention",
    "attribution_opt_out": f"Names removed {cause_by('attribution_opt_out')}",
}

Row = Mapping[str, Any]
When = Callable[[object], str]
# The document's own address hashes: those `audit.list` answers it matched rows on, or a
# day's transcript's. They tell which list of an exclusion row names it.
Known = frozenset[str]


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "audit",
        help="check whether and why one document was deleted",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="audit_cmd", required=True)
    doc = cmds.add_parser(
        "document",
        help="whether and why one document was deleted",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    doc.add_argument(
        "value",
        nargs="?",
        metavar="ADDRESS_OR_LINK",
        help="the document's address, or a Drive or Slack link to it",
    )
    doc.add_argument("--namespace", required=True, help="the namespace the document lives in")
    doc.add_argument(
        "--source", metavar="NAME", help="with --day: the recording source of the transcripts"
    )
    doc.add_argument(
        "--day",
        type=_day,
        metavar="YYYY-MM-DD",
        help="with --source: the UTC day the meetings started on",
    )
    doc.add_argument("--json", action="store_true", help="print the matching audit rows")
    _session_options(doc)


def _day(text: str) -> date:
    try:
        if len(text) != len("YYYY-MM-DD"):
            raise ValueError(text)
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"a day as YYYY-MM-DD, got {text!r}") from None


# ---------------------------------------------------------------- the verdict


def subject_of(row: Row) -> dict[str, Any]:
    """A row's subject as a dict: the wire's JSON text parsed; {} for anything else."""
    raw = row.get("subject")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _hashes(value: object) -> set[str]:
    return {h for h in value if isinstance(h, str)} if isinstance(value, list) else set()


def is_preview(row: Row) -> bool:
    """A row that deleted nothing: a dry run or a preview."""
    s = subject_of(row)
    return s.get("dry_run") is True or s.get("action") == "preview"


def _is_zoom_link(value: str) -> bool:
    """A link to zoom.us or a subdomain of it, other than the address a recording source
    stores (`https://api.zoom.us/v2/meetings/<uuid>/recordings`)."""
    text = value.strip()
    parts = urlsplit(text if "://" in text else f"https://{text}")
    host = (parts.hostname or "").lower()
    if host != "zoom.us" and not host.endswith(".zoom.us"):
        return False
    return not (host == "api.zoom.us" and parts.path.startswith("/v2/meetings/"))


def _removal_of(row: Row, rows: Sequence[Row]) -> dict[str, Any]:
    """The subject that names the document's source, item type and time: a removal's or
    a deferral's own, a purge's from the same address's `.removed` row; {} otherwise."""
    if row.get("event_type") in (REMOVED, DEFERRED):
        return subject_of(row)
    if row.get("event_type") != PURGED:
        return {}
    address = subject_of(row).get("address_sha256")
    for other in rows:
        s = subject_of(other)
        if other.get("event_type") == REMOVED and address and s.get("address_sha256") == address:
            return s
    return {}


def _cause_of(row: Row) -> str:
    s = subject_of(row)
    if row.get("event_type") == PURGED:
        return _text(s.get("purge_cause"))
    if row.get("event_type") in (REMOVED, DEFERRED):
        return _text(s.get("cause"))
    return ""


def _older_versions_purge(row: Row) -> bool:
    """Whether a purge took only the versions below the document's head, which stays: its
    row says so (`older_versions`), or its cause is `attribution_opt_out`, which never
    purges a whole document and whose rows written before the key existed lack it."""
    if row.get("event_type") != PURGED:
        return False
    return subject_of(row).get("older_versions") is True or _cause_of(row) == "attribution_opt_out"


def _kind_of(row: Row, rows: Sequence[Row], kinds: Mapping[str, str]) -> str:
    """The kind of the row's source, from the name -> kind map; '' for a name the map
    lacks (a removed source) or no source."""
    return kinds.get(_text(_removal_of(row, rows).get("source")), "")


def _rewrite_counts(row: Row) -> tuple[int, int]:
    """(turns, participants) of a rewrite; a missing or non-integer
    value reads 0."""
    s = subject_of(row)

    def count(value: object) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return count(s.get("turns")), count(s.get("participants"))


def _let_back_in(row: Row, known: Known) -> bool:
    """Whether an exclusion row lets the document back in rather than excludes it: its
    `released_sha256s` holds one of the document's hashes. One call may exclude one
    document and let another back in, and a check finds the row by one of its two lists."""
    return bool(known & _hashes(subject_of(row).get("released_sha256s")))


def _changed_nothing(row: Row) -> bool:
    """A preview, or a restore that restored nothing."""
    return is_preview(row) or (
        row.get("event_type") == RESTORE and subject_of(row).get("restored") is False
    )


def _restorable(ts: object, now: datetime) -> str:
    """Whether a restorable delete at `ts` can still be undone: '; restorable until
    2027-03-02.' inside its window, '; no longer restorable.' after it, '.' for a time that
    does not parse."""
    at = _parsed(ts)
    if at is None:
        return "."
    until = at + RESTORE_WINDOW
    return f"; restorable until {until:%Y-%m-%d}." if now <= until else "; no longer restorable."


def _sentence(
    row: Row,
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    known: Known,
    when: When,
    now: datetime,
) -> str:
    event, s, at = row.get("event_type"), subject_of(row), when(row.get("ts"))
    passed = f", pass {_line(s['pass_id'])}" if _text(s.get("pass_id")) else ""
    kind = _kind_of(row, rows, kinds)
    if _older_versions_purge(row):
        by = cause_by(_cause_of(row), kind)
        return f"Older versions of it were deleted for good {by} on {at}{passed}."
    if event in (PURGED, REMOVED):
        return f"Deleted for good {cause_by(_cause_of(row), kind)} on {at}{passed}."
    if event == DEFERRED:
        cause = _cause_of(row)
        noun = f" ({cause_words(cause, kind)})" if cause else ""
        return f"Deletion deferred by a legal hold on {at}{noun}{passed}."
    if event == REWRITTEN:
        turns, participants = _rewrite_counts(row)
        if s.get("cause") == "retention":
            return f"Older messages were removed from it by its source's retention on {at}{passed}."
        if s.get("cause") == "attribution_opt_out":
            listed = f"People on the {cause_words('attribution_opt_out')} list"
            if turns == 0 and participants > 0:
                return f"{listed} were removed from its participant list on {at}."
            return f"{listed} were renamed Participant in it on {at}; their words stay."
        if turns == 0 and participants > 0:
            return f"A person was removed from its participant list by a speaker erasure on {at}."
        return f"A person's words were removed from it by a speaker erasure on {at}."
    if event == HOLD_WAIT_FINISHED:
        return f"An erasure that waited for a legal hold finished on {at}."
    who = _line(actor_text(_text(row.get("actor"))))
    if event == MOVE:
        to = _text(s.get("to_namespace")) or _text(row.get("namespace"))
        return f"Moved to {_line(to)} on {at} by {who}."
    if event == RESTORE:
        return f"Restored on {at} by {who}."
    restorable = _restorable(row.get("ts"), now)
    if event == EXCLUDE:
        if _let_back_in(row, known):
            return f"Let back in on {at} by {who}."
        return f"Excluded from {_line(s.get('name'))} on {at} by {who}{restorable}"
    return f"{_delete_sentence(row, s, at, passed, who)}{restorable}"


def _delete_sentence(row: Row, s: Mapping[str, Any], at: str, passed: str, who: str) -> str:
    """A `knowledge.delete` or `knowledge.bulk_delete` row, every one restorable: a
    retirement by its reason, else a person's delete."""
    reason = _text(s.get("reason"))
    if reason == "excluded":
        return f"Excluded from {_line(s.get('source_name'))} on {at}"
    if reason == "removed":
        return f"Retired {cause_by('source_removed')} on {at}"
    if reason == "legal_hold_released":
        return f"Deleted after its legal hold was released on {at}{passed}"
    if reason in ("expired", "revoked"):
        return f"Retired on {at} ({cause_words('copy_expired')})"
    if reason == "reported" or (not reason and row.get("actor") == SYNC_ACTOR):
        return f"Retired on {at} because the store no longer has it"
    if reason:
        return f"Retired on {at}"
    return f"Deleted on {at} by {who}"


def _verdict(
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    known: Known,
    *,
    when: When = utc_minute,
    now: datetime | None = None,
) -> tuple[Row, str] | None:
    """The newest row that changed the document, and its sentence; None when no row did.
    `rows` are newest first, as `audit.list` answers; `now` (default the clock's) says
    whether a restorable delete can still be undone."""
    shown = [r for r in rows if not is_preview(r)]
    row = next((r for r in shown if not _changed_nothing(r)), None)
    if row is None:
        return None
    return row, _sentence(row, shown, kinds, known, when, now or datetime.now(UTC))


def _label(row: Row, known: Known) -> str:
    event = _text(row.get("event_type"))
    if event == EXCLUDE:
        return "Let back in" if _let_back_in(row, known) else "Excluded from its source"
    if event == RESTORE and subject_of(row).get("restored") is False:
        return "Restore refused"
    if event == REWRITTEN:
        return REWRITE_LABELS.get(_text(subject_of(row).get("cause")), REWRITE_LABELS["erasure"])
    return LABELS.get(event, event)


def timeline(rows: Sequence[Row], kinds: Mapping[str, str], known: Known) -> list[dict[str, str]]:
    """One entry per row that is not a preview, newest first: its time, label, actor (as
    `actor_text` words it), the cause's words, and the document's item type and time;
    never a title."""
    shown = [r for r in rows if not is_preview(r)]
    out = []
    for row in shown:
        cause, facts = _cause_of(row), _removal_of(row, shown)
        out.append(
            {
                "ts": _text(row.get("ts")),
                "label": _label(row, known),
                "actor": actor_text(_text(row.get("actor"))),
                "cause": cause_words(cause, _kind_of(row, shown, kinds)) if cause else "",
                "item_type": _text(facts.get("item_type")),
                "item_time": _text(facts.get("item_time")),
            }
        )
    return out


def _timeline_line(entry: Mapping[str, str]) -> str:
    parts = [
        utc_minute(entry["ts"]),
        entry["label"],
        entry["actor"],
        entry["cause"],
        TYPE_NOUNS.get(entry["item_type"], (entry["item_type"],))[0],
        utc_minute(entry["item_time"]) if entry["item_time"] else "",
    ]
    return "  " + " · ".join(_line(p) for p in parts if p)


def _day_groups(rows: Sequence[Row]) -> list[tuple[str, str, list[Row]]]:
    """(address hash, item time, rows) per transcript of the day, in item-time order: the
    day's hashes are those of the `.removed` and `.deferred` rows; a row joins the group
    of its `address_sha256`, or of each of the day's hashes its lists name."""
    shown = [r for r in rows if not is_preview(r)]
    started: dict[str, str] = {}
    for row in shown:
        s = subject_of(row)
        address = _text(s.get("address_sha256"))
        if row.get("event_type") in (REMOVED, DEFERRED) and address:
            started[address] = started.get(address) or _text(s.get("item_time"))
    groups: dict[str, list[Row]] = {h: [] for h in started}
    for row in shown:
        s = subject_of(row)
        named = {_text(s.get("address_sha256"))}
        named |= _hashes(s.get("address_sha256s")) | _hashes(s.get("released_sha256s"))
        for address in sorted(named & started.keys()):
            groups[address].append(row)
    order = sorted(started, key=lambda h: (not started[h], started[h], h))
    return [(h, started[h], groups[h]) for h in order]


# ---------------------------------------------------------------- the command


def _usage(message: str) -> int:
    print(f"loom audit document: {message}", file=sys.stderr)
    return EXIT_FAILED


def _request(args: argparse.Namespace) -> dict[str, Any] | str:
    """The check's `audit.list` fields, or the usage error that stops it before a request."""
    by_day = args.source is not None or args.day is not None
    if args.value is not None and by_day:
        return "give the address, or --source with --day, not both"
    if by_day and (args.source is None or args.day is None):
        return "--source and --day go together"
    if args.value is None and not by_day:
        return "give the document's address or a link to it, or --source with --day"
    # A blank value would ask for no document at all.
    if args.value is not None and not args.value.strip():
        return "the document's address or link is empty"
    if by_day and not args.source.strip():
        return "the source's name is empty"
    if args.value is not None:
        return {"document": args.value}
    return {"document_source": args.source, "document_day": args.day.isoformat()}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom audit document`; its exit code."""
    body = _request(args)
    if isinstance(body, str):
        return _usage(body)
    try:
        kinds, rows, known, notes = asyncio.run(_read(args, base_url, body))
    except NotAppliedError:
        # A server a release behind answers every row unfiltered: no verdict from them.
        print(NOT_YET, file=sys.stderr)
        return EXIT_FAILED
    except LoomError as e:
        return refused("audit document", e)
    found = EXIT_OK if _verdict(rows, kinds, known) is not None else EXIT_NEGATIVE
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        cli_output.print_note_lines(notes)
        return found
    if len(rows) >= MAX_ROWS:
        print(f"Only the newest {MAX_ROWS} matching rows are listed.", file=sys.stderr)
    if args.value is None:
        lines = _by_day(args, rows, kinds)
    else:
        lines = _of_document(args, rows, kinds, known)
    print("\n".join(lines))
    cli_output.print_note_lines(notes)
    return found


async def _read(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> tuple[dict[str, str], list[dict[str, Any]], Known, list[str]]:
    """(the name -> kind map, the matching rows newest first, the hashes the server matched
    them on, the notes of the pages): one source list, then up to five pages of the audit
    log. The SDK raises `NotAppliedError` on a page that ignored the document fields."""
    async with _session(args, base_url) as agent:
        kinds = await _kinds(agent)
        rows: list[dict[str, Any]] = []
        notes: list[str] = []
        cursor: str | None = None
        while True:
            page = await agent.call(
                "audit.list", {**body, "limit": PAGE, **({"cursor": cursor} if cursor else {})}
            )
            rows += [r for r in page.get("rows") or [] if isinstance(r, dict)]
            notes += cli_output.notes(page)
            cursor = page.get("next_cursor")
            if not cursor or len(rows) >= MAX_ROWS:
                known = frozenset(
                    h for h in page.get("document_sha256s") or () if isinstance(h, str)
                )
                return kinds, rows[:MAX_ROWS], known, notes


async def _kinds(agent: Any) -> dict[str, str]:
    """The namespace's sources, name -> kind; {} when the list is refused or fails, so a
    cause reads "the source" and the check still runs."""
    try:
        listed = await agent.call("knowledge.source.list", {})
    except LoomError:
        return {}
    return {
        str(s["name"]): str(s.get("kind") or "")
        for s in listed.get("sources") or []
        if isinstance(s, dict) and isinstance(s.get("name"), str)
    }


def _of_document(
    args: argparse.Namespace, rows: Sequence[Row], kinds: Mapping[str, str], known: Known
) -> list[str]:
    verdict = _verdict(rows, kinds, known)
    if verdict is None:
        if not _is_zoom_link(args.value):
            return [NONE]
        words = ["loom", "audit", "document", "--source", "NAME", "--day", "YYYY-MM-DD"]
        words += ["--namespace", "NS"]
        command = cli_output.printed_command(words, cli_output.session_words(args))
        return [ZOOM_MISS.format(command=command)]
    return [verdict[1], *(_timeline_line(e) for e in timeline(rows, kinds, known))]


def _by_day(args: argparse.Namespace, rows: Sequence[Row], kinds: Mapping[str, str]) -> list[str]:
    groups = _day_groups(rows)
    lines: list[str] = []
    for address, started, members in groups:
        known = frozenset({address})
        verdict = _verdict(members, kinds, known)
        if verdict is None:
            continue
        if lines:
            lines.append("")
        lines += [f"Meeting at {utc_minute(started)}", verdict[1]]
        lines += [_timeline_line(e) for e in timeline(members, kinds, known)]
    if not lines:
        return [
            f"No deletion recorded for a transcript of {_line(args.source)} that started on "
            f"{args.day.isoformat()} (UTC)."
        ]
    if len(groups) >= MAX_DAY_DOCUMENTS:
        lines += ["", FIRST_100]
    return lines
