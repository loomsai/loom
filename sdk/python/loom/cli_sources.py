"""`loom sources`: one source's retention and exclusion rules, read, previewed, confirmed
and cancelled, its held values listed, released or purged, a Zoom source's recording links
turned on or off, and a Slack source's opt-out reaction set or cleared.

  loom sources show --namespace legal --name board-calls
  loom sources retention --namespace legal --name board-calls --retention-days 30 --dry-run
  loom sources retention --namespace legal --name board-calls --cancel-pending pc_31
  loom sources retention --namespace legal --name board-calls --check-store
  loom sources rules add --namespace legal --name board-calls --title-contains '[privileged]' \\
      --dry-run
  loom sources rules cancel --namespace legal --name board-calls --cancel-pending pc_32
  loom sources held --namespace eng --name wiki
  loom sources links --namespace legal --name board-calls --on
  loom sources optout-reaction --namespace eng --name eng-chat --reaction no_entry_sign \\
      --confirm eng-chat

Signs in with the `loom login` session (pip install clickhouse-loom). `show` prints what the
caller may read of the source; every other command needs a namespace admin. A change that
deletes stored documents is previewed first and confirmed with the source's name and the
preview's hash; turning recording links on and setting an opt-out reaction are confirmed
with the source's name. Adding a
source, its items or channels, and letting an excluded document back in are the server
CLI's `loom knowledge source` (in the server package and image; it reaches a remote server
with --server-url and a minted token).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final, TextIO

from loom import cli_output, cli_source_held, cli_source_rules
from loom.cli_curator import _line, _session_options
from loom.cli_docs import CLI_TEXT, docs_session, on_terminal
from loom.cli_holds import cause_words
from loom.cli_output import utc_minute
from loom.errors import LoomError, NotAppliedError, NotFound

SET_RETENTION: Final = "knowledge.source.set_retention"
INSPECT: Final = "knowledge.source.inspect"
UPDATE: Final = "knowledge.source.update"
# A kind's noun, as the header of `show` prints it.
KIND_NOUNS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "recording": "Zoom transcripts",
        "slack": "Slack channels",
        "gdrive": "Google Drive",
        "notion": "Notion",
        "linear": "Linear",
    }
)
# Item types as a count names them: (one, many).
TYPE_NOUNS: Final[Mapping[str, tuple[str, str]]] = MappingProxyType(
    {
        "meeting_transcript": ("meeting transcript", "meeting transcripts"),
        "slack_thread": ("Slack thread", "Slack threads"),
        "slack_channel_day": ("Slack channel day", "Slack channel days"),
        "other_document": ("document", "documents"),
    }
)
# How long a source with no retention of its own keeps its documents, after "kept", by
# kind: the dashboard's Sources row and Source details say the same (`KEPT_WHILE` in
# frontend/src/lib/knowledgeSources.ts; tests/unit/test_source_retention_words.py).
KEPT_WHILE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "recording": "until someone deletes them in Loom",
        "gdrive": "while Drive has them",
        "slack": "while Slack has them",
        "notion": "while Notion has them",
        "linear": "while Linear has them",
    }
)
# What a recording source that follows the store keeps, after "kept".
KEPT_WHILE_FOLLOWING: Final = "while Zoom has them"
UNREADABLE: Final = (
    "Loom couldn't read this source's retention settings: save them again with "
    "--retention-days or --no-retention."
)
_SHOW_UNREADABLE: Final = (
    "Loom couldn't read this source's retention settings: a namespace admin saves them "
    "again with the retention command's --retention-days or --no-retention."
)
_RETENTION_HELP: Final = """\
Change one source's retention: how many days after its own time (a meeting's start, a
document's last change) each document is deleted for good, and what that reaches
(knowledge.source.set_retention; knowledge.source.inspect reads the source's kind for the
summary). Only what is given changes. A change that deletes stored documents is previewed
first: at a terminal without --preview-sha256 the command previews, prints the counts and
asks for the source's name; elsewhere --dry-run prints the counts and the exact command that
applies them, with the full hash. A confirmed deletion waits one hour; stop it with
--cancel-pending and the id it printed. --follow-store deletes the transcripts Zoom has
deleted, once a Zoom check (--check-store) has finished. Needs a namespace admin. Exit 0
when the change was applied, made pending, cancelled or previewed, or the check started; 1
when the server refused it (the counts changed since the preview, a change already waits, a
missing confirm, no finished check), does not support it yet, or did not answer; 2 for flags
that do not go together.

  loom sources retention --namespace legal --name board-calls --retention-days 30 --dry-run
  loom sources retention --namespace legal --name board-calls --retention-days 30 \\
      --confirm board-calls --preview-sha256 <hash>
  loom sources retention --namespace legal --name board-calls --cancel-pending pc_31
  loom sources retention --namespace legal --name board-calls --no-retention
  loom sources retention --namespace legal --name board-calls --check-store
  loom sources retention --namespace legal --name board-calls --follow-store --dry-run
