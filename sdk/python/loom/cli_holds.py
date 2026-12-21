"""`loom holds`: a namespace's legal holds.

  loom holds place --namespace eng --reason "Matter 2026-14" --source weekly-planning [--repository REPO]... [--document ADDRESS_OR_LINK]... [--dry-run]
  loom holds update H-7 --namespace eng [--add-source N]... [--remove-source N]... [--add-repository REPO]... [--remove-repository REPO]... [--add-document ADDRESS_OR_LINK]... [--remove-document ADDRESS_OR_LINK]... [--reason "..."] [--dry-run] [--confirm H-7 --preview-sha256 H]
  loom holds release H-7 --namespace eng [--dry-run] [--confirm H-7 --preview-sha256 H]
  loom holds show H-7 --namespace eng [--documents] [--waiting] [--if-removed-source N]... [--if-removed-repository REPO]... [--if-removed-document ADDRESS_OR_LINK]... [--limit N] [--cursor C]
  loom holds list (--namespace eng | --all-namespaces) [--include-released] [--limit N] [--cursor C]

A legal hold keeps a source's documents, a repository's document set, or named documents,
from being deleted or moved until a namespace admin releases it. A hold on a source synced
into the namespace's mirror keeps its copies there too; those are not counted. Releasing
it, or removing a target, lets deletions and erasures that waited start within 15 minutes,
and they cannot be undone. When something waits, --dry-run prints what would run and the
exact command that applies it, with the hold id and the preview's hash; at a terminal the
command previews and asks for the hold id instead. When nothing waits, update and release
apply at once. show --waiting lists the documents whose deletion or erasure waits on a
hold, and with --if-removed-source, --if-removed-repository or --if-removed-document,
those that removing these targets lets go. A repository is named by its repo:<id> tag,
its id or its git remote.
list --all-namespaces lists the holds of every namespace of the org, for an org admin, and
takes no --namespace.
The sources a hold can name, and adding one, are the server CLI's `loom knowledge source`
(`loom knowledge source list --namespace eng`).
--json prints the operation's answer on stdout and every other line (a preview, the
prompt) on stderr. Exit 0 on success, 1 when the server refuses or a change needs a
confirmation, 2 on a usage error.
"""  # noqa: E501 — the usage lines are the commands as typed

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, TextIO

from loom import _checkout, cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.errors import LoomError

OPS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "place": "knowledge.legal_hold.place",
        "update": "knowledge.legal_hold.update",
        "release": "knowledge.legal_hold.release",
        "show": "knowledge.legal_hold.get",
        "list": "knowledge.legal_hold.list",
    }
)

# The words every surface prints for why a document was or will be deleted, by cause: the
# server's `hold_causes` literals, kept equal by tests/unit/test_hold_cause_words.py.
CAUSE_WORDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "retention": "retention passed",
        "store_deleted": "deleted at {store}",
        "rule": "matched an exclusion rule",
        "channel_change": "channel changed",
        "optout": "opted out",
        "erasure": "erased",
        "attribution_opt_out": "attribution opt-out",
        "held_purge": "held value purged",
        "credential_revoked": "credential revoked",
        "source_removed": "source removed",
        "source_retired": "source retired",
        "store_retired": "gone from {store}",
        "copy_expired": "copy expired",
    }
)
STORE_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "recording": "Zoom",
        "slack": "Slack",
        "gdrive": "Google Drive",
        "notion": "Notion",
        "linear": "Linear",
    }
)
# The causes whose released documents stay restorable for 89 days.
RESTORE_WINDOW_CAUSES: Final = ("source_retired", "store_retired")
# What follows "deleted for good": for the privacy causes, and for each cause a purge of a
# document's older versions names in its audit row.
CAUSE_BY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "retention": "by the source's retention",
        "store_deleted": "after deletion at {store}",
        "rule": "by an exclusion rule",
        "channel_change": "after a Slack channel change",
        "optout": "by the opt-out reaction",
        "erasure": "by an erasure",
        "attribution_opt_out": "for the attribution opt-out",
        "held_purge": "by the purge of a held value",
        "credential_revoked": "after its credential was revoked",
        "source_removed": "with its source",
    }
)

