"""`loom sources rules`: one source's exclusion rules, listed, previewed, added, removed and
cancelled (knowledge.source.set_rules), and the Excluded block `loom sources show` prints.

  loom sources rules list --namespace legal --name board-calls
  loom sources rules add --namespace legal --name board-calls --title-contains '[privileged]' \\
      --dry-run
  loom sources rules cancel --namespace legal --name board-calls --cancel-pending pc_31
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final, TextIO
from zoneinfo import ZoneInfo

from loom import cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_docs import CLI_TEXT, docs_session
from loom.cli_output import utc_minute
from loom.errors import LoomError, NotFound

SET_RULES: Final = "knowledge.source.set_rules"
INSPECT: Final = "knowledge.source.inspect"
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2

RULES_HELP: Final = """\
One source's exclusion rules (knowledge.source.set_rules; add and remove read the source's
kind with knowledge.source.inspect). A rule stops matching items before Loom fetches them
(a --min-length rule: once Loom has read them, before it stores them), from the moment it
is saved, and deletes for good the stored items it matches: one hour after you confirm, or
at once for a --document rule, which records why (--reason, default privacy) and who asked
(--requester, default you). A rule that deletes is previewed first: at a terminal without
--preview-sha256 the command previews, prints the counts and asks for the source's name;
elsewhere --dry-run prints the counts and the exact command that applies them, with the
full hash. Stop a deletion within its hour with `rules cancel --cancel-pending` and the id
it printed. Needs a namespace admin. Exit 0 when the change was applied, made pending,
cancelled or previewed; 1 when the server refused it, does not support it yet, or did not
answer; 2 for flags that do not go together.

  loom sources rules list --namespace legal --name board-calls
  loom sources rules add --namespace legal --name board-calls --title-contains '[privileged]' \\
      --dry-run
  loom sources rules add --namespace legal --name board-calls \\
      --document https://drive.google.com/file/d/1AbC/view --reason privacy
  loom sources rules add --namespace eng --name eng-chat --non-human --dry-run
  loom sources rules remove --namespace legal --name board-calls --rule r_14 --dry-run
  loom sources rules cancel --namespace legal --name board-calls --cancel-pending pc_31