"""
_SHOW_HELP: Final = (
    "Print one source's retention, its pending deletions with the commands that stop them, "
    "everything it excludes with each undo, and, for namespace admins, the legal holds "
    "covering it and the deletions they defer (knowledge.source.inspect). Exit 0 when "
    "printed; 1 when the server refused the read or did not answer."
)
_LINKS_HELP: Final = (
    "Turn a Zoom source's recording links on or off: whether citations of its transcripts "
    "carry the meeting's Zoom share link with no passcode, which agents may paste. Turning "
    "them on asks for the source's name; turning them off needs nothing. A new source sets "
    "them with the server CLI's `loom knowledge source add --recording-links`."
)
_LINKS_OFF: Final = (
    "Recording links are off for {name}. Citations stop carrying them now, and the next sync "
    "pass removes them from storage."
)
_LINKS_ON: Final = (
    "Recording links are on for {name}. Citations gain each meeting's Zoom share link, "
    "without its passcode, over the next sync passes."
)
_LINKS_LEAD: Final = (
    "Turn on recording links for {name}? Citations of {transcripts} transcripts will carry a "
    "Zoom link that agents may paste."
)
_LINKS_UNSUPPORTED: Final = (
    "Not changed: the server that answered does not support recording links yet. Try again."
)
_CONFIRM_WITH_OFF: Final = (
    "loom sources links: --confirm goes with --on: turning links off needs no confirm"
)
_OPTOUT_HELP: Final = (
    "Set or clear the opt-out reaction of one Slack source. Setting a new reaction removes "
    "from Loom the stored threads whose first message carries it; Loom cannot count them "
    "before it reads Slack, so the command takes the source's name, not a preview hash. "
    "(clickhouse-loom CLI; signed in with `loom login`.)"
)
_OPTOUT_SET: Final = "Set the opt-out reaction of {name}."
_OPTOUT_CLEARED: Final = (
    "Cleared the opt-out reaction of {name}. Removals waiting on a legal hold are cancelled "
    "when the hold ends; removed threads come back at their channel's next read."
)
_NOTICE_CHANGED: Final = "The notice changed. Post the new text in each channel:"
_CONFIRM_WITH_CLEAR: Final = (
    "loom sources optout-reaction: --confirm goes with --reaction: clearing needs no confirm"
)
_NOTHING_CHANGED: Final = "Nothing was changed."
_SET_IT_WITH: Final = "Nothing was changed. Set it with:"
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "sources",
        help="one source's retention, exclusion rules and held values, previewed and "
        "confirmed, and a Zoom source's links",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="sources_cmd", required=True)

    retention = cmds.add_parser(
        "retention",
        help="change one source's retention",
        description=_RETENTION_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _common(retention)
    days = retention.add_mutually_exclusive_group()
    days.add_argument(
        "--retention-days",
        type=int,
        metavar="D",
        help="days after an item's own time its copy is deleted for good (1-36500)",
    )
    days.add_argument("--no-retention", action="store_true", help="clear the source's retention")
    retention.add_argument(
        "--retention-scope",
        choices=("discussions", "all"),
        help="discussions (meeting transcripts and Slack items) or all documents",
    )
    retention.add_argument(
        "--dry-run", action="store_true", help="print what it would delete; change nothing"
    )
    retention.add_argument(
        "--confirm", metavar="NAME", default="", help="the source's name, to delete documents"
    )
    retention.add_argument(
        "--preview-sha256",
        metavar="H",
        default="",
        help="the hash --dry-run printed, all 64 characters",
    )
    retention.add_argument(
        "--cancel-pending",
        metavar="ID",
        default="",
        help="stop the pending deletion with this id; send it alone",
    )
    follow = retention.add_mutually_exclusive_group()
    follow.add_argument(
        "--follow-store",
        dest="follow_store",
        action="store_const",
        const=True,
        default=None,
        help="Zoom sources: delete the transcripts Zoom has deleted, once a Zoom check has "
        "finished",
    )
    follow.add_argument(
        "--no-follow-store",
        dest="follow_store",
        action="store_const",
        const=False,
        help="Zoom sources: keep transcripts Zoom deleted",
    )
    retention.add_argument(
        "--check-store",
        action="store_true",
        help="Zoom sources: start a Zoom check of every stored transcript; send it alone",
    )

    show = cmds.add_parser("show", help="print one source's retention", description=_SHOW_HELP)
    _common(show)

    links = cmds.add_parser(
        "links", help="turn a Zoom source's recording links on or off", description=_LINKS_HELP
    )
    _common(links)
    switch = links.add_mutually_exclusive_group(required=True)
    switch.add_argument("--on", action="store_true", help="turn the source's recording links on")
    switch.add_argument("--off", action="store_true", help="turn the source's recording links off")
    links.add_argument(
        "--confirm", metavar="NAME", default="", help="the source's name, to turn links on"
    )
    _add_optout_reaction(cmds)
    cli_source_rules.add_parser(cmds, _common)
    cli_source_held.add_parser(cmds, _common)


def _add_optout_reaction(cmds: Any) -> None:
    optout = cmds.add_parser(
        "optout-reaction",
        help="set or clear a Slack source's opt-out reaction",
        description=_OPTOUT_HELP,
    )
    _common(optout)
    which = optout.add_mutually_exclusive_group(required=True)
    which.add_argument("--reaction", metavar="E", help="an emoji name, such as no_entry_sign")
    which.add_argument(
        "--clear",
        action="store_true",
        help="stop excluding threads by reaction; removed threads come back at their "
        "channel's next read",
    )
    optout.add_argument(
        "--confirm",
        metavar="NAME",
        default="",
        help="the source's name, required for a new reaction",
    )


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", required=True, help="the source's name")
    p.add_argument("--namespace", help="the source's namespace (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


# ---------------------------------------------------------------- words


def _plural(n: object, one: str, many: str = "") -> str:
    count = n if isinstance(n, int) else 0
    return f"{count} {one}" if count == 1 else f"{count} {many or one + 's'}"


def typed_counts(by_type: object) -> str:
    """`214 meeting transcripts and 3 documents`: the counts of `by_type` above 0."""
    counts = by_type if isinstance(by_type, Mapping) else {}
    parts = [
        _plural(n, *TYPE_NOUNS.get(str(t), (str(t), str(t))))
        for t, n in counts.items()
        if isinstance(n, int) and n > 0
    ]
    if not parts:
        return "0 documents"
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _change_counts(change: Mapping[str, Any], kind: str) -> str:
    """What a pending change deletes: its documents by type, or, for a chat source's
    retention change that deletes none, the older messages of the threads it cuts."""
    if kind == "slack" and change.get("cause") == "retention" and not change.get("documents"):
        return "older messages of chat threads past retention"
    return typed_counts(change.get("by_type"))


def retention_clause(days: object, scope: object, kind: str) -> str:
    """`30 days after the meeting`, or `none`: counted from the kind's item time, a
    meeting's start on a recording source and a file's or page's last change elsewhere
    (a Meet transcript in Drive included)."""
    if not isinstance(days, int) or days <= 0:
        return "none"
    span = _plural(days, "day")
    if kind == "recording":
        return f"{span} after the meeting"
    if kind == "slack":
        return f"{span} after the conversation"
    if scope == "discussions":
        return f"{span} after each document's last change, for meeting transcripts"
    return f"{span} after each document's last change"


def no_retention_label(kind: str, *, following: bool = False) -> str:
    """`No retention: kept while Drive has them`: what keeps the documents of a source with
    no retention of its own; a recording source that follows the store keeps them while
    Zoom has them."""
    kept = KEPT_WHILE_FOLLOWING if following and kind == "recording" else KEPT_WHILE.get(kind)
    return f"No retention: kept {kept}" if kept else "No retention"


def _day(value: object) -> str:
    """A time of an answer as `2026-12-20`."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _line(value)
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.strftime("%Y-%m-%d")