_BY_LINK = "by its address or a Slack or Drive link to it"
_BY_REPO = "by repo:<id>, id or remote"
_METAVARS: Final[Mapping[str, str]] = MappingProxyType(
    {"source": "NAME", "repository": "REPO", "document": "ADDRESS_OR_LINK"}
)
# A source target synced into the namespace's mirror: the hold keeps its copies there,
# which no namespace read counts.
_MIRROR_KEPT = "(copies in the mirror are kept, not counted)"
_PAIRED = "--confirm and --preview-sha256 go together; take both from --dry-run"
_OFF_TERMINAL = "Nothing was changed. Preview with --dry-run, then run the command it prints."
_STALE = (
    "What this change lets run changed since the preview. Nothing was changed. "
    "Preview again with --dry-run."
)
_PARTIAL = "Restricted namespaces and collections you aren't a member of are not listed."
_NAMESPACE_OR_ALL = "list takes --namespace, or --all-namespaces"
# The server checks an org-wide listing's admin role on a namespace: the token's default.
_NO_DEFAULT = (
    "list --all-namespaces is checked against your admin role on a namespace, and this "
    "token names no default namespace: pass --namespace"
)
# What the command ends with for the repository option `{option}` whose value names no
# repository: the forms a hold takes for one, and none of the value.
_NOT_NAMED = "{option} names no repository: pass repo:<id>, an id or " + _checkout.HOSTED


def cause_words(cause: str, kind: str = "") -> str:
    """The words for `cause`; an unknown cause reads as itself, and `{store}` as the
    store `kind` names, else "the source"."""
    return CAUSE_WORDS.get(cause, cause).replace("{store}", STORE_NAMES.get(kind, "the source"))


def cause_by(cause: str, kind: str = "") -> str:
    """What follows "deleted for good" for `cause`; an unknown cause reads "for privacy"."""
    return CAUSE_BY.get(cause, "for privacy").replace(
        "{store}", STORE_NAMES.get(kind, "the source")
    )