"""
# Why a document rule removes its document, as the server records it.
REASONS: Final = ("privacy", "legal", "quality", "other")
# The store in a sentence about what comes back, by kind: the dashboard's `storeStill`
# says the same (frontend/src/lib/knowledgeSources.ts).
STORE_STILL: Final[Mapping[str, str]] = {
    "recording": "that Zoom still lists (last 30 days)",
    "gdrive": "that Drive still has",
    "notion": "that Notion still has",
    "linear": "that Linear still has",
    "slack": "that Slack still has",
}
# What a rule's stored items are, by kind: (one, many).
ITEM_NOUNS: Final[Mapping[str, tuple[str, str]]] = {
    "recording": ("stored transcript", "stored transcripts"),
    "slack": ("stored thread", "stored threads"),
}
# Why a rule can't check some stored items, by reason; `{n}` is the count with its noun,
# and the other fields agree with it (`_unchecked_words`).
UNCHECKED_WORDS: Final[Mapping[str, str]] = {
    "no_participant_data": "{n} {has} no attendee data, so this rule can't match {them}; "
    "{stay} in Loom.",
    "no_participant_emails": "{n} {has} no attendee emails, so this rule can't match {them}; "
    "{stay} in Loom.",
    "no_slack_ids": "{n} {has} no Slack user ids, so this rule can't match {them}; {stay} in Loom.",
    "no_topic": "{n} {has} no meeting topic Loom can read; {stay} in Loom.",
    "text_not_read": "{n} {is_} too far into {its} day for this preview to read; Loom checks "
    "{them} at the next sync.",
    "no_author": "{n} {has} no author Loom can read, so this rule can't match {them}; "
    "{stay} in Loom.",
    "no_labels": "{n} {has} no labels Loom recorded, so this rule can't match {them}; "
    "{stay} in Loom.",
    "no_container": "{n} {has} no container Loom recorded, so this rule can't match {them}; "
    "{stay} in Loom.",
    "no_path": "{n} {has} no path Loom recorded, so this rule can't match {them}; {stay} in Loom.",
    "no_chars": "{n} {has} no length Loom can read; {stay} in Loom.",
}
# One flag per rule kind: (dest, flag, kind, value key).
RULE_FLAGS: Final = (
    ("title_contains", "--title-contains", "title_contains", "text"),
    ("email", "--email", "participant", "email"),
    ("slack_user_id", "--slack-user-id", "participant", "slack_user_id"),
    ("speaker_name", "--speaker-name", "participant", "speaker_name"),
    ("meeting", "--meeting", "meeting", "meeting_id"),
    ("occurrence", "--occurrence", "occurrence", "meeting_id"),
    ("thread", "--thread", "thread", "permalink"),
    ("document", "--document", "document", "address"),
    ("author", "--author", "author", "author_id"),
    ("non_human", "--non-human", "author", "non_human"),
    ("label", "--label", "label", "label"),
    ("container", "--container", "container", "container_id"),
    ("path_prefix", "--path-prefix", "path_prefix", "path"),
    ("min_length", "--min-length", "min_length", "chars"),
)


def add_parser(cmds: Any, common: Any) -> None:
    """`loom sources rules` and its four commands, under `loom sources`."""
    rules = cmds.add_parser(
        "rules",
        help="one source's exclusion rules",
        description=RULES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = rules.add_subparsers(dest="rules_cmd", required=True)
    common(
        sub.add_parser(
            "list",
            help="list the source's exclusion rules",
            description="List one source's exclusion rules with what each deleted and its "
            "pending change (knowledge.source.inspect); a reader who is not a namespace admin "
            "gets their count by kind.",
        )
    )
    add = sub.add_parser(
        "add",
        help="preview and add one exclusion rule",
        description=RULES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common(add)
    which = add.add_mutually_exclusive_group(required=True)
    which.add_argument("--title-contains", metavar="T", help="titles (a meeting's topic) holding T")
    which.add_argument("--email", metavar="E", help="meetings an attendee with this email joined")
    which.add_argument("--slack-user-id", metavar="U", help="threads this Slack user wrote in")
    which.add_argument(
        "--speaker-name", metavar="NAME", help="meetings a speaker of this name joined"
    )
    which.add_argument("--meeting", metavar="ID", help="every meeting of this Zoom meeting ID")
    which.add_argument(
        "--occurrence", metavar="MEETING_ID", help="one day's meeting of this ID (with --on, --tz)"
    )
    which.add_argument("--thread", metavar="LINK", help="one Slack thread, by its link")
    which.add_argument(
        "--document",
        metavar="ADDRESS_OR_LINK",
        help="one stored document, by its address or its Drive or Slack link: deleted now",
    )
    which.add_argument(
        "--author",
        metavar="ID",
        help="items this upstream account id started or wrote, such as U0123ABCD; "
        "--slack-user-id (chat) or --email (meetings) matches any item the person took part in",
    )
    which.add_argument(
        "--non-human",
        action="store_const",
        const="true",
        help="items a bot, app, integration or webhook started or wrote",
    )
    which.add_argument("--label", metavar="L", help="items carrying the label L")
    which.add_argument(
        "--container",
        metavar="ID",
        help="items in this channel, project, space or folder, by its id (a rename keeps the rule)",
    )
    which.add_argument("--path-prefix", metavar="P", help="items whose path is P or under P")
    which.add_argument(
        "--min-length",
        metavar="N",
        help="items shorter than N characters, checked once Loom has read them",
    )
    add.add_argument("--on", metavar="DATE", help="the occurrence's day, YYYY-MM-DD")
    add.add_argument(
        "--tz", metavar="ZONE", help="the occurrence's time zone, such as Europe/Berlin"
    )
    add.add_argument("--note", default="", help="why the rule exists, for namespace admins")
    add.add_argument(
        "--reason",
        choices=REASONS,
        help="with --document: why it goes, recorded with the removal (default privacy)",
    )
    add.add_argument(
        "--requester",
        default="",
        metavar="EMAIL_OR_PRINCIPAL",
        help="with --document: who asked, an email address or a Loom principal (user:<id>); "
        "default you",
    )
    add.add_argument("--dry-run", action="store_true", help="print what it matches; add nothing")
    add.add_argument("--confirm", metavar="NAME", default="", help="the source's name")
    add.add_argument("--preview-sha256", metavar="H", default="", help="the hash --dry-run printed")
    remove = sub.add_parser(
        "remove",
        help="remove one exclusion rule",
        description="Remove one exclusion rule: what it kept out is read again from the next "
        "sync; what it deleted stays deleted, and only what the store still has comes back. "
        "Asks for the source's name.",
    )
    common(remove)
    remove.add_argument("--rule", required=True, metavar="ID", help="the rule's id, such as r_14")
    remove.add_argument(
        "--dry-run", action="store_true", help="print what comes back; remove nothing"
    )
    remove.add_argument("--confirm", metavar="NAME", default="", help="the source's name")
    cancel = sub.add_parser(
        "cancel",
        help="stop a rule's pending deletion",
        description="Stop a rule's pending deletion within its hour: the rule is removed and "
        "nothing is deleted.",
    )
    common(cancel)
    cancel.add_argument(
        "--cancel-pending", required=True, metavar="ID", help="the pending change's id"
    )


def common_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", required=True, help="the source's name")
    p.add_argument("--namespace", help="the source's namespace (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


# ---------------------------------------------------------------- words


def _plural(n: object, one: str, many: str = "") -> str:
    count = n if isinstance(n, int) else 0
    return f"{count} {one}" if count == 1 else f"{count} {many or one + 's'}"


def rule_label(rule: Mapping[str, Any]) -> str:
    """A rule in words, as the dashboard's `ruleLabel` says it."""
    kind = str(rule.get("kind") or "")
    value = rule.get("value")
    v = {str(k): _line(x) for k, x in value.items()} if isinstance(value, Mapping) else {}
    if kind == "title_contains":
        return f"Title contains '{v.get('text', '')}'"
    if kind == "participant":
        return f"Attended by {next(iter(v.values()), '')}"
    if kind == "meeting":
        return f"Meeting {v.get('meeting_id', '')}"
    if kind == "occurrence":
        return f"Meeting {v.get('meeting_id', '')} on {v.get('date', '')} ({v.get('timezone', '')})"
    if kind == "thread":
        if "permalink" in v:
            return f"Thread {v['permalink']}"
        return f"Thread {v.get('channel_id', '')} {v.get('thread_ts', '')}"
    if kind == "document":
        return _line(rule.get("note") or "") or v.get("address", "") or "One document"
    if kind == "author":
        if "non_human" in v:
            return "Written by a bot or integration"
        return f"Written by {v.get('author_id', '')}"
    if kind == "label":
        return f"Labelled '{v.get('label', '')}'"
    if kind == "container":
        return f"In {v.get('container_id', '')}"
    if kind == "path_prefix":
        return f"Under {v.get('path', '')}"
    if kind == "min_length":
        return f"Shorter than {v.get('chars', '')} characters"
    return "A rule Loom couldn't read"