def _count(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) else "0"


def store_check_line(
    check: Mapping[str, Any],
    namespace: str,
    name: str,
    args: argparse.Namespace,
    *,
    following: bool = False,
) -> str:
    """A Zoom check's state in one line, with the command to run next; '' when no check
    ran, and for a source that follows the store already, whose sweeps ask Zoom and which
    takes no check."""
    if following:
        return ""
    state = str(check.get("state") or "")
    checked, total = _count(check.get("checked")), _count(check.get("total"))
    again = command(namespace, name, args, "--check-store")
    if state == "running":
        return f"Checking Zoom: {checked} of {total} transcripts."
    if state == "done":
        missing = _count(check.get("missing_at_store"))
        apply = command(namespace, name, args, "--follow-store", "--dry-run")
        return (
            f"Zoom check finished: Zoom no longer has {missing} of {total} transcripts. Turn on "
            f"deletion from this check until {_day(check.get('usable_until'))}: {apply}"
        )
    if state == "failed":
        reason = _line(check.get("error") or "no reason given").rstrip(".")
        return f"Zoom check stopped: {reason}. Check again: {again}"
    if state == "stale":
        return f"The Zoom check is older than 7 days. Check again: {again}"
    return ""


def command(namespace: str, name: str, args: argparse.Namespace, *flags: str) -> str:
    """A `loom sources retention` command as printed, which runs as printed: the full hash,
    the namespace the command read, and the `--org`, `--server` and `--profile` the run
    was given."""
    words = ["loom", "sources", "retention", "--namespace", namespace, "--name", name, *flags]
    return cli_output.printed_command(words, cli_output.session_words(args))


def cancel_command(
    namespace: str, name: str, args: argparse.Namespace, change: Mapping[str, Any]
) -> str:
    """The command that stops a pending change: `loom sources retention` for a retention
    change, `loom sources rules cancel` for an exclusion rule's."""
    change_id = str(change.get("id") or "")
    if str(change.get("cause") or "").startswith("rule"):
        return cli_source_rules.rules_command(
            "cancel", namespace, name, args, "--cancel-pending", change_id
        )
    return command(namespace, name, args, "--cancel-pending", change_id)


def _stop_line(
    namespace: str, name: str, args: argparse.Namespace, change: Mapping[str, Any]
) -> list[str]:
    """`To stop the deletion: <command>`, or nothing for a change this command cannot stop."""
    stop = cancel_command(namespace, name, args, change)
    return [f"To stop the deletion: {stop}"] if stop else []


def would_delete_lines(would: Mapping[str, Any]) -> list[str]:
    """What a change deletes and the threads it cuts, then what it keeps."""
    lines: list[str] = []
    found = _found(would)
    if found:
        deleted = int(would.get("decisions_deleted") or 0)
        decisions = f"{'at least ' if would.get('decisions_exact') is False else ''}{deleted}"
        lines.append(
            f"  Would delete {typed_counts(would.get('by_type'))} and {decisions} decisions "
            "mined only from them, for good, 1 hour after you confirm."
        )
        if kept := int(would.get("decisions_kept") or 0):
            lines.append(f"  {_plural(kept, 'decision')} a person kept stay, marked 'Source gone'.")
        if held := int(would.get("documents_on_hold") or 0):
            lines.append(
                f"  {_plural(held, 'document')} on legal hold are deleted when the hold is "
                "released."
            )
    held_threads = int(would.get("shortened_on_hold") or 0)
    lines += shortened_lines(_shortened(would), timed=not found, held=held_threads)
    if unknown := int(would.get("unknown_time") or 0):
        lines.append(f"  {_plural(unknown, 'document')} have no date and are kept.")
    return lines