class _Given(argparse.Action):
    """Store the value as `append` or `store` would, and record the flag and the value
    its `type` returned in the order typed: a dry run prints the command that applies
    it from this record. `run` replaces a repository option's value in both
    (`_name_repositories`)."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if self.nargs == 0:
            setattr(namespace, self.dest, True)
        elif self.default == []:
            setattr(namespace, self.dest, [*getattr(namespace, self.dest, []), values])
        else:
            setattr(namespace, self.dest, values)
        given = list(getattr(namespace, "given", None) or [])
        given.append((option_string or "", None if self.nargs == 0 else str(values)))
        namespace.given = given


def _flag(p: argparse.ArgumentParser, *names: str, **kwargs: Any) -> None:
    if kwargs.pop("switch", False):
        kwargs.update(nargs=0, default=False)
    p.add_argument(*names, action=_Given, **kwargs)


def _common(p: argparse.ArgumentParser, *, required: bool = True) -> None:
    said = "the namespace of the holds" + ("" if required else " (--all-namespaces needs none)")
    _flag(p, "--namespace", required=required, help=said)
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def _confirm_flags(p: argparse.ArgumentParser, what: str) -> None:
    _flag(p, "--confirm", metavar="H-N", help=f"the hold id, when {what}")
    _flag(
        p,
        "--preview-sha256",
        metavar="H",
        help="the hash --dry-run printed, all 64 characters",
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "holds",
        help="a namespace's legal holds",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="holds_cmd", required=True)

    place = cmds.add_parser(
        "place", help="place a legal hold over sources, repositories and documents"
    )
    _common(place)
    _flag(
        place,
        "--reason",
        required=True,
        help="the matter, 1-500 characters (shown to namespace admins only)",
    )
    _flag(
        place,
        "--source",
        metavar="NAME",
        default=[],
        help="hold every document of this source (repeatable)",
    )
    _flag(
        place,
        "--repository",
        metavar="REPO",
        default=[],
        type=_checkout.without_user_info,
        help=f"hold every document of this repository's document set, {_BY_REPO} (repeatable)",
    )
    _flag(
        place,
        "--document",
        metavar="ADDRESS_OR_LINK",
        default=[],
        help=f"hold this document, {_BY_LINK} (repeatable)",
    )
    _flag(place, "--dry-run", switch=True, help="print what it would cover; change nothing")

    update = cmds.add_parser("update", help="add or remove targets, or change the matter")
    update.add_argument("hold_id", metavar="H-N", help="the hold")
    _common(update)
    for flag, what in (
        ("--add-source", "add this source (repeatable)"),
        ("--remove-source", "remove this source (repeatable)"),
        ("--add-repository", "add this repository's document set (repeatable)"),
        ("--remove-repository", "remove this repository's document set (repeatable)"),
        ("--add-document", f"add this document, {_BY_LINK} (repeatable)"),
        ("--remove-document", f"remove this document, {_BY_LINK} (repeatable)"),
    ):
        kind = flag.rsplit("-", 1)[1]
        read = _checkout.without_user_info if kind == "repository" else None
        _flag(update, flag, metavar=_METAVARS[kind], default=[], type=read, help=what)
    _flag(update, "--reason", help="the new matter, 1-500 characters")
    _flag(update, "--dry-run", switch=True, help="print what the change lets run; change nothing")
    _confirm_flags(update, "a removal lets deletions or erasures run")

    release = cmds.add_parser("release", help="release a legal hold")
    release.add_argument("hold_id", metavar="H-N", help="the hold")
    _common(release)
    _flag(release, "--dry-run", switch=True, help="print what the release lets run; change nothing")
    _confirm_flags(release, "anything would run")

    show = cmds.add_parser("show", help="one hold, and its documents with --documents")
    show.add_argument("hold_id", metavar="H-N", help="the hold")
    _common(show)
    _flag(show, "--documents", switch=True, help="list the documents the hold covers")
    _flag(
        show,
        "--waiting",
        switch=True,
        help="only documents whose deletion or erasure waits on a legal hold (implies --documents)",
    )
    _flag(
        show,
        "--if-removed-source",
        metavar="NAME",
        default=[],
        help="list what removing this source from the hold lets go (repeatable)",
    )
    _flag(
        show,
        "--if-removed-repository",
        metavar="REPO",
        default=[],
        type=_checkout.without_user_info,
        help="list what removing this repository's document set from the hold lets go (repeatable)",
    )
    _flag(
        show,
        "--if-removed-document",
        metavar="ADDRESS_OR_LINK",
        default=[],
        help=f"list what removing this document, {_BY_LINK}, from the hold lets go (repeatable)",
    )
    _flag(show, "--limit", type=int, metavar="N", default=100, help="documents per page (1-500)")
    _flag(show, "--cursor", metavar="C", help="the next page, as the last one printed it")

    listing = cmds.add_parser("list", help="the namespace's legal holds")
    _common(listing, required=False)
    _flag(
        listing,
        "--all-namespaces",
        switch=True,
        help="every namespace of the org (org admins)",
    )
    _flag(listing, "--include-released", switch=True, help="list released holds too")
    _flag(listing, "--limit", type=int, metavar="N", default=50, help="holds per page (1-200)")
    _flag(listing, "--cursor", metavar="C", help="the next page, as the last one printed it")


# ---------------------------------------------------------------- rendering


def apply_command(args: argparse.Namespace, would_run: Mapping[str, Any] | None = None) -> str:
    """The command that applies a dry run: the words of `_typed`, without --dry-run (and
    without a confirm or hash sent with it); with `--confirm H-N --preview-sha256 <hash>`
    when the preview lets something run. A recorded value is printed with no escape, so
    the command sends what the dry run previewed; the hash is the answer's text, which
    the printer quotes and escapes."""
    words = _typed(args, leave_out=("--dry-run", "--confirm", "--preview-sha256"))
    digest = str((would_run or {}).get("preview_sha256") or "")
    after: list[str] = []
    if digest:
        after += cli_output.option("--confirm", hold_label(args))
        after += cli_output.option("--preview-sha256", digest)
    return cli_output.typed_command(words, cli_output.session_words(args), after)


def _next_page(args: argparse.Namespace, cursor: object) -> str:
    """The command that prints the next page: the words of `_typed`, with `cursor`, the
    answer's text, quoted and escaped."""
    words = _typed(args, leave_out=("--cursor",))
    after = cli_output.option("--cursor", str(cursor))
    return cli_output.typed_command(words, cli_output.session_words(args), after)


def _typed(args: argparse.Namespace, *, leave_out: Sequence[str]) -> list[str]:
    """The words of the command in the order typed, without the flags of `leave_out`
    and the session options, which the printer adds. Each value is the one `_Given`
    recorded, a repository option's as `_name_repositories` left it, which is what the
    command sends."""
    words = ["loom", "holds", args.holds_cmd]
    if getattr(args, "hold_id", None):
        words.append(args.hold_id)
    for flag, value in getattr(args, "given", None) or []:
        if flag in leave_out:
            continue
        words += [flag] if value is None else cli_output.option(flag, value)
    return words


def hold_label(args: argparse.Namespace) -> str:
    return str(args.hold_id).strip().upper()


