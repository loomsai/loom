"""`loom ingest-transcript` over the sessions on this machine, `--file x.jsonl`, and
`--undo`: mode and dry-run resolution, the per-session pipeline, the listing, the import
with its batch id and the extraction it queues, and the undo of a batch."""

from __future__ import annotations

import argparse
import hashlib
import math
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Final, Literal, TextIO

from server.cli._client import (
    SDK_SERVER_OPTIONS,
    agent_mode,
    connect,
    given_token_org,
    jwt_claims,
    loom_config,
    not_signed_in,
    option,
    printed_command,
    refused_for_agent,
    sdk_words,
    server_shown,
)
from server.cli._ingest_extract import Window, extracts, window_body, windows
from server.cli._ingest_http import (
    NamespacePolicy,
    OpReply,
    Readers,
    capabilities,
    check_op,
    checked_ops,
    ledger_reader,
    namespace_policy,
    post_op,
    post_turn,
    readers,
    thread_turns,
)
from server.cli._ingest_off_record import (
    LedgerRead,
    LedgerScope,
    OffView,
    kept_turns,
    ledger_scope,
    off_view,
)
from server.cli._transcript_exports import (
    ExportTurn,
    _parse_iso_ts,
    normalize_turn_timestamps,
    parse_date_bound,
    redact_secrets,
    sanitize_display_title,
)
from server.cli._transcripts import (
    CLIENT_IDS,
    checkout_root,
    client,
    parse_jsonl_file,
    scan_sessions,
    select_sessions,
    summarize,
)
from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    _try_parse_iso_ts,
    filter_by_retention,
    format_bytes,
    read_or_reason,
    session_sort_key,
    turn_msg_ids,
)
from server.cli.native_memory import checkout_remote
from server.code.domain.index.remote import reference_tag

BATCH_RE: Final = re.compile(r"^imp_[0-9a-f]{16}$")
# not a setting: a scan or check that ends sooner needs no status line
STATUS_AFTER_S: Final = 2.0
# not a setting: a scan finds thousands of files a second; the next draw shows the text
_REDRAW_S: Final = 0.1
# not a setting: a call waits on <=10 thread leases and one mutation; a rerun continues
UNDO_TIMEOUT_S: Final = 120.0
# not a setting: a busy thread lease answers 503 "retry"
UNDO_BUSY_RETRIES: Final = 3
# not a setting: millions of turns at up to 1,000 per call
_MAX_UNDO_CALLS: Final = 10_000
# not a setting: conversation.threads lists 30 days unless asked for more
_THREADS_WINDOW_DAYS: Final = 30
# not a setting: the import throttle: a pause after every 30 posts of a run
_THROTTLE_EVERY: Final = 30
# not a setting: a session whose file or last turn changed this recently may still be
# written by its tool
STILL_WRITTEN_FOR: Final = timedelta(minutes=5)
_UNDO_ALONE: Final = (
    "file",
    "project",
    "discover",
    "client",
    "thread_id",
    "since",
    "until",
    "newest",
    "list",
    "title",
    "select",
    "extract",
)
EXPORT_ONLY = "ERROR: --list, --title, --since, --until and --select require a .zip export."
_SETTING = "LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS"


@dataclass(frozen=True)
class Hold:
    """Why a run holds back the sessions it would extract: the server cannot store their
    memories `imported`, and a later run does not extract the turns it finds stored."""

    cause: str  # named on each session held back
    fix: str  # what makes a rerun extract them


# The phrases the hold lines share: the field a server may lack, a replica of an older
# build, what such a server does with the memories, and the operator's step.
_NO_FIELD = "does not take source_class on memory.set_from_messages"
_REPLICA = f"a server replica that {_NO_FIELD}"
_AS_EXTRACTED = "stored as extracted, not imported"
_STEP = (
    f"An operator turns on {_SETTING} once every replica and extraction worker runs a build "
    "that takes the field."
)
# The server refused the declared class: its build takes it, with the setting off.
OFF: Final = Hold("extraction is off on this server", _STEP)
# ops.capabilities lists no such field.
UNSUPPORTED: Final = Hold(
    f"this server {_NO_FIELD}", f"Their memories would be {_AS_EXTRACTED}. {_STEP}"
)
# A replica of an older build took a call and ignored the field.
IGNORED: Final = Hold(f"{_REPLICA} queued a call", UNSUPPORTED.fix)
HELD_BACK = "not imported"


def mixed_call_line(queue_id: str, session: str, batch: str) -> str:
    """The line that names a call a replica of an older build queued without the field,
    whose memories that replica stores `extracted`."""
    return (
        f"{_REPLICA} queued extraction call {queue_id} for {session}: its memories are "
        f"{_AS_EXTRACTED}, with the tag import-batch:{batch}"
    )


def held_line(hold: Hold, held: int) -> str:
    """The run's closing error once it held back `held` sessions to extract."""
    return (
        f"ERROR: {hold.cause}, so {held} session(s) to extract were not imported, or not in "
        f"full. {hold.fix} Then run it again, or run it now without --extract to import "
        "their turns only: a later run does not extract the turns it finds stored."
    )


def mixed_line(queue_ids: Sequence[str], batch: str) -> str:
    """The run's closing error once a replica that ignored the field queued a call."""
    return (
        f"ERROR: {_REPLICA} queued extraction call(s) {', '.join(queue_ids)}: their memories "
        f"are {_AS_EXTRACTED}, with the tag import-batch:{batch}. {_STEP}"
    )


CAPTURED = "already recorded in {namespace} by another agent, such as the coding-agent plugin"


def new_batch_id() -> str:
    return "imp_" + secrets.token_hex(8)


def queued_line(queued: int, batch: str) -> str:
    """The extraction calls a run queued, which the server runs whatever ends the run, and
    the tag their memories carry; "" for none."""
    if not queued:
        return ""
    return (
        f"queued {queued} extraction call(s): the server extracts memories from them in the "
        f"background, tagged import-batch:{batch}"
    )


# ---- the status line -------------------------------------------------------------------


def _isatty(stream: object) -> bool:
    try:
        return bool(stream.isatty())  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        return False