def _found(would: Mapping[str, Any]) -> int:
    """The documents a preview deletes, the held ones included."""
    return int(would.get("documents") or 0) + int(would.get("documents_on_hold") or 0)


def _shortened(would: Mapping[str, Any]) -> int:
    return int(would.get("shortened") or 0)


def _cuts(would: Mapping[str, Any]) -> int:
    """The threads a preview cuts older messages from, the held ones included."""
    return _shortened(would) + int(would.get("shortened_on_hold") or 0)


def shortened_lines(n: int, *, timed: bool = False, held: int = 0) -> list[str]:
    """The `n` chat threads a change keeps that lose their messages past retention, then
    the `held` ones that lose them once the hold is released; `timed` says when, where no
    line of deleted documents says it."""
    lines: list[str] = []
    if n:
        what = "1 thread loses" if n == 1 else f"{n:,} threads lose"
        when = ", 1 hour after you confirm" if timed else ""
        lines.append(f"  {what} older messages, from every earlier version too{when}.")
    if held:
        what = (
            "1 thread on legal hold loses" if held == 1 else f"{held:,} threads on legal hold lose"
        )
        lines.append(f"  {what} older messages when the hold is released.")
    return lines


def refusal_lines(e: LoomError, namespace: str, name: str, args: argparse.Namespace) -> list[str]:
    """A refusal of `set_retention` in words, from its code and detail: the message, then
    what to run next. The hash is never shortened."""
    detail = e.detail if isinstance(e.detail, Mapping) else {}
    reason = str(detail.get("reason") or "")
    lines = [f"loom sources: {e.code}: {_line(detail.get('message') or e)}"]
    would = detail.get("would_delete")
    if reason == "change_pending" and isinstance(detail.get("pending_change"), Mapping):
        lines += _stop_line(namespace, name, args, detail["pending_change"])
    elif reason == "change_unreadable":
        for change_id in detail.get("change_ids") or []:
            lines.append(f"  {command(namespace, name, args, '--cancel-pending', str(change_id))}")
    elif reason == "preview_stale":
        if isinstance(would, Mapping):
            lines += would_delete_lines(would)
        lines.append("Preview again with --dry-run.")
    elif e.code == "CONFIRM_REQUIRED":
        if isinstance(would, Mapping):
            lines += would_delete_lines(would)
        lines.append("Preview with --dry-run, then run the command it prints.")
    elif reason == "store_check_required":
        start = command(namespace, name, args, "--check-store")
        lines = [f"Loom needs a finished Zoom check first. Start one with: {start}"]
        check = detail.get("store_check")
        if isinstance(check, Mapping) and check.get("state") == "running":
            lines.append(store_check_line(check, namespace, name, args))
    return lines


# ---------------------------------------------------------------- retention


def _body(args: argparse.Namespace) -> dict[str, Any]:
    body: dict[str, Any] = {"name": args.name}
    if args.cancel_pending:
        body["cancel_pending"] = args.cancel_pending
        return body
    if args.check_store:
        body["start_store_check"] = True
        return body
    if args.follow_store is not None:
        body["follow_store"] = args.follow_store
    if args.no_retention:
        body["retention_days"] = 0
    elif args.retention_days is not None:
        body["retention_days"] = args.retention_days
    if args.retention_scope:
        body["retention_scope"] = args.retention_scope
    if args.dry_run:
        body["dry_run"] = True
    if args.confirm:
        body["confirm"] = args.confirm
    if args.preview_sha256:
        body["preview_sha256"] = args.preview_sha256
    return body


def _value_flags(args: argparse.Namespace) -> list[str]:
    """The flags of the values asked, as an apply command repeats them."""
    flags: list[str] = []
    if args.follow_store is not None:
        flags.append("--follow-store" if args.follow_store else "--no-follow-store")
    if args.no_retention:
        flags.append("--no-retention")
    elif args.retention_days is not None:
        flags += ["--retention-days", str(args.retention_days)]
    if args.retention_scope:
        flags += ["--retention-scope", args.retention_scope]
    return flags


def _say(out: TextIO, lines: Sequence[str]) -> None:
    if lines:
        print("\n".join(lines), file=out)


def follow_preview_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace
) -> list[str]:
    """A dry run of turning follow-the-store on, in words: the check it needs first, or
    what the check found and the command that applies it."""
    name = str(answer.get("name") or args.name)
    check = answer.get("store_check") or {}
    would = answer.get("would_delete")
    if not isinstance(would, Mapping):
        lines = [f"Loom needs a finished Zoom check first for {_line(name)}."]
        if check.get("state") == "running":
            lines.append(store_check_line(check, namespace, name, args))
        else:
            lines.append(f"Start one with: {command(namespace, name, args, '--check-store')}")
        return lines
    missing, total = _count(check.get("missing_at_store")), _count(check.get("total"))
    lines = [
        f"Delete the transcripts Zoom has deleted, for {_line(name)}: Zoom no longer has "
        f"{missing} of {total} transcripts."
    ]
    flags = ["--follow-store"]
    if _found(would):
        lines += would_delete_lines(would)
        digest = str(would.get("preview_sha256") or "")
        flags += ["--confirm", name, "--preview-sha256", digest]
        expires = f" This preview expires at {utc_minute(would.get('expires_at'))}."
    else:
        expires = ""
    lines.append(f"Nothing was changed (--dry-run).{expires} Apply it with:")
    lines.append(f"  {command(namespace, name, args, *flags)}")
    return lines