def occurrence_window(day: str, zone: str) -> str:
    """`2026-12-19 23:00 to 2026-12-20 23:00 UTC`: the day in its zone, in UTC; '' when
    either does not read."""
    try:
        tz = ZoneInfo(zone)
        d = date.fromisoformat(day)
    except (ValueError, KeyError):
        return ""
    start = datetime.combine(d, time(0), tzinfo=tz).astimezone(UTC)
    end = datetime.combine(d + timedelta(days=1), time(0), tzinfo=tz).astimezone(UTC)
    return f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"


def _nouns(kind: str) -> tuple[str, str]:
    return ITEM_NOUNS.get(kind, ("stored document", "stored documents"))


def _item_nouns(kind: str) -> tuple[str, str]:
    """`_nouns` without "stored": what a deletion counts."""
    one, many = _nouns(kind)
    return one.removeprefix("stored "), many.removeprefix("stored ")


# ---------------------------------------------------------------- the rule asked for


def asked_rule(args: argparse.Namespace) -> dict[str, Any]:
    """The rule `add` sends: its kind, its value as given, its note."""
    for dest, _flag, kind, key in RULE_FLAGS:
        given = getattr(args, dest, None)
        if given is None:
            continue
        value = {key: given}
        if dest == "occurrence":
            value |= {"date": args.on or "", "timezone": args.tz or ""}
        rule: dict[str, Any] = {"kind": kind, "value": value}
        if args.note:
            rule["note"] = args.note
        if getattr(args, "reason", None):
            rule["reason"] = args.reason
        if getattr(args, "requester", ""):
            rule["requester"] = args.requester
        return rule
    return {}