class StatusLine:
    """One stderr line rewritten in place while a scan or a ledger check runs, only on a
    terminal and only from STATUS_AFTER_S on; cleared before any other line is printed,
    so a pipe, a file or a hook reads exactly what it would without it."""

    def __init__(
        self, stream: TextIO | None = None, *, clock: Callable[[], float] | None = None
    ) -> None:
        self._stream = stream if stream is not None else sys.stderr
        self._clock = clock or time.monotonic
        self._quiet_until = self._clock() + STATUS_AFTER_S
        self._tty = _isatty(self._stream)
        self._text = ""
        self._drawn = 0  # the longest text drawn since the last clear
        self._up = False
        self._last_draw = -math.inf
        self._lock = threading.Lock()

    def _draw(self, now: float) -> None:
        width = max(1, shutil.get_terminal_size().columns - 1)
        text = self._text[:width]
        self._drawn = max(self._drawn, len(text))
        self._stream.write("\r" + text.ljust(self._drawn))
        self._stream.flush()
        self._up = True
        self._last_draw = now

    def _blank(self) -> None:
        if self._up:
            self._stream.write("\r" + " " * self._drawn + "\r")
            self._stream.flush()
        self._up = False
        self._drawn = 0

    def show(self, text: str) -> None:
        with self._lock:
            self._text = text
            now = self._clock()
            if not self._tty or now < self._quiet_until:
                return
            if self._up and now - self._last_draw < _REDRAW_S:
                return
            self._draw(now)

    def show_now(self, text: str) -> None:
        """Draw at once and end the quiet period: a 429 wait is itself the delay."""
        with self._lock:
            self._text = text
            self._quiet_until = -math.inf
            if self._tty:
                self._draw(self._clock())

    def clear(self) -> None:
        with self._lock:
            self._text = ""
            self._blank()

    def _print(self, text: str, out: TextIO) -> None:
        with self._lock:
            was_up = self._up
            self._blank()
            print(text, file=out, flush=True)
            if was_up and self._text:
                self._draw(self._clock())

    def emit(self, text: str) -> None:
        """Print `text` on stdout below no status, and redraw the status after it."""
        self._print(text, sys.stdout)

    def say(self, text: str) -> None:
        """Print `text` on stderr (terminal or not) below no status, and redraw it."""
        self._print(text, self._stream if self._tty else sys.stderr)


# ---- arguments ---------------------------------------------------------------------------


def _arg(args: argparse.Namespace, name: str, default: object = None) -> object:
    return getattr(args, name, default)


def _strs(args: argparse.Namespace, name: str) -> list[str]:
    """A repeatable flag's values; [] when it is unset."""
    value = getattr(args, name, None)
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else []


def ingest_mode(args: argparse.Namespace) -> str:
    """`undo`, `file` or `sessions`."""
    if _arg(args, "undo"):
        return "undo"
    return "file" if _arg(args, "file") else "sessions"


def _usage(text: str, rc: int = 2) -> int:
    print(f"ERROR: {text}", file=sys.stderr)
    return rc


def prepare_args(args: argparse.Namespace) -> int | None:
    """Refuse a flag that does not fit the mode (exit 2, or 4 for an export-only flag),
    then resolve the dry run: --file writes unless --dry-run; every other mode is a dry
    run unless --apply. None to go on."""
    file = str(_arg(args, "file") or "")
    zip_file = file.lower().endswith(".zip")
    if str(_arg(args, "agent") or "").strip() in ("*", "-"):
        return _usage("--agent names the one agent the import writes as, not '*' or '-'")
    if _arg(args, "undo"):
        if any(_arg(args, n) for n in _UNDO_ALONE) or _arg(args, "retention_days") is not None:
            return _usage("--undo takes only --namespace and --apply")
        if not BATCH_RE.match(str(_arg(args, "undo"))):
            return _usage("--undo needs an imp_… batch id")
    if file and (_arg(args, "project") or _arg(args, "discover") or _arg(args, "client")):
        return _usage("--file names one file; --project, --client and --discover find sessions")
    if _arg(args, "thread_id") and not file:
        return _usage("--thread-id names the thread of one --file")
    if file and _arg(args, "retention_days") is not None:
        return _usage("--retention-days applies to session imports, not to --file")
    if file and _arg(args, "extract"):
        return _usage("--extract applies to session imports, not to --file")
    export_only = _arg(args, "list") or any(str(_arg(args, n) or "") for n in ("title", "select"))
    dated = any(str(_arg(args, n) or "").strip() for n in ("since", "until"))
    if (export_only and not zip_file) or (dated and file and not zip_file):
        print(EXPORT_ONLY, file=sys.stderr)
        return 4
    if ingest_mode(args) == "file":
        args.dry_run, args.apply_gated = bool(_arg(args, "dry_run")), False
    else:
        args.dry_run, args.apply_gated = _arg(args, "dry_run") is not False, True
    return None


def _nothing_to_apply(args: argparse.Namespace) -> None:
    """--apply would write nothing either: no `re-run with --apply` hint after the run."""
    args.apply_gated = False


# ---- one import -------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportTarget:
    base: str
    headers: dict[str, str] = field(repr=False)
    org: str
    namespace: str
    agent: str
    batch: str
    token: str = field(default="", repr=False)
    profile: str = ""  # the `--profile` the run was given
    # The org the `--token` the run was given signs for; '' for a run given none.
    token_flag_org: str = ""
    # The `--server` and `--profile` a printed `loom call` carries (`sdk_words`).
    session: tuple[str, ...] = ()


def no_token(args: argparse.Namespace) -> str:
    """What a command that needs a token says when it found none."""
    return f"ERROR: {not_signed_in(args)}, or pass --token or set LOOM_API_KEY."


def _token_org(token: str) -> str:
    """The org a call signed by `token` names when no `--org` is given."""
    return str(jwt_claims(token).get("org") or "") or "dev"


def import_target(args: argparse.Namespace, token: str, batch: str) -> ImportTarget:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return ImportTarget(
        base=str(args.server_url).rstrip("/"),
        headers=headers,
        # The token's org: authz checks the body's org against it.
        org=str(_arg(args, "org") or "") or _token_org(token),
        namespace=str(_arg(args, "namespace") or ""),
        agent=str(_arg(args, "agent") or "ingest-cli"),
        batch=batch,
        token=token,
        profile=str(_arg(args, "profile") or ""),
        token_flag_org=given_token_org(args),
        session=tuple(sdk_words(args, SDK_SERVER_OPTIONS)),
    )


def undo_line(target: ImportTarget) -> str:
    """The `undo:` line of a run: the `--undo` of its batch as any shell runs it. The
    server is always named, since a shell given none resolves its own, from its
    `LOOM_BASE_URL`, its `loom login` session or its config file. The `--profile` is
    named when the import was given one, so the undo signs with that session on its
    server, and the org when it is not the token's, or when the import was given
    `--token`, which the shell of the undo need not resolve, and that token names an org.
    The line holds no token, no `user:password@` of the server's address, and no
    `--apply`: as printed it counts the batch's turns."""
    argv = ["loom", "ingest-transcript", "--undo", target.batch]
    argv += option("--namespace", target.namespace)
    argv += option("--server-url", server_shown(target.base))
    if target.profile:
        argv += option("--profile", target.profile)
    if target.org != _token_org(target.token) or target.token_flag_org:
        argv += option("--org", target.org)
    return "undo: " + printed_command(argv)


@dataclass
class Tally:
    """One run's posts, shared by every thread it writes, so the throttle spans threads."""

    sent: int = 0  # posts sent, answered or not
    written: int = 0
    duplicate: int = 0
    deleted: int = 0
    queued: int = 0  # extraction calls queued
    # Stored turns, new or duplicate, with no search vector because their embed failed.
    # Not counted: a system, tool or high-sensitivity turn, which is never embedded.
    unembedded: int = 0
    logging_off: bool = False
    rc: int = 0
    # The post the run stopped on may have stored its turn uncounted: it got no answer or
    # an error (a proxy's 504 can follow the store), or one that ignored ts/source_class.
    # Not a post no request was built for, which the server never saw.
    maybe_stored: bool = False


