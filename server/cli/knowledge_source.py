"""`loom knowledge source list|inspect|check|add|update|rotate|sync-now|assign|exclude|push|remove`
and its `worker-*` commands: a namespace's document sources over a running server's
`knowledge.source.*` ops, as the token's principal. `inspect` prints one stored source
and `check` probes one; both are in `server.cli.knowledge_source_inspect`. `push` reads,
starts, confirms and ends the change notifications a source's provider sends; its
commands are in `server.cli.knowledge_source_push`. Items are
given as pasted links (`--link`) or as JSON objects (`--item-json`), a recording source's
meetings as `--meeting-id`; a credential is read from a file, never from the command
line, by `add` and by `rotate`, which replaces it. A `slack` add or an
update that adds channels or reads one again (`--read-again`) needs `--members-notified`:
without it the command prints the notice to post in each channel and the command that
confirms it, and writes nothing; a field an older server did not apply ends the command
with 1. `add --retention-days` and `--retention-scope` set the retention a source starts
with; the SDK CLI's `loom sources retention` changes it later. `update --pause` and
`--resume` pause and resume a worker source. `sync-now` records a sync request and
prints when its sync pass starts; `list` names on stderr each source whose sync pass held
a retirement, which `sync-now --accept-absent` accepts, and for a Slack source how far it
follows Slack's deletions and edits, until when Slack limited it, and each channel it
stopped reading with the command that reads it again or removes it. `assign` names the
worker subject that syncs a source and takes no credential; with `--dry-run` it previews
the assignment in words and writes nothing. `exclude` keeps documents out of a source by their
addresses, and with `--remove` lets them back in. `remove` retires a source of any kind and sends
nothing unless the name is typed again. A pause, a resume, a refresh and a removal of a
worker source say what becomes of its stored copies (`_copies_sentence`). The `worker-*`
commands call the source worker setup ops: a selection is given as `--resource` flags or
a JSON file, and `worker-preview --save` writes the answer `worker-register
--preview-file` reads. `worker-resources` prints one page of the ids and titles of the
caller's own worker account, which `--resource` takes, and `worker-capabilities` what
the server behind that account supports. `worker-connect` prints where a person connects
their own account and starts nothing: the browser that finishes a connection holds its
cookie. `live` reads one resource of a
worker source and stores nothing. Those ops answer only a call that declares session
protection (`server.cli._client.declares`). `search` names up to three connected sources
in one `knowledge.search` and prints each source's hits and outcome, never the stored
passages. A command that words its answer ends with, on standard error, the fields the
server did not apply and what the answer is missing (`_call`)."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from server.cli._client import (
    UNDECLARED_HINT,
    add_client_options,
    connect,
    declares,
    detail_line,
    jwt_claims,
    not_signed_in,
    option,
    post_op,
    print_notes,
    printed_command,
    refused_for_agent,
    sdk_words,
    server_shown,
    session_words,
    typed_command,
)
from server.cli._paths import create_private
from server.cli._transcript_exports import sanitize_display_title
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S

_NO_MINING = "Do not mine decisions from this source's documents."


def register_knowledge_source_cli(ksub: Any) -> None:
    p = ksub.add_parser("source", help="A namespace's document sources, over a running server.")
    ssub = p.add_subparsers(dest="source_command", required=True)
    _register_reads(ssub)
    _register_add(ssub)
    _register_update(ssub)
    _register_rotate(ssub)
    p_sync = ssub.add_parser(
        "sync-now",
        help="Record a request to sync a source and print when its sync pass starts; nothing "
        "is fetched on the request (knowledge.source.sync_now).",
    )
    _common(p_sync)
    p_sync.add_argument("--name", required=True, help="The source's name in the namespace")
    p_sync.add_argument(
        "--full",
        action="store_true",
        help="List every document, not only those changed since the last sync",
    )
    p_sync.add_argument(
        "--accept-absent",
        action="store_true",
        help="Run a full sync pass that may retire every document the source no longer lists. "
        "Use after `loom knowledge source list` shows a held retirement you have checked.",
    )
    p_sync.set_defaults(func=_cmd_sync_now)
    p_assign = ssub.add_parser(
        "assign",
        help="Assign a source to a worker subject, or change that assignment; every reader "
        "of the namespace reads the copies (knowledge.source.worker_assign, experimental).",
    )
    _common(
        p_assign,
        "The namespace the copies live in: the agent's own for an agent's subject, a "
        "shared one for any other",
    )
    p_assign.add_argument("--name", required=True, help="The source's name in the namespace")
    p_assign.add_argument(
        "--worker-subject",
        required=True,
        help="The subject whose token syncs the source: an agent's, sa:<trust>:<agent>, "
        "or a service account's",
    )
    p_assign.add_argument("--reader", required=True, help="The reader the worker runs")
    p_assign.add_argument("--ref", required=True, help="The host's id of the connection")
    p_assign.add_argument(
        "--generation", required=True, type=int, help="The connection's generation, from 1"
    )
    p_assign.add_argument(
        "--profile-digest", required=True, help="The approved reader profile's SHA-256"
    )
    p_assign.add_argument(
        "--selection",
        required=True,
        choices=("selected", "listed"),
        help="selected: each --item is a document; listed: the one --item is a container",
    )
    p_assign.add_argument(
        "--item", action="append", required=True, help="An id to read; repeatable"
    )
    p_assign.add_argument(
        "--changed-since",
        action="store_true",
        help="listed: ask the container only for what changed since the last pass",
    )
    p_assign.add_argument(
        "--max-documents",
        type=int,
        default=None,
        help="The documents kept, at most; default 2000",
    )
    p_assign.add_argument(
        "--paused", action="store_true", help="Keep the assignment and stop its sync"
    )
    p_assign.add_argument(
        "--dry-run", action="store_true", help="Preview the assignment and write nothing"
    )
    p_assign.set_defaults(func=_cmd_assign)
    p_remove = ssub.add_parser(
        "remove",
        help="Retire a source: its row goes inactive and its credential is cleared. The "
        "copies of a mirrored source and of one assigned to a worker subject always go; "
        "for an assigned source the answer's documents_pending counts those still live "
        "(knowledge.source.remove).",
    )
    _common(p_remove)
    p_remove.add_argument("--name", required=True, help="The source's name in the namespace")
    p_remove.add_argument(
        "--confirm", required=True, help="Type the source's name again to confirm"
    )
    p_remove.add_argument(
        "--delete-documents",
        action="store_true",
        help="Also retire the documents a namespace source wrote; they stay by default",
    )
    p_remove.set_defaults(func=_cmd_remove)
    _register_exclude(ssub)
    _register_push(ssub)
    _register_worker_setup(ssub)
    _register_worker_resources(ssub)
    _register_worker_capabilities(ssub)
    _register_worker_links(ssub)
    _register_live(ssub)
    _register_search(ssub)


def _register_reads(ssub: Any) -> None:
    """`list`, then `inspect` and `check`."""
    p_list = ssub.add_parser("list", help="List the namespace's sources, items and sync state.")
    _common(p_list)
    p_list.set_defaults(func=_cmd_list)
    # Imported here: the module takes its helpers from this one.
    from server.cli.knowledge_source_inspect import register_knowledge_source_inspect_cli

    register_knowledge_source_inspect_cli(ssub)


def _register_exclude(ssub: Any) -> None:
    text = (
        "Keep documents of this source out of search: each copy is retired, and the source's "
        "sync passes store the document no more. --id is a "
        "document's address, its source_uri as `loom knowledge source inspect` and a search "
        "hit show it. With --remove the documents return at the next full sync pass "
        "(knowledge.source.exclude)."
    )
    p_exclude = ssub.add_parser("exclude", help=text, description=text)
    _common(p_exclude)
    p_exclude.add_argument("--name", required=True, help="The source's name in the namespace")
    p_exclude.add_argument(
        "--id",
        action="append",
        required=True,
        metavar="ADDRESS",
        help="A document's address; repeat for more, 100 at most",
    )
    p_exclude.add_argument(
        "--remove", action="store_true", help="Let the named documents back into the source"
    )
    p_exclude.set_defaults(func=_cmd_exclude)


def _register_push(ssub: Any) -> None:
    # Imported here: the module takes its helpers from this one.
    from server.cli.knowledge_source_push import register_knowledge_source_push_cli

    register_knowledge_source_push_cli(ssub)


def _register_add(ssub: Any) -> None:
    p_add = ssub.add_parser(
        "add",
        help="Register a source from links or items (a recording source: Zoom meeting ids), "
        "probed with the credential before anything is stored; a source added with a "
        "credential file is read by every reader of the namespace (knowledge.source.add).",
    )
    _common(p_add)
    p_add.add_argument("--name", required=True, help="The source's name in the namespace")
    p_add.add_argument(
        "--kind", required=True, help="The source kind: gdrive, linear, notion, recording or slack"
    )
    _items(p_add)
    _include(p_add)
    p_add.add_argument(
        "--meeting-id",
        action="append",
        default=[],
        help="A numeric Zoom meeting id (9 to 12 digits); repeat for several, up to 20; "
        "recording only",
    )
    links = p_add.add_mutually_exclusive_group()
    links.add_argument(
        "--recording-links",
        action="store_true",
        default=False,
        help="Citations carry the Zoom share link with no passcode; agents may paste it "
        "(default off)",
    )
    links.add_argument(
        "--no-recording-links",
        dest="recording_links",
        action="store_false",
        help="Citations carry no Zoom link (the default)",
    )
    p_add.add_argument(
        "--credential-file",
        required=True,
        help="The file holding the source's read-only credential (slack: the app's xoxb- bot "
        "token, bare or as JSON); - reads it from stdin",
    )
    p_add.add_argument(
        "--retention-days",
        type=int,
        metavar="D",
        help="Delete each document for good D days after its own time (a meeting's start, a "
        "document's last change); default none",
    )
    p_add.add_argument(
        "--retention-scope",
        choices=("discussions", "all"),
        help="What retention reaches: meeting transcripts and Slack items, or every document "
        "(notion and linear need all); default the kind's",
    )
    p_add.add_argument("--dry-run", action="store_true", help="Probe and store nothing")
    p_add.add_argument("--no-mining", action="store_true", help=_NO_MINING)
    p_add.add_argument(
        "--backfill-days",
        type=int,
        default=None,
        help="slack: how many days before each channel is added its threads are also read, "
        "0-365 (default 30); fixed once the source is added",
    )
    _attesting(p_add)
    p_add.set_defaults(func=_cmd_add)


def _register_rotate(ssub: Any) -> None:
    p_rotate = ssub.add_parser(
        "rotate",
        help="Replace a source's credential, probed before it is stored; a probe that fails "
        "stores nothing (knowledge.source.rotate).",
    )
    _common(p_rotate)
    p_rotate.add_argument("--name", required=True, help="The source's name in the namespace")
    p_rotate.add_argument(
        "--credential-file",
        required=True,
        help="The file holding the replacement credential, of the same form as add's; - reads "
        "it from stdin",
    )
    p_rotate.set_defaults(func=_cmd_rotate)


def _register_update(ssub: Any) -> None:
    p_update = ssub.add_parser(
        "update",
        help="Add and remove a source's items, read a Slack channel again, change its file "
        "kinds or turn its decision mining on or off, the added items probed with the stored "
        "credential; or pause or resume a worker source (knowledge.source.update).",
    )
    _common(p_update)
    p_update.add_argument("--name", required=True, help="The source's name in the namespace")
    _items(p_update)
    _include(p_update)
    _items(p_update, prefix="remove-", verb="remove")
    p_update.add_argument(
        "--read-again",
        action="append",
        default=[],
        metavar="CHANNEL_ID",
        help="slack: a channel to read again from now, once it is public again or the app "
        "was invited back, with the threads of its backfill days; repeatable",
    )
    _mining(p_update)
    _pausing(p_update)
    _attesting(p_update)
    p_update.set_defaults(func=_cmd_update)


# The preview op's client timeout (`client_timeout_s`); the selection proof runs inline.
# A test holds the two equal: importing the op here would load its handlers.
PREVIEW_TIMEOUT_S = PUBLISHER_WAIT_TIMEOUT_S

_COLLECTION = "The collection (namespace)"


def _worker_parser(
    ssub: Any, name: str, summary: str, op: str | None = None
) -> argparse.ArgumentParser:
    """A worker command's parser, its help naming the op it calls: `op`, else the one
    named as the command is."""
    op = op or "knowledge.source." + name.replace("-", "_")
    answered = "experimental; answered only to a call that declares session protection"
    # How a call declares is a second sentence: the CLI reference prints the first.
    text = (
        f"{summary} ({op}; {answered}). A call declares at a terminal, or with "
        "LOOM_SESSION_PROTECTION=v1."
    )
    parser: argparse.ArgumentParser = ssub.add_parser(name, help=text, description=text)
    return parser


def _page_arguments(parser: argparse.ArgumentParser) -> None:
    _common(parser, _COLLECTION)
    parser.add_argument(
        "--limit", type=int, default=None, help="Profiles per page, 1-50; 20 by default"
    )
    parser.add_argument("--after-json", default=None, help="The previous page's next_page, as JSON")


def _register_worker_setup(ssub: Any) -> None:
    p_profiles = _worker_parser(
        ssub,
        "worker-profiles",
        "List the provisioned source worker profiles and the collection's approval of each",
    )
    _page_arguments(p_profiles)
    p_profiles.set_defaults(func=_cmd_worker_profiles)
    p_approve = _worker_parser(
        ssub,
        "worker-approve",
        "Set or revoke the collection's approval of one worker profile",
    )
    _common(p_approve, _COLLECTION)
    _profile(p_approve)
    modes = p_approve.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--mode",
        action="append",
        help="A mode to approve (live, snapshot, selected_refresh); repeatable",
    )
    modes.add_argument("--revoke", action="store_true", help="Revoke the approval")
    p_approve.add_argument("--team-access", action="store_true", help="Approve team reads")
    p_approve.add_argument(
        "--expected-generation", required=True, help="The approval_generation last read"
    )
    p_approve.set_defaults(func=_cmd_worker_approve)
    p_accounts = _worker_parser(
        ssub,
        "worker-accounts",
        "List the worker profiles the collection approves, with your own account on each",
    )
    _page_arguments(p_accounts)
    p_accounts.set_defaults(func=_cmd_worker_accounts)
    p_enroll = _worker_parser(
        ssub,
        "worker-enroll",
        "Link your own worker account to an approved profile",
    )
    _common(p_enroll, _COLLECTION)
    _profile(p_enroll)
    p_enroll.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_enroll.add_argument(
        "--connection-generation", required=True, help="That account's generation"
    )
    p_enroll.set_defaults(func=_cmd_worker_enroll)
    p_preview = _worker_parser(
        ssub,
        "worker-preview",
        "Check a worker source's selection through your linked account; nothing is written",
    )
    _worker_source(p_preview)
    p_preview.add_argument(
        "--save",
        default=None,
        metavar="FILE",
        help="Write the answer to a new file only you can read, for worker-register "
        "--preview-file, and print a summary; an existing file is never replaced",
    )
    p_preview.set_defaults(func=_cmd_worker_preview)
    p_register = _worker_parser(
        ssub,
        "worker-register",
        "Register the worker source a preview showed",
    )
    _worker_source(p_register)
    p_register.add_argument(
        "--preview-file",
        required=True,
        help="The file worker-preview --save wrote; - reads the answer from stdin",
    )
    p_register.set_defaults(func=_cmd_worker_register)


def _register_worker_resources(ssub: Any) -> None:
    p_resources = _worker_parser(
        ssub,
        "worker-resources",
        "List or search the resources of your own worker account; nothing is imported",
    )
    _common(p_resources, _COLLECTION)
    _profile(p_resources)
    p_resources.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_resources.add_argument(
        "--query", default=None, help="Search the account for this text; default: list it"
    )
    p_resources.add_argument(
        "--cursor", default=None, help="The previous page's cursor, with the same --query"
    )
    p_resources.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_resources.set_defaults(func=_cmd_worker_resources)


def _register_worker_capabilities(ssub: Any) -> None:
    p_capabilities = _worker_parser(
        ssub,
        "worker-capabilities",
        "Show what the server behind your own worker account supports",
    )
    _common(p_capabilities, _COLLECTION)
    _profile(p_capabilities)
    p_capabilities.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_capabilities.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_capabilities.set_defaults(func=_cmd_worker_capabilities)


def _register_worker_links(ssub: Any) -> None:
    p_link = _worker_parser(
        ssub,
        "worker-link",
        "Link your own enrolled worker account to a team worker source, to read it live",
    )
    _common(p_link, _COLLECTION)
    p_link.add_argument("--name", required=True, help="The team worker source's name")
    p_link.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_link.set_defaults(func=_cmd_worker_link)
    p_unlink = _worker_parser(
        ssub,
        "worker-unlink",
        "Unlink your own worker account from a worker source, or, as an administrator, a reader's",
    )
    _common(p_unlink, _COLLECTION)
    p_unlink.add_argument("--name", required=True, help="The worker source's name")
    p_unlink.add_argument(
        "--reader", default=None, help="Any verified spelling of the reader; default: yourself"
    )
    p_unlink.set_defaults(func=_cmd_worker_unlink)
    p_disconnect = _worker_parser(
        ssub,
        "worker-disconnect",
        "Disconnect your own worker accounts on a profile; stored copies are kept",
    )
    _common(p_disconnect, _COLLECTION)
    _profile(p_disconnect)
    p_disconnect.set_defaults(func=_cmd_worker_disconnect)
    p_connect = _worker_parser(
        ssub,
        "worker-connect",
        "Print where to connect your own account, for each profile a person authorizes",
        op="knowledge.source.worker_accounts",
    )
    _page_arguments(p_connect)
    p_connect.set_defaults(func=_cmd_worker_connect)


def _register_live(ssub: Any) -> None:
    p_live = _worker_parser(
        ssub,
        "live",
        "Read one selected resource of a worker source now, through your linked account; "
        "nothing is stored",
    )
    _common(p_live, _COLLECTION)
    p_live.add_argument("--name", required=True, help="The worker source's name")
    p_live.add_argument("--resource", required=True, metavar="ID", help="The resource's ID")
    p_live.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_live.set_defaults(func=_cmd_live)


def _register_search(ssub: Any) -> None:
    text = (
        "Search up to three connected sources now, beside the namespace's documents, and "
        "print each source's hits and what happened to it; nothing is stored "
        "(knowledge.search). A source answers only a call that declares session protection: "
        "at a terminal, or with LOOM_SESSION_PROTECTION=v1."
    )
    p_search = ssub.add_parser("search", help=text, description=text)
    p_search.add_argument("query", help="What to search for")
    _common(p_search, "The namespace searched; a --source with no namespace is one of its sources")
    p_search.add_argument(
        "--source",
        action="append",
        required=True,
        metavar="[NAMESPACE/]NAME",
        help="A connected source to search, split at its last /; repeatable, at most three",
    )
    p_search.add_argument(
        "--top-k", type=int, default=10, help="The hits returned, at most; default 10"
    )
    p_search.add_argument("--json", action="store_true", help="Print the live section as JSON")
    p_search.set_defaults(func=_cmd_search)


def _common(
    p: argparse.ArgumentParser,
    namespace_help: str = "The namespace the source's documents live in",
) -> None:
    p.add_argument("--namespace", required=True, help=namespace_help)
    p.add_argument("--org", default="", help="Default: the token's org")
    add_client_options(p)


def _items(p: argparse.ArgumentParser, prefix: str = "", verb: str = "read") -> None:
    p.add_argument(
        f"--{prefix}link", action="append", default=[], help=f"A link to {verb}; repeatable"
    )
    p.add_argument(
        f"--{prefix}item-json",
        action="append",
        default=[],
        help=f'An item to {verb} as JSON, such as {{"type": "folder", "id": "..."}}; repeatable',
    )


def _include(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--include",
        action="append",
        default=None,
        help="gdrive: a file kind to read (docs, slides, pdf, pptx, docx); repeatable",
    )


def _mining(p: argparse.ArgumentParser) -> None:
    """`--mining` and `--no-mining`; with neither, `mining` is None and the op keeps the
    stored value."""
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--mining",
        dest="mining",
        action="store_true",
        default=None,
        help="Mine decisions from this source's documents.",
    )
    group.add_argument(
        "--no-mining", dest="mining", action="store_false", default=None, help=_NO_MINING
    )


def _attesting(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--members-notified",
        action="store_true",
        help="slack: say you posted the notice in each channel added; a dry run, or a call "
        "without it, prints the notice and writes nothing",
    )


def _pausing(p: argparse.ArgumentParser) -> None:
    """`--pause` and `--resume`; with neither, `paused` is None and the op changes no
    flag."""
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--pause",
        dest="paused",
        action="store_true",
        default=None,
        help="Pause a worker source: it is not synced until it is resumed. Given alone.",
    )
    group.add_argument(
        "--resume",
        dest="paused",
        action="store_false",
        default=None,
        help="Resume a paused worker source. Given alone.",
    )


def _profile(p: argparse.ArgumentParser) -> None:
    p.add_argument("--worker-id", required=True, help="The profile's worker ID")
    p.add_argument("--profile-digest", required=True, help="The profile's digest")


def _worker_source(p: argparse.ArgumentParser) -> None:
    _common(p, _COLLECTION)
    p.add_argument("--name", required=True, help="The source's name in the namespace")
    _profile(p)
    p.add_argument("--connection-id", required=True, help="Your linked worker account's ID")
    p.add_argument(
        "--mode",
        required=True,
        help="live, snapshot or selected_refresh; the last two answer unavailable unless the "
        "server keeps worker copies",
    )
    p.add_argument(
        "--interval-seconds",
        type=int,
        default=None,
        help="selected_refresh: the least seconds between a resource's copies, 300-86400",
    )
    p.add_argument(
        "--team-access",
        action="store_true",
        help="Let other members read; answers unavailable, since no operation links a team reader",
    )
    selection = p.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--resource",
        action="append",
        metavar="ID",
        help="A resource to read, by its ID; repeatable, kept in the order given",
    )
    selection.add_argument(
        "--selection-file",
        help='A JSON list of the resources to read, such as [{"type": "resource", "id": '
        '"..."}]; - reads it from stdin',
    )
    p.add_argument(
        "--replaces",
        default=None,
        metavar="SOURCE_ID",
        help="Replace the selection of your own source of this name and keep the source: "
        "its ID, worker.source_id in `loom knowledge source list`. Every other flag must "
        "be the source's own",
    )


def _item_objects(values: list[str], flag: str = "--item-json") -> list[dict[str, Any]] | None:
    """The items as objects, or None (with the reason printed) when one is not one."""
    out = []
    for value in values:
        try:
            item = json.loads(value)
        except ValueError:
            item = None
        if not isinstance(item, dict):
            print(f"{flag}: not a JSON object: {value[:80]}", file=sys.stderr)
            return None
        out.append(item)
    return out


def _json_file(path: str, flag: str, kind: type, wrong: str) -> Any:
    """The file's JSON value of type `kind`, or None with the reason printed: the file's
    read error, or `wrong` for a value of another type."""
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        value = json.loads(text)
    except (OSError, ValueError) as e:
        # UnicodeDecodeError is a ValueError too.
        why = e.strerror if isinstance(e, OSError) else "not UTF-8 JSON"
        print(f"{flag}: cannot read {path} ({why})", file=sys.stderr)
        return None
    if not isinstance(value, kind):
        print(f"{flag}: {wrong}", file=sys.stderr)
        return None
    return value


def _text_file(path: str, flag: str) -> str | None:
    """The file's text with the space around it stripped, standard input's for `-`, or
    None with the reason printed: the file's read error, or that it is not UTF-8 text.
    The one reader of a file that holds a secret."""
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        why = "not UTF-8 text" if isinstance(e, UnicodeDecodeError) else e.strerror
        print(f"{flag}: cannot read {path} ({why})", file=sys.stderr)
        return None
    return text.strip()


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return ""


def _principal(args: argparse.Namespace) -> tuple[str, str] | None:
    """The token and the org a command calls with, on the server `connect` resolved, or
    None once it has printed why it has none: an agent with no token, or no `--org` and
    no token or one that names no org."""
    token, source = connect(args)
    if refused_for_agent(source):
        return None
    org = args.org or str(jwt_claims(token).get("org") or "")
    if not org and not token:
        print(f"{not_signed_in(args)}, or pass --org", file=sys.stderr)
        return None
    if not org:
        print("Could not infer org from the token; pass --org.", file=sys.stderr)
        return None
    return token, org


def _call(
    args: argparse.Namespace,
    op: str,
    body: dict[str, Any],
    timeout: float | None = None,
    has_status: bool = False,
    show: Callable[[dict[str, Any]], None] | None = None,
    refused: Callable[[argparse.Namespace, str, dict[str, Any]], list[str]] | None = None,
    notes: Callable[[dict[str, Any]], list[str]] | None = None,
    unserved: str = "",
    whole: bool = False,
) -> int:
    """Call `op` and print its answer: as JSON, followed on stderr by the lines `notes`
    makes of it, or through `show` for a command that words it. After `show`, on stderr:
    the fields the server did not apply and what the answer is missing (`print_notes`),
    unless `whole` says that `show` printed the answer itself as JSON, which holds both;
    then one line when the answer shown carries the server's mark of private source text
    (the JSON holds the mark itself). A refusal prints one line, or what `refused` makes
    of that line and the refusal's detail, and a 401 to a call sent without a token is
    followed by `not_signed_in`. A `denied` or `unavailable` status of a call that
    declared no session protection is followed by `UNDECLARED_HINT`, and so is its
    refusal with `SESSION_PROTECTION_REQUIRED`. With `unserved`, a server that does not
    serve `op` prints that sentence and exits 2."""
    principal = _principal(args)
    if principal is None:
        return 2
    token, org = principal
    request = {"org": org, "namespace": args.namespace, **body}
    # Only a command with its own wait passes one; the rest keep `post_op`'s.
    if timeout is None:
        status, out = post_op(args.server_url, op, request, token)
    else:
        status, out = post_op(args.server_url, op, request, token, timeout)
    if status == 0:
        print(f"{op} → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return 1
    if status != 200:
        phrase = _phrase(status)
        detail = out.get("detail")
        if unserved and status in (404, 405) and not isinstance(detail, dict):
            # The transport's own answer for a path it does not serve: a Loom refusal's
            # detail is an object with a code.
            print(unserved, file=sys.stderr)
            return 2
        # A string detail here is another server's page (a proxy's), never printed.
        line = detail_line(status, phrase, None if isinstance(detail, str) else detail)
        refusal = detail if isinstance(detail, dict) else {}
        code = str(refusal.get("code") or "")
        lines = [f"{op} → {line}"] if refused is None else refused(args, f"{op} → {line}", refusal)
        if code == "SESSION_PROTECTION_REQUIRED" and not declares():
            lines.append(UNDECLARED_HINT)
        if status == 401 and not token:
            lines.append(not_signed_in(args))
        print("\n".join(lines), file=sys.stderr)
        return 1
    if show is None:
        print(json.dumps(out, indent=2, sort_keys=True))
        for line in notes(out) if notes is not None else []:
            print(line, file=sys.stderr)
    else:
        show(out)
        if not whole:
            print_notes(out)
        if out.get("mirrored") is True:
            print("This answer holds text from a private source.", file=sys.stderr)
    # A worker setup op and a live read answer a refusal as a 200 carrying its `status`.
    if has_status and out.get("status") != "ok":
        print(f"{op} → {out.get('status')}", file=sys.stderr)
        if out.get("status") in ("denied", "unavailable") and not declares():
            print(UNDECLARED_HINT, file=sys.stderr)
        return 1
    return 0


def _held_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """One line for each listed source whose last full sync pass held a retirement: how many
    of its copies the listing no longer named, and the command that accepts the loss,
    with the options the run was given. An answer without the fields, an older server's,
    names none."""
    session = session_words(args)
    lines = []
    for source in out.get("sources") or []:
        sync = source.get("sync") if isinstance(source, dict) else None
        if not isinstance(sync, dict):
            continue
        held = sync.get("absent_held")
        if type(held) is not int or held <= 0:
            continue
        name = str(source.get("name") or "")
        words = ["loom", "knowledge", "source", "sync-now"]
        words += [*option("--namespace", args.namespace), *option("--name", name)]
        accept = printed_command([*words, "--accept-absent"], session)
        lines.append(
            f"HELD {_one_line(name)}: {held} of {sync.get('copies', 0)} documents are no "
            "longer listed "
            f"and were not retired. Check the source, then accept the loss: {accept}"
        )
    return lines


def _record_results(args: argparse.Namespace) -> str:
    """The command that records results for a held file, in the run's namespace and on
    the run's server (`sdk_words`): a `loom call` that names no namespace writes to the
    token's first."""
    call = ["loom", "call", "knowledge.suites.submit_results"]
    command = printed_command(
        [*call, *option("--namespace", args.namespace)],
        sdk_words(args),
        ["--data", "@results.json"],
    )
    return (
        f"record passing results for a hash with: {command} "
        "(source_uri, content_sha256); the next sync writes the file"
    )