def rule_flags(args: argparse.Namespace) -> list[str]:
    """The rule's flags as given, as a printed command repeats them."""
    for dest, flag, _kind, _key in RULE_FLAGS:
        given = getattr(args, dest, None)
        if given is None:
            continue
        flags = [flag] if dest == "non_human" else [flag, given]
        if dest == "occurrence":
            flags += ["--on", args.on or "", "--tz", args.tz or ""]
        if args.note:
            flags += ["--note", args.note]
        if getattr(args, "reason", None):
            flags += ["--reason", args.reason]
        if getattr(args, "requester", ""):
            flags += ["--requester", args.requester]
        return flags
    return []


def rules_command(
    verb: str, namespace: str, name: str, args: argparse.Namespace, *flags: str
) -> str:
    """A `loom sources rules <verb>` command as printed, which runs as printed."""
    words = ["loom", "sources", "rules", verb, "--namespace", namespace, "--name", name, *flags]
    return cli_output.printed_command(words, cli_output.session_words(args))


def optout_command(namespace: str, name: str, args: argparse.Namespace, *flags: str) -> str:
    """A `loom sources optout-reaction` command as printed, which runs as printed."""
    words = ["loom", "sources", "optout-reaction", "--namespace", namespace, "--name", name]
    return cli_output.printed_command([*words, *flags], cli_output.session_words(args))


def usage_error(args: argparse.Namespace) -> str:
    """Why the flags do not go together, '' when they do."""
    if args.rules_cmd != "add":
        return ""
    if (args.on or args.tz) and args.occurrence is None:
        return "loom sources rules add: --on and --tz go with --occurrence"
    if (getattr(args, "reason", None) or getattr(args, "requester", "")) and args.document is None:
        return "loom sources rules add: --reason and --requester go with --document"
    if args.occurrence is not None and not (args.on and args.tz):
        return (
            "loom sources rules add: --occurrence needs --on DATE and --tz ZONE, for example "
            "--tz Europe/Berlin"
        )
    return ""


# ---------------------------------------------------------------- previews and answers


def _sample_lines(preview: Mapping[str, Any]) -> list[str]:
    out = []
    for s in preview.get("sample") or []:
        if not isinstance(s, Mapping):
            continue
        when = f" · {utc_minute(s.get('item_time'))}" if s.get("item_time") else ""
        field = _line(s.get("matched_field") or "")
        text = _line(s.get("matched_text") or "")
        out.append(f'    {_line(s.get("title") or "")}{when}     matched {field} "{text}"')
    return out


def _decisions(would: Mapping[str, Any]) -> str:
    """`5 decisions`, `1 decision`, `at least 5 decisions`: what a deletion takes along."""
    words = _plural(int(would.get("decisions_deleted") or 0), "decision")
    return f"at least {words}" if would.get("decisions_exact") is False else words


def _unchecked_words(count: int, reason: str, one: str, many: str) -> str:
    """Why `count` stored items can't be checked, in the singular for one. `text_not_read`
    counts the messages of a day, not stored items."""
    single = count == 1
    nouns = ("message", "messages") if reason == "text_not_read" else (one, many)
    return UNCHECKED_WORDS.get(reason, "{n} can't be checked.").format(
        n=_plural(count, *nouns),
        has="has" if single else "have",
        is_="is" if single else "are",
        its="its" if single else "their",
        them="it" if single else "them",
        stay="it stays" if single else "they stay",
    )