def unembedded_line(tally: Tally, *, use_import: bool) -> str:
    """The line naming the stored turns whose embed failed, "" for none: found by words,
    not by meaning. A re-sent conversation.import embeds such a turn while the
    namespace's retention keeps it; a re-sent conversation.append never does."""
    if not tally.unembedded:
        return ""
    rerun = (
        "run the same command again, within the namespace's retention, to embed them"
        if use_import
        else "a re-run does not embed them"
    )
    n = tally.unembedded
    return f"{n} turn(s) not searchable by meaning (embed failed), only by words: {rerun}"


def import_turns(
    target: ImportTarget,
    *,
    thread_id: str,
    turns: Sequence[ExportTurn],
    source: str,
    use_import: bool,
    tally: Tally,
    start: int = 0,
) -> None:
    """Post the turns in order, each carrying the run's batch id, counting into `tally`
    as each answer arrives; stop at the first error, at an ignored `ts`/`source_class`
    (exit 4) or when recording is off. `start` is the first turn's index in its thread's
    turns, which an error names."""
    meta: dict[str, str] = {"import_batch": target.batch} | ({"source": source} if source else {})
    for i, t in enumerate(turns, start):
        body: dict[str, object] = {
            "org": target.org,
            "namespace": target.namespace,
            "agent": target.agent,
            "thread_id": thread_id,
            "msg_id": t.msg_id,
            "role": t.role,
            "content": t.content,
            "metadata": meta,
        }
        if use_import:
            body["source_class"] = "imported"
            if t.ts is not None:
                body["ts"] = t.ts.isoformat()
        tally.sent += 1
        rc, resp, built = post_turn(
            target.base,
            target.headers,
            body,
            use_import=use_import,
            thread_id=thread_id,
            index=i,
            written=tally.written,
        )
        if rc:
            tally.rc, tally.maybe_stored = rc, built
            break
        if use_import and {"ts", "source_class"} & {str(x) for x in resp.get("ignored_args") or []}:
            print(
                "ERROR: server ignored ts/source_class on conversation.import; aborting import",
                file=sys.stderr,
            )
            tally.rc, tally.maybe_stored = 4, True
            break
        reason = str(resp.get("reason") or "")
        if resp.get("stored") is False and reason == "logging_disabled":
            tally.logging_off = True
            break
        if resp.get("stored") is False:
            tally.deleted += 1
        elif reason == "duplicate":
            tally.duplicate += 1
        else:
            tally.written += 1
        if resp.get("stored") is not False and resp.get("not_indexed") == "embed_failed":
            tally.unembedded += 1
        if tally.sent % _THROTTLE_EVERY == 0:
            time.sleep(0.5)


def _native_msg_id(client_id: str, turn: SessionTurn) -> str:
    """Stable while the source edits a message in place: its own id, not its text."""
    if not turn.native_id:
        return ""
    key = f"{client_id}\n{turn.native_id}\n{turn.role}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def session_export_turns(
    info: SessionInfo, turns: list[SessionTurn], *, token: str, view: OffView
) -> tuple[list[ExportTurn], int]:
    """The turns to send, redacted, with their msg ids and source times, and how many
    were kept off the record. Ids are taken before anything is left out, so they match
    earlier imports; the off filter reads source times, before normalisation moves any."""
    contents = [redact_secrets(t.content, token) for t in turns]
    hashed = turn_msg_ids([(t.role, body) for t, body in zip(turns, contents, strict=True)])
    c = client(info.client)
    # The plugin clients keep the content-derived ids their earlier imports used.
    ids = (
        hashed
        if c.plugin
        else [_native_msg_id(c.id, t) or h for t, h in zip(turns, hashed, strict=True)]
    )
    export = [
        ExportTurn(t.role, body, mid, _parse_iso_ts(t.timestamp))
        for t, body, mid in zip(turns, contents, ids, strict=True)
    ]
    off = 0
    if c.plugin:
        switch_texts = [
            body if t.switch_text is None else redact_secrets(t.switch_text, token)
            for t, body in zip(turns, contents, strict=True)
        ]
        export, off = kept_turns(export, view, switch_texts)
    export = normalize_turn_timestamps(export, conv_ts=_parse_iso_ts(info.first_ts))
    return [t for t in export if t.content.strip()], off


def recording_off_line(
    org: str,
    namespace: str,
    policy: NamespacePolicy | None,
    who: Readers | None,
    session: Sequence[str] = (),
) -> str:
    """Recording is off: who turns it on, and how. The call names its org in a field, so
    `session` is the `--server` and `--profile` of `sdk_words`."""
    head = f"Record conversations is off for {namespace}, so nothing is stored."
    fields = [f"org={org}", f"namespace={namespace}", "enabled=true"]
    call = printed_command(["loom", "call", "conversation.set_logging", *fields], session)
    if policy is not None and policy.own:
        return f"{head} Turn it on: {call}"
    known = (policy.owner_email if policy else "", *(who.admins if who else ()))
    names = list(dict.fromkeys(n for n in known if n))[:3]
    named = f" ({', '.join(names)})" if names else ""
    return (
        f"{head} A namespace admin{named} turns it on on the dashboard's Conversations page, "
        f"or with {call} and an admin token."
    )


def interrupted(target: ImportTarget, tally: Tally) -> int:
    """Ctrl-C: the turns written, the extraction calls queued, and, once a post was
    sent, the undo line, since the post in flight may have been stored (exit 130)."""
    print(f"interrupted after {tally.written} new turn(s)")
    if queued := queued_line(tally.queued, target.batch):
        print(queued)
    if tally.sent:
        print(undo_line(target))
    return 130


def finish_import(target: ImportTarget, tally: Tally, done: str, *, use_import: bool) -> int:
    """The end of a file or export import: its error, the recording-off stop, or `done`,
    then the turns whose embed failed (`unembedded_line`, `use_import` saying the turns
    went through conversation.import) and the undo line when a turn was written, or may
    have been by the post an error stopped on. A run that stopped because no request
    could be built from the server's address prints no undo line."""
    if tally.logging_off:
        print(recording_off_line(target.org, target.namespace, None, None, target.session))
        print(f"stopped after {tally.written} turn(s)")
    elif not tally.rc:
        print(done)
    if unembedded := unembedded_line(tally, use_import=use_import):
        print(unembedded)
    if tally.written or tally.maybe_stored:
        print(undo_line(target))
    return tally.rc