def _suite_held_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """The files a required regression suite holds, as the answer serves them: a line
    for each source that holds any, with their count; a line for each listed file, with
    its address, the hash results are recorded under, the suite and the state (left out
    when the server served none, as to a token narrowed below the namespace); how many
    more the answer does not list; and once, last, the command that records results.
    An answer without the fields, an older server's, names none. A name, an address and
    a suite are a writer's text: each is printed on one line (`_one_line`)."""
    lines = []
    for source in out.get("sources") or []:
        sync = source.get("sync") if isinstance(source, dict) else None
        if not isinstance(sync, dict):
            continue
        total = sync.get("checks_held_total")
        if type(total) is not int or total <= 0:
            continue
        name = _one_line(str(source.get("name") or ""))
        lines.append(f"{name}: {total} file(s) held by a required regression suite")
        listed = [f for f in sync.get("checks_held") or [] if isinstance(f, dict)]
        for f in listed:
            uri, sha, suite, state = (
                _one_line(str(f.get(key) or ""))
                for key in ("source_uri", "content_sha256", "suite", "state")
            )
            line = f"  {uri}  {sha}  suite {suite} revision {f.get('revision') or 0}"
            lines.append(f"{line}  {state}" if state else line)
        if total > len(listed):
            lines.append(f"  and {total - len(listed)} more")
    return [*lines, _record_results(args)] if lines else []