def _would_lines(would: Mapping[str, Any], *, kind: str, now: bool, title: str) -> list[str]:
    held = int(would.get("documents_on_hold") or 0)
    documents = int(would.get("documents") or 0)
    lines: list[str] = []
    if now:
        if documents:
            lines.append(
                f"  Would delete '{title}' and {_decisions(would)} mined only from it, for "
                "good, now."
            )
        if held:
            lines.append("  It is on legal hold: Loom deletes it for good when no hold covers it.")
    else:
        one, many = _item_nouns(kind)
        if documents:
            them = "it" if documents == 1 else "them"
            lines.append(
                f"  Would delete {_plural(documents, one, many)} and {_decisions(would)} mined "
                f"only from {them}, for good, 1 hour after you confirm."
            )
        if held:
            verb = "is" if held == 1 else "are"
            lines.append(
                f"  {_plural(held, one, many)} {verb} on legal hold and {verb} deleted when the "
                "hold is released."
            )
    if kept := int(would.get("decisions_kept") or 0):
        stays = "stays" if kept == 1 else "stay"
        lines.append(f"  {_plural(kept, 'decision')} a person kept {stays}, marked 'Source gone'.")
    return lines


def deletes(answer: Mapping[str, Any]) -> bool:
    """Whether a dry run's rules delete or rewrite a stored item: the confirm needs the
    name and the hash."""
    would = answer.get("would_delete") or {}
    found = int(would.get("documents") or 0) + int(would.get("documents_on_hold") or 0)
    partial = sum(int(p.get("partial") or 0) for p in answer.get("previews") or [])
    return bool(found or partial)


def add_preview_lines(
    answer: Mapping[str, Any],
    rule: Mapping[str, Any],
    namespace: str,
    args: argparse.Namespace,
    kind: str,
) -> list[str]:
    """An add's dry run in words, then the command that applies it."""
    name = str(answer.get("name") or args.name)
    one, many = _nouns(kind)
    lines = [f"Exclusion rule for {_line(name)}: {rule_label(rule)}"]
    preview: Mapping[str, Any] = next(iter(answer.get("previews") or []), {})
    if preview.get("rule_id") and not preview.get("matches"):
        lines.append(f"  Rule {_line(preview['rule_id'])} already says this; nothing is added.")
    matches = int(preview.get("matches") or 0)
    if matches:
        lines.append(f"  Matches {_plural(matches, one, many)}:")
        lines += _sample_lines(preview)
    elif not preview.get("rule_id"):
        lines.append(f"  Matches no {one}.")
    if partial := int(preview.get("partial") or 0):
        lines.append(
            f"  Also removes the matching messages from {_plural(partial, 'stored Slack day')}; "
            "the rest of each day stays."
        )
    unchecked = preview.get("unchecked") or {}
    if count := int(unchecked.get("count") or 0):
        words = _unchecked_words(count, str(unchecked.get("reason") or ""), one, many)
        lines.append(f"  Not checked: {words}")
    for warning in preview.get("warnings") or []:
        if warning == "name_only":
            shown = (rule.get("value") or {}).get("speaker_name", "")
            lines.append(
                f"  Matches anyone shown as '{_line(shown)}'. Use an email to match one person."
            )
        elif warning == "over_half":
            lines.append(
                "  This rule matches more than half of the stored items. Check that it is not "
                "too broad."
            )
    would = answer.get("would_delete") or {}
    title = _first_title(preview)
    lines += _would_lines(would, kind=kind, now=rule.get("kind") == "document", title=title)
    flags = rule_flags(args)
    expires = ""
    if deletes(answer):
        flags += ["--confirm", name, "--preview-sha256", str(would.get("preview_sha256") or "")]
        expires = f" This preview expires at {utc_minute(would.get('expires_at'))}."
    lines.append(f"Nothing was changed (--dry-run).{expires} Apply it with:")
    lines.append(f"  {rules_command('add', namespace, name, args, *flags)}")
    return lines