def _plural(count: object, noun: str) -> str:
    n = int(count) if isinstance(count, int) else 0
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _when(value: object) -> str:
    """A time as `2026-11-03 14:12 UTC`; '-' when absent."""
    if not value:
        return "-"
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _line(value)
    return at.strftime("%Y-%m-%d %H:%M UTC")


def _person(actor: object) -> str:
    """An actor without its kind: `human:` and `process:` are dropped."""
    text = str(actor or "")
    for prefix in ("human:", "process:"):
        if text.startswith(prefix):
            return _line(text[len(prefix) :])
    return _line(text or "-")


def _key(target: Mapping[str, Any]) -> str:
    return f"{target.get('kind')}:{target.get('value')}"


def _covered(hold: Mapping[str, Any]) -> dict[str, int]:
    return {
        str(c.get("target")): int(c.get("documents") or 0)
        for c in hold.get("coverage") or []
        if isinstance(c, Mapping)
    }


def _mirrored(hold: Mapping[str, Any]) -> set[str]:
    """The source targets whose copies in the namespace's mirror the hold keeps."""
    return {
        str(c.get("target"))
        for c in hold.get("coverage") or []
        if isinstance(c, Mapping) and c.get("mirrored")
    }


def _target_text(target: Mapping[str, Any]) -> str:
    value = _line(target.get("value"))
    if target.get("kind") == "source":
        state = target.get("source_state")
        return f"source {value}" + (f" ({_line(state)})" if state else "")
    if target.get("kind") == "repository":
        return f"repository {value}"
    title = target.get("title")
    return f"document {_line(title)} ({value})" if title else f"document {value}"


def _cover_line(hold: Mapping[str, Any]) -> str:
    """What a hold covers, per source and repository, and the documents it names
    together."""
    covered, mirrored = _covered(hold), _mirrored(hold)
    parts = []
    named = 0
    for t in hold.get("targets") or []:
        if t.get("kind") in ("source", "repository"):
            part = f"{t.get('kind')} {_line(t.get('value'))} {covered.get(_key(t), 0)}"
            parts.append(part + (f" {_MIRROR_KEPT}" if _key(t) in mirrored else ""))
        else:
            named += covered.get(_key(t), 0)
    if named:
        parts.append(f"{_plural(named, 'document')} named")
    return f"{_plural(hold.get('documents', 0), 'document')}: " + "; ".join(parts)


def render_hold(hold: Mapping[str, Any], namespace: str) -> list[str]:
    """`show`'s lines for one hold."""
    state = _line(hold.get("state"))
    head = (
        f"{_line(hold.get('hold_id'))} · {_line(hold.get('namespace') or namespace)} · "
        f"{_line(hold.get('reason') or '-')} · {state} · placed by "
        f"{_person(hold.get('placed_by'))} on {_when(hold.get('placed_at'))}"
    )
    if hold.get("released_at"):
        head += (
            f" · released by {_person(hold.get('released_by'))} on {_when(hold.get('released_at'))}"
        )
    covered, mirrored = _covered(hold), _mirrored(hold)
    targets = [
        f"{_target_text(t)} · {_plural(covered.get(_key(t), 0), 'document')}"
        + (f" {_MIRROR_KEPT}" if _key(t) in mirrored else "")
        for t in hold.get("targets") or []
    ]
    lines = [head]
    if targets:
        lines.append("Targets: " + "; ".join(targets))
    covers = f"Covers {_plural(hold.get('documents', 0), 'document')}"
    if waiting := _waiting(hold.get("deferred_deletions")):
        covers += f" · waiting deletions: {sum(waiting.values())} ({_counts(waiting)})"
    lines.append(covers)
    if erasures := [e for e in hold.get("waiting_erasures") or [] if isinstance(e, Mapping)]:
        lines.append("Waiting erasures: " + "; ".join(_erasure_text(e) for e in erasures))
    if hold.get("state") == "active":
        lines += conflicts_lines(hold)
    return lines


def _erasure_text(erasure: Mapping[str, Any]) -> str:
    """An erasure waiting on the hold: its reference (else its id) and what it waits on."""
    text = f"{_line(erasure.get('reference') or erasure.get('erasure_id'))} ("
    text += _plural(int(erasure.get("documents") or 0), "document")
    if turns := int(erasure.get("turns") or 0):
        text += f", {_plural(turns, 'turn')}"
    return text + ")"