# How long a Slack source's follow times may trail before `list` calls it behind: the
# bound a source keeps while every pass turns it (`LoomSlackFollowBehind`).
# not a setting: the alert rule's threshold, which the chart's rules file states
SLACK_BEHIND_S = 26 * 3600
# What `list` says of a channel a Slack source stopped reading, by its status; `{c}` is
# the channel, `{again}` the command that reads it again, `{remove}` the one that
# removes it. `ok` says nothing.
_STOPPED = {
    "channel_private": (
        "{c} became private. Loom removes the threads it read from it and reads it no "
        "more. Once it is public, post the notice (the same command without "
        "--members-notified prints it) and run: {again}"
    ),
    "channel_external": (
        "{c} is now shared with another organisation. Loom removes the threads it read "
        "from it and reads it no more. Once it is no longer shared, post the notice (the "
        "same command without --members-notified prints it) and run: {again}"
    ),
    "not_in_channel": "The app was removed from {c}. Invite it back, then run: {again}",
    "channel_not_found": "{c} was deleted in Slack. Remove it: {remove}",
    "archived": "{c} is archived; nothing new is read.",
}


def _when(value: object) -> datetime | None:
    """An answer's ISO time with its offset, or None for an empty or unreadable one."""
    try:
        at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _follow_line(name: str, sync: dict[str, Any], now: datetime) -> str:
    """How far a Slack source follows Slack's deletions and edits: the older of its walk's
    and its recent reply round's times, a warning past `SLACK_BEHIND_S`; '' while either
    is empty."""
    times: list[tuple[datetime, str]] = []
    for key in ("slack_changes_reflected_at", "slack_reply_edits_reflected_at"):
        at = _when(sync.get(key))
        if at is None:
            return ""
        times.append((at, str(sync[key])))
    at, shown = min(times)
    if (now - at).total_seconds() > SLACK_BEHIND_S:
        return f"{name}: Behind: Slack deletions and edits since {shown} may still show in Loom"
    return f"{name}: Slack deletions and edits reflected up to {shown}"