def follow_off_preview_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace
) -> list[str]:
    """A dry run of turning follow-the-store off, which deletes nothing, and the command
    that applies it."""
    name = str(answer.get("name") or args.name)
    if not answer.get("follow_store"):
        return [f"{_line(name)} keeps transcripts Zoom deleted already; nothing to change."]
    return [
        f"{_line(name)} would keep transcripts Zoom deleted; turning this off deletes nothing.",
        "Nothing was changed (--dry-run). Apply it with:",
        f"  {command(namespace, name, args, '--no-follow-store')}",
    ]


def preview_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace, kind: str
) -> list[str]:
    """A dry run in words, and the command that applies it."""
    if args.follow_store is not None:
        follow = follow_preview_lines if args.follow_store else follow_off_preview_lines
        return follow(answer, namespace, args)
    name = str(answer.get("name") or args.name)
    days = 0 if args.no_retention else args.retention_days
    asked = retention_clause(
        days if days is not None else answer.get("retention_days"),
        args.retention_scope or answer.get("retention_scope"),
        kind,
    )
    now = retention_clause(answer.get("retention_days"), answer.get("retention_scope"), kind)
    lines = [f"Retention of {_line(name)}: {asked} (now: {now})."]
    would = answer.get("would_delete") or {}
    lines += would_delete_lines(would)
    if answer.get("retention_unreadable"):
        lines.append(UNREADABLE)
    flags = _value_flags(args)
    if _found(would) or _cuts(would):
        digest = str(would.get("preview_sha256") or "")
        flags += ["--confirm", name, "--preview-sha256", digest]
        expires = f" This preview expires at {utc_minute(would.get('expires_at'))}."
    else:
        expires = ""
    lines.append(f"Nothing was changed (--dry-run).{expires} Apply it with:")
    lines.append(f"  {command(namespace, name, args, *flags)}")
    return lines


def answer_lines(
    answer: Mapping[str, Any],
    namespace: str,
    args: argparse.Namespace,
    kind: str,
    *,
    shortened: int = 0,
) -> list[str]:
    """What an applied call did; `shortened`, the threads its confirmed preview counted
    as losing older messages."""
    name = str(answer.get("name") or args.name)
    lines: list[str] = []
    change = answer.get("pending_change") if args.cancel_pending == "" else None
    if args.check_store:
        check = answer.get("store_check") or {}
        line = store_check_line(check, namespace, name, args)
        lines.append(line or "The server did not start a Zoom check.")
    elif args.cancel_pending:
        lines.append(_line(answer.get("restored") or "Nothing was changed."))
    elif args.follow_store is not None and not (isinstance(change, Mapping) and change):
        on = bool(answer.get("follow_store"))
        state = (
            "deletes the transcripts Zoom has deleted" if on else "keeps transcripts Zoom deleted"
        )
        done = "" if answer.get("changed") else " already; nothing was changed"
        lines.append(f"{_line(name)} {state}{done}.")
    elif isinstance(change, Mapping) and answer.get("changed"):
        change_id = _line(change.get("id"))
        lead = (
            f"Change {change_id} turns on deleting transcripts Zoom deleted"
            if change.get("cause") == "store_check"
            else f"Retention change {change_id}"
        )
        when = utc_minute(change.get("deletes_at"))
        lines.append(f"{lead}: {_change_counts(change, kind)} will be deleted at {when}.")
        lines += shortened_lines(shortened)
        lines += _stop_line(namespace, name, args, change)
    elif answer.get("changed"):
        clause = retention_clause(answer.get("retention_days"), answer.get("retention_scope"), kind)
        lines.append(f"Retention of {_line(name)}: {clause}.")
    else:
        clause = retention_clause(answer.get("retention_days"), answer.get("retention_scope"), kind)
        lines.append(f"Retention of {_line(name)} already reads {clause}; nothing was changed.")
    if answer.get("retention_unreadable"):
        lines.append(UNREADABLE)
    return lines