def ingest_jsonl_file(
    args: argparse.Namespace,
    src: Path,
    token: str,
    *,
    thread_id: str,
    home: Path,
    env: Mapping[str, str],
) -> int:
    """`--file x.jsonl`: a Claude Code or Codex transcript, imported like a session of
    this machine (source times, off-the-record turns left out); writes unless --dry-run."""
    parsed = parse_jsonl_file(src)
    if parsed is None or not parsed[1]:
        print(
            f"ERROR: no valid turns parsed from {src}. "
            "Expected a Claude Code or Codex JSONL session file.",
            file=sys.stderr,
        )
        return 5
    info, raw = parsed
    target = import_target(args, token, new_batch_id())
    status = StatusLine()
    try:
        ledger = None
        if token:
            scope = ledger_scope(target.namespace, home=home, env=env, claims=jwt_claims(token))
            ledger = ledger_reader(
                target.base,
                target.org,
                scope.namespaces(info.project),
                target.headers,
                on_wait=status.show_now,
            )
        view = off_view(info.session_id, home=home, tmp=Path(tempfile.gettempdir()), ledger=ledger)
    finally:
        status.clear()
    if view.skip_reason:
        print(f"skipped {src}: {view.skip_reason}")
        return 0
    turns, off = session_export_turns(info, raw, token=token, view=view)
    kept_note = f" ({off} kept off the record)" if off else ""
    if args.dry_run:
        unchecked = "" if view.ledger_checked else "; run ledger not checked without a token"
        print(f"would ingest {len(turns)} turns into thread {thread_id}{kept_note}{unchecked}")
        for i, t in enumerate(turns):
            print(f"  [{i}] {len(t.content.encode('utf-8'))} bytes")
        return 0
    rc = check_op(target.base, target.headers, "conversation.import", "importing sessions")
    if rc:
        return rc
    tally = Tally()
    try:
        import_turns(
            target,
            thread_id=thread_id,
            turns=turns,
            source=info.client,
            use_import=True,
            tally=tally,
        )
    except KeyboardInterrupt:
        return interrupted(target, tally)
    done = f"✓ ingested {tally.written} turns into thread {thread_id} on {target.namespace}"
    return finish_import(target, tally, done + kept_note, use_import=True)


# ---- the sessions on this machine -----------------------------------------------------


@dataclass
class _Run:
    """One session-mode run: what every step reads."""

    args: argparse.Namespace
    home: Path
    env: Mapping[str, str]
    status: StatusLine
    ctx: ScanContext
    target: ImportTarget
    policy: NamespacePolicy | None = None
    who: Readers | None = None
    plugin_sessions: int = 0
    checked: int = 0
    extract: bool = False  # queue memory extraction: on with --extract
    # Set once the run finds the server cannot store the memories `imported`: from then on
    # the sessions with a window to extract are held back (`held` counts them), and the
    # run exits 4.
    hold: Hold | None = None
    held: int = 0
    # The queue ids of the calls a replica that ignored the field queued: their memories
    # are stored `extracted`, and the run names them however it ends (`_with_ignored`).
    ignored: list[str] = field(default_factory=list)
    scopes: dict[str, list[str]] = field(default_factory=dict)  # project -> its scope tags
    # The checkout the run started in; None outside one.
    here: Path | None = None

    @property
    def reads_target(self) -> bool:
        """Whether the target namespace is read (its run ledger, and each session's thread
        for the turns it holds and who recorded them): with a token and --namespace."""
        return bool(self.target.token and self.target.namespace)

    @property
    def cutoff(self) -> datetime | None:
        """The oldest turn time the namespace's conversation retention keeps; None: all."""
        days = self.policy.retention_days if self.policy else 0
        return datetime.now(UTC) - timedelta(days=days) if days > 0 else None

    @property
    def held_back(self) -> str:
        """Why a session to extract is held back; "" while the run extracts."""
        return f"{HELD_BACK}: {self.hold.cause}" if self.hold else ""

    @cached_property
    def ledgers(self) -> LedgerScope:
        """Resolved once: the token's claims and the plugin's config file are read here."""
        return ledger_scope(
            self.target.namespace,
            home=self.home,
            env=self.env,
            claims=jwt_claims(self.target.token),
        )

    def scope_tags(self, info: SessionInfo) -> list[str]:
        """The tags the plugins' default (`tag`) project scope stamps on a capture from
        the session's folder: `project:<name>`, the name of its checkout (or of the folder
        outside one), and `repo:<id>` from the checkout's remote as it is now. The id is
        the one the plugins stamp from the same remote: both reduce it by one rule
        (`reference_tag`, the plugins' `identityParts`), by which a remote with no
        identity gives no `repo:` tag, and `checkout_remote` names the one bound the
        plugins add. None for a folder that is gone, and no `repo:` tag
        without a remote. This shell's LOOM_PROJECT_NAME and LOOM_REPO_REMOTE name the
        checkout the run started in alone, not a repository nested in it, as the plugin
        applies them inside the session it runs in."""
        if info.project not in self.scopes:
            folder = Path(info.project)
            tags: list[str] = []
            if info.project and folder.is_dir():
                root, here = checkout_root(folder), self.here
                # A relative folder is no place on this machine, as for `select_sessions`.
                ours = (
                    here is not None and folder.is_absolute() and root.resolve() == here.resolve()
                )
                env = self.env if ours else {}
                name = env.get("LOOM_PROJECT_NAME", "").strip() or root.name
                tags.append(f"project:{name or 'default'}")
                if repo := reference_tag(checkout_remote(folder, env)):
                    tags.append(repo)
            self.scopes[info.project] = tags
        return self.scopes[info.project]

    def ledger_for(self, info: SessionInfo) -> LedgerRead | None:
        if not self.reads_target:
            return None
        return ledger_reader(
            self.target.base,
            self.target.org,
            self.ledgers.namespaces(info.project),
            self.target.headers,
            on_wait=self.status.show_now,
        )


@dataclass(frozen=True)
class _Prepared:
    turns: list[ExportTurn]
    off: int = 0
    skip: str = ""
    held: bool = False  # skipped as a session to extract the run holds back
    windows: list[Window] = field(default_factory=list)  # the extraction calls to queue


class _ThreadUnread(Exception):
    """A read of the target's thread failed: the run stops with its exit code."""

    def __init__(self, thread_id: str, r: OpReply) -> None:
        super().__init__(f"ERROR: could not read thread {thread_id}: {r.error}")
        self.rc = r.rc


def _prepare(run: _Run, info: SessionInfo) -> _Prepared:
    """One session's turns to send, or why it is skipped whole: held back when it has a
    window to extract and the run holds those back (`run.hold`). A session with none,
    such as one whose turns the thread holds, imports as it would with the hold off."""
    c = client(info.client)
    view = OffView()
    if c.plugin:
        run.checked += 1
        check = f"checking off-the-record marks: {run.checked}/{run.plugin_sessions} sessions"
        if run.reads_target:
            run.status.show(check)
        view = off_view(
            info.session_id,
            home=run.home,
            tmp=Path(tempfile.gettempdir()),
            ledger=run.ledger_for(info),
        )
        if run.reads_target:
            run.status.show(check)  # a 429 wait drew its own text
        if view.skip_reason:
            return _Prepared([], skip=view.skip_reason)
    raw, reason = read_or_reason(info.path, c.label, lambda: c.turns(info, run.ctx))
    if reason:
        return _Prepared([], skip=reason)
    turns, off = session_export_turns(info, raw or [], token=run.target.token, view=view)
    p = _against_thread(run, info, _Prepared(turns, off))
    if run.held_back and p.windows:
        return _Prepared([], skip=run.held_back, held=True)
    return p