def _channel_lines(args: argparse.Namespace, name: str, source: dict[str, Any]) -> list[str]:
    """A line for each channel the source stopped reading, with the command that reads it
    again or removes it, with the options the run was given."""
    session = session_words(args)
    words = ["loom", "knowledge", "source", "update"]
    words += [*option("--namespace", args.namespace), *option("--name", name)]
    lines = []
    for channel in source.get("channels") or []:
        if not isinstance(channel, dict):
            continue
        said = _STOPPED.get(str(channel.get("status") or ""))
        if said is None:
            continue
        cid = _one_line(str(channel.get("id") or ""))
        label = _one_line(str(channel.get("name") or ""))
        again = printed_command(
            [*words, *option("--read-again", cid), "--members-notified"], session
        )
        item = json.dumps({"type": "channel", "id": cid})
        remove = printed_command([*words, *option("--remove-item-json", item)], session)
        c = f"#{label}" if label else cid
        lines.append(f"{_one_line(name)}: {said.format(c=c, again=again, remove=remove)}")
    return lines


def _slack_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """For each listed Slack source: how far it follows Slack's deletions and edits, when
    its requests continue after Slack limited them, and each channel it stopped reading.
    An answer without the fields, an older server's, names none."""
    now = datetime.now(UTC)
    lines = []
    for source in out.get("sources") or []:
        if not isinstance(source, dict) or source.get("kind") != "slack":
            continue
        name = str(source.get("name") or "")
        found = source.get("sync")
        sync: dict[str, Any] = found if isinstance(found, dict) else {}
        if follow := _follow_line(_one_line(name), sync, now):
            lines.append(follow)
        due = _when(sync.get("next_due_at"))
        if sync.get("status") == "rate_limited" and due is not None and due > now:
            lines.append(
                f"{_one_line(name)}: Slack limited the requests; continues at "
                f"{sync.get('next_due_at')}."
            )
        lines += _channel_lines(args, name, source)
    return lines


def _utc_minute(raw: Any) -> str:
    """An ISO time of an answer as `2026-12-13 15:05 UTC`; as sent when it does not read."""
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return _one_line(str(raw))
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.strftime("%Y-%m-%d %H:%M UTC")


def _cancel_command(args: argparse.Namespace, name: str, change: dict[str, Any]) -> str:
    """The SDK CLI's `loom sources retention` command that stops a pending change, in the
    run's namespace, org and server (`sdk_words`); '' for an exclusion rule's change,
    which that command does not stop."""
    if str(change.get("cause") or "").startswith("rule"):
        return ""
    words = ["loom", "sources", "retention", *option("--namespace", args.namespace)]
    words += [*option("--name", name), *option("--cancel-pending", str(change.get("id")))]
    return printed_command(words, sdk_words(args))


def deferred_words(deferred: dict[str, Any], kind: str) -> str:
    """`retention passed 2, matched an exclusion rule 1`: the deferred deletions by cause
    in the words of `hold_causes.cause_words`."""
    from server.knowledge.domain.hold_causes import cause_words

    return ", ".join(
        f"{cause_words(str(cause), kind)} {n}"
        for cause, n in sorted(deferred.items())
        if type(n) is int and n > 0
    )