def _first_title(preview: Mapping[str, Any]) -> str:
    sample: Mapping[str, Any] = next(iter(preview.get("sample") or []), {})
    return _line(sample.get("title") or "")


def add_answer_lines(
    answer: Mapping[str, Any],
    rule: Mapping[str, Any],
    namespace: str,
    args: argparse.Namespace,
    kind: str,
) -> list[str]:
    """What an applied add did."""
    name = str(answer.get("name") or args.name)
    preview: Mapping[str, Any] = next(iter(answer.get("previews") or []), {})
    rule_id = _line(preview.get("rule_id") or "")
    if not answer.get("changed"):
        return [f"Rule {rule_id} already says this; nothing was added."]
    if rule.get("kind") == "document":
        title = _first_title(preview)
        would = answer.get("would_delete") or {}
        if int(would.get("documents_on_hold") or 0):
            return [
                f"Added rule {rule_id}. '{title}' is on legal hold and is deleted for good when "
                "the hold is released."
            ]
        return [f"Added rule {rule_id} and deleted '{title}' for good."]
    changes = [c for c in answer.get("pending_changes") or [] if isinstance(c, Mapping)]
    if changes:
        change = changes[0]
        noun = _plural(int(change.get("documents") or 0), *_item_nouns(kind))
        cancel = rules_command(
            "cancel", namespace, name, args, "--cancel-pending", str(change.get("id") or "")
        )
        deletes_at = utc_minute(change.get("deletes_at"))
        return [
            f"Added rule {rule_id}. {noun} will be deleted at {deletes_at} "
            f"(pending change {_line(change.get('id'))}).",
            f"To stop the deletion: {cancel}",
        ]
    one, _many = _nouns(kind)
    never = "stores" if rule.get("kind") == "min_length" else "reads"
    line = (
        f"Added rule {rule_id}: {rule_label(rule)}. It matches no {one}; Loom never {never} "
        "one it matches."
    )
    value = rule.get("value") or {}
    if rule.get("kind") == "occurrence":
        window = occurrence_window(str(value.get("date") or ""), str(value.get("timezone") or ""))
        if window:
            line += f" The day reads {window}."
    return [line]


def returns_line(answer: Mapping[str, Any], kind: str) -> str:
    n = int(answer.get("returns_now") or 0)
    store = STORE_STILL.get(kind, "that the store still has")
    least = "at least " if answer.get("returns_now_exact") is False else ""
    come = "comes" if n == 1 else "come"
    return f"{least}{n} {store} {come} back at the next sync."


def refusal_lines(e: LoomError, namespace: str, name: str, args: argparse.Namespace) -> list[str]:
    """A refusal of `set_rules` in words: the server's message, then what to run next."""
    detail = e.detail if isinstance(e.detail, Mapping) else {}
    reason = str(detail.get("reason") or "")
    lines = [f"loom sources rules: {e.code}: {_line(detail.get('message') or e)}"]
    if reason == "retention_change":
        stop = cli_output.printed_command(
            [
                "loom",
                "sources",
                "retention",
                "--namespace",
                namespace,
                "--name",
                name,
                "--cancel-pending",
                str(getattr(args, "cancel_pending", "") or ""),
            ],
            cli_output.session_words(args),
        )
        lines.append(f"To stop that deletion: {stop}")
    elif reason == "change_pending" and isinstance(detail.get("pending_change"), Mapping):
        change_id = str(detail["pending_change"].get("id") or "")
        lines.append(
            f"  {rules_command('cancel', namespace, name, args, '--cancel-pending', change_id)}"
        )
    elif reason == "preview_stale":
        lines.append("Preview again with --dry-run.")
    elif e.code == "CONFIRM_REQUIRED":
        lines.append("Preview with --dry-run, then run the command it prints.")
    return lines