def _against_thread(run: _Run, info: SessionInfo, p: _Prepared) -> _Prepared:
    """`p` with its extraction windows over the turns the target's thread does not hold,
    or skipped whole when another agent, the coding-agent plugin, recorded the session
    there: every agent's turns of the thread outnumber the import's own. Raises
    `_ThreadUnread` when a read fails."""
    extract = run.extract and extracts(info.client)
    plugin = client(info.client).plugin
    if not run.reads_target or not (extract or plugin):
        return replace(p, windows=windows(p.turns, (), run.cutoff) if extract else [])
    t = run.target
    where = {"org": t.org, "namespace": t.namespace, "agent": t.agent}
    own, r = thread_turns(t.base, t.headers, where, info.session_id, ids=extract)
    if not r.rc and plugin:
        every, r = thread_turns(
            t.base, t.headers, {**where, "agent": "*"}, info.session_id, ids=False
        )
        if not r.rc and every.count > own.count:
            return _Prepared([], skip=CAPTURED.format(namespace=t.namespace))
    if r.rc:
        raise _ThreadUnread(info.session_id, r)
    return replace(p, windows=windows(p.turns, own.ids, run.cutoff) if extract else [])


def _find(run: _Run, cwd: Path) -> list[SessionInfo] | int:
    """The sessions the mode names, or the exit code when none matched."""
    args = run.args
    clients = _strs(args, "client") or list(CLIENT_IDS)
    sessions = scan_sessions(run.ctx, clients)
    run.status.clear()
    projects = _strs(args, "project")
    if _arg(args, "discover"):
        found, scope = sessions, "any project"
    elif projects:
        found, scope = select_sessions(sessions, projects=projects), ", ".join(projects)
    else:
        root = checkout_root(cwd)
        print(
            f"importing sessions of {root} (--project chooses another, --discover lists every "
            "project)"
        )
        found, scope = select_sessions(sessions, under=root), str(root)
    if found:
        return found
    ids = ", ".join(clients)
    if _arg(args, "discover"):
        print(f"No sessions found (clients: {ids}).")
        _nothing_to_apply(args)
        return 0
    print(
        f"ERROR: no sessions matched {scope} (clients: {ids}); --discover lists every project",
        file=sys.stderr,
    )
    return 3


def still_written(info: SessionInfo, now: datetime) -> bool:
    """Whether the session's tool may still be writing it: its last turn, or the last
    change of its file when the file holds no other session, is within
    STILL_WRITTEN_FOR. A store of many sessions changes whenever its tool writes any of
    them, so only the turn counts there. A SQLite file in WAL mode takes its writes in
    `<file>-wal` first, so that file's change counts too."""
    changed = [session_sort_key(info)]
    if not info.shared_store:
        for path in (info.path, info.path.with_name(info.path.name + "-wal")):
            try:
                changed.append(datetime.fromtimestamp(path.stat().st_mtime, UTC))
            except OSError:
                pass
    return max(changed) > now - STILL_WRITTEN_FOR


def _narrow(
    run: _Run, sessions: list[SessionInfo]
) -> tuple[list[SessionInfo], int, list[SessionInfo]] | int:
    """The sessions within retention (the tighter of the flag and the namespace's),
    `--since` and `--until`, not still being written, and `--newest`; how many retention
    dropped, and the sessions the dates kept that are left out as still being written."""
    args = run.args
    cli = max(0, int(_arg(args, "retention_days") or 0))  # type: ignore[call-overload]
    ns = run.policy.retention_days if run.policy else 0
    within, past = filter_by_retention(sessions, min(cli, ns) if cli and ns else cli or ns)
    try:
        since_raw = str(_arg(args, "since") or "").strip()
        until_raw = str(_arg(args, "until") or "").strip()
        since = parse_date_bound(since_raw) if since_raw else None
        until = parse_date_bound(until_raw, end_of_day=True) if until_raw else None
    except ValueError as e:
        return _usage(str(e), 4)
    if since is not None:
        within = [s for s in within if session_sort_key(s) >= since]
    if until is not None:
        within = [
            s for s in within if (_try_parse_iso_ts(s.first_ts) or session_sort_key(s)) <= until
        ]
    now = datetime.now(UTC)
    kept: list[SessionInfo] = []
    active: list[SessionInfo] = []
    for s in within:
        (active if still_written(s, now) else kept).append(s)
    newest = int(_arg(args, "newest") or 0)  # type: ignore[call-overload]
    return (kept[:newest] if newest > 0 else kept), past, active


def _active_line(active: Sequence[SessionInfo]) -> str:
    named = ", ".join(f"{s.client} {sanitize_display_title(s.session_id)}" for s in active)
    minutes = int(STILL_WRITTEN_FOR.total_seconds() // 60)
    return (
        f"left out {len(active)} session(s) still being written (changed in the last "
        f"{minutes} minutes): {named}"
    )


def _who(run: _Run) -> str:
    ns, token = run.target.namespace, run.target.token
    if not token:
        return f"who reads {ns} is not checked without a token"
    if run.policy is not None and run.policy.own:
        return "your own namespace: only you read these sessions"
    if run.policy is None or run.who is None:
        return f"who reads {ns} could not be read"
    count = "500 or more" if run.who.truncated else str(run.who.count)
    return f"{count} people and agents with access read every imported session"


def _ledger_line(run: _Run) -> str:
    ns, plugin = run.target.namespace, run.ledgers.plugin
    if not plugin:
        return f"off-the-record marks: run ledgers of {ns} and of each session's project namespace"
    if plugin == ns:
        return f"off-the-record marks: run ledger of {ns}"
    return (
        f"off-the-record marks: run ledgers of {ns} and {plugin} "
        "(where the coding-agent plugin records)"
    )


def _read_target(run: _Run) -> int | None:
    """The target's policy and readers, the target line and, when recording is off, the
    line that says who turns it on (exit 0). None to go on."""
    t = run.target
    if t.token and t.namespace:
        run.policy = namespace_policy(t.base, t.org, t.namespace, t.headers)
        if run.policy is None and not run.args.dry_run:
            print(
                f"ERROR: could not verify recording/retention policy for namespace "
                f"{t.namespace}; aborting import",
                file=sys.stderr,
            )
            return 1
        if run.policy is not None and not run.policy.own:
            run.who = readers(t.base, t.org, t.namespace, t.headers)
    if not t.namespace:
        print("target: none (--namespace chooses one)")
        return None
    print(f"target: namespace {t.namespace}: {_who(run)}")
    if run.policy is not None and not run.policy.recording:
        print(recording_off_line(t.org, t.namespace, run.policy, run.who, t.session))
        _nothing_to_apply(run.args)
        return 0
    return None


def _session_line(info: SessionInfo, p: _Prepared) -> str:
    day = session_sort_key(info).date().isoformat()
    line = (
        f"  {info.client}  {sanitize_display_title(info.session_id)}  {day}  "
        f"{len(p.turns)} turns  {format_bytes(info.size_bytes)}"
    )
    if p.off:
        line += f"  ({p.off} kept off the record)"
    if p.skip:
        line += f"  (skipped: {sanitize_display_title(p.skip)})"  # can name the store's path
    return line


def _old_sessions_hint(sessions: Sequence[SessionInfo]) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=_THREADS_WINDOW_DAYS)
    old = sum(1 for s in sessions if session_sort_key(s) < cutoff)
    if old:
        print(
            f"{old} session(s) ended more than {_THREADS_WINDOW_DAYS} days ago: "
            "conversation.threads lists them only with a wider window_days (up to 365); "
            "conversation.search and conversation.get find them."
        )