def _governance_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """A line for each pending deletion of a listed source, with the SDK CLI's command that
    stops it (shown to an admin, whose answer names who confirmed it), and one for each
    source whose deletions legal holds defer (admins). An answer without the fields, an
    older server's, names none."""
    lines = []
    for source in out.get("sources") or []:
        if not isinstance(source, dict):
            continue
        stored_name = str(source.get("name") or "")
        name = _one_line(stored_name)
        for change in source.get("pending_changes") or []:
            if not isinstance(change, dict):
                continue
            line = (
                f"{name}: {change.get('documents', 0)} documents will be deleted at "
                f"{_utc_minute(change.get('deletes_at'))} ({_one_line(str(change.get('id')))})."
            )
            stop = _cancel_command(args, stored_name, change)
            if change.get("confirmed_by") is not None and stop:
                line += f" To stop the deletion: {stop}"
            lines.append(line)
        deferred = source.get("deferred_deletions")
        if isinstance(deferred, dict) and (
            total := sum(n for n in deferred.values() if type(n) is int and n > 0)
        ):
            words = deferred_words(deferred, str(source.get("kind") or ""))
            lines.append(f"{name}: {total} deletions deferred by legal holds ({words})")
    return lines


def _cmd_list(args: argparse.Namespace) -> int:
    def notes(out: dict[str, Any]) -> list[str]:
        return (
            _held_lines(args, out)
            + _suite_held_lines(args, out)
            + _slack_lines(args, out)
            + _governance_lines(args, out)
        )

    return _call(args, "knowledge.source.list", {}, notes=notes)


_RECORDING_ITEMS = "a recording source takes --meeting-id, not --link or --item-json"
_MEETING_ID_ALONE = "--meeting-id and --recording-links go with --kind recording"
_LINKS_NOT_ADDED = (
    "Added without recording links: the server that answered does not support them yet. "
    "Turn them on once every replica runs this build."
)
_RETENTION_NOT_ADDED = "This server can't apply retention yet. Set it after the upgrade with:"


def _retention(args: argparse.Namespace) -> dict[str, Any]:
    """The `retention` an add sends: the keys given, none when neither flag was."""
    given = {"retention_days": args.retention_days, "retention_scope": args.retention_scope}
    return {key: value for key, value in given.items() if value is not None}


def _retention_flags(args: argparse.Namespace) -> list[str]:
    """The retention flags the run was given, as a printed command repeats them."""
    flags: list[str] = []
    if args.retention_days is not None:
        flags += option("--retention-days", str(args.retention_days))
    if args.retention_scope:
        flags += option("--retention-scope", args.retention_scope)
    return flags


def _retention_command(args: argparse.Namespace) -> str:
    """The SDK CLI's `loom sources retention` command that sets the retention an add asked
    for, in the run's namespace, org and server (`sdk_words`)."""
    words = ["loom", "sources", "retention", *option("--namespace", args.namespace)]
    words += [*option("--name", args.name), *_retention_flags(args)]
    return printed_command(words, sdk_words(args))


def _add_items(args: argparse.Namespace) -> dict[str, Any] | None:
    """An add's items as its body sends them: a recording source's meetings in `config`,
    another kind's links and item objects; None, with the reason printed, for items the
    kind does not take."""
    if args.kind.strip().lower() == "recording":
        if args.link or args.item_json:
            print(_RECORDING_ITEMS, file=sys.stderr)
            return None
        if not args.meeting_id:
            print("give --meeting-id", file=sys.stderr)
            return None
        return {"config": {"provider": "zoom", "ids": args.meeting_id}}
    if args.meeting_id or args.recording_links:
        print(_MEETING_ID_ALONE, file=sys.stderr)
        return None
    if not args.link and not args.item_json:
        print("give --link or --item-json", file=sys.stderr)
        return None
    items = _item_objects(args.item_json)
    if items is None:
        return None
    return {**({"items": items} if items else {}), **({"links": args.link} if args.link else {})}


def _cmd_add(args: argparse.Namespace) -> int:
    fields = _add_items(args)
    if fields is None:
        return 2
    credential = _text_file(args.credential_file, "--credential-file")
    if credential is None:
        return 2
    body: dict[str, Any] = {
        "name": args.name,
        "kind": args.kind,
        "credential": credential,
        "dry_run": args.dry_run,
        **fields,
    }
    if args.include:
        body["include"] = args.include
    if args.no_mining:
        body["mine_decisions"] = False
    # Off is the default, so it is never sent.
    if args.recording_links:
        body["recording_links"] = True
    if retention := _retention(args):
        body["retention"] = retention
    if getattr(args, "backfill_days", None) is not None:
        body["backfill_days"] = args.backfill_days
    if getattr(args, "members_notified", False):
        body["members_notified"] = True
    if args.kind.strip().lower() == "slack" and (args.dry_run or "members_notified" not in body):
        return _slack_dry_run(args, body)
    then = {"retention": f"  {_retention_command(args)}"} if retention else {}
    check = _AppliedCheck(body, then)
    return check.exit_code(_call(args, "knowledge.source.add", body, show=check, whole=True))


def _cmd_rotate(args: argparse.Namespace) -> int:
    credential = _text_file(args.credential_file, "--credential-file")
    if credential is None:
        return 2
    body = {"name": args.name, "credential": credential}
    return _call(args, "knowledge.source.rotate", body)


# What a Slack add or update without `--members-notified` prints before the notice.
_TELL_MEMBERS = (
    "Tell each channel's members that Loom reads it (notice below), then run again with "
    "--members-notified."
)
_NO_NOTICE = "Loom could not build the notice. Check again."
_NOT_APPLIED = (
    "The server that answered did not apply {field}: a Loom process runs an older build; "
    "retry once the rollout is done."
)
# The fields an add or update sends that an older server may not apply, each with the line
# it prints then.
_CHECKED_FIELDS: Mapping[str, str] = {
    "members_notified": _NOT_APPLIED.format(field="members_notified"),
    "backfill_days": _NOT_APPLIED.format(field="backfill_days"),
    "read_again": _NOT_APPLIED.format(field="read_again"),
    "recording_links": _LINKS_NOT_ADDED,
    "retention": _RETENTION_NOT_ADDED,
}


def _again(
    args: argparse.Namespace, verb: str, flags: list[str], answered: Sequence[str] = ()
) -> str:
    """The command that runs `verb` again with `--members-notified`: the server, profile
    and org the run was given, the namespace, then `flags`, each value quoted, then
    `answered`, the words an answer gave, each escaped too. Never the token, and never
    a server `connect` resolved: one from the environment, a session or the config file
    can carry a credential nobody typed."""
    words = ["loom", "knowledge", "source", verb, *session_words(args)]
    return typed_command(
        [*words, "--namespace", args.namespace, *flags], [*answered, "--members-notified"]
    )


def _item_flags(args: argparse.Namespace, prefix: str = "") -> list[str]:
    attr = prefix.replace("-", "_")
    flags: list[str] = []
    for link in getattr(args, f"{attr}link", None) or []:
        flags += [f"--{prefix}link", link]
    for item in getattr(args, f"{attr}item_json", None) or []:
        flags += [f"--{prefix}item-json", item]
    return flags


def _notice_lines(notice: str, first: str, command: str) -> list[str]:
    """`first`, the notice and the command that confirms it was posted; only that the
    notice could not be built when the answer has none, since nothing may be confirmed
    then."""
    if not notice:
        return [_NO_NOTICE]
    return [first, "", notice, "", command]


def _slack_dry_run(args: argparse.Namespace, body: dict[str, Any]) -> int:
    """A Slack dry run, or an add without `--members-notified`: the dry run, then the
    notice to post and the command that adds the source, with the window the notice
    describes. Exit 0 for an asked dry run, 2 for an add that wrote nothing, 1 when the
    notice was not built."""
    asked = bool(args.dry_run)
    notice = ""

    def show(out: dict[str, Any]) -> None:
        nonlocal notice
        if asked:
            print(json.dumps(out, indent=2, sort_keys=True))
        notice = str(out.get("notice") or "")
        flags = ["--name", args.name, "--kind", args.kind, *_item_flags(args)]
        flags += ["--credential-file", args.credential_file]
        if args.no_mining:
            flags.append("--no-mining")
        flags += _retention_flags(args)
        days = out.get("backfill_days")
        window = [] if days is None else option("--backfill-days", str(days))
        first = "Post this notice in each channel:" if asked else _TELL_MEMBERS
        lines = _notice_lines(notice, first, _again(args, "add", flags, window))
        if asked and notice:
            lines[-1:] = ["Then add the source:", lines[-1]]
        print("\n".join(lines), file=sys.stderr)

    # An asked dry run prints the answer itself.
    code = _call(args, "knowledge.source.add", body | {"dry_run": True}, show=show, whole=asked)
    if code or not notice:
        return code or 1
    return 0 if asked else 2


class _AppliedCheck:
    """An answer's `show`: the answer as JSON, then on stderr a line for each field of
    `_CHECKED_FIELDS` the request sent and the answer's `ignored_args` names, which an
    older server answers without applying it, each followed by its line of `then`."""

    def __init__(self, body: dict[str, Any], then: Mapping[str, str] | None = None) -> None:
        self.body = body
        self.then = then or {}
        self.missed: list[str] = []

    def __call__(self, out: dict[str, Any]) -> None:
        print(json.dumps(out, indent=2, sort_keys=True))
        ignored = out.get("ignored_args") or []
        self.missed = [f for f in _CHECKED_FIELDS if f in self.body and f in ignored]
        for field in self.missed:
            print(_CHECKED_FIELDS[field], file=sys.stderr)
            if field in self.then:
                print(self.then[field], file=sys.stderr)

    def exit_code(self, code: int) -> int:
        """1 for an answer that left a sent field unapplied, else `code`."""
        return 1 if code == 0 and self.missed else code