def _conflict_count(conflicts: object, key: str) -> int:
    n = conflicts.get(key) if isinstance(conflicts, Mapping) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def conflicts_lines(hold: Mapping[str, Any]) -> list[str]:
    """What the hold keeps that its source's retention or an exclusion rule would delete,
    as a warning; none at 0, unread, or from a server that does not count it. The
    dashboard's `conflictsLine` says the same."""
    conflicts = hold.get("conflicts")
    past = _conflict_count(conflicts, "past_retention")
    ruled = _conflict_count(conflicts, "rule_matched")
    clauses = [
        (n, one if n == 1 else many)
        for n, one, many in (
            (past, "is past its source's retention", "are past their source's retention"),
            (ruled, "matches an exclusion rule", "match an exclusion rule"),
        )
        if n
    ]
    if not clauses:
        return []
    if hold.get("documents") == 1:
        what = " and ".join(words for _, words in clauses)
        return [
            f"This document {what}. The hold keeps it until it is released; then it is deleted."
        ]
    (n, words), *rest = clauses
    lead = f"{n} of these documents {words}" + "".join(f" and {m} {w}" for m, w in rest)
    if past + ruled == 1:
        return [f"{lead}. The hold keeps it until it is released; then it is deleted."]
    return [f"{lead}. The hold keeps them until it is released; then they are deleted."]


def _waiting(counts: object) -> dict[str, int]:
    """A hold's waiting deletions by cause, without the causes at 0."""
    if not isinstance(counts, Mapping):
        return {}
    return {str(c): int(n) for c, n in counts.items() if isinstance(n, int) and n > 0}


def _kept_clause(would_run: Mapping[str, Any]) -> str:
    kept = [k for k in would_run.get("let_go_kept") or [] if isinstance(k, Mapping)]
    return "".join(
        f"; {_line(k.get('hold_id'))} still preserves {int(k.get('documents') or 0)} of them"
        for k in kept
    )


def _empty(would_run: Mapping[str, Any]) -> bool:
    return not would_run.get("deferred_deletions") and not would_run.get("erasures")


def _counts(counts: Mapping[str, Any]) -> str:
    return ", ".join(f"{cause_words(str(c))} {int(n)}" for c, n in counts.items())


def run_lines(would_run: Mapping[str, Any]) -> list[str]:
    """What a change lets run, one line each; [] when nothing waits."""
    if _empty(would_run):
        return []
    lines = ["It lets this start within 15 minutes:"]
    counts = would_run.get("deferred_deletions") or {}
    total = sum(int(n) for n in counts.values())
    if total:
        lines.append(f"  {_plural(total, 'document')} deleted ({_counts(counts)})")
        restorable = sum(int(counts.get(c, 0)) for c in RESTORE_WINDOW_CAUSES)
        if restorable:
            lines.append(
                f"    {restorable} of them can be restored for 89 days; the other "
                f"{total - restorable} are deleted for good"
            )
    decided = [int(would_run.get(f"decisions_{k}") or 0) for k in ("deleted", "retired", "kept")]
    if any(decided):
        lines.append(
            f"  decisions mined only from them: {decided[0]} deleted, {decided[1]} retired "
            f"(a restore within 14 days brings them back), {decided[2]} kept"
        )
    for e in would_run.get("erasures") or []:
        name = _line(e.get("reference") or e.get("erasure_id"))
        lines.append(f"  erasure {name} finishes for {_plural(e.get('documents', 0), 'document')}")
    for s in would_run.get("still_held") or []:
        lines.append(
            f"  {_plural(s.get('documents', 0), 'document')} stay under {_line(s.get('hold_id'))}"
        )
    if would_run.get("truncated"):
        lines[-1] += " (counted over the first 1,000 documents)"
    return lines


def _removed_text(args: argparse.Namespace) -> str:
    removed = (
        [f"source {s}" for s in args.remove_source]
        + [f"repository {r}" for r in args.remove_repository]
        + [f"document {d}" for d in args.remove_document]
    )
    return ", ".join(_line(r) for r in removed)


def _removes(args: argparse.Namespace) -> bool:
    """Whether an update removes a target."""
    return bool(args.remove_source or args.remove_repository or args.remove_document)


def preview_lines(
    args: argparse.Namespace, hold: Mapping[str, Any], would_run: Mapping[str, Any]
) -> list[str]:
    """A release's or a removal's preview: what it stops preserving, then what it lets
    run."""
    label, namespace = hold_label(args), _line(args.namespace)
    let_go = int(would_run.get("documents_let_go") or 0)
    if args.holds_cmd == "release":
        first = (
            f"Releasing {label} ({namespace}, {_line(hold.get('reason') or '-')}) stops "
            f"preserving its {_plural(let_go, 'document')}"
        )
    else:
        first = (
            f"Removing {_removed_text(args)} from {label} stops preserving "
            f"{_plural(let_go, 'document')}"
        )
    first += _kept_clause(would_run) + "."
    if _empty(would_run):
        first += " Nothing waits on it."
    return [first, *run_lines(would_run)]