def _extraction_line(
    run: _Run, calls: int, sessions: int, listed: Sequence[SessionInfo], held: int
) -> str:
    """What --apply would queue for extraction, which calls the server's model; "" when
    the run does not extract and no listed session's client could."""
    if not run.extract:
        able = [s for s in listed if extracts(s.client)]
        if not able:
            return ""
        clients = ", ".join(sorted({s.client for s in able}))
        return (
            "would queue no extraction: --extract has the server extract memories from the "
            f"{len(able)} {clients} session(s) (memory.set_from_messages, which calls the "
            "server's model); a later run does not extract the turns this one stores"
        )
    if run.hold is not None:
        return (
            f"would queue no extraction: {run.hold.cause}, so --apply --extract holds back "
            f"{held} session(s) to extract; --apply without --extract imports their turns only"
        )
    # The setting is read by no call a dry run makes: --apply holds back at its refusal.
    assumes = f"; the count assumes the server has {_SETTING} on" if calls else ""
    line = (
        f"would queue {calls} extraction call(s) for {sessions} session(s) "
        f"(memory.set_from_messages, which calls the server's model{assumes})"
    )
    if turns_only := sorted({s.client for s in listed if not extracts(s.client)}):
        line += f"; {', '.join(turns_only)} sessions import their turns only"
    if not run.reads_target:
        line += "; turns already stored not checked without a token and --namespace"
    return line


def _takes_declared_class(run: _Run, fields: Mapping[str, set[str]]) -> None:
    """Hold back the sessions to extract when `fields`, the request fields
    ops.capabilities lists, show the server does not take memory.set_from_messages'
    `source_class`: it would store their memories `extracted`."""
    if run.extract and "source_class" not in fields.get("memory.set_from_messages", set()):
        run.hold = UNSUPPORTED


def _list_sessions(run: _Run, sessions: list[SessionInfo], past: int) -> int:
    """The dry run: each project's sessions with what an import would send. With a token
    and --namespace it reads ops.capabilities, as --apply does, so it names the sessions
    --apply would hold back on a server without the field."""
    if run.extract and run.reads_target:
        fields, r = capabilities(run.target.base, run.target.headers)
        if not r.rc:
            _takes_declared_class(run, fields)
    total_turns = total_off = skipped = held = calls = extracted = 0
    listed: list[SessionInfo] = []
    try:
        for block in summarize(sessions):
            name = sanitize_display_title(block.project) if block.project else "(project unknown)"
            run.status.emit(f"{name}  ({len(block.sessions)} sessions)")
            for info in block.sessions:
                p = _prepare(run, info)
                run.status.emit(_session_line(info, p))
                if p.skip:
                    skipped += 1
                    held += p.held
                    continue
                listed.append(info)
                total_turns += len(p.turns)
                total_off += p.off
                calls += len(p.windows)
                extracted += bool(p.windows)
    except _ThreadUnread as e:
        run.status.clear()
        print(e, file=sys.stderr)
        return e.rc
    run.status.clear()
    into = f" into {run.target.namespace}" if run.target.namespace else ""
    unchecked = ""
    if run.plugin_sessions and not run.target.token:
        unchecked = "; run ledger not checked without a token"
    elif run.plugin_sessions and not run.target.namespace:
        unchecked = "; run ledger not checked without --namespace"
    print(
        f"would import {len(listed)} session(s) ({total_turns} turns; {total_off} kept off the "
        f"record; {skipped} skipped; {past} past retention){into}{unchecked}"
    )
    if extraction := _extraction_line(run, calls, extracted, listed, held):
        print(extraction)
    _old_sessions_hint(listed)
    if not total_turns:
        _nothing_to_apply(run.args)
    return 0


# How queueing one window's extraction ended: `ignored` is queued by a replica that does
# not take the declared class, which stores its memories `extracted`.
_Queued = Literal["queued", "ignored", "refused", "stopped"]
# How one session's import ended: `held` leaves the rest of its turns to a later run.
_Imported = Literal["imported", "held", "stopped"]


def _queue(run: _Run, info: SessionInfo, p: _Prepared, window: Window, tally: Tally) -> _Queued:
    """Queue one window's extraction, counting a queued call into `tally`: `refused` when
    the server refuses the declared class (its setting off), `ignored` when the replica
    that took the call ignored it (named on its line), and `stopped` when the run stops
    before the window's turns: the namespace does not record conversations
    (`tally.logging_off`), or any other failure (its exit code in `tally.rc`)."""
    t = run.target
    body = window_body(
        {"org": t.org, "namespace": t.namespace, "agent": t.agent},
        session_id=info.session_id,
        turns=p.turns,
        window=window,
        tags=[f"source:{info.client}", *run.scope_tags(info), f"import-batch:{t.batch}"],
        cutoff=run.cutoff,
    )
    r = post_op(t.base, t.headers, "memory.set_from_messages", body, timeout=30.0)
    if r.status == 422 and r.reason == "declared_source_class_off":
        return "refused"
    if r.status == 422 and r.reason == "logging_disabled":
        tally.logging_off = True
        return "stopped"
    if r.rc:
        print(f"ERROR: queueing extraction of {info.session_id} failed: {r.error}", file=sys.stderr)
        tally.rc = r.rc
        return "stopped"
    # A window of turns removed from the thread (an undo leaves their tombstones) is
    # answered without a queue id: the server extracts none of them.
    tally.queued += r.body.get("deferred") is True
    if "source_class" not in {str(x) for x in r.body.get("ignored_args") or []}:
        return "queued"
    # ops.capabilities listed the field, so another replica answered it: this one queued
    # the call without the field.
    queue_id = sanitize_display_title(str(r.body.get("queue_id") or "(no id)"))
    session = sanitize_display_title(info.session_id)
    print(mixed_call_line(queue_id, session, t.batch))
    run.ignored.append(queue_id)
    return "ignored"