def list_lines(answer: Mapping[str, Any]) -> list[str]:
    """One line per rule for an admin; the count by kind for any other reader."""
    rules = answer.get("rules")
    if isinstance(rules, list):
        if not rules:
            return ["No exclusion rule."]
        out = []
        for r in rules:
            if not isinstance(r, Mapping):
                continue
            line = f"{_line(r.get('rule_id'))}  {_line(r.get('kind'))}  {rule_label(r)}"
            line += f"  removed {int(r.get('removed') or 0)}"
            if r.get("pending_change"):
                line += f"  pending {_line(r['pending_change'])}"
            out.append(line)
        return out
    counts = answer.get("rule_counts")
    counts = (
        {str(k): n for k, n in counts.items() if isinstance(n, int)}
        if isinstance(counts, Mapping)
        else {}
    )
    total = sum(counts.values())
    if not total:
        return ["No exclusion rule."]
    by_kind = ", ".join(f"{k} {n}" for k, n in sorted(counts.items()))
    return [f"{_plural(total, 'exclusion rule')} ({by_kind})"]


def excluded_lines(
    answer: Mapping[str, Any], namespace: str, args: argparse.Namespace
) -> list[str]:
    """`show`'s Excluded block: every restorable exclusion, then every rule (an admin's
    view) or their count, each with its undo command."""
    name = str(answer.get("name") or args.name)
    rows: list[str] = []
    for e in answer.get("exclusions") or []:
        if not isinstance(e, Mapping):
            continue
        uri = str(e.get("source_uri") or "")
        words = ["loom", "knowledge", "source", "exclude", "--namespace", namespace]
        undo = cli_output.printed_command([*words, "--name", name, "--id", uri, "--remove"], ())
        rows += [
            f"  {_line(e.get('title') or uri)} · restorable",
            f"    undo: let it back in from Source details, or with {undo} (server CLI)",
        ]
    count = len(rows) // 2
    rules = answer.get("rules")
    if isinstance(rules, list):
        for r in rules:
            if not isinstance(r, Mapping):
                continue
            rule_id = str(r.get("rule_id") or "")
            removed = int(r.get("removed") or 0)
            gone = (
                "deleted for good" if r.get("kind") == "document" else f"{removed} deleted for good"
            )
            rows += [
                f"  Rule {_line(rule_id)} · {rule_label(r)} · {gone}",
                f"    undo: {rules_command('remove', namespace, name, args, '--rule', rule_id)}",
            ]
            count += 1
    else:
        counts = answer.get("rule_counts")
        total = (
            sum(n for n in counts.values() if isinstance(n, int))
            if isinstance(counts, Mapping)
            else 0
        )
        if total:
            rows.append(f"  {_plural(total, 'exclusion rule')}")
            count += total
    if reaction := str(answer.get("optout_reaction") or ""):
        rows.append(f"  Threads with the :{_line(reaction)}: reaction")
        if isinstance(rules, list):  # an admin's view: the caller may clear it
            rows.append(f"    undo: {optout_command(namespace, name, args, '--clear')}")
        count += 1
    if not rows:
        return ["Excluded: none"]
    return [f"Excluded ({count}):", *rows]


# ---------------------------------------------------------------- the commands


def _say(out: TextIO, lines: Sequence[str]) -> None:
    if lines:
        print("\n".join(lines), file=out)


def _not_supported() -> str:
    return CLI_TEXT["cli.not_supported"].format(field=SET_RULES, what="changed")


async def _kind(agent: Any, name: str) -> str:
    try:
        listed = await agent.call(INSPECT, {"name": name})
    except LoomError:
        return ""
    return str(listed.get("kind") or "")


async def _ask_name(out: TextIO) -> str:
    try:
        with contextlib.redirect_stdout(out):  # input() prompts there
            return (await asyncio.to_thread(input, "Type the source's name to confirm: ")).strip()
    except EOFError:
        return ""