def applied_lines(
    args: argparse.Namespace, hold: Mapping[str, Any], would_run: Mapping[str, Any]
) -> list[str]:
    """What a change that was applied did."""
    label, namespace = hold_label(args), _line(args.namespace)
    said = f"{'Released' if args.holds_cmd == 'release' else 'Changed'} {label} in {namespace}."
    if not _empty(would_run):
        return [f"{said} The deletions start within 15 minutes."]
    let_go = int(would_run.get("documents_let_go") or 0)
    if args.holds_cmd == "release" or _removes(args):
        whose = "its " if args.holds_cmd == "release" else ""
        said += (
            f" It no longer preserves {whose}{_plural(let_go, 'document')}"
            f"{_kept_clause(would_run)}. Nothing waited on it."
        )
    else:
        said += f" Covers {_plural(hold.get('documents', 0), 'document')}."
    return [said]


def list_line(hold: Mapping[str, Any]) -> str:
    return "  ".join(
        [
            _line(hold.get("hold_id")),
            _line(hold.get("namespace")),
            _line(hold.get("state")),
            f"Covers {_plural(hold.get('documents', 0), 'document')}",
            _line(hold.get("reason") or "-"),
            f"placed {_when(hold.get('placed_at'))} by {_person(hold.get('placed_by'))}",
        ]
    )


def document_line(doc: Mapping[str, Any]) -> str:
    """One held document: address, title, item time, then why its deletion waits, the
    erasure waiting on it and the other holds that keep it after this one is released."""
    cells = [_line(doc.get("source_uri")), _line(doc.get("title") or "-")]
    if doc.get("item_time"):
        cells.append(_when(doc["item_time"]))
    if cause := doc.get("deferred_cause"):
        cells.append(_line(cause_words(str(cause))))
    if erasure := doc.get("waiting_erasure"):
        cells.append(f"erasure {_line(erasure)} waits")
    if also := [_line(h) for h in doc.get("also_held_by") or []]:
        cells.append(f"stays under {', '.join(also)}")
    return " · ".join(cells)


def list_command(args: argparse.Namespace) -> str:
    """The command that lists the documents a release or a removal lets go: `show
    --documents --waiting`, with an `--if-removed-*` flag per removed target."""
    words = ["loom", "holds", "show", hold_label(args)]
    words += [*cli_output.option("--namespace", args.namespace), "--documents", "--waiting"]
    if args.holds_cmd == "update":
        for source in args.remove_source:
            words += cli_output.option("--if-removed-source", source)
        for repository in args.remove_repository:
            words += cli_output.option("--if-removed-repository", repository)
        for document in args.remove_document:
            words += cli_output.option("--if-removed-document", document)
    return cli_output.printed_command(words, cli_output.session_words(args))


# ---------------------------------------------------------------- requests


def _repository(value: str) -> str | None:
    """What a repository option sends and prints for `value`, its value as read
    (`_checkout.without_user_info`), by the rule of every command whose operation
    resolves the repository from the value it is sent (`_checkout.repo_sent`): the
    host and path of a remote or a host/owner/name where both builds that serve during
    an upgrade read it as the value, else the value as read, and a `repo:<id>`, an id
    or another name as given. None for a value nothing is sent for: one that names no
    repository, and one that would go as read and holds an `@`."""
    try:
        return _checkout.repo_sent(value)
    except ValueError:
        return None


def _name_repositories(args: argparse.Namespace) -> str:
    """Replace the value of each repository option (a flag that ends in `-repository`)
    by what it sends and prints (`_repository`), where `_Given` stored it and where it
    recorded it: every request and every printed line reads one of the two. The flag of
    the first value that names no repository, with nothing replaced; '' when each
    names one."""
    given: list[tuple[str, str | None]] = []
    named: dict[str, list[str]] = {}
    for flag, value in getattr(args, "given", None) or []:
        if value is not None and flag.endswith("-repository"):
            value = _repository(value)
            if value is None:
                return str(flag)
            named.setdefault(flag, []).append(value)
        given.append((flag, value))
    args.given = given
    for flag, values in named.items():
        setattr(args, flag.lstrip("-").replace("-", "_"), values)
    return ""