async def _retention(args: argparse.Namespace, base_url: str | None) -> int:
    out = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the answer
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        body = _body(args)
        kind = ""
        shortened = 0
        at_terminal = (
            not (args.dry_run or args.preview_sha256 or args.cancel_pending or args.check_store)
            and args.follow_store is not False
            and sys.stdin.isatty()
        )
        try:
            if at_terminal:
                preview = await agent.call(SET_RETENTION, {**body, "dry_run": True})
                if missed := _missed(preview, body):
                    return _not_applied(missed)
                kind = await _kind(agent, args.name)
                would = preview.get("would_delete") or {}
                shortened = _shortened(would)
                # Cutting older messages from threads takes the confirm, as deleting does.
                if _found(would) or _cuts(would):
                    _say(out, preview_lines(preview, namespace, args, kind)[:-2])
                    with contextlib.redirect_stdout(out):  # input() prompts there
                        prompt = "Type the source's name to confirm: "
                        typed = (await asyncio.to_thread(input, prompt)).strip()
                    if typed != str(preview.get("name") or args.name):
                        _say(out, ["Nothing was changed."])
                        return EXIT_REFUSED
                    body |= {"confirm": typed, "preview_sha256": would.get("preview_sha256")}
            answer = await agent.call(SET_RETENTION, body)
        except NotFound as e:
            if not e.detail.get("code"):  # a server a release behind: no route for the op
                print(_not_supported(SET_RETENTION), file=sys.stderr)
                return EXIT_REFUSED
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED
        except LoomError as e:
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED
        if missed := _missed(answer, body):
            return _not_applied(missed)
        if args.json:
            print(json.dumps(answer, indent=2, default=str))
        kind = kind or await _kind(agent, args.name)
        if args.dry_run:
            _say(out, preview_lines(answer, namespace, args, kind))
        else:
            _say(out, answer_lines(answer, namespace, args, kind, shortened=shortened))
    cli_output.print_notes(answer)
    return EXIT_OK


async def _kind(agent: Any, name: str) -> str:
    """The source's kind, for the words of its retention; '' when it cannot be read."""
    try:
        listed = await agent.call(INSPECT, {"name": name})
    except LoomError:
        return ""
    return str(listed.get("kind") or "")


def _not_supported(what: str) -> str:
    return CLI_TEXT["cli.not_supported"].format(field=what, what="changed")


def _not_applied(fields: Sequence[str]) -> int:
    """Fields of the change that the server answered without: the line both CLIs print for
    them, and exit 1. The same change sent after the upgrade applies the field and leaves
    what the server applied as it is, so the line asks for that, whatever the server
    stored. It names the setting, not the `confirm` that only guards it, as the dashboard
    does."""
    named = [f for f in fields if f != "confirm"] or fields
    print(f"loom sources: {cli_output.not_applied_line(named)}", file=sys.stderr)
    return EXIT_REFUSED


# What a retention body carries beside the settings it changes: the source it names and the
# guard of a confirmed change.
_NOT_SETTINGS: Final = frozenset({"name", "confirm", "preview_sha256"})


def _missed(answer: Mapping[str, Any], body: Mapping[str, Any]) -> list[str]:
    """The settings of `body` the answer names in `ignored_args`. The op has no entry in
    `APPLIED_FIELDS`, so the transport raises `NotAppliedError` for none of them: the
    command reads the answer itself before it words the change as made."""
    return cli_output.unapplied(answer, (k for k in body if k not in _NOT_SETTINGS))


# ---------------------------------------------------------------- show


def show_lines(answer: Mapping[str, Any], namespace: str, args: argparse.Namespace) -> list[str]:
    """`show`'s lines, each only when its field is served."""
    name = str(answer.get("name") or args.name)
    kind = str(answer.get("kind") or "")
    noun = KIND_NOUNS.get(kind, kind)
    lines = [
        f"{_line(name)} ({noun}) in {_line(namespace)}"
        if noun
        else f"{_line(name)} in {_line(namespace)}"
    ]
    days = answer.get("retention_days")
    if answer.get("retention_unreadable"):
        lines.append(_SHOW_UNREADABLE)
    elif isinstance(days, int) and days > 0:
        clause = retention_clause(days, answer.get("retention_scope"), kind)
        lines.append(f"Retention: {clause}.")
        if unknown := int(answer.get("retention_unknown_time") or 0):
            lines.append(f"  {_plural(unknown, 'document')} have no date and are kept.")
    # '' scope for a source that takes none; beside a pending deletion the label would say
    # two things at once, as the dashboard's `retentionSummary` holds too.
    elif days == 0 and answer.get("retention_scope") and not answer.get("pending_changes"):
        following = answer.get("follow_store") is True
        lines.append(f"{no_retention_label(kind, following=following)}.")
    if kind == "recording" and "follow_store" in answer:
        lines += _follow_lines(answer, namespace, name, args)
    for change in answer.get("pending_changes") or []:
        if not isinstance(change, Mapping):
            continue
        cause = str(change.get("cause") or "")
        lines.append(
            f"Pending {_line(change.get('id'))} ({_line(cause)}): "
            f"{_change_counts(change, kind)} will be deleted at "
            f"{utc_minute(change.get('deletes_at'))}."
        )
        if change.get("confirmed_by") is not None:  # an admin's view
            lines += [f"  {line}" for line in _stop_line(namespace, name, args, change)]
    if kind == "recording" and "recording_links" in answer:
        lines.append(f"Recording links: {'on' if answer.get('recording_links') else 'off'}.")
    if holds := [str(h) for h in answer.get("hold_ids") or []]:
        lines.append(f"On legal holds: {', '.join(_line(h) for h in holds)}.")
    if "secret_policy" in answer:
        lines.append(_secrets_line(answer))
    deferred = answer.get("deferred_deletions")
    if isinstance(deferred, Mapping):
        counts = {str(c): n for c, n in deferred.items() if isinstance(n, int) and n > 0}
        if counts:
            words = ", ".join(f"{cause_words(c, kind)} {n}" for c, n in sorted(counts.items()))
            lines.append(f"Deferred by legal holds: {sum(counts.values())} ({words}).")
    return lines + cli_source_rules.excluded_lines(answer, namespace, args)