# What an answer's `copies` word says of a worker source's stored copies; `expiring`
# is worded with the answer's two times.
_COPIES = {
    "kept": "Stored copies are kept.",
    "retiring": "Its stored copies will be removed.",
    "none": "Nothing is stored for this source.",
}
_NOT_CHANGED = (
    "Not changed: the server that answered does not pause or refresh worker sources yet. Try again."
)


def _copies_sentence(out: dict[str, Any], *, paused: bool = False) -> str:
    """The sentence for an answer's `copies` word; `paused` after a pause. A word this
    command does not know is printed as sent, and an empty one prints nothing."""
    word = str(out.get("copies") or "")
    if word == "expiring":
        return (
            f"Its copies are withheld after {out.get('copies_withheld_at', '')} and deleted "
            f"on {out.get('copies_delete_at', '')} unless it is resumed and verified."
        )
    if word == "kept" and paused:
        return "Stored copies are kept and are not served while it is paused."
    return _COPIES.get(word, word)


def _control_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """What a refused pause, resume or refresh prints: a paused source's refusal with the
    command that resumes it, and for a server that manages no worker source that
    nothing changed; any other refusal as it is."""
    code = detail.get("code")
    if code == "SOURCE_PAUSED":
        words = ["loom", "knowledge", "source", "update", *option("--name", args.name)]
        words += [*option("--namespace", args.namespace), "--resume"]
        return [line, f"Resume it: {printed_command(words, session_words(args))}"]
    if code == "SOURCE_WORKER_OWNED":
        return [_NOT_CHANGED]
    return [line]


def _show_sync_request(out: dict[str, Any], *, accepts: bool = False) -> None:
    """A recorded sync request: the source, whether the server runs the sync worker, and
    when the sync pass starts. `starts_after` is the earliest time the request worker
    starts the sync pass; an empty one, and an older server's answer without the field,
    is a request that waits for a pass. A deployment with sync off starts nothing,
    whatever time it answered. A worker source's answer also says what becomes of its stored copies;
    with `accepts`, a request that accepts a held retirement, it says what the accepted
    sync pass of an assigned source retires, and that a registration keeps its copies, in
    place of the sentence that the copies are kept."""
    enabled = out.get("enabled") is True
    if not enabled:
        starts = (
            "once sync is enabled on the server; the request is recorded and nothing runs "
            "until then"
        )
    elif out.get("starts_after"):
        starts = f"after {out['starts_after']}"
    else:
        # The answer does not say whether a worker subject syncs the source.
        starts = (
            "at the sync worker's next pass (an assigned source: at its worker subject's "
            "next claim)"
        )
    print(f"source: {out.get('name', '')}")
    print(f"sync enabled on the server: {'yes' if enabled else 'no'}")
    print(f"starts: {starts}")
    ignored = "accept_absent" in (out.get("ignored_args") or [])
    sentence = _copies_sentence(out)
    # `kept` is the answer of both worker sources and does not say which: an assigned
    # source, which holds a retirement, or a source worker's registration, which holds
    # none. A source the sync worker lists itself answers no word.
    if accepts and not ignored and out.get("copies") == "kept":
        sentence = (
            "An assigned source's next full sync pass retires every copy its listing no "
            "longer names; a source worker's registration keeps its copies."
        )
    if sentence:
        print(sentence)
    if ignored:
        # A server that does not read the field holds no retirement either.
        print(
            "The server that answered holds no retirement: --accept-absent was not read, "
            "and the request is a full sync.",
            file=sys.stderr,
        )


def _cmd_sync_now(args: argparse.Namespace) -> int:
    body = {"name": args.name, "full": args.full}
    if args.accept_absent:
        # Sent as a full request too: a server that does not read the field lists
        # every document all the same.
        body |= {"full": True, "accept_absent": True}
    return _call(
        args,
        "knowledge.source.sync_now",
        body,
        show=lambda out: _show_sync_request(out, accepts=args.accept_absent),
        refused=_control_refusal,
    )


def _show_assign_preview(out: dict[str, Any]) -> None:
    """A previewed assignment in words: what it would do to the source, who reads the
    copies, whether a copy is stored, whether later matches are included and how many
    items it names. A policy other than `collection_wide` prints its code and reason as
    the server sent them."""
    name, source_id = out.get("name", ""), out.get("source_id", "")
    if out.get("created") is True:
        print(f"Would create source {name}.")
    elif out.get("changed") is True:
        print(f"Would change source {name} (id {source_id}).")
    else:
        print(
            f"Source {name} (id {source_id}) is already as sent: the assignment would "
            "write nothing."
        )
    rule = out.get("access_rule")
    rule = rule if isinstance(rule, dict) else {}
    policy, reason = str(rule.get("reader_policy") or ""), str(rule.get("reason") or "")
    if policy == "collection_wide":
        print("Read by: every reader of the namespace.")
    else:
        print(f"Read by: {policy}{f' ({reason})' if reason else ''}.")
    print("A copy is stored." if out.get("stores_copy") is True else "No copy is stored.")
    if out.get("includes_later_matches") is True:
        print("Later matches are included: the worker lists the container on each pass.")
    else:
        print("Later matches are not included: only the items named are read.")
    print(f"Items named: {out.get('item_count', 0)}.")
    print("Nothing was written.")


def _cmd_assign(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "name": args.name,
        "worker_subject": args.worker_subject,
        "reader": args.reader,
        "ref": args.ref,
        "generation": args.generation,
        "profile_digest": args.profile_digest,
        "selection": args.selection,
        "changed_since": args.changed_since,
        "items": [{"id": item} for item in args.item],
        "paused": args.paused,
    }
    if args.max_documents is not None:
        body["max_documents"] = args.max_documents
    if not args.dry_run:
        return _call(args, "knowledge.source.worker_assign", body)
    return _call(
        args,
        "knowledge.source.worker_assign_preview",
        body,
        show=_show_assign_preview,
        unserved="This server cannot preview; nothing was written.",
    )


def _cmd_remove(args: argparse.Namespace) -> int:
    # The op compares `confirm` with the name and refuses a mismatch; the answer printed
    # carries `documents_pending` and, for a worker source, `copies`.
    body = {"name": args.name, "confirm": args.confirm, "delete_documents": args.delete_documents}
    return _call(args, "knowledge.source.remove", body, show=_show_removed, whole=True)


def _cmd_exclude(args: argparse.Namespace) -> int:
    # The answer printed carries `excluded`, the list's size, and `retired`, the
    # addresses of the copies the call retired.
    body = {"name": args.name, "remove" if args.remove else "add": args.id}
    return _call(args, "knowledge.source.exclude", body)


def _show_removed(out: dict[str, Any]) -> None:
    """A removal's answer as JSON on standard output, which a script parses, and what
    becomes of a worker source's stored copies on standard error."""
    print(json.dumps(out, indent=2, sort_keys=True))
    if sentence := _copies_sentence(out):
        print(sentence, file=sys.stderr)


def _pause(args: argparse.Namespace) -> int:
    """`update --pause` or `--resume`: the flag alone, and one line for the answer."""
    other = (args.item_json, args.link, args.remove_item_json, args.remove_link, args.include)
    if (
        any(other)
        or args.read_again
        or args.mining is not None
        or getattr(args, "members_notified", False)
    ):
        print("--pause and --resume are given alone, with no other change", file=sys.stderr)
        return 2

    def show(out: dict[str, Any]) -> None:
        did = "paused" if args.paused else "resumed"
        sentence = _copies_sentence(out, paused=args.paused)
        print(f"{out.get('name') or args.name}: {did}. {sentence}".rstrip())

    body = {"name": args.name, "paused": args.paused}
    return _call(args, "knowledge.source.update", body, show=show, refused=_control_refusal)


def _cmd_update(args: argparse.Namespace) -> int:
    if args.paused is not None:
        return _pause(args)
    added = _item_objects(args.item_json)
    removed = _item_objects(args.remove_item_json, "--remove-item-json")
    if added is None or removed is None:
        return 2
    body: dict[str, Any] = {
        "name": args.name,
        "add_items": added,
        "add_links": args.link,
        "remove_items": removed,
        "remove_links": args.remove_link,
    }
    if args.include:
        body["include"] = args.include
    if args.mining is not None:
        body["mine_decisions"] = args.mining
    if args.read_again:
        body["read_again"] = args.read_again
    if getattr(args, "members_notified", False):
        body["members_notified"] = True
    check = _AppliedCheck(body)
    code = _call(
        args, "knowledge.source.update", body, show=check, refused=_update_refusal, whole=True
    )
    return check.exit_code(code)