def _targets(
    sources: Sequence[str], repositories: Sequence[str], documents: Sequence[str]
) -> list[dict[str, str]]:
    return (
        [{"kind": "source", "value": s} for s in sources]
        + [{"kind": "repository", "value": r} for r in repositories]
        + [{"kind": "document", "value": d} for d in documents]
    )


def _body(args: argparse.Namespace) -> dict[str, Any]:
    cmd = args.holds_cmd
    if cmd == "place":
        return {
            "reason": args.reason,
            "targets": _targets(args.source, args.repository, args.document),
            "dry_run": args.dry_run,
        }
    if cmd == "list":
        return _paged(
            args,
            {
                "namespaces": ["*"] if args.all_namespaces else [],
                "include_released": args.include_released,
            },
        )
    body: dict[str, Any] = {"hold_id": args.hold_id}
    if cmd == "show":
        removed = _targets(
            args.if_removed_source, args.if_removed_repository, args.if_removed_document
        )
        body["documents"] = bool(args.documents or args.waiting or removed)
        if args.waiting:
            body["waiting_only"] = True
        if removed:
            body["if_removed"] = removed
        return _paged(args, body)
    if cmd == "update":
        body.update(
            add_targets=_targets(args.add_source, args.add_repository, args.add_document),
            remove_targets=_targets(
                args.remove_source, args.remove_repository, args.remove_document
            ),
        )
        if args.reason is not None:
            body["reason"] = args.reason
    body["dry_run"] = args.dry_run
    if args.confirm:
        body.update(confirm=args.confirm, preview_sha256=args.preview_sha256)
    return body


def _paged(args: argparse.Namespace, body: dict[str, Any]) -> dict[str, Any]:
    body["limit"] = args.limit
    if args.cursor:
        body["cursor"] = args.cursor
    return body


def _refused(args: argparse.Namespace, e: LoomError) -> int:
    """A refusal, exit 1: a stale preview prints the fresh counts and how to go on, any
    other `loom holds: <code>: <message>`."""
    if e.detail.get("reason") == "preview_stale":
        _print(args, [*run_lines(e.detail.get("would_run") or {}), _STALE])
        return 1
    message = str(e.detail.get("message") or e)
    print(f"loom holds: {e.code}: {_line(message)}", file=sys.stderr)
    return 1


def _text_out(args: argparse.Namespace) -> TextIO:
    """Where the lines for a person go: stderr under --json, which keeps stdout for the
    answer a script parses."""
    return sys.stderr if args.json else sys.stdout


def _print(args: argparse.Namespace, lines: Sequence[str]) -> None:
    print("\n".join(lines), file=_text_out(args))


def _list_them(args: argparse.Namespace, would_run: Mapping[str, Any]) -> list[str]:
    """`List them with:` and the command, when a preview lets something run."""
    return [] if _empty(would_run) else [f"List them with: {list_command(args)}"]


def _dry_run_tail(args: argparse.Namespace, would_run: Mapping[str, Any] | None) -> list[str]:
    verb = {"place": "Place", "update": "Apply", "release": "Release"}[args.holds_cmd]
    return [
        f"Nothing was changed (--dry-run). {verb} it with:",
        f"  {apply_command(args, would_run)}",
    ]


def _render(args: argparse.Namespace, answer: Mapping[str, Any]) -> list[str]:
    cmd, namespace = args.holds_cmd, _line(args.namespace)
    hold: Mapping[str, Any] = answer.get("hold") or {}
    if cmd == "list":
        holds = [h for h in answer.get("holds") or [] if isinstance(h, Mapping)]
        lines = [list_line(h) for h in holds] or ["No legal holds."]
        if cursor := answer.get("next_cursor"):
            lines.append(f"More: {_next_page(args, cursor)}")
        if args.all_namespaces and answer.get("partial"):
            lines.append(_PARTIAL)
        return lines
    if cmd == "show":
        lines = render_hold(hold, namespace)
        if not (
            args.documents
            or args.waiting
            or args.if_removed_source
            or args.if_removed_repository
            or args.if_removed_document
        ):
            read = ["loom", "holds", "show", hold_label(args)]
            read += [*cli_output.option("--namespace", args.namespace), "--documents"]
            session = cli_output.session_words(args)
            return [*lines, f"List the documents with: {cli_output.printed_command(read, session)}"]
        docs = [d for d in answer.get("documents") or [] if isinstance(d, Mapping)]
        lines += [document_line(d) for d in docs]
        if cursor := answer.get("next_cursor"):
            lines.append(f"More: {_next_page(args, cursor)}")
        return lines
    if cmd == "place":
        if args.dry_run:
            cover = [f"Would cover {_cover_line(hold)}", *conflicts_lines(hold)]
            return [*cover, *_dry_run_tail(args, None)]
        return [
            f"Placed legal hold {_line(hold.get('hold_id'))} in {namespace}. Covers "
            f"{_plural(hold.get('documents', 0), 'document')}."
        ]
    would_run: Mapping[str, Any] = answer.get("would_run") or {}
    if cmd == "release" and not args.dry_run and not answer.get("released"):
        return [f"{hold_label(args)} in {namespace} was released already; nothing was changed."]
    if args.dry_run:
        if cmd == "update" and not _removes(args):
            lines = [f"Would cover {_cover_line(hold)}", *conflicts_lines(hold)]
        else:
            lines = [*preview_lines(args, hold, would_run), *_list_them(args, would_run)]
        return [*lines, *_dry_run_tail(args, would_run)]
    if cmd == "update" and not answer.get("changed"):
        return [f"{hold_label(args)} in {namespace} already reads so; nothing was changed."]
    return applied_lines(args, hold, would_run)