# What a source's documents do with a credential-shaped value, by its secret policy.
_SECRET_WORDS = {
    "redact": "masked",
    "hold": "held apart behind a placeholder",
    "refuse": "the document is not stored",
}


def _secrets_line(answer: Mapping[str, Any]) -> str:
    """The source's secret policy ('' follows the deployment's default) and how many
    allow patterns it keeps."""
    policy = str(answer.get("secret_policy") or "")
    words = _SECRET_WORDS.get(policy, "as the deployment's default policy says")
    allowed = answer.get("secret_allow_pattern_count")
    tail = f"; {_plural(allowed, 'allow pattern')}" if isinstance(allowed, int) and allowed else ""
    return f"Secrets: {words}{tail}."


def _follow_lines(
    answer: Mapping[str, Any], namespace: str, name: str, args: argparse.Namespace
) -> list[str]:
    """A recording source's follow-the-store switch, then its store check when served."""
    following = answer.get("follow_store") is True
    lines = [f"Delete transcripts Zoom has deleted: {'on' if following else 'off'}."]
    check = answer.get("store_check")
    if isinstance(check, Mapping):
        if line := store_check_line(check, namespace, name, args, following=following):
            lines.append(line)
    return lines


async def _show(args: argparse.Namespace, base_url: str | None) -> int:
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        try:
            answer = await agent.call(INSPECT, {"name": args.name})
        except LoomError as e:
            message = e.detail.get("message") if isinstance(e.detail, Mapping) else None
            print(f"loom sources: {e.code}: {_line(message or e)}", file=sys.stderr)
            return EXIT_REFUSED
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        _say(sys.stdout, show_lines(answer, namespace, args))
    cli_output.print_notes(answer)
    return EXIT_OK


# ---------------------------------------------------------------- links


def links_command(name: str, args: argparse.Namespace) -> str:
    """The `loom sources links --on` command that applies the change, as printed: the
    `--namespace`, `--org`, `--server` and `--profile` the run was given, and the source's
    name as `--confirm`. No hash: turning links on deletes nothing."""
    words = ["loom", "sources", "links"]
    if args.namespace:
        words += ["--namespace", args.namespace]
    words += ["--name", name, "--on"]
    return cli_output.printed_command(words, cli_output.session_words(args), ["--confirm", name])


async def _confirm_by_name(
    send: Callable[[str], Awaitable[Mapping[str, Any]]],
    *,
    name: str,
    confirm: str,
    lead: Callable[[Mapping[str, Any]], str],
    apply: str,
) -> Mapping[str, Any] | int:
    """A change confirmed with the source's name: `send` once with `confirm` ('' for
    none). When the server answers CONFIRM_REQUIRED to a call without a confirm, the line
    `lead` makes of its detail; then at a terminal the name asked for and sent again, and
    off one `apply`, the command that confirms it, and exit 1. A name the server refuses,
    given or typed, prints the name to type and, off a terminal, `apply`; it is not asked
    for again. Answers the server's answer, or the exit code once a refusal is printed."""
    try:
        return await send(confirm)
    except LoomError as e:
        if e.code != "CONFIRM_REQUIRED":
            raise
        detail = e.detail if isinstance(e.detail, Mapping) else {}
    if confirm:
        return _wrong_name(name, apply)
    print(lead(detail), file=sys.stderr)
    if not on_terminal():
        print(apply, file=sys.stderr)
        return EXIT_REFUSED
    try:
        with contextlib.redirect_stdout(sys.stderr):  # input() prompts there
            typed = (await asyncio.to_thread(input, f"Type {_line(name)} to confirm: ")).strip()
    except EOFError:
        typed = ""
    if not typed:
        print("Not changed.", file=sys.stderr)
        return EXIT_REFUSED
    try:
        return await send(typed)
    except LoomError as e:
        if e.code != "CONFIRM_REQUIRED":
            raise
    return _wrong_name(name, apply)


def _wrong_name(name: str, apply: str) -> int:
    """A confirm the server refused: the name to type, then off a terminal the command
    that applies the change; exit 1."""
    print(f"Not changed: the name to type is {_line(name)}.", file=sys.stderr)
    if not on_terminal():
        print(apply, file=sys.stderr)
    return EXIT_REFUSED


def _transcripts(detail: Mapping[str, Any]) -> str:
    n = detail.get("transcripts")
    return f"{n:,}" if isinstance(n, int) else "its"


async def _links(args: argparse.Namespace, base_url: str | None) -> int:
    out = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the answer
    async with docs_session(args, base_url) as agent:

        async def send(confirm: str) -> Mapping[str, Any]:
            body: dict[str, Any] = {"name": args.name, "recording_links": bool(args.on)}
            if confirm:
                body["confirm"] = confirm
            return await agent.call(UPDATE, body)

        try:
            if args.off:
                answer: Mapping[str, Any] | int = await send("")
            else:
                answer = await _confirm_by_name(
                    send,
                    name=args.name,
                    confirm=args.confirm,
                    lead=lambda d: _LINKS_LEAD.format(
                        name=_line(args.name), transcripts=_transcripts(d)
                    ),
                    apply=links_command(args.name, args),
                )
        except NotAppliedError as e:
            return _not_applied(e.fields)
        except LoomError as e:
            if e.code == "BAD_KIND":  # a replica a release behind refuses the update
                print(_LINKS_UNSUPPORTED, file=sys.stderr)
                return EXIT_USAGE
            message = e.detail.get("message") if isinstance(e.detail, Mapping) else None
            print(f"loom sources: {e.code}: {_line(message or e)}", file=sys.stderr)
            return EXIT_REFUSED
    if isinstance(answer, int):
        return answer
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    name = _line(answer.get("name") or args.name)
    _say(out, [(_LINKS_ON if args.on else _LINKS_OFF).format(name=name)])
    cli_output.print_notes(answer)
    return EXIT_OK