def _import_session(run: _Run, info: SessionInfo, p: _Prepared, tally: Tally) -> _Imported:
    """Post the session's turns in order, queueing each window's extraction before its
    turns: a run that stops between the two leaves the turns unstored, so the rerun
    queues the window again, and a window whose turns are stored is never queued again.
    The turns after the last window, which no window extracts, go last. A window the
    server cannot extract as `imported` sets `run.hold` and leaves the session's later
    windows unwritten (`held`): a refused one with its own turns, an ignored one, which
    is queued, after its turns. An ignored last window leaves nothing to hold back; the
    run still exits 4 for the call it queued (`run.ignored`)."""
    done = 0
    for n, window in enumerate(p.windows, 1):
        queued = _queue(run, info, p, window, tally)
        if queued == "stopped":
            return "stopped"
        if queued == "refused":
            run.hold = OFF
            return "held"
        if not _write_turns(run, info, p, tally, done, window.last + 1):
            return "stopped"
        done = window.last + 1
        if queued == "ignored":
            run.hold = IGNORED
            if n < len(p.windows):
                return "held"
    if not _write_turns(run, info, p, tally, done, len(p.turns)):
        return "stopped"
    return "imported"


def _write_turns(
    run: _Run, info: SessionInfo, p: _Prepared, tally: Tally, start: int, end: int
) -> bool:
    """Post the session's turns `start` to `end`; whether the run goes on."""
    import_turns(
        run.target,
        thread_id=info.session_id,
        turns=p.turns[start:end],
        source=info.client,
        use_import=True,
        tally=tally,
        start=start,
    )
    return not (tally.rc or tally.logging_off)


def _progress_line(head: str, p: _Prepared, total: Tally, before: Tally) -> str:
    """One imported session's progress line: what it added to `total` since `before`."""
    line = f"{head}: {total.written - before.written} new, "
    line += f"{total.duplicate - before.duplicate} already stored, "
    line += f"{total.deleted - before.deleted} skipped"
    line += f", {p.off} kept off the record" if p.off else ""
    if unembedded := total.unembedded - before.unembedded:
        line += f", {unembedded} not searchable by meaning (embed failed)"
    if queued := total.queued - before.queued:
        line += f", {queued} queued for extraction"
    return line


def _apply_session(run: _Run, head: str, info: SessionInfo, total: Tally) -> bool:
    """Import one session into `total` and print its line; whether it was imported in
    full. A session to extract that the run holds back, and one whose window the server
    could not extract as `imported`, count in `run.held`. A run stopping (`total.rc`, or
    logging off) prints no line."""
    p = _prepare(run, info)
    run.status.clear()
    if p.skip:
        run.held += p.held
        print(f"{head}: skipped: {sanitize_display_title(p.skip)}")  # can name the store's path
        return False
    before = replace(total)
    imported = _import_session(run, info, p, total)
    if imported == "stopped":
        return False
    progress = _progress_line(head, p, total, before)
    if imported == "imported":
        print(progress)
        return True
    run.held += 1
    wrote = total.written > before.written
    rest = run.held_back
    print(f"{progress}; the rest {rest}" if wrote else f"{head}: skipped: {rest}")
    return False


def _with_ignored(run: _Run, rc: int) -> int:
    """The run's exit code `rc`, after the line that names the calls whose memories a
    replica stored `extracted` (`run.ignored`), whatever ended the run: 4 when it ended
    with no error of its own (finished, or stopped by recording turned off)."""
    if not run.ignored:
        return rc
    print(mixed_line(run.ignored, run.target.batch), file=sys.stderr)
    return rc or 4


def _stopped(run: _Run, total: Tally, rc: int) -> int:
    """A run stopped before its end: the extraction calls it queued, which the server
    runs anyway, and the undo line once it wrote a turn, or the post it stopped on may
    have; its exit code `rc`, as `_with_ignored` sets it."""
    t = run.target
    if queued := queued_line(total.queued, t.batch):
        print(queued)
    if total.written or total.maybe_stored:
        print(undo_line(t))
    return _with_ignored(run, rc)


def _closing(run: _Run) -> int:
    """The run's exit code once every session was taken: 4, after the line that names
    the cause, when it held back a session to extract or a replica stored a call's
    memories `extracted`; else 0."""
    rc = 0
    if run.held and run.hold is not None:
        print(held_line(run.hold, run.held), file=sys.stderr)
        rc = 4
    return _with_ignored(run, rc)


def _import_sessions(run: _Run, sessions: list[SessionInfo], past: int) -> int:
    """The apply: every session in turn, oldest first by its last turn, its progress line
    after it. One session's windows are queued in order, their dates (each its last
    turn's) not decreasing, and the extraction worker takes a namespace's calls in the
    order queued, sorting each claimed pass by date, so a session's statements are
    extracted in the order they were said. Across sessions that overlap in time the
    order is not the order said: a long session is queued after a shorter one that ends
    first. Once the server cannot store their memories `imported` (it does not take the
    field, its setting is off, or a replica ignores it), the sessions with a window to
    extract are held back, the others go on, and the run exits 4 with the line that
    names the cause and the run without `--extract`."""
    t = run.target
    rc, fields = checked_ops(t.base, t.headers, "conversation.import", "importing sessions")
    if rc:
        return rc
    _takes_declared_class(run, fields)
    sessions = sorted(sessions, key=session_sort_key)
    print(f"importing {len(sessions)} session(s) into {t.namespace} ({past} past retention)")
    # One tally for the run, so a Ctrl-C mid-session counts what that session stored; a
    # session's line shows what it added.
    total, stored, imported = Tally(), 0, []
    try:
        for i, info in enumerate(sessions, 1):
            head = f"[{i}/{len(sessions)}] {info.client} {sanitize_display_title(info.session_id)}"
            before = total.written
            full = _apply_session(run, head, info, total)
            if total.rc or total.logging_off:
                if total.logging_off:
                    print(recording_off_line(t.org, t.namespace, run.policy, run.who, t.session))
                    print(f"stopped after {total.written} turn(s)")
                return _stopped(run, total, total.rc)
            stored += total.written > before
            if full:
                imported.append(info)
    except _ThreadUnread as e:
        run.status.clear()
        print(e, file=sys.stderr)
        return _stopped(run, total, e.rc)
    except KeyboardInterrupt:
        run.status.clear()
        return _with_ignored(run, interrupted(t, total))
    print(f"✓ imported {stored} session(s) ({total.written} new turns) into {t.namespace}")
    if queued := queued_line(total.queued, t.batch):
        print(queued)
    if unembedded_note := unembedded_line(total, use_import=True):
        print(unembedded_note)
    if total.written:
        print(undo_line(t))
    _old_sessions_hint(imported)
    return _closing(run)