class _NoNamespace(Exception):
    """`list --all-namespaces` with no --namespace, for a token with no default one."""


async def _call(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> Any:
    # An org-wide listing names no namespace of its own: the server checks the caller's
    # admin role on the token's default one, which is not said, since it lists no less.
    every = args.holds_cmd == "list" and not args.namespace
    async with _session(args, base_url, defaults_namespace=every, quiet=every) as agent:
        if not agent.namespace:
            raise _NoNamespace
        return await agent.call(OPS[args.holds_cmd], body)


def _confirm_at_terminal(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> int:
    """Preview the change, ask for the hold id, and apply it with the preview's hash."""
    preview = asyncio.run(_call(args, base_url, {**body, "dry_run": True}))
    would_run = preview.get("would_run") or {}
    _print(
        args,
        [*preview_lines(args, preview.get("hold") or {}, would_run), *_list_them(args, would_run)],
    )
    # The preview's notes (fields not applied, parts unread) come before the person confirms.
    cli_output.print_notes(preview)
    verb = "release" if args.holds_cmd == "release" else "apply"
    with contextlib.redirect_stdout(_text_out(args)):  # input() writes its prompt there
        typed = input(f"Type {hold_label(args)} to {verb} it: ").strip().upper()
    if typed != hold_label(args):
        _print(args, ["Nothing was changed."])
        return 1
    sent = {**body, "confirm": typed, "preview_sha256": would_run.get("preview_sha256") or ""}
    return _answered(args, asyncio.run(_call(args, base_url, sent)))


def _needs_confirm(args: argparse.Namespace, base_url: str | None, e: LoomError) -> int:
    """A change that lets something run, sent without a confirm: at a terminal, preview
    and ask; off one, print the preview and how to apply it."""
    if sys.stdin.isatty():
        return _confirm_at_terminal(args, base_url, _body(args))
    would_run = e.detail.get("would_run") or {}
    _print(args, [*preview_lines(args, {}, would_run), _OFF_TERMINAL])
    return 1


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom holds`; a refusal prints `loom holds: <code>: <message>` and exits 1. A
    repository option whose value names no repository exits 2 before any request, with
    a line that holds none of the value."""
    if unnamed := _name_repositories(args):
        print(f"loom holds: {_NOT_NAMED.format(option=unnamed)}", file=sys.stderr)
        return 2
    if args.holds_cmd in ("update", "release") and bool(args.confirm) != bool(args.preview_sha256):
        print(f"loom holds: {_PAIRED}", file=sys.stderr)
        return 2
    if args.holds_cmd == "list" and not (args.namespace or args.all_namespaces):
        print(f"loom holds: {_NAMESPACE_OR_ALL}", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_call(args, base_url, _body(args)))
    except _NoNamespace:
        print(f"loom holds: {_NO_DEFAULT}", file=sys.stderr)
        return 2
    except LoomError as e:
        if e.code == "CONFIRM_REQUIRED" and args.holds_cmd in ("update", "release"):
            try:
                return _needs_confirm(args, base_url, e)
            except LoomError as again:
                return _refused(args, again)
        return _refused(args, e)
    return _answered(args, answer)


def _answered(args: argparse.Namespace, answer: Any) -> int:
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        _print(args, _render(args, answer))
        cli_output.print_notes(answer)
    return 0