# ---------------------------------------------------------------- the opt-out reaction


def optout_apply_command(args: argparse.Namespace) -> str:
    """The `loom sources optout-reaction` command that sets the reaction, as printed: the
    flags as given, with the source's name as the one `--confirm`."""
    words = ["loom", "sources", "optout-reaction"]
    if args.namespace:
        words += ["--namespace", args.namespace]
    words += ["--name", args.name, "--reaction", args.reaction]
    return cli_output.printed_command(
        words, cli_output.session_words(args), ["--confirm", args.name]
    )


async def _optout(args: argparse.Namespace, base_url: str | None) -> int:
    out = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the answer
    async with docs_session(args, base_url) as agent:

        async def send(confirm: str) -> Mapping[str, Any]:
            body: dict[str, Any] = {"name": args.name, "optout_reaction": args.reaction or ""}
            if confirm:
                body["confirm"] = confirm
            return await agent.call(UPDATE, body)

        try:
            # The notice before, so the answer says when the change rewrote it.
            before = await agent.call(INSPECT, {"name": args.name, "details": True})
            answer: Mapping[str, Any] | int = (
                await send("") if args.clear else await _optout_confirmed(send, args)
            )
        except NotAppliedError as e:
            return _not_applied(e.fields)
        except LoomError as e:
            message = e.detail.get("message") if isinstance(e.detail, Mapping) else None
            print(f"loom sources: {e.code}: {_line(message or e)}", file=sys.stderr)
            return EXIT_REFUSED
    if isinstance(answer, int):
        return answer
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    name = _line(answer.get("name") or args.name)
    lines = [(_OPTOUT_CLEARED if args.clear else _OPTOUT_SET).format(name=name)]
    notice = str(answer.get("notice") or "")
    if notice and notice != str(before.get("notice") or ""):
        lines += [_NOTICE_CHANGED, notice]
    _say(out, lines)
    cli_output.print_notes(answer)
    return EXIT_OK


async def _optout_confirmed(
    send: Callable[[str], Awaitable[Mapping[str, Any]]], args: argparse.Namespace
) -> Mapping[str, Any] | int:
    """A new reaction, sent with the `--confirm` given. Answered CONFIRM_REQUIRED, the
    server's message; then at a terminal the source's name asked for and, typed right,
    sent again (anything else changes nothing, with no second request), and off one the
    command that sets it. Answers the server's answer, or exit 1."""
    try:
        return await send(args.confirm)
    except LoomError as e:
        if e.code != "CONFIRM_REQUIRED":
            raise
        detail = e.detail if isinstance(e.detail, Mapping) else {}
        message = _line(detail.get("message") or e)
    print(f"loom sources: {message}", file=sys.stderr)
    if not on_terminal():
        print(f"{_SET_IT_WITH}\n  {optout_apply_command(args)}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        with contextlib.redirect_stdout(sys.stderr):  # input() prompts there
            typed = await asyncio.to_thread(input, f"Type {_line(args.name)} to set it: ")
    except EOFError:
        typed = ""
    if typed.strip() != args.name.strip():
        print(_NOTHING_CHANGED, file=sys.stderr)
        return EXIT_REFUSED
    return await send(typed.strip())


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom sources`."""
    if args.sources_cmd == "rules":
        return cli_source_rules.run(args, base_url)
    if args.sources_cmd == "held":
        return cli_source_held.run(args, base_url)
    if args.sources_cmd == "optout-reaction":
        if args.clear and args.confirm:
            print(_CONFIRM_WITH_CLEAR, file=sys.stderr)
            return EXIT_USAGE
        return asyncio.run(_optout(args, base_url))
    if args.sources_cmd == "show":
        return asyncio.run(_show(args, base_url))
    if args.sources_cmd == "links":
        if args.off and args.confirm:
            print(_CONFIRM_WITH_OFF, file=sys.stderr)
            return EXIT_USAGE
        return asyncio.run(_links(args, base_url))
    values = (
        args.retention_days is not None
        or args.no_retention
        or args.retention_scope
        or args.follow_store is not None
        or args.dry_run
        or args.confirm
        or args.preview_sha256
    )
    if args.cancel_pending and (values or args.check_store):
        print("loom sources retention: --cancel-pending goes alone", file=sys.stderr)
        return EXIT_USAGE
    if args.check_store and values:
        print("loom sources retention: --check-store goes alone", file=sys.stderr)
        return EXIT_USAGE
    if args.retention_days is not None and not 1 <= args.retention_days <= 36500:
        print(
            "loom sources retention: --retention-days takes 1 to 36500; clear it with "
            "--no-retention",
            file=sys.stderr,
        )
        return EXIT_USAGE
    return asyncio.run(_retention(args, base_url))
