"""`loom erasure speaker preview`: where one person's words are in meetings and chats.

  loom erasure speaker preview --namespace eng --email ana@acme.com [--speaker-name "Ana R."]... [--save ana.json]
  loom erasure speaker preview --all-namespaces --email ana@acme.com
  loom erasure speaker preview --from-preview ana.json --speaker-name "Ana R." --skip-document eng/ADDRESS --save ana.json

Lists, per namespace, the documents and turns that match the person (by email, Slack
member id or name), what could not be checked and why, names the person may appear under,
titles that name them, documents on legal hold, and the decisions that quote or name
them. Nothing is changed: the server writes one audit row with the identifiers hashed.
Each document line ends with its NS/ADDRESS, the token --skip-document takes to leave that
document out of a later preview. --save writes the request and answer to a file only you
can read; --from-preview reads one back and previews again with what the flags add.
Needs admin on each namespace (an org admin for several, or for --all-namespaces).
--json prints the server's answer and no lines. Exit 0 on an answer, 1 when the server
refuses, 2 on a usage error.
"""  # noqa: E501 — the usage lines are the commands as typed

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from loom import cli_output
from loom._address import server_shown
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs import _escaped
from loom.errors import LoomError

OP: Final = "erasure.speaker_preview"
SAVE_VERSION: Final = 1
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 5000
_BASIS: Final[Mapping[str, str]] = {
    "email": "email",
    "slack_id": "Slack ID",
    "name_only": "name only",
}
_ITEM_NOUNS: Final[Mapping[str, tuple[str, str]]] = {
    "meeting_transcript": ("transcript", "transcripts"),
    "slack_thread": ("Slack thread", "Slack threads"),
    "slack_channel_day": ("Slack channel day", "Slack channel days"),
}
_SEP: Final = "  "


def _limit(value: str) -> int:
    n = int(value)
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"--limit takes 1 to {MAX_LIMIT}")
    return n


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "erasure",
        help="preview one person's words in meetings and chats",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="erasure_cmd", required=True)
    speaker = cmds.add_parser("speaker", help="one person's words in meetings and chats")
    speaker_cmds = speaker.add_subparsers(dest="speaker_cmd", required=True)
    preview = speaker_cmds.add_parser("preview", help="list where the person's words are")
    where = preview.add_mutually_exclusive_group()
    where.add_argument(
        "--namespace", action="append", default=[], help="a namespace to search (repeatable)"
    )
    where.add_argument(
        "--all-namespaces",
        action="store_true",
        help="every namespace with meetings or chats, the first 500 by name (org admin)",
    )
    preview.add_argument(
        "--email", action="append", default=[], help="the person's email (repeatable)"
    )
    preview.add_argument(
        "--slack-user-id",
        action="append",
        default=[],
        help="the person's Slack member id, U… (repeatable; usually found from the email)",
    )
    preview.add_argument(
        "--speaker-name",
        action="append",
        default=[],
        help="a name exactly as transcripts show it (repeatable)",
    )
    preview.add_argument(
        "--from-preview", metavar="FILE", help="a file --save wrote: preview it again"
    )
    preview.add_argument(
        "--skip-document",
        action="append",
        default=[],
        metavar="NS/ADDRESS",
        help="leave this document out, as a document line ends (repeatable)",
    )
    preview.add_argument(
        "--limit",
        type=_limit,
        default=DEFAULT_LIMIT,
        help=f"document and title lines printed, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT})",
    )
    preview.add_argument(
        "--save", metavar="FILE", help="write the request and answer here, readable by you only"
    )
    preview.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(preview)


# ============================================================
# The request
# ============================================================