def _update_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """A Slack update that names channels to add or read again without
    `--members-notified` is answered with the notice to post: it, and the command that
    confirms it, with the options the run was given. Any other refusal as it is."""
    if detail.get("reason") != "members_not_notified":
        return [line]
    flags = ["--name", args.name, *_item_flags(args), *_item_flags(args, "remove-")]
    for channel in args.read_again:
        flags += ["--read-again", channel]
    if args.mining is not None:
        flags.append("--mining" if args.mining else "--no-mining")
    notice = str(detail.get("notice") or "")
    return _notice_lines(notice, _TELL_MEMBERS, _again(args, "update", flags))


def _page_body(args: argparse.Namespace) -> dict[str, Any] | None:
    """A profile page's body, or None when `--after-json` is unreadable."""
    body: dict[str, Any] = {}
    if args.limit is not None:
        body["limit"] = args.limit
    if args.after_json is not None:
        after = _item_objects([args.after_json], "--after-json")
        if after is None:
            return None
        body["after"] = after[0]
    return body


def _cmd_worker_profiles(args: argparse.Namespace) -> int:
    body = _page_body(args)
    if body is None:
        return 2
    return _call(args, "knowledge.source.worker_profiles", body, has_status=True)


def _cmd_worker_accounts(args: argparse.Namespace) -> int:
    body = _page_body(args)
    if body is None:
        return 2
    return _call(args, "knowledge.source.worker_accounts", body, has_status=True)


def _cmd_worker_approve(args: argparse.Namespace) -> int:
    if args.revoke and args.team_access:
        # A revocation approves nothing, team access included.
        print("--team-access cannot go with --revoke", file=sys.stderr)
        return 2
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "modes": [] if args.revoke else args.mode,
        "team_access": args.team_access,
        "expected_generation": args.expected_generation,
    }
    return _call(args, "knowledge.source.worker_approve", body, has_status=True)


def _cmd_worker_enroll(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        "connection_generation": args.connection_generation,
    }
    return _call(args, "knowledge.source.worker_enroll", body, has_status=True)


def _one_line(text: str) -> str:
    """`text` with each control character and each Unicode line or paragraph separator a
    space, so it cannot break its line or move the cursor."""
    return "".join(
        " " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char for char in text
    )


def _show_resources(out: dict[str, Any]) -> None:
    """One page of an account's resources in words: on standard output a line a resource,
    its id, a tab and its title, each kept on its line (`_one_line`); then, on standard
    error, how to read on. `--json` prints an id exactly as sent."""
    if out.get("status") != "ok":
        return
    items = [item for item in out.get("items") or [] if isinstance(item, dict)]
    for item in items:
        print(f"{_one_line(str(item.get('id')))}\t{_one_line(str(item.get('title')))}")
    if not items:
        print("No resource matches.", file=sys.stderr)
    if out.get("next_cursor"):
        print(f"more: --cursor {shlex.quote(str(out['next_cursor']))}", file=sys.stderr)
    elif not out.get("complete"):
        print("This list may not be everything.", file=sys.stderr)


def _cmd_worker_resources(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        **({} if args.query is None else {"query": args.query}),
        **({} if args.cursor is None else {"cursor": args.cursor}),
    }
    show = None if args.json else _show_resources
    return _call(args, "knowledge.source.worker_resources", body, has_status=True, show=show)


# The keys of a capabilities answer, in the order the command prints them.
_CAPABILITY_KEYS = (
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
)


def _show_capabilities(out: dict[str, Any]) -> None:
    """What a server supports in words: on standard output a line a key, the key and its
    word, each kept on its line (`_one_line`). A status other than `ok` prints none."""
    if out.get("status") != "ok":
        return
    for key in _CAPABILITY_KEYS:
        print(f"{key}: {_one_line(str(out.get(key)))}")


def _cmd_worker_capabilities(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
    }
    show = None if args.json else _show_capabilities
    return _call(args, "knowledge.source.worker_capabilities", body, has_status=True, show=show)


def _cmd_worker_link(args: argparse.Namespace) -> int:
    body = {"name": args.name, "connection_id": args.connection_id}
    return _call(args, "knowledge.source.worker_link", body, has_status=True)


def _cmd_worker_unlink(args: argparse.Namespace) -> int:
    body = {"name": args.name, **({} if args.reader is None else {"reader": args.reader})}
    return _call(args, "knowledge.source.worker_unlink", body, has_status=True)


# What each `credential` word of a disconnect means for the person who asked.
_DISCONNECTED = {
    "none": "You have no account on this profile here; nothing changed.",
    "deleted": "Disconnected. The stored token was deleted.",
    "kept": "Disconnected. The credential stays with your operator: ask them to delete it.",
    "pending": (
        "Loom has stopped reading. The worker has not confirmed the deletion yet:"
        " run the command again."
    ),
}
_COPIES_KEPT = (
    "Sources that read through this account have stopped; their stored copies are kept,"
    " are not served, and are removed when the source is retired."
)


def _cmd_worker_disconnect(args: argparse.Namespace) -> int:
    body = {"worker_id": args.worker_id, "profile_digest": args.profile_digest}
    answered: dict[str, Any] = {}

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        # A status other than `ok` is printed by `_call`, as for the other worker commands.
        if out.get("status") != "ok":
            return
        print(_DISCONNECTED.get(str(out.get("credential")), json.dumps(out, sort_keys=True)))
        if out.get("copies") == "kept":
            print(_COPIES_KEPT)

    code = _call(args, "knowledge.source.worker_disconnect", body, has_status=True, show=show)
    # The worker's half is not done: a script must not read that as success.
    return 1 if code == 0 and answered.get("credential") == "pending" else code


def _show_connect(args: argparse.Namespace, out: dict[str, Any]) -> None:
    """One line on standard output for each profile of the page a person authorizes: the
    worker id, the profile digest, `connected` or `not connected`, and where to connect,
    a relative address joined to the server URL as a line shows it (`server_shown`), each
    kept on its line (`_one_line`); then, on standard error, how to read on. A server URL
    that cannot be shown leaves the relative address as answered."""
    if out.get("status") != "ok":
        return
    profiles = [
        profile
        for profile in out.get("profiles") or []
        if isinstance(profile, dict) and profile.get("authorization") == "person"
    ]
    for profile in profiles:
        fields = (
            profile.get("worker_id"),
            profile.get("profile_digest"),
            "connected" if profile.get("account_linked") is True else "not connected",
            urljoin(
                server_shown(args.server_url).rstrip("/") + "/",
                str(profile.get("connect_url") or ""),
            ),
        )
        print("\t".join(_one_line(str(field)) for field in fields))
    if not profiles:
        print("No profile on this page lets a person connect their own account.", file=sys.stderr)
    if out.get("next_page"):
        print(f"more: --after-json {shlex.quote(json.dumps(out['next_page']))}", file=sys.stderr)


def _cmd_worker_connect(args: argparse.Namespace) -> int:
    """Reads the accounts list and calls nothing else: a connection is started in the
    browser that will finish it, which holds the cookie the start sets."""
    body = _page_body(args)
    if body is None:
        return 2
    op = "knowledge.source.worker_accounts"
    return _call(args, op, body, has_status=True, show=lambda out: _show_connect(args, out))


def _worker_source_body(args: argparse.Namespace) -> dict[str, Any] | None:
    """The fields preview and register share, or None when the selection is unreadable."""
    if args.resource:
        selection = [{"type": "resource", "id": resource} for resource in args.resource]
    else:
        selection = _json_file(args.selection_file, "--selection-file", list, "not a JSON list")
    if selection is None:
        return None
    return {
        "name": args.name,
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        "mode": args.mode,
        "team_access": args.team_access,
        "selection": selection,
        **({} if args.interval_seconds is None else {"interval_seconds": args.interval_seconds}),
        **({} if args.replaces is None else {"replaces": args.replaces}),
    }


# What a refused replacement adds to its status line, by status.
_REPLACEMENT_REFUSED = {
    "denied": "Only the selection changes: the worker, profile, connection, mode, interval "
    "and team access must be the source's own.",
    # A server that does not know `replaces` checks the name as for a new source.
    "name_taken": "The server that answered does not replace selections yet. Try again.",
}


def _replacement_lines(out: dict[str, Any]) -> list[str]:
    """What a replacement's answer says beside its JSON: a preview's counts and whether
    the members link again, a registration's sentence for its `copies` word, or why a
    refused one was refused."""
    status = out.get("status")
    if status != "ok":
        return [line] if (line := _REPLACEMENT_REFUSED.get(str(status))) else []
    lines = []
    if out.get("adds") is not None:
        lines.append(
            f"Adds {out.get('adds')}, removes {out.get('removes')}, keeps {out.get('keeps')}; "
            f"{out.get('retiring')} stored copies will be removed."
        )
    if out.get("team_links_end"):
        lines.append("Members who linked this source must link it again.")
    if out.get("copies") == "retiring":
        # The word's own sentence speaks of every copy; a replacement removes some.
        lines.append(f"{out.get('retiring')} stored copies will be removed; the rest are kept.")
    elif out.get("copies"):
        lines.append(_copies_sentence(out))
    return lines