async def _add(args: argparse.Namespace, agent: Any, namespace: str, out: TextIO) -> int:
    rule = asked_rule(args)
    body: dict[str, Any] = {"name": args.name, "add": [rule]}
    kind = await _kind(agent, args.name)
    at_terminal = not (args.dry_run or args.preview_sha256) and sys.stdin.isatty()
    if args.dry_run or at_terminal:
        preview = await agent.call(SET_RULES, {**body, "dry_run": True})
        if args.dry_run:
            if args.json:
                print(json.dumps(preview, indent=2, default=str))
            _say(out, add_preview_lines(preview, rule, namespace, args, kind))
            return EXIT_OK
        if deletes(preview):
            _say(out, add_preview_lines(preview, rule, namespace, args, kind)[:-2])
            typed = await _ask_name(out)
            if typed != str(preview.get("name") or args.name):
                _say(out, ["Nothing was changed."])
                return EXIT_REFUSED
            sha = (preview.get("would_delete") or {}).get("preview_sha256") or ""
            body |= {"confirm": typed, "preview_sha256": sha}
    else:
        if args.confirm:
            body["confirm"] = args.confirm
        if args.preview_sha256:
            body["preview_sha256"] = args.preview_sha256
    answer = await agent.call(SET_RULES, body)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    _say(out, add_answer_lines(answer, rule, namespace, args, kind))
    cli_output.print_notes(answer)
    return EXIT_OK


async def _remove(args: argparse.Namespace, agent: Any, namespace: str, out: TextIO) -> int:
    body: dict[str, Any] = {"name": args.name, "remove": [args.rule]}
    name = args.name
    at_terminal = not (args.dry_run or args.confirm) and sys.stdin.isatty()
    if args.dry_run or at_terminal:
        preview = await agent.call(SET_RULES, {**body, "dry_run": True})
        kind = await _kind(agent, name)
        lines = [f"Removing rule {_line(args.rule)}: {returns_line(preview, kind)}"]
        if args.dry_run:
            if args.json:
                print(json.dumps(preview, indent=2, default=str))
            apply = rules_command(
                "remove", namespace, name, args, "--rule", args.rule, "--confirm", name
            )
            _say(out, [*lines, "Nothing was changed (--dry-run). Apply it with:", f"  {apply}"])
            return EXIT_OK
        _say(out, lines)
        typed = await _ask_name(out)
        if typed != str(preview.get("name") or name):
            _say(out, ["Nothing was changed."])
            return EXIT_REFUSED
        body["confirm"] = typed
    elif args.confirm:
        body["confirm"] = args.confirm
    answer = await agent.call(SET_RULES, body)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    _say(out, [_line(answer.get("removed") or "Nothing was changed.")])
    cli_output.print_notes(answer)
    return EXIT_OK


async def _cancel(args: argparse.Namespace, agent: Any, out: TextIO) -> int:
    answer = await agent.call(SET_RULES, {"name": args.name, "cancel_pending": args.cancel_pending})
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    _say(out, [_line(answer.get("removed") or "Nothing was changed.")])
    cli_output.print_notes(answer)
    return EXIT_OK


async def _list(args: argparse.Namespace, agent: Any) -> int:
    answer = await agent.call(INSPECT, {"name": args.name})
    if args.json:
        shown = (
            answer.get("rules") if answer.get("rules") is not None else answer.get("rule_counts")
        )
        print(json.dumps(shown or {}, indent=2, default=str))
    else:
        _say(sys.stdout, list_lines(answer))
    cli_output.print_notes(answer)
    return EXIT_OK


async def _rules(args: argparse.Namespace, base_url: str | None) -> int:
    out = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the answer
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        try:
            if args.rules_cmd == "list":
                return await _list(args, agent)
            if args.rules_cmd == "add":
                return await _add(args, agent, namespace, out)
            if args.rules_cmd == "remove":
                return await _remove(args, agent, namespace, out)
            return await _cancel(args, agent, out)
        except NotFound as e:
            if not e.detail.get("code"):  # a server a release behind: no route for the op
                print(_not_supported(), file=sys.stderr)
                return EXIT_REFUSED
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED
        except LoomError as e:
            print("\n".join(refusal_lines(e, namespace, args.name, args)), file=sys.stderr)
            return EXIT_REFUSED


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom sources rules`."""
    if why := usage_error(args):
        print(why, file=sys.stderr)
        return EXIT_USAGE
    return asyncio.run(_rules(args, base_url))