def _read_saved(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    if not isinstance(saved, dict) or saved.get("v") != SAVE_VERSION:
        raise ValueError(f"{path}: not a preview file --save wrote")
    return saved


def _earlier(answer: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The turn hashes and revision of each document a saved answer listed."""
    hashes: dict[str, dict[str, list[str]]] = {}
    revisions: dict[str, dict[str, int]] = {}
    for block in answer.get("namespaces") or []:
        ns = str(block.get("namespace"))
        for d in block.get("documents") or []:
            hashes.setdefault(ns, {})[d["source_uri"]] = list(d.get("turn_sha256s") or [])
            revisions.setdefault(ns, {})[d["source_uri"]] = int(d.get("revision") or 0)
    return hashes, revisions


def _skip(token: str) -> tuple[str, str]:
    ns, sep, address = token.partition("/")
    if not sep or not ns or not address:
        raise ValueError(f"--skip-document {token!r}: give NS/ADDRESS as a document line ends")
    return ns, address


def _added(values: Sequence[str], more: Sequence[str]) -> list[str]:
    """`values` then each of `more` not already among them."""
    out = list(values)
    out += [v for v in more if v not in out]
    return out


def build_request(args: argparse.Namespace) -> dict[str, Any]:
    """The preview's body: a saved preview's, if any, with what the flags add. ValueError
    for a usage error."""
    body: dict[str, Any] = {"namespaces": [], "identifiers": {}, "selection": {}}
    if args.from_preview:
        saved = _read_saved(args.from_preview)
        request = saved.get("request") or {}
        body["namespaces"] = list(request.get("namespaces") or [])
        body["identifiers"] = dict(request.get("identifiers") or {})
        body["selection"] = {ns: dict(d) for ns, d in (request.get("selection") or {}).items()}
        body["earlier"], body["earlier_revisions"] = _earlier(saved.get("answer") or {})
    if args.all_namespaces:
        body["namespaces"] = ["*"]
    elif args.namespace:
        body["namespaces"] = _added(body["namespaces"], args.namespace)
    if not body["namespaces"]:
        raise ValueError("name the namespaces: --namespace NS (repeatable) or --all-namespaces")
    ids = body["identifiers"]
    for key, flag in (
        ("emails", args.email),
        ("slack_user_ids", args.slack_user_id),
        ("speaker_names", args.speaker_name),
    ):
        ids[key] = _added(ids.get(key) or [], flag)
    if not any(ids.values()):
        raise ValueError("name the person: --email, --slack-user-id or --speaker-name")
    for token in args.skip_document:
        ns, address = _skip(token)
        body["selection"].setdefault(ns, {})[address] = []
    return body


# ============================================================
# The answer as lines
# ============================================================


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _day(value: object) -> str:
    return str(value)[:10] if value else "no date"


def _quoted(names: Sequence[str]) -> str:
    return ", ".join(f'"{_escaped(n)}"' for n in names)


def _doc_line(ns: str, d: Mapping[str, Any]) -> str:
    """One document: basis, state, turns, names, title and day, then NS/ADDRESS."""
    fields = [_BASIS.get(str(d.get("match_basis")), str(d.get("match_basis")))]
    if d.get("deleted"):
        fields.append(f"deleted {_day(d.get('deleted_at'))}, still restorable")
    if d.get("on_hold"):
        fields.append(f"on legal hold {', '.join(map(str, d.get('hold_ids') or []))}")
    if not d.get("selected_names") and d.get("matched_names"):
        fields.append("skipped")
    elif d.get("participant_only"):
        fields.append("participant only")
    else:
        fields.append(_plural(int(d.get("turns") or 0), "turn", "turns"))
    fields.append(f"as {_quoted(d.get('matched_names') or [])}")
    fields.append(f"{_escaped(d.get('title') or 'Untitled')} · {_day(d.get('item_time'))}")
    fields.append(_escaped(f"{ns}/{d.get('source_uri')}"))
    return _SEP.join(fields)


def _group(d: Mapping[str, Any]) -> int:
    """Name-only matches first (they may be other people), then deleted, then held."""
    if d.get("match_basis") == "name_only":
        return 0
    if d.get("deleted"):
        return 1
    return 2 if d.get("on_hold") else 3


def ordered_documents(answer: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    docs = [
        (str(b.get("namespace")), d)
        for b in answer.get("namespaces") or []
        for d in b.get("documents") or []
    ]
    docs.sort(key=lambda nd: (nd[0], nd[1].get("source_uri") or ""))
    docs.sort(key=lambda nd: str(nd[1].get("item_time") or ""), reverse=True)
    docs.sort(key=lambda nd: (_group(nd[1]), nd[0]))
    return docs


def _noun(docs: Sequence[Mapping[str, Any]], n: int) -> str:
    """The word for these documents: their kind when they share one, else documents."""
    kinds = {str(d.get("item_type")) for d in docs}
    shared = kinds.pop() if len(kinds) == 1 else ""
    one, many = _ITEM_NOUNS.get(shared, ("document", "documents"))
    return one if n == 1 else many


def _summary(block: Mapping[str, Any]) -> list[str]:
    ns = _line(block.get("namespace"))
    docs = block.get("documents") or []
    by: dict[str, int] = {}
    for d in docs:
        by[str(d.get("match_basis"))] = by.get(str(d.get("match_basis")), 0) + 1
    how = ", ".join(f"{n} by {_BASIS[k]}" for k, n in by.items() if k in _BASIS)
    turns = sum(int(d.get("turns") or 0) for d in docs)
    found = _plural(len(docs), "document", "documents")
    parts = [f"{ns}: {found} ({how}), {_plural(turns, 'turn', 'turns')}"]
    quoting = block.get("decisions_quoting") or []
    if quoting:
        kept = sum(1 for q in quoting if q.get("frozen"))
        tail = f" ({kept} kept by a person)" if kept else ""
        parts.append(
            f"{_plural(len(quoting), 'decision quotes', 'decisions quote')} the person{tail}"
        )
    naming = block.get("decisions_naming") or []
    if naming:
        parts.append(
            f"{_plural(len(naming), 'decision names', 'decisions name')} the person without "
            "quoting them (an erasure keeps them unless asked to delete them too)"
        )
    if mentions := int(block.get("mentions") or 0):
        parts.append(
            f"{_plural(mentions, 'mention', 'mentions')} by other speakers stay (never erased)"
        )
    if held := block.get("held") or []:
        ids = sorted({h for x in held for h in x.get("hold_ids") or []})
        parts.append(f"{len(held)} on legal hold ({', '.join(ids)})")
    lines = ["; ".join(parts)]
    if gone := [d for d in docs if d.get("deleted")]:
        lines.append(
            f"{ns}: {len(gone):,} deleted {_noun(gone, len(gone))} still restorable "
            "(erasing removes them for good)"
        )
    if more := int(block.get("documents_more") or 0):
        lines.append(
            f"{ns}: {_plural(more, 'more document matches', 'more documents match')} than Loom "
            "lists (1,000 per namespace). Erasing also removes this person's turns from the "
            "documents past the list that match by email or Slack ID, never from name-only ones."
        )
    if outside := int(block.get("decisions_outside_scope") or 0):
        lines.append(
            f"{_plural(outside, 'decision that quotes', 'decisions that quote')} or "
            f"{'names' if outside == 1 else 'name'} this person {'is' if outside == 1 else 'are'} "
            "in namespaces you don't administer: only an org admin's erasure can change "
            f"{'it' if outside == 1 else 'them'}."
        )
    return lines


def _suggestion_text(s: Mapping[str, Any]) -> str:
    where = ", ".join(
        f"{_plural(int(src.get('items') or 0), 'document', 'documents')} of "
        f"{_escaped(src.get('name') or 'uploads')}"
        for src in s.get("sources") or []
    )
    return f'"{_escaped(s.get("label"))}" ({where})'


def _title_line(ns: str, t: Mapping[str, Any]) -> str:
    if t.get("can_retitle"):
        cite = int(t.get("decisions_citing") or 0)
        what = "would be retitled" + (
            f" · {_plural(cite, 'other decision cites', 'other decisions cite')} it" if cite else ""
        )
    else:
        what = "kept: Slack owns the channel name"
    return _SEP.join(
        [_escaped(f"{ns}/{t.get('source_uri')}"), f'"{_escaped(t.get("title"))}"', what]
    )


def _capped(lines: list[str], limit: int, noun: str) -> list[str]:
    if len(lines) <= limit:
        return lines
    return [*lines[:limit], f"  {len(lines) - limit:,} more {noun}; see --json"]


def _unchecked_lines(answer: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    left = [str(n) for n in answer.get("unchecked_namespaces") or []]
    if left:
        shown = ", ".join(_line(n) for n in left[:5]) + (", ..." if len(left) > 5 else "")
        out.append(
            f"Not checked: {_plural(len(left), 'namespace', 'namespaces')} ({shown}). Preview "
            "them with --namespace; a saved preview names only the namespaces checked here."
        )
    for block in answer.get("namespaces") or []:
        out += [f"Not checked: {_line(u.get('hint'))}" for u in block.get("unchecked") or []]
    return out


def render(answer: Mapping[str, Any], *, limit: int) -> list[str]:
    """The answer as a person reads it: what could not be checked first, then each
    namespace's summary, one line per document and per title, and the changes."""
    blocks = list(answer.get("namespaces") or [])
    lines = _unchecked_lines(answer)
    for b in blocks:
        lines += [
            f"Resolved: {_escaped(r.get('email'))} -> "
            f"{', '.join(_escaped(m) for m in r.get('member_ids') or [])} "
            f"({_escaped(r.get('workspace'))})"
            for r in b.get("resolved") or []
        ]
    suggestions = [_suggestion_text(s) for b in blocks for s in b.get("name_suggestions") or []]
    if suggestions:
        lines.append(f"Names this person may appear under: {', '.join(suggestions)}")
    docs = ordered_documents(answer)
    if not docs:
        lines.append(_no_match(blocks))
    for b in blocks:
        if b.get("documents"):
            lines += _summary(b)
    if docs:
        lines.append(
            "Documents (name-only matches first: they can be other people with the same name; "
            "leave one out with --skip-document NS/ADDRESS):"
        )
        lines += _capped([f"  {_doc_line(ns, d)}" for ns, d in docs], limit, "documents")
    titles = [
        f"  {_title_line(str(b.get('namespace')), t)}"
        for b in blocks
        for t in b.get("titles_naming") or []
    ]
    if titles:
        lines.append(
            "Titles naming the person (an erasure would retitle them; Slack keeps its "
            "channel names):"
        )
        lines += _capped(titles, limit, "titles")
    changes = [c for b in blocks for c in b.get("changes") or []]
    if changes:
        lines.append(f"Changes since the earlier preview: {'; '.join(_line(c) for c in changes)}")
    return lines


def _no_match(blocks: Sequence[Mapping[str, Any]]) -> str:
    counted = sum(int(u.get("documents") or 0) for b in blocks for u in b.get("unchecked") or [])
    tail = (
        f" {_plural(counted, 'document', 'documents')} could not be checked (above)."
        if counted
        else ""
    )
    return f"No match by these identifiers in the documents Loom could check.{tail}"


# ============================================================
# Save and run
# ============================================================


def saved_request(body: Mapping[str, Any], answer: Mapping[str, Any]) -> dict[str, Any]:
    """What a saved preview keeps of the request: the namespaces checked (never one left
    unsearched), the identifiers, and the documents the answer left out. A document the
    selection does not name erases every name matched in it, so a name added later is
    selected wherever it matches."""
    blocks = answer.get("namespaces") or []
    selection: dict[str, dict[str, list[str]]] = {}
    for b in blocks:
        for d in b.get("documents") or []:
            if d.get("matched_names") and not d.get("selected_names"):
                selection.setdefault(str(b.get("namespace")), {})[d["source_uri"]] = []
    return {
        "org": body.get("org", ""),
        "namespaces": [str(b.get("namespace")) for b in blocks],
        "identifiers": body.get("identifiers") or {},
        "selection": selection,
    }


def save(
    path: str, *, server: str, org: str, body: Mapping[str, Any], answer: Mapping[str, Any]
) -> None:
    """Write the preview file, readable by its owner only: it holds the person's
    identifiers in clear."""
    data = {
        "v": SAVE_VERSION,
        "server": server,
        "org": org,
        "request": saved_request(body, answer),
        "answer": answer,
    }
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        # os.open sets the mode only on a file it creates: an older file is narrowed
        # before it holds anything (os.chmod: Windows has no os.fchmod before 3.13).
        os.chmod(path, 0o600)
        json.dump(data, f, indent=2, default=str)


async def _call(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> tuple[Any, str, str]:
    """The answer, the server's address and the org the call ran as."""
    from loom.erasure import ErasureClient

    first = body["namespaces"][0]
    session = argparse.Namespace(**{**vars(args), "namespace": "" if first == "*" else first})
    async with _session(session, base_url) as agent:
        ids = body["identifiers"]
        answer = await ErasureClient(agent).speaker_preview(
            namespaces=body["namespaces"],
            emails=ids.get("emails") or [],
            slack_user_ids=ids.get("slack_user_ids") or [],
            speaker_names=ids.get("speaker_names") or [],
            selection=body.get("selection") or None,
            earlier=body.get("earlier") or None,
            earlier_revisions=body.get("earlier_revisions") or None,
        )
        return answer, server_shown(agent.transport.base_url), agent.org


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure speaker preview`; a refusal prints `loom erasure: <code>:
    <message>` and exits 1."""
    try:
        body = build_request(args)
    except (OSError, ValueError) as e:
        print(f"loom erasure: {_line(e)}", file=sys.stderr)
        return 2
    try:
        answer, server, org = asyncio.run(_call(args, base_url, body))
    except LoomError as e:
        message = str(e.detail.get("message") or e)
        print(f"loom erasure: {e.code}: {_line(message)}", file=sys.stderr)
        return 1
    if args.save:
        save(args.save, server=server, org=org, body={**body, "org": org}, answer=answer)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    lines = render(answer, limit=args.limit)
    if args.save:
        lines += _saved_lines(args, answer)
    print("\n".join(lines))
    return 0


def _saved_lines(args: argparse.Namespace, answer: Mapping[str, Any]) -> list[str]:
    out = [
        f"Saved preview {_escaped(args.save)} (sha256 {answer.get('preview_sha256')}). The file "
        "holds the person's identifiers in clear; delete it when you are done."
    ]
    first = next(
        (s for b in answer.get("namespaces") or [] for s in b.get("name_suggestions") or []), None
    )
    if first:
        words = ["loom", "erasure", "speaker", "preview", "--from-preview", args.save]
        words += [
            *cli_output.option("--speaker-name", str(first.get("label"))),
            "--save",
            args.save,
        ]
        command = cli_output.printed_command(words, cli_output.session_words(args))
        out.append(f"Add a suggested name with: {command}")
    return out


__all__ = [
    "add_parser",
    "build_request",
    "ordered_documents",
    "render",
    "run",
    "save",
    "saved_request",
]