def plugin_agent_refusal(args: argparse.Namespace, *, home: Path, env: Mapping[str, str]) -> str:
    """Why `--agent` cannot be the import's agent, "" when it can: it is the agent the
    coding-agent plugin records a session of a client the run reads as (`LOOM_AGENT`,
    `agent` in ~/.loom/config.json, else the client id). The import skips a session the
    plugin recorded by counting the thread's turns under other agents, which would find
    none, so it would store and extract that session a second time."""
    agent = str(_arg(args, "agent") or "ingest-cli").strip()
    config = {} if agent_mode(env) else loom_config(home, env)
    configured = str(env.get("LOOM_AGENT") or config.get("agent") or "").strip()
    for c in _strs(args, "client") or list(CLIENT_IDS):
        if client(c).plugin and agent == (configured or c):
            return (
                f"--agent {agent} is the agent the coding-agent plugin records {c} sessions "
                "as, so the import could not tell the sessions it recorded; choose another, "
                "such as the default ingest-cli"
            )
    return ""


def run_sessions(
    args: argparse.Namespace, *, home: Path, env: Mapping[str, str], platform: str, cwd: Path
) -> int:
    """`--discover`, `--project`, `--client` or the current checkout: list what an
    import would send (the default), or import it with `--apply`."""
    if refused := plugin_agent_refusal(args, home=home, env=env):
        return _usage(refused)
    token, source = connect(args)
    # An agent gets no token: its dry run checks the local records only, as one without.
    if not args.dry_run and refused_for_agent(source):
        return 2
    if not args.dry_run and not token:
        print(no_token(args), file=sys.stderr)
        return 2
    if not args.dry_run and not _arg(args, "namespace"):
        return _usage("--apply needs --namespace")
    status = StatusLine()

    def say(line: str) -> None:  # a scan's `copying <path> …` line names a store's path
        status.say(sanitize_display_title(line))

    ctx = ScanContext(home, env, platform, [], say=say, show=status.show)
    target = import_target(args, token, new_batch_id())
    run = _Run(args, home, env, status, ctx, target, extract=bool(_arg(args, "extract")))
    root = checkout_root(cwd)
    run.here = root if (root / ".git").exists() else None
    try:
        return _run_sessions(run, cwd)
    finally:
        ctx.copies.close()
        status.clear()
        for skipped in ctx.skipped:
            # The path is a scanned file's name, and the reason can repeat it.
            line = sanitize_display_title(f"{skipped.path}: {skipped.reason}")
            print(f"skipped {line}", file=sys.stderr)


def _run_sessions(run: _Run, cwd: Path) -> int:
    found = _find(run, cwd)
    if isinstance(found, int):
        return found
    stop = _read_target(run)
    if stop is not None:
        return stop
    narrowed = _narrow(run, found)
    if isinstance(narrowed, int):
        return narrowed
    sessions, past, active = narrowed
    run.plugin_sessions = sum(1 for s in sessions if client(s.client).plugin)
    if run.reads_target and run.plugin_sessions:
        print(_ledger_line(run))
    if active:
        print(_active_line(active))
    if run.args.dry_run:
        return _list_sessions(run, sessions, past)
    return _import_sessions(run, sessions, past)


# ---- undo ---------------------------------------------------------------------------------


def _undo_call(target: ImportTarget, body: dict[str, object]) -> OpReply:
    r = post_op(
        target.base, target.headers, "conversation.undo_import", body, timeout=UNDO_TIMEOUT_S
    )
    for _ in range(UNDO_BUSY_RETRIES):
        if r.status != 503:
            break
        print(f"the server is busy (503); retrying in {r.retry_after_s:g} s", file=sys.stderr)
        time.sleep(r.retry_after_s)
        r = post_op(
            target.base, target.headers, "conversation.undo_import", body, timeout=UNDO_TIMEOUT_S
        )
    return r


def _undo_error(total: int, error: str, rc: int) -> int:
    if total:
        print(f"removed {total} turns before the error", file=sys.stderr)
    print(
        f"ERROR: undo failed: {error}; run the same command again to remove what is left",
        file=sys.stderr,
    )
    return rc


def _undo_failed(r: OpReply, total: int) -> int | None:
    """The exit code of a failed undo call, its line printed; None when it answered."""
    if r.status == 404:
        print(
            "ERROR: a server replica does not serve conversation.undo_import yet; "
            "run the same command again",
            file=sys.stderr,
        )
        return 6
    return _undo_error(total, r.error, r.rc) if r.rc else None


def run_undo(args: argparse.Namespace) -> int:
    """`--undo imp_…`: count the batch's live turns and the threads a stopped `--apply`
    emptied and left titled (the default), or remove them page by page with `--apply`; a
    rerun after any failure continues with what is left."""
    token, source = connect(args)
    if refused_for_agent(source):
        return 2
    if not token:
        print(no_token(args), file=sys.stderr)
        return 2
    target = import_target(args, token, str(args.undo))
    ns, batch = target.namespace, target.batch
    if not ns:
        return _usage("--undo needs --namespace")
    rc = check_op(target.base, target.headers, "conversation.undo_import", "undoing an import")
    if rc:
        return rc
    body: dict[str, object] = {"org": target.org, "namespace": ns, "batch_id": batch}
    nothing = f"batch {batch} holds no live turns you wrote in {ns}"
    if args.dry_run:
        r = _undo_call(target, {**body, "dry_run": True})
        if (failed := _undo_failed(r, 0)) is not None:
            return failed
        n, threads = int(r.body.get("turns_removed") or 0), int(r.body.get("threads") or 0)
        if not n and not threads:
            print(nothing)
            _nothing_to_apply(args)
            return 0
        if not n:
            print(
                f"would blank the titles of {threads} threads a stopped --apply of batch "
                f"{batch} emptied in {ns}; the batch holds no live turns you wrote"
            )
            return 0
        # `threads` also counts the emptied threads whose titles a stopped --apply left.
        print(
            f"would remove {n} turns of batch {batch} from {ns} and change {threads} threads "
            "(turns or titles); turns removed this way are not imported again by a later run"
        )
        return 0
    total = blanked = 0
    try:
        for _ in range(_MAX_UNDO_CALLS):
            r = _undo_call(target, body)
            if (failed := _undo_failed(r, total)) is not None:
                return failed
            n, more = int(r.body.get("turns_removed") or 0), r.body.get("more") is True
            threads = int(r.body.get("threads") or 0)
            total += n
            if n:
                print(f"removed {total} turns…")
            else:
                blanked += threads
            if not more:
                if total:
                    print(f"✓ removed {total} turns of batch {batch} from {ns}")
                elif blanked:
                    print(
                        f"✓ blanked the titles of {blanked} threads a stopped --apply of batch "
                        f"{batch} emptied in {ns}"
                    )
                else:
                    print(nothing)
                return 0
            # A call that blanks titles an earlier call left removes no turn.
            if not n and not threads:
                return _undo_error(total, "the server removed nothing this call", 6)
        return _undo_error(total, f"turns remain after {_MAX_UNDO_CALLS} calls", 6)
    except KeyboardInterrupt:
        print(
            f"interrupted after removing {total} turns; "
            "run the same command again to remove the rest"
        )
        return 130