def _save_path(value: str) -> Path | None:
    """Where `--save` writes, or None with the reason printed: standard output, a path
    that exists or a directory that does not. A saved preview is never replaced: its
    evidence expires, and a newer file under the same name would hide which preview a
    registration used."""
    path = Path(value)
    if value == "-":
        why = "names a file, not standard output"
    elif path.exists() or path.is_symlink():
        why = f"{value} exists and is not replaced; name a new file"
    elif not path.parent.is_dir():
        why = f"the directory of {value} does not exist"
    else:
        return path
    print(f"--save: {why}", file=sys.stderr)
    return None


def _saved_summary(out: dict[str, Any], path: Path) -> list[str]:
    """A saved preview in words. The fingerprint and the evidence stay in the file."""
    expires = out.get("expires_at")
    if isinstance(expires, int):
        expires = datetime.fromtimestamp(expires, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stores = out.get("stores_copy")
    return [
        f"status: {out.get('status')}",
        f"selected: {out.get('selected')}",
        f"reader_policy: {out.get('reader_policy')}",
        f"stores_copy: {'yes' if stores is True else 'no' if stores is False else stores}",
        f"disclosure: {out.get('disclosure')}",
        f"expires_at: {expires}",
        f"saved: {path}",
    ]


def _call_worker_source(
    args: argparse.Namespace,
    op: str,
    body: dict[str, Any],
    timeout: float | None = None,
    save: Path | None = None,
) -> int:
    """Call a preview or a registration and print its answer as JSON on stdout. With
    `save`, an `ok` preview is written to that new file, which `worker-register
    --preview-file` reads, and stdout gets a summary; any other status is printed and
    nothing is written. A replacement's sentences go to stderr, after the status line of
    a refusal."""
    answered: dict[str, Any] = {}
    unsaved: list[str] = []

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        text = json.dumps(out, indent=2, sort_keys=True)
        if save is None:
            print(text)
        elif out.get("status") != "ok":
            print(f"status: {out.get('status')}")
        else:
            try:
                create_private(save, text + "\n")
            except OSError as e:
                # A file that appeared since the check is kept as it is; a write that
                # failed left none.
                unsaved.append(e.strerror or "not written")
                return
            print("\n".join(_saved_summary(out, save)))

    # Without `save` standard output is the answer itself.
    code = _call(args, op, body, timeout=timeout, has_status=True, show=show, whole=save is None)
    if unsaved:
        print(f"--save: {save} was not written ({unsaved[0]})", file=sys.stderr)
        code = 1
    if args.replaces is not None:
        for line in _replacement_lines(answered):
            print(line, file=sys.stderr)
    return code


def _cmd_worker_preview(args: argparse.Namespace) -> int:
    save = None
    if args.save is not None:
        save = _save_path(args.save)
        if save is None:
            return 2
    body = _worker_source_body(args)
    if body is None:
        return 2
    op = "knowledge.source.worker_preview"
    return _call_worker_source(args, op, body, timeout=PREVIEW_TIMEOUT_S, save=save)


def _cmd_worker_register(args: argparse.Namespace) -> int:
    if args.selection_file == "-" and args.preview_file == "-":
        print("--selection-file and --preview-file cannot both read stdin", file=sys.stderr)
        return 2
    body = _worker_source_body(args)
    if body is None:
        return 2
    wrong = "not an ok worker-preview answer"
    preview = _json_file(args.preview_file, "--preview-file", dict, wrong)
    if preview is None:
        return 2
    if preview.get("status") != "ok":
        print(f"--preview-file: {wrong}", file=sys.stderr)
        return 2
    body["fingerprint"] = preview.get("fingerprint")
    body["evidence"] = preview.get("evidence")
    return _call_worker_source(args, "knowledge.source.worker_register", body)


def _show_live(out: dict[str, Any]) -> None:
    """A live read in words: its status, and for a document its title, its link when
    the worker gave one, an empty line and the text."""
    print(f"status: {out.get('status')}")
    document = out.get("document")
    if out.get("status") != "ok" or not isinstance(document, dict):
        return
    print(f"title: {document.get('title', '')}")
    if document.get("source_link"):
        print(f"link: {document['source_link']}")
    print()
    print(document.get("text", ""))


def _cmd_live(args: argparse.Namespace) -> int:
    body = {"name": args.name, "resource_id": args.resource}
    show = None if args.json else _show_live
    return _call(args, "knowledge.source.live", body, has_status=True, show=show)


# not a setting: the most entries `live_sources` of `knowledge.search` takes.
_MAX_LIVE_SOURCES = 3
# An outcome's status and reason in words; a word not listed is printed as sent.
_LIVE_STATUS = {"cut_off": "cut off", "not_found": "not found"}
_LIVE_REASON = {
    ("skipped", "kind"): "not a connected source with its own search",
    ("skipped", "owner"): "another person's connected source",
    ("skipped", "inactive"): "not active",
    ("skipped", "limit"): "over the number of sources one search asks",
    ("cut_off", "hits"): "the hit budget was spent before it",
    ("cut_off", "time"): "the search ran out of time",
}
_NOT_SERVED = "This deployment or this token serves no live search."
_NO_LIVE_SECTION = "This server does not search live sources by name."


def _live_selection(args: argparse.Namespace) -> list[dict[str, str]] | None:
    """The sources `--source` names, in order, each `{namespace, name}`: a value is split
    at its last `/` and a bare name is a source of `--namespace`. None, with the reason
    printed, for more than three, an empty part or one source named twice."""
    if len(args.source) > _MAX_LIVE_SOURCES:
        print(f"--source: at most {_MAX_LIVE_SOURCES} sources", file=sys.stderr)
        return None
    chosen: list[dict[str, str]] = []
    for value in args.source:
        namespace, slash, name = value.rpartition("/")
        ref = {"namespace": namespace if slash else args.namespace, "name": name}
        if not ref["namespace"] or not name:
            print(f"--source: not [<namespace>/]<name>: {value[:80]}", file=sys.stderr)
            return None
        if ref in chosen:
            print(f"--source: {ref['namespace']}/{name} is named twice", file=sys.stderr)
            return None
        chosen.append(ref)
    return chosen


def _source_name(ref: Any) -> str:
    """`<namespace>/<name>` of a hit's source or an outcome, on one line."""
    named = ref if isinstance(ref, dict) else {}
    return sanitize_display_title(f"{named.get('namespace', '')}/{named.get('name', '')}")


def _outcome_line(outcome: dict[str, Any]) -> str:
    """One source's outcome: its status in words, the hits the server counted and its
    reason in words. `not_found` says nothing else."""
    status = str(outcome.get("status") or "")
    line = f"{_source_name(outcome)}: {_LIVE_STATUS.get(status, sanitize_display_title(status))}"
    if status == "not_found":
        return line
    hits = outcome.get("hits", 0)
    line = f"{line}, {hits} hit{'' if hits == 1 else 's'}"
    reason = str(outcome.get("reason") or "")
    why = _LIVE_REASON.get((status, reason), sanitize_display_title(reason))
    return f"{line} ({why})" if why else line


def _show_live_search(live: dict[str, Any]) -> None:
    """A `live` section in words: each hit on one line with its excerpt under it, one
    line per named source, and why no source was searched. Text a source sent is kept on
    its line with its control characters escaped."""
    for hit in live.get("results") or []:
        title = sanitize_display_title(str(hit.get("title") or "")) or "(no title)"
        url = sanitize_display_title(str(hit.get("url") or ""))
        print(f"{title} ({_source_name(hit.get('source'))}) {url}")
        if hit.get("content"):
            print(f"  {sanitize_display_title(str(hit['content']))}")
    for outcome in live.get("sources") or []:
        print(_outcome_line(outcome))
    reason = str(live.get("reason") or "")
    # `not_declared` is said by the command, with or without `--json`.
    if reason and reason != "not_declared":
        print(_NOT_SERVED if reason == "not_served" else sanitize_display_title(reason))


def _cmd_search(args: argparse.Namespace) -> int:
    selection = _live_selection(args)
    if selection is None:
        return 2
    body: dict[str, Any] = {
        "query": args.query,
        "top_k": args.top_k,
        "namespace_scope": "this",
        "live_sources": selection,
    }
    # Each selection's namespace is one the request reads.
    others = dict.fromkeys(r["namespace"] for r in selection if r["namespace"] != args.namespace)
    if others:
        body["namespaces"] = list(others)
    unanswered: list[bool] = []

    def show(out: dict[str, Any]) -> None:
        live = out.get("live")
        if not isinstance(live, dict):
            # The server ignored the selection: said, never shown as a search with no hit.
            unanswered.append(True)
            print(_NO_LIVE_SECTION, file=sys.stderr)
        elif args.json:
            print(json.dumps(live, indent=2, sort_keys=True))
        else:
            _show_live_search(live)
        if isinstance(live, dict) and live.get("reason") == "not_declared" and not declares():
            print(UNDECLARED_HINT, file=sys.stderr)

    code = _call(args, "knowledge.search", body, show=show)
    return 1 if unanswered else code


__all__ = ["register_knowledge_source_cli"]
