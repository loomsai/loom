"""`loom sources`: one source's retention, read, previewed, confirmed and cancelled, and a
Zoom source's recording links turned on or off.

  loom sources show --namespace legal --name board-calls
  loom sources retention --namespace legal --name board-calls --retention-days 30 --dry-run
  loom sources retention --namespace legal --name board-calls --cancel-pending pc_31
  loom sources links --namespace legal --name board-calls --on

Signs in with the `loom login` session (pip install clickhouse-loom). `show` prints what the
caller may read of the source; every other command needs a namespace admin. A change that
deletes stored documents is previewed first and confirmed with the source's name and the
preview's hash; turning recording links on is confirmed with the source's name. Adding a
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

from loom import cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_docs import CLI_TEXT, docs_session, on_terminal
from loom.cli_holds import cause_words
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
(knowledge.source.set_retention). Only what is given changes. A change that deletes stored
documents is previewed first: at a terminal without --preview-sha256 the command previews,
prints the counts and asks for the source's name; elsewhere --dry-run prints the counts and
the exact command that applies them, with the full hash. A confirmed deletion waits one hour;
stop it with --cancel-pending and the id it printed. Needs a namespace admin. Exit 0 when
the change was applied, made pending, cancelled or previewed; 1 when the server refused it
(the counts changed since the preview, a change already waits, a missing confirm), does not
support it yet, or did not answer; 2 for flags that do not go together.

  loom sources retention --namespace legal --name board-calls --retention-days 30 --dry-run
  loom sources retention --namespace legal --name board-calls --retention-days 30 \\
      --confirm board-calls --preview-sha256 <hash>
  loom sources retention --namespace legal --name board-calls --cancel-pending pc_31
  loom sources retention --namespace legal --name board-calls --no-retention
"""
_SHOW_HELP: Final = (
    "Print one source's retention, its pending deletions with the commands that stop them, "
    "and, for namespace admins, the legal holds covering it and the deletions they defer "
    "(knowledge.source.inspect). Exit 0 when printed; 1 when the server refused the read or "
    "did not answer."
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
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "sources",
        help="one source's retention, previewed and confirmed, and a Zoom source's links",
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


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", required=True, help="the source's name")
    p.add_argument("--namespace", help="the source's namespace (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


# ---------------------------------------------------------------- words


def _plural(n: object, one: str, many: str = "") -> str:
    count = n if isinstance(n, int) else 0
    return f"{count} {one}" if count == 1 else f"{count} {many or one + 's'}"


def _when(value: object) -> str:
    """A time of an answer as `2026-12-13 15:05 UTC`."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _line(value)
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.strftime("%Y-%m-%d %H:%M UTC")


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


def no_retention_label(kind: str) -> str:
    """`No retention: kept while Drive has them`: what keeps the documents of a source with
    no retention of its own."""
    kept = KEPT_WHILE.get(kind)
    return f"No retention: kept {kept}" if kept else "No retention"


def command(namespace: str, name: str, args: argparse.Namespace, *flags: str) -> str:
    """A `loom sources retention` command as printed, which runs as printed: the full hash,
    the namespace the command read, and the `--org`, `--server` and `--profile` the run
    was given."""
    words = ["loom", "sources", "retention", "--namespace", namespace, "--name", name, *flags]
    return cli_output.printed_command(words, cli_output.session_words(args))


def cancel_command(
    namespace: str, name: str, args: argparse.Namespace, change: Mapping[str, Any]
) -> str:
    """The command that stops a pending change; '' for an exclusion rule's change, which
    `loom sources retention` does not stop."""
    if str(change.get("cause") or "").startswith("rule"):
        return ""
    return command(namespace, name, args, "--cancel-pending", str(change.get("id") or ""))


def _stop_line(
    namespace: str, name: str, args: argparse.Namespace, change: Mapping[str, Any]
) -> list[str]:
    """`To stop the deletion: <command>`, or nothing for a change this command cannot stop."""
    stop = cancel_command(namespace, name, args, change)
    return [f"To stop the deletion: {stop}"] if stop else []


def would_delete_lines(would: Mapping[str, Any]) -> list[str]:
    """What a change deletes, then what it keeps."""
    deleted = int(would.get("decisions_deleted") or 0)
    decisions = f"{'at least ' if would.get('decisions_exact') is False else ''}{deleted}"
    lines = [
        f"  Would delete {typed_counts(would.get('by_type'))} and {decisions} decisions mined "
        "only from them, for good, 1 hour after you confirm."
    ]
    if kept := int(would.get("decisions_kept") or 0):
        lines.append(f"  {_plural(kept, 'decision')} a person kept stay, marked 'Source gone'.")
    if held := int(would.get("documents_on_hold") or 0):
        lines.append(
            f"  {_plural(held, 'document')} on legal hold are deleted when the hold is released."
        )
    if unknown := int(would.get("unknown_time") or 0):
        lines.append(f"  {_plural(unknown, 'document')} have no date and are kept.")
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
    return lines


# ---------------------------------------------------------------- retention


def _body(args: argparse.Namespace) -> dict[str, Any]:
    body: dict[str, Any] = {"name": args.name}
    if args.cancel_pending:
        body["cancel_pending"] = args.cancel_pending
        return body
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


def preview_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace, kind: str
) -> list[str]:
    """A dry run in words, and the command that applies it."""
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
    found = int(would.get("documents") or 0) + int(would.get("documents_on_hold") or 0)
    if found:
        lines += would_delete_lines(would)
    elif unknown := int(would.get("unknown_time") or 0):
        lines.append(f"  {_plural(unknown, 'document')} have no date and are kept.")
    if answer.get("retention_unreadable"):
        lines.append(UNREADABLE)
    flags = _value_flags(args)
    if found:
        digest = str(would.get("preview_sha256") or "")
        flags += ["--confirm", name, "--preview-sha256", digest]
        expires = f" This preview expires at {_when(would.get('expires_at'))}."
    else:
        expires = ""
    lines.append(f"Nothing was changed (--dry-run).{expires} Apply it with:")
    lines.append(f"  {command(namespace, name, args, *flags)}")
    return lines


def answer_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace, kind: str
) -> list[str]:
    """What an applied call did."""
    name = str(answer.get("name") or args.name)
    lines: list[str] = []
    change = answer.get("pending_change") if args.cancel_pending == "" else None
    if args.cancel_pending:
        lines.append(_line(answer.get("restored") or "Nothing was changed."))
    elif isinstance(change, Mapping) and answer.get("changed"):
        lines.append(
            f"Retention change {_line(change.get('id'))}: {typed_counts(change.get('by_type'))} "
            f"will be deleted at {_when(change.get('deletes_at'))}."
        )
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
        at_terminal = (
            not (args.dry_run or args.preview_sha256 or args.cancel_pending) and sys.stdin.isatty()
        )
        try:
            if at_terminal:
                preview = await agent.call(SET_RETENTION, {**body, "dry_run": True})
                kind = await _kind(agent, args.name)
                would = preview.get("would_delete") or {}
                found = int(would.get("documents") or 0) + int(would.get("documents_on_hold") or 0)
                if found:
                    _say(out, preview_lines(preview, namespace, args, kind)[:-2])
                    with contextlib.redirect_stdout(out):  # input() prompts there
                        prompt = "Type the source's name to confirm: "
                        typed = (await asyncio.to_thread(input, prompt)).strip()
                    if typed != str(preview.get("name") or args.name):
                        _say(out, ["Nothing was changed."])
                        return EXIT_REFUSED
                    body |= {"confirm": typed, "preview_sha256": would.get("preview_sha256")}
            answer = await agent.call(SET_RETENTION, body)
        except NotAppliedError as e:
            print(_not_supported(", ".join(e.fields)), file=sys.stderr)
            return EXIT_REFUSED
        except NotFound as e:
            if not e.detail.get("code"):  # a server a release behind: no route for the op
                print(_not_supported(SET_RETENTION), file=sys.stderr)
                return EXIT_REFUSED
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED
        except LoomError as e:
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED
        if args.json:
            print(json.dumps(answer, indent=2, default=str))
        kind = kind or await _kind(agent, args.name)
        if args.dry_run:
            _say(out, preview_lines(answer, namespace, args, kind))
        else:
            _say(out, answer_lines(answer, namespace, args, kind))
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
        lines.append(f"{no_retention_label(kind)}.")
    for change in answer.get("pending_changes") or []:
        if not isinstance(change, Mapping):
            continue
        cause = str(change.get("cause") or "")
        lines.append(
            f"Pending {_line(change.get('id'))} ({_line(cause)}): "
            f"{typed_counts(change.get('by_type'))} will be deleted at "
            f"{_when(change.get('deletes_at'))}."
        )
        if change.get("confirmed_by") is not None:  # an admin's view
            lines += [f"  {line}" for line in _stop_line(namespace, name, args, change)]
    if kind == "recording" and "recording_links" in answer:
        lines.append(f"Recording links: {'on' if answer.get('recording_links') else 'off'}.")
    if holds := [str(h) for h in answer.get("hold_ids") or []]:
        lines.append(f"On legal holds: {', '.join(_line(h) for h in holds)}.")
    deferred = answer.get("deferred_deletions")
    if isinstance(deferred, Mapping):
        counts = {str(c): n for c, n in deferred.items() if isinstance(n, int) and n > 0}
        if counts:
            words = ", ".join(f"{cause_words(c, kind)} {n}" for c, n in sorted(counts.items()))
            lines.append(f"Deferred by legal holds: {sum(counts.values())} ({words}).")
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
        except NotAppliedError:
            print(_LINKS_UNSUPPORTED, file=sys.stderr)
            return EXIT_USAGE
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


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom sources`."""
    if args.sources_cmd == "show":
        return asyncio.run(_show(args, base_url))
    if args.sources_cmd == "links":
        if args.off and args.confirm:
            print(_CONFIRM_WITH_OFF, file=sys.stderr)
            return EXIT_USAGE
        return asyncio.run(_links(args, base_url))
    if args.cancel_pending and (
        args.retention_days is not None
        or args.no_retention
        or args.retention_scope
        or args.dry_run
        or args.confirm
        or args.preview_sha256
    ):
        print("loom sources retention: --cancel-pending goes alone", file=sys.stderr)
        return EXIT_USAGE
    if args.retention_days is not None and not 1 <= args.retention_days <= 36500:
        print(
            "loom sources retention: --retention-days takes 1 to 36500; clear it with "
            "--no-retention",
            file=sys.stderr,
        )
        return EXIT_USAGE
    return asyncio.run(_retention(args, base_url))
