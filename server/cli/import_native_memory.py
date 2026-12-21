"""`loom import-native-memory`: Claude Code auto memory notes or Codex memories into Loom,
listed unless `--apply`, and `--undo` of one import.

Each note is one row under a key the next run finds again (`native_entries`), written by
`memory.set` as imported content under the namespace's review rule, so a re-import writes
only what changed. No note's text leaves the machine before the run has skipped the
personal notes others could read and the notes an off-the-record session may have
written. A run probes and writes at most RUN_BUDGET notes; the next run continues.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from server.cli import _client, native_memory
from server.cli._apply import add_apply_flags
from server.cli._client import (
    add_client_options,
    agent_mode,
    connect,
    given_token_org,
    jwt_claims,
    loom_config,
    option,
    printed_command,
    refused_for_agent,
    run_notes,
    server_shown,
)
from server.cli._ingest_http import ledger_reader
from server.cli._ingest_off_record import LedgerRead, OffView, ledger_scope, off_view
from server.cli._ingest_sessions import BATCH_RE, StatusLine, new_batch_id, no_token
from server.cli._proposed import stored_as_proposal
from server.cli._transcript_exports import redact_secrets
from server.cli._transcripts import checkout_root
from server.cli.client_state import SessionRecord, Unreadable, ever_off_records, turn_ms
from server.cli.native_entries import NativeEntry, claude_entries, codex_entries, slug
from server.cli.native_memory import (
    NativeState,
    _git,
    _plural,
    _tilde,
    claude_memory_state,
    codex_memory_state,
    native_mark,
    native_memory_line,
)
from server.code.domain.index.remote import reference_tag
from server.core.hashing import sha256_text, sha256_value

# not a setting: one op call
CALL_TIMEOUT_S: Final = 30.0
# not a setting: resends of one call after a 429, which the server refuses before any work
BUSY_RETRIES: Final = 6
# Entries probed (and written) per run; the next run continues, since what this one wrote
# is then unchanged. Only it bounds the origin sessions checked: a note skipped as off the
# record stays queued, so a budget of sessions would stop every run at the same notes.
# not a setting: it bounds one run of a client command, which no deployment tunes
RUN_BUDGET: Final = 500
# not a setting: memory.list's largest page
_LIST_PAGE: Final = 1000
# not a setting: grants.list's largest page; a fuller namespace is not read alone
_GRANTS_PAGE: Final = 500
# not a setting: revisions one history page of an undo reads; it reads on while the
# oldest read carries the batch tag
_UNDO_HISTORY: Final = 10
# not a setting: probes and writes in flight; each thread waits out its own 429
_THREADS: Final = 4
CLIENTS: Final = ("claude-code", "codex")
_NAMES: Final = {"claude-code": "Claude Code auto memory", "codex": "Codex memories"}
_OTHER: Final = {"claude-code": "codex", "codex": "claude-code"}
# The statuses in the order the listing and its Total line print them.
_ORDER: Final = (
    *("new", "changed", "unchanged", "pending", "in Loom", "held", "retired", "rejected"),
    *("deleted", "removed", "skipped", "failed", "later"),
)
_SAME_SHA: Final = {"superseded": "retired", "proposed": "pending", "duplicate": "in Loom"}
_SERVED: Final = frozenset({"new", "changed", "unchanged", "in Loom"})
# What the classify and the undo read of a row.
_ROW_FIELDS: Final = ("memory_key", "content_sha256", "tags", "status", "version")
REVIVED = "was deleted in Loom; written again because of --include-deleted"
DUPLICATE = "stored in Loom as a duplicate"
CHANGED_MEANWHILE = "changed in Loom during the import; run it again"
NO_HASH = "Loom served no content hash for the key, so a write could overwrite it; not written"
OUT_OF_SCOPE = "held by a row outside your read scope, which your recall does not return"
# A write that does not pin never replaces a pinned key, and Loom refuses one close to a pinned row.
PINNED_REFUSAL = "Loom refuses its earlier text: this key, or a row close to that text, is pinned"
# The row key `read_hashes` notes a failed hash read under.
_UNHASHED: Final = "unhashed"
# A deletion makes Loom refuse the deleted text, under any key and inside a longer one.
FORGOTTEN = "its text was deleted in Loom, which refuses it; not imported again"
_INCLUDE_OFF = " (--include-off-record imports it)"


# ---- calls -------------------------------------------------------------------------------


def wait_s(out: dict[str, Any]) -> float:
    """How long a 429 asks to wait (`detail.retry_after_s`), within [1, 30]; else 2."""
    detail = out.get("detail")
    s = detail.get("retry_after_s") if isinstance(detail, dict) else None
    if isinstance(s, bool) or not isinstance(s, int | float) or s <= 0:
        return 2.0
    return float(min(max(s, 1), 30))


def failure_line(status: int, out: dict[str, Any]) -> str:
    if status == 0:
        return f"no answer from Loom: {str(out.get('detail', ''))[:200]}"
    return _client.detail_line(status, "", _client.answered_detail(out))


class OpCaller:
    """Every op call of an import or an undo. A 429 is refused before any work, so it is
    waited out and sent again; every other answer, a 5xx included (a write may have
    landed), is the caller's. Safe across threads: each call sleeps on its own."""

    def __init__(self, base: str, token: str) -> None:
        self._base, self._token = base, token

    def send(self, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        def post() -> tuple[int, dict[str, Any]]:
            return _client.post_op(self._base, op, body, self._token, timeout=CALL_TIMEOUT_S)

        status, out = post()
        for _ in range(BUSY_RETRIES):
            if status != 429:
                break
            time.sleep(wait_s(out))
            status, out = post()
        if status == 200:
            _client.count_notes(out)
        return status, out


def _pages(call: OpCaller, body: dict[str, Any]) -> list[dict[str, Any]] | str:
    """Every `memory.list` entry for `body`, page by page; the failure line otherwise."""
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        status, got = call.send("memory.list", {**body, "limit": _LIST_PAGE, "offset": offset})
        entries = got.get("entries") if status == 200 else None
        if not isinstance(entries, list):
            return failure_line(status, got) if status != 200 else "memory.list sent no entries"
        rows += [e for e in entries if isinstance(e, dict)]
        step = got.get("rows_read") or len(entries)
        if got.get("truncated") is not True or not step:
            return rows
        offset += int(step)


# ---- who reads the namespace -------------------------------------------------------------


@dataclass(frozen=True)
class Readers:
    """Who reads the target namespace: whether personal notes may go there, and who can
    accept the proposals a review rule makes of the writes."""

    namespace: str
    alone: bool
    count: int | None  # people and agents with a live grant; None when unknown
    public: bool
    admins: tuple[str, ...]  # admins other than the caller
    reason: str  # why the readers are unknown
    retention_days: int = 0  # the namespace's own memory window; 0 = none or unread
    admins_known: bool = False  # `admins` is every admin other than the caller
    truncated: bool = False  # more grants than one page: `count` is a floor
    # `namespace.get` `own`: a personal or sign-up namespace of this person (every
    # namespace on a server without sign-in); a team namespace is never own.
    own: bool = False


def readers(call: OpCaller, org: str, ns: str, me: str) -> Readers:
    """From `namespace.get` and one `grants.list` page; any failure reads as not alone."""
    status, info = call.send("namespace.get", {"org": org, "namespace": ns})
    if status != 200:
        return Readers(
            namespace=ns,
            alone=False,
            count=None,
            public=False,
            admins=(),
            reason=failure_line(status, info),
        )
    public = info.get("visibility") == "public"
    days = info.get("retention_days")
    window = days if isinstance(days, int) and not isinstance(days, bool) and days > 0 else 0
    status, got = call.send("grants.list", {"org": org, "namespace": ns, "limit": _GRANTS_PAGE})
    rows = got.get("rows") if status == 200 else None
    if not isinstance(rows, list):
        why = failure_line(status, got) if status != 200 else "grants.list sent no rows"
        return Readers(
            namespace=ns,
            alone=False,
            count=None,
            public=public,
            admins=(),
            reason=why,
            retention_days=window,
        )
    live = [r for r in rows if isinstance(r, dict) and r.get("status", "active") == "active"]

    def mine(r: dict[str, Any]) -> bool:
        return bool(me) and (r.get("subject") == me or me in (r.get("also") or ()))

    truncated = got.get("truncated") is True
    admins = tuple(str(r.get("subject")) for r in live if r.get("role") == "admin" and not mine(r))
    own = info.get("own") is True
    return Readers(
        namespace=ns,
        alone=own
        and info.get("visibility") == "private"
        and all(map(mine, live))
        and not truncated,
        count=len(live),
        public=public,
        admins=admins,
        reason="",
        retention_days=window,
        admins_known=not truncated or bool(admins),
        truncated=truncated,
        own=own,
    )


def _members(r: Readers) -> str:
    if r.truncated:
        return f"{_GRANTS_PAGE} or more people and agents with a grant"
    return f"{r.count} {'person or agent' if r.count == 1 else 'people and agents'} with a grant"


def _personal_skip(r: Readers) -> str:
    if r.public:
        who = "everyone in the org could read it"
    elif r.count is None:
        who = f"who could read it is unknown ({r.reason})"
    elif not r.own:
        who = f"{r.namespace} is not your own namespace"
    else:
        who = f"{_members(r)} could read it"
    return f"personal note; {who} (--include-personal imports it)"


# ---- the plan ----------------------------------------------------------------------------


@dataclass
class Planned:
    entry: NativeEntry
    # queued (plan only), new, changed, unchanged, pending, in Loom, held, retired,
    # rejected, deleted, skipped, later, failed
    status: str
    detail: str = ""
    if_match: str = ""
    off: bool = False  # skipped by the off check (counted in the Total line)
    proposed: bool = False  # the write was stored as a proposal
    wrote: bool = False  # this run stored a row under the key


def plan(
    entries: list[NativeEntry],
    live: Mapping[str, dict[str, Any]],
    *,
    readers: Readers,
    include_personal: bool,
    include_deleted: bool,
) -> list[Planned]:
    """What each entry needs, decided without sending its text: a parse skip, the live
    row's state, or the personal rule; the rest are `queued` for `settle`."""
    out = []
    for e in entries:
        row, detail = live.get(e.key), ""
        if e.skip:
            out.append(Planned(e, "skipped", e.skip))
            continue
        if row is not None and row.get("tombstoned_at"):
            if not include_deleted:
                out.append(Planned(e, "deleted"))
                continue
            row, detail = None, REVIVED  # its sha is the deleted row's
        if row is not None and row.get("content_sha256") == sha256_value(e.value):
            status = _SAME_SHA.get(str(row.get("status")), "unchanged")
            out.append(Planned(e, status, DUPLICATE if status == "in Loom" else ""))
        elif e.personal and not readers.alone and not include_personal:
            out.append(Planned(e, "skipped", _personal_skip(readers)))
        elif row is not None and not row.get("content_sha256"):
            # An empty if_match_sha256 checks nothing: no write without the live hash.
            out.append(Planned(e, "failed", str(row.get(_UNHASHED) or NO_HASH)))
        else:
            sha = "absent" if row is None else str(row["content_sha256"])
            out.append(Planned(e, "queued", detail, if_match=sha))
    return out


def read_hashes(
    call: OpCaller, t: _Target, live: Mapping[str, dict[str, Any]], keys: set[str]
) -> None:
    """Fill in the hash `memory.list` withholds from a `high` row (its value detects as a
    card number, a credential, …) by reading the key with `memory.get`, which serves it;
    a read that fails leaves the hash empty and why under `_UNHASHED`."""
    for key in sorted(keys):
        row = live.get(key)
        if row is None or row.get("tombstoned_at") or row.get("content_sha256"):
            continue
        ident = {"org": t.org, "namespace": t.namespace, "agent": t.agent, "memory_key": key}
        status, got = call.send("memory.get", {**ident, "fields": ["content_sha256"]})
        if status != 200:
            row[_UNHASHED] = failure_line(status, got)
        elif got.get("content_sha256"):
            row["content_sha256"] = str(got["content_sha256"])
        else:
            row[_UNHASHED] = NO_HASH if got.get("found") else CHANGED_MEANWHILE


def removed_keys(entries: list[NativeEntry], live: Mapping[str, dict[str, Any]]) -> list[str]:
    """The live keys no entry produced: the notes gone from the folder. A file skipped
    whole (unknown format, unreadable) keeps the section keys under it."""
    keys = {e.key for e in entries}
    held = tuple(f"{e.key}#" for e in entries if e.skip)
    return sorted(
        k
        for k, row in live.items()
        if not row.get("tombstoned_at") and k not in keys and not k.startswith(held)
    )


# ---- the off-the-record check ------------------------------------------------------------


def _utc_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).date().isoformat()


def _first_start(records: Sequence[SessionRecord], t: int | None) -> int | None:
    """The earliest start of an off span at or before `t` (any, when `t` is unknown); an
    ever-off record with no span is off from the start."""
    starts = [s for r in records for s, _ in (r.spans or ((0, None),)) if t is None or s <= t]
    return min(starts, default=None)


def off_checker(
    client: str,
    *,
    project_folder: str,
    home: Path,
    tmp: Path,
    ledger: LedgerRead,
    status: StatusLine | None = None,
    sessions: int = 0,
) -> Callable[[NativeEntry], str]:
    """Why a note may hold off-the-record text, "" when it may be imported. A note file
    holds every edit made to it and says only when it last changed, so any off span that
    may have reached its folder and began by then skips it; so does its origin session's
    own state, read once per session."""
    records = ever_off_records(home=home, tmp=tmp)

    def may_reach(r: SessionRecord) -> bool:
        if r.client == _OTHER[client]:
            return False
        # Codex keeps one folder for all projects; a custom folder or an unknown root
        # (project_folder "") and a record without its root count for every folder.
        if client == "codex" or not project_folder or not r.main_root:
            return True
        return native_memory.project_folder(Path(r.main_root)) == project_folder

    mine = [] if isinstance(records, Unreadable) else [r for r in records if may_reach(r)]
    views: dict[str, OffView] = {}

    def began(s: int) -> str:
        if s <= 0:  # a record or offhold file that went off with no span it kept
            unknown = "may have changed during an off-the-record session whose start is unknown"
            return unknown + _INCLUDE_OFF
        return f"changed after an off-the-record session began ({_utc_date(s)}){_INCLUDE_OFF}"

    def off_reason(e: NativeEntry) -> str:
        if isinstance(records, Unreadable):
            return f"could not tell whether it was written off the record ({records.reason})"
        t = turn_ms(e.written_at)
        if (s := _first_start(mine, t)) is not None:
            return began(s)
        if not e.origin_session:
            return ""
        key = e.origin_session.lower()
        if key not in views:
            if status is not None:
                status.show(f"checking off-the-record marks: {len(views) + 1}/{sessions} sessions")
            views[key] = off_view(e.origin_session, home=home, tmp=tmp, ledger=ledger)
        v = views[key]
        if v.skip_reason:
            return f"its session: {v.skip_reason}{_INCLUDE_OFF}"
        own = [v.record] if v.record is not None and v.record.ever_off else []
        return "" if (s := _first_start(own, t)) is None else began(s)

    return off_reason


# ---- probe and write ---------------------------------------------------------------------


def _duplicate_key(out: dict[str, Any]) -> str:
    dup = str(out.get("duplicate_of") or "")
    peers = [p for p in out.get("peers") or [] if isinstance(p, dict)]
    return next((str(p.get("memory_key")) for p in peers if p.get("memory_id") == dup), dup)


def _held_under(key: str) -> str:
    # The server names no key of a row outside the caller's read scope.
    return f"already held under {key}" if key else OUT_OF_SCOPE


def _merged(p: Planned, out: dict[str, Any]) -> None:
    """A merge wrote nothing at the key: another key holds the text, or this one does
    (named by `memory_id` alone; a row outside the read scope leaves both empty)."""
    key = str(out.get("merged_into_key") or "")
    if key or not out.get("memory_id"):
        p.status, p.detail = "in Loom", _held_under(key)
    else:
        p.status, p.detail = "unchanged", ""


def _refused(
    p: Planned,
    status: int,
    out: dict[str, Any],
    post: Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]],
    ident: dict[str, Any],
) -> None:
    detail = out.get("detail")
    code = detail.get("code") if isinstance(detail, dict) else ""
    if status == 409 and code == "KEY_HOLDS_FACT":
        p.status, p.detail = "held", ""
    elif status == 422 and isinstance(detail, dict) and detail.get("reason") == "forgotten":
        p.status, p.detail = "deleted", FORGOTTEN
    elif status == 409 and code == "PRECONDITION_FAILED":
        p.status, p.detail = "failed", CHANGED_MEANWHILE
        if p.if_match == "absent":
            # The list leaves out a rejected proposal, so its key reads as absent.
            got_status, got = post("memory.history", {**ident, "limit": 1})
            rows = got.get("rows") if got_status == 200 else None
            if isinstance(rows, list) and rows and rows[0].get("status") == "rejected":
                p.status, p.detail = "rejected", ""
    else:
        later = "; run it again later" if status == 429 else ""
        p.status, p.detail = "failed", failure_line(status, out) + later


def _probed(p: Planned, status: int, out: dict[str, Any]) -> bool:
    """Read a dry run's 200; False for any other answer."""
    if status != 200:
        return False
    verdict = out.get("conflict_verdict")
    if verdict == "merge":
        _merged(p, out)
    elif verdict == "duplicate":
        p.status, p.detail = "in Loom", _held_under(_duplicate_key(out))
    elif verdict == "rejected":
        peers = [x for x in out.get("peers") or [] if isinstance(x, dict)]
        why = out.get("next") or (peers[0].get("memory_key") if peers else "")
        p.status, p.detail = "failed", f"Loom refuses it: {why}"
    else:
        p.status = "new" if p.if_match == "absent" else "changed"
    return True


def _written(p: Planned, status: int, out: dict[str, Any]) -> bool:
    """Read a write's 200; False for any other answer."""
    if status != 200:
        return False
    if out.get("noop") and out.get("conflict_verdict") == "merge":
        _merged(p, out)
        return True
    p.wrote = True
    if out.get("status") == "duplicate":
        p.status, p.detail = "in Loom", DUPLICATE
    else:
        p.proposed = stored_as_proposal(out)
    return True


def _settle_one(
    p: Planned,
    post: Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]],
    body: dict[str, Any],
    apply: bool,
) -> None:
    ident = {k: body[k] for k in ("org", "namespace", "agent", "memory_key")}
    write = {**body, "if_match_sha256": p.if_match}
    status, out = post("memory.set", {**write, "dry_run": True})
    if not _probed(p, status, out):
        _refused(p, status, out, post, ident)
    elif apply and p.status in ("new", "changed"):
        status, out = post("memory.set", write)
        if not _written(p, status, out):
            _refused(p, status, out, post, ident)


def settle(
    planned: list[Planned],
    *,
    off_reason: Callable[[NativeEntry], str] | None,
    post: Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]],
    body: Callable[[Planned], dict[str, Any]],
    apply: bool,
) -> list[Planned]:
    """The queued entries in key order: the off check one at a time (`off_reason` None
    is `--include-off-record`), then a probe of each of the first RUN_BUDGET that pass,
    and on `apply` the write of each the probe found new or changed. Every entry after
    those is `later`, unchecked."""
    reached: list[Planned] = []
    for p in sorted((p for p in planned if p.status == "queued"), key=_by_key):
        if len(reached) == RUN_BUDGET:
            p.status = "later"
        elif off_reason is not None and (why := off_reason(p.entry)):
            p.status, p.detail, p.off = "skipped", why, True
        else:
            reached.append(p)
    with ThreadPoolExecutor(max_workers=_THREADS) as pool:
        list(pool.map(lambda p: _settle_one(p, post, body(p), apply), reached))
    return planned


# ---- the run -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    base: str
    token: str
    org: str
    namespace: str
    agent: str
    client: str
    me: str  # the token's subject
    profile: str = ""  # the `--profile` the import was given
    # The org the `--token` the import was given signs for; '' for an import given none.
    token_flag_org: str = ""


def undo_command(target: _Target, batch: str) -> str:
    """The undo of `batch` as any shell runs it: the flags that name where its rows are.
    The server is always named, without any `user:password@`, since a shell given none
    resolves its own, from its `LOOM_BASE_URL`, its `loom login` session or its config
    file. The org is named when it is not the token's, or when the import was given
    `--token`, which the shell of the undo need not resolve, and that token names an org.
    The `--profile` is named when the import was given one, so the undo signs with that
    session on its server."""
    argv = ["loom", "import-native-memory", "--client", target.client]
    argv += option("--server-url", server_shown(target.base))
    if target.profile:
        argv += option("--profile", target.profile)
    token_org = str(jwt_claims(target.token).get("org") or "default")
    if target.org != token_org or target.token_flag_org:
        argv += option("--org", target.org)
    argv += [*option("--namespace", target.namespace), *option("--agent", target.agent)]
    return printed_command([*argv, "--undo", batch, "--apply"])


def _home() -> Path:
    # `HOME` wins over the OS home folder on every OS, as the coding-agent plugin reads it.
    return Path(os.environ.get("HOME") or Path.home())


def _target(args: argparse.Namespace, token: str) -> _Target:
    """The import's identity: the namespace and agent the plugin hooks write under from
    the project (`scopeFor`), so its sessions recall the notes, and the token's org."""
    env, home = os.environ, _home()
    claims = jwt_claims(token)
    config = {} if agent_mode(env) else loom_config(home, env)
    agent = str(args.agent or env.get("LOOM_AGENT") or config.get("agent") or "").strip()
    return _Target(
        base=str(args.server_url).rstrip("/"),
        token=token,
        # The token's org: authz checks the body's org against it.
        org=str(args.org or claims.get("org") or "default"),
        namespace=str(args.namespace or _hooks_namespace(args, home, claims)),
        agent=agent or args.client,
        client=args.client,
        me=str(claims.get("sub") or ""),
        profile=str(getattr(args, "profile", None) or ""),
        token_flag_org=given_token_org(args),
    )


def _hooks_namespace(args: argparse.Namespace, home: Path, claims: dict[str, Any]) -> str:
    """The namespace the plugin hooks write to from the project: under
    LOOM_PROJECT_SCOPE=namespace the project's own, else `intended_namespace`'s. Only the
    plugin's half of the ledger scope is read, so its target is left empty."""
    hooks = ledger_scope("", home=home, env=os.environ, claims=claims)
    return hooks.plugin_for(str(_project(args))) or "default"


def project_scope(project: Path, me: str) -> tuple[str, str]:
    """The key scope of a project's notes imported by the token subject `me`, and the tag
    they carry. The scope is the main checkout's name and 8 hex of `me` and the checkout's
    real path: Claude Code keeps one notes folder per main checkout, so a linked worktree
    keys the notes as its main checkout does, while a second clone, another project of
    the same name or another person's checkout at the same path keys its own. The tag is
    the repository's `repo:<10 hex>`, which the plugin's captures carry from the same
    remote (`reference_tag` and the plugins reduce it by one rule, and `checkout_remote`
    names the one bound the plugins add), else
    `project:<name>` with the checkout's own name, as they carry it."""
    root = os.path.realpath(native_memory.main_root(project).path)
    digest = sha256_text(f"{me}\0{root}")[:8]
    scope = f"{slug(Path(root).name or 'default')}-{digest}"
    if tag := reference_tag(native_memory.checkout_remote(project, os.environ)):
        return scope, tag
    override = os.environ.get("LOOM_PROJECT_NAME", "").strip()
    return scope, f"project:{override or project.name or 'default'}"


def summary_scope(me: str) -> str:
    """The key scope of Codex's summary of all projects: `global-` and 8 hex of the token
    subject `me`, as each person's Codex keeps its own."""
    return f"global-{sha256_text(me)[:8]}"


def checkouts(project: Path) -> tuple[Path, ...]:
    """The main checkout of `project` and its linked worktrees (`git worktree list`),
    whose Codex task groups are this project's; `project` alone where git gives no
    answer."""
    out, head = _git(["worktree", "list", "--porcelain"], project) or "", "worktree "
    found = [Path(line[len(head) :]) for line in out.splitlines() if line.startswith(head)]
    return tuple(found) or (project,)


def _entries(
    state: NativeState, project: Path, scopes: tuple[str, ...], token: str
) -> list[NativeEntry]:
    """The folder's entries under `scopes` (the project's, then Codex's summary's) with
    secrets redacted; none when there is no folder."""
    if state.dir is None:
        return []
    if state.client == "claude-code":
        raw = claude_entries(state.dir, *scopes)
    else:
        raw = codex_entries(state.dir, checkouts(project), *scopes)
    return [e if e.skip else replace(e, value=redact_secrets(e.value, token)) for e in raw]


def _body(t: _Target, batch: str, project_tag: str) -> Callable[[Planned], dict[str, Any]]:
    def body(p: Planned) -> dict[str, Any]:
        e = p.entry
        tags = ["source:native-memory", f"import-batch:{batch}"]
        if e.native_type:
            tags.insert(1, f"native-type:{e.native_type}")
        if e.project and not e.personal:
            tags.append(project_tag)
        return {
            "org": t.org,
            "namespace": t.namespace,
            "agent": t.agent,
            "memory_key": e.key,
            "memory_type": e.memory_type,
            "value": e.value,
            "tags": tags,
            "source_class": "imported",
            "source_resource_id": f"{t.client}-memory:{e.rel}",
        }

    return body


def _origin_sessions(planned: list[Planned]) -> int:
    queued = {p.entry.origin_session.lower() for p in planned if p.status == "queued"}
    return len(queued - {""})


def _off_reason(
    t: _Target,
    state: NativeState,
    project: Path,
    planned: list[Planned],
    status: StatusLine,
) -> Callable[[NativeEntry], str]:
    """The run's off check, with the ledger of the target namespace and of the one the
    plugin records to, read once per origin session."""
    home = _home()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {t.token}"}
    scope = ledger_scope(t.namespace, home=home, env=os.environ, claims=jwt_claims(t.token))
    ledger = ledger_reader(
        t.base, t.org, scope.namespaces(str(project)), headers, on_wait=status.show_now
    )
    return off_checker(
        t.client,
        project_folder=state.project_folder,
        home=home,
        tmp=Path(tempfile.gettempdir()),
        ledger=ledger,
        status=status,
        sessions=_origin_sessions(planned),
    )


def _import(args: argparse.Namespace, t: _Target, call: OpCaller, status: StatusLine) -> int:
    home, project = _home(), _project(args)
    reader = claude_memory_state if t.client == "claude-code" else codex_memory_state
    state = reader(home, os.environ, project)
    scope, project_tag = project_scope(project, t.me)
    scopes = (scope, summary_scope(t.me)) if t.client == "codex" else (scope,)
    entries = _entries(state, project, scopes, t.token)
    if not entries:
        line = native_memory_line(state, home, mark=native_mark(state, home))
        why = f" ({line})" if line else ""
        print(f"ERROR: no {_NAMES[t.client]} found for {project}{why}", file=sys.stderr)
        return 3
    live: dict[str, dict[str, Any]] = {}
    for prefix in (f"native/{t.client}/{s}/" for s in scopes):
        got = _pages(
            call, _list_body(t, prefix, [*_ROW_FIELDS, "tombstoned_at"], include_tombstoned=True)
        )
        if isinstance(got, str):
            print(f"ERROR: {got}", file=sys.stderr)
            return 1
        live |= {str(row.get("memory_key")): row for row in got}
    read_hashes(call, t, live, {e.key for e in entries if not e.skip})
    who = readers(call, t.org, t.namespace, t.me)
    planned = plan(
        entries,
        live,
        readers=who,
        include_personal=args.include_personal,
        include_deleted=args.include_deleted,
    )
    batch = new_batch_id()
    off = None if args.include_off_record else _off_reason(t, state, project, planned, status)
    apply = not args.dry_run
    try:
        settle(
            planned, off_reason=off, post=call.send, body=_body(t, batch, project_tag), apply=apply
        )
    except BaseException:
        # Ctrl-C or a raising worker: the writes sent land tagged with the batch.
        if apply and any(p.wrote or p.status in ("new", "changed") for p in planned):
            status.clear()
            print(f"Undo this import: {undo_command(t, batch)}", file=sys.stderr)
        raise
    status.clear()
    report = _Report(t, who, planned, removed_keys(entries, live), apply=apply, batch=batch)
    report.show(state, home, project_tag, personal=args.include_personal)
    if report.idle:
        args.apply_gated = False  # --apply would write nothing either: no hint after the run
    return 1 if any(p.status == "failed" for p in planned) else 0


def _list_body(t: _Target, prefix: str, fields: list[str], **flags: Any) -> dict[str, Any]:
    return {
        "org": t.org,
        "namespace": t.namespace,
        "agent": t.agent,
        "prefix": prefix,
        "include_proposed": True,
        "include_duplicates": True,
        "include_superseded": True,
        "fields": fields,
        **flags,
    }


def _project(args: argparse.Namespace) -> Path:
    if args.project:
        return Path(args.project).expanduser().resolve()
    return checkout_root(Path.cwd().resolve())


# ---- what the run prints -----------------------------------------------------------------


class _Report:
    def __init__(
        self,
        t: _Target,
        who: Readers,
        planned: list[Planned],
        removed: list[str],
        *,
        apply: bool,
        batch: str,
    ) -> None:
        self.t, self.who, self.planned, self.removed = t, who, planned, removed
        self.apply, self.batch = apply, batch
        self.counts = {s: sum(p.status == s for p in planned) for s in _ORDER}
        self.counts["removed"] = len(removed)
        # A write that came back a duplicate is `in Loom` but still needs its undo line.
        self.idle = not any(self.counts[s] for s in ("new", "changed", "later")) and not any(
            p.wrote for p in planned
        )

    def _readers_line(self, include_personal: bool) -> str:
        r, ns = self.who, self.t.namespace
        if r.alone:
            return f"only you can read {ns}"
        if r.public:
            line = f"{ns} is public in {self.t.org}"
        elif r.count is None:
            line = f"unknown ({r.reason})"
        elif not r.own:
            line = f"{ns} is not your own namespace; {_members(r)} on it"
        else:
            line = f"{_members(r)} can read {ns}"
        if include_personal or not any(p.entry.personal for p in self.planned):
            return line
        return f"{line}; personal notes are skipped"

    def _note(self) -> str:
        # The setting, not what it does: under the Postgres memory authority it removes
        # no memory, and the client cannot tell which authority the server runs.
        ns, days = self.t.namespace, self.who.retention_days
        if not days:
            return ""
        return (
            f"{ns} sets retention_days {days} (its own window; an org or server window is "
            "not shown); a note a window removes is written again by a later import"
        )

    def _line(self, p: Planned) -> str:
        e, ns = p.entry, self.t.namespace
        fixed = {
            "pending": "waiting for review in Loom",
            "in Loom": f"{p.detail}; not written",
            "held": f"{ns} requires independent review and this key holds an accepted fact; "
            "an admin revises it in Loom",
            "retired": "Loom replaced it with a later fact; not imported again",
            "rejected": "an admin rejected it in review; not imported again",
            "deleted": p.detail
            or "deleted in Loom; not imported again (--include-deleted imports it)",
        }
        if p.status == "skipped":
            label = e.rel + (f"#{e.key.split('#', 1)[1]}" if "#" in e.key else "")
            return f"  {'skipped':<10} {label} — {p.detail}"
        why = fixed.get(p.status, p.detail)
        return f"  {p.status:<10} {e.key}  ({e.rel})" + (f" — {why}" if why else "")

    def _lines(self) -> list[str]:
        name, lines = _NAMES[self.t.client], []
        for status in _ORDER:
            if status == "removed":
                gone = f"no longer in {name}; Loom keeps it until you delete it"
                lines += [f"  {'removed':<10} {k} — {gone}" for k in self.removed]
            elif status == "later":
                if n := self.counts["later"]:
                    lines.append(
                        f"  {'later':<10} {_plural(n, 'more note', 'more notes')}, not checked "
                        f"yet: a run checks and writes at most {RUN_BUDGET}; run the import "
                        "again after this one"
                    )
            else:
                same = sorted((p for p in self.planned if p.status == status), key=_by_key)
                lines += [self._line(p) for p in same]
        return lines

    def _total(self) -> str:
        off = sum(p.off for p in self.planned)
        parts = [f"{self.counts[s]} {s}" for s in _ORDER if self.counts[s]]
        if off:
            at = [s for s in _ORDER if self.counts[s]].index("skipped")
            parts[at] += f" ({off} off the record)"
        return f"Total: {', '.join(parts)}."

    def _tail(self) -> list[str]:
        t, lines = self.t, []
        if k := sum(p.proposed for p in self.planned):
            wait = _plural(k, "of these writes waits", "of these writes wait")
            lines.append(
                f"{wait} for review: {t.namespace} needs a reviewer other than you."
                + self._reviewers()
            )
            lines.append(f"Keep {_NAMES[t.client]} on until they are accepted.")
        listed = [p for p in self.planned if p.status != "skipped"]
        served = sum(map(_served, listed))
        lines.append(f"Now served: {served} of {len(listed)} entries in {t.namespace}.")
        if any(p.wrote for p in self.planned):
            lines.append(f"Undo this import: {undo_command(t, self.batch)}")
        return lines

    def _reviewers(self) -> str:
        r, ns = self.who, self.t.namespace
        if r.admins:
            more = len(r.admins) - 3
            names = ", ".join(r.admins[:3]) + (f" and {more} more" if more > 0 else "")
            return f" {names} can accept them in the dashboard under Review queue → Proposals."
        if r.admins_known:
            return f" No one else holds an admin grant on {ns}: ask an org admin to review them."
        return (
            f" An admin of {ns} other than you can accept them in the dashboard under Review "
            "queue → Proposals."
        )

    def show(self, state: NativeState, home: Path, project_tag: str, *, personal: bool) -> None:
        t = self.t
        files = _plural(len({p.entry.rel for p in self.planned}), "file", "files")
        print(f"Importing {_NAMES[t.client]} ({'applying' if self.apply else 'dry run'})")
        print(f"  from:    {_tilde(state.dir or '', home)} ({files})")
        into = f"{t.namespace} on {server_shown(t.base)} as agent {t.agent}"
        print(f"  into:    {into}; project notes tagged {project_tag}")
        print(f"  readers: {self._readers_line(personal)}")
        if note := self._note():
            print(f"  note:    {note}")
        for line in self._lines():
            print(line)
        print(self._total())
        if self.idle:
            held = all(
                p.status in ("unchanged", "in Loom", "pending") and p.detail != OUT_OF_SCOPE
                for p in self.planned
            )
            print(
                f"Nothing to write: every entry is already in {t.namespace}."
                if held
                else "Nothing to write."
            )
        elif self.apply:
            for line in self._tail():
                print(line)


def _by_key(p: Planned) -> str:
    return p.entry.key


def _served(p: Planned) -> bool:
    """Whether the caller's recall returns the note now: not a proposal, and not held
    only by a row outside their read scope."""
    return p.status in _SERVED and not p.proposed and p.detail != OUT_OF_SCOPE


# ---- undo --------------------------------------------------------------------------------


def _versions(call: OpCaller, ident: dict[str, Any], tag: str) -> list[dict[str, Any]] | str:
    """The key's history, newest first, read page by page while the oldest version read
    carries `tag`, so that it holds the import's version and the one before it: a pin, a
    check or a status change after the import is a version with the same text and tags.
    The failure line otherwise."""
    rows: list[dict[str, Any]] = []
    page: dict[str, Any] = {**ident, "limit": _UNDO_HISTORY}
    while True:
        status, got = call.send("memory.history", page)
        listed = got.get("rows") if status == 200 else None
        if not isinstance(listed, list):
            return failure_line(status, got) if status != 200 else "memory.history sent no rows"
        rows += [r for r in listed if isinstance(r, dict)]
        cursor = got.get("next_cursor")
        if not cursor or not rows or tag not in (rows[-1].get("tags") or []):
            return rows
        page["cursor"] = cursor


def _undo_row(
    call: OpCaller, t: _Target, row: dict[str, Any], batch: str, keys: set[str], apply: bool
) -> tuple[str, str]:
    """One row of the batch: (removed | withdrawn | restored | kept | failed, detail).
    `keys`: the keys of every row of the batch. Without `apply` the restore is a
    `dry_run`, so the answer is what `apply` does to Loom as it is now."""
    ident = {
        "org": t.org,
        "namespace": t.namespace,
        "agent": t.agent,
        "memory_key": row["memory_key"],
    }
    tag = f"import-batch:{batch}"
    rows = _versions(call, ident, tag)
    if isinstance(rows, str):
        return "failed", rows
    if not rows:
        return "failed", "no history"
    ours = [r for r in rows if tag in (r.get("tags") or [])]
    head = rows[0]
    if not ours or head.get("content_sha256") != ours[-1].get("content_sha256"):
        return "kept", "changed since the import"
    at = rows.index(ours[-1])
    prior = rows[at + 1] if at + 1 < len(rows) else None
    held = ""
    # Only a version whose text history serves is restored: a redacted one's value is the
    # redaction marker, and a withheld one (anonymized, refused) has none.
    if (
        prior is not None
        and not prior.get("tombstoned_at")
        and not prior.get("redacted_at")
        and prior.get("value") is not None
    ):
        if not head.get("content_sha256"):  # history serves no hash of a withheld text
            return "failed", NO_HASH
        status, out = call.send(
            "memory.set",
            {
                **ident,
                "value": prior["value"],
                "memory_type": row.get("memory_type") or "semantic",
                "tags": prior.get("tags") or [],
                "source_class": "imported",
                "if_match_sha256": head.get("content_sha256"),
                "dry_run": not apply,
            },
        )
        detail = out.get("detail")
        code = detail.get("code") if isinstance(detail, dict) else ""
        # A dry run answers a pin's refusal as a verdict, the write as a 409.
        if out.get("conflict_verdict") == "rejected" or (
            status == 409 and code == "PINNED_CONFLICT"
        ):
            return "kept", PINNED_REFUSAL
        if status == 409:
            return "kept", "changed since the import"
        if status == 422 and isinstance(detail, dict) and detail.get("reason") == "forgotten":
            return "kept", "its earlier text was deleted in Loom, which refuses it"
        if status != 200:
            return "failed", failure_line(status, out)
        if out.get("conflict_verdict") != "merge":
            return "restored", f"(version {prior.get('version')})"
        # A merge writes nothing: another row holds the earlier text. The import's version
        # goes only when that row is named (the caller reads it) and is outside the batch,
        # whose own undo removes or replaces it.
        key = str(out.get("merged_into_key") or "")
        if not key:
            return "kept", f"its earlier text is {OUT_OF_SCOPE}"
        if key in keys:
            return "kept", f"its earlier text is what this import wrote under {key}"
        held = f"its earlier text is held under {key}"
    done = "withdrawn" if head.get("status") == "proposed" else "removed"
    if apply:
        status, out = call.send("memory.delete_version", {**ident, "version": head.get("version")})
        if status == 409 or (status == 200 and out.get("reason") == "version_changed"):
            return "kept", "changed since the import"
        if status != 200:
            return "failed", failure_line(status, out)
    return done, held or ("proposal withdrawn" if done == "withdrawn" else "")


def run_undo(t: _Target, call: OpCaller, batch: str, *, apply: bool) -> int:
    """Remove what one import wrote: a key it created is deleted (a proposal withdrawn),
    a key it revised gets its earlier value back, a key changed since is kept."""
    body = _list_body(
        t, f"native/{t.client}/", [*_ROW_FIELDS, "memory_type"], tags=[f"import-batch:{batch}"]
    )
    rows = _pages(call, body)
    if isinstance(rows, str):
        print(f"ERROR: {rows}", file=sys.stderr)
        return 1
    if not rows:
        print(
            f"ERROR: no rows of import {batch} in {t.namespace} under agent {t.agent}",
            file=sys.stderr,
        )
        return 3
    counts = dict.fromkeys(("removed", "withdrawn", "restored", "kept", "failed"), 0)
    keys = {str(r.get("memory_key")) for r in rows}
    for row in sorted(rows, key=lambda r: str(r.get("memory_key"))):
        done, detail = _undo_row(call, t, row, batch, keys, apply)
        counts[done] += 1
        sep = " " if done == "restored" else " — "
        print(f"  {done:<10} {row['memory_key']}" + (f"{sep}{detail}" if detail else ""))
    summary = ", ".join(f"{counts[k]} {k}" for k in ("removed", "withdrawn", "restored", "kept"))
    failed = f", {counts['failed']} failed" if counts["failed"] else ""
    print(f"Undo of {batch}: {summary}{failed}.")
    if counts["removed"] + counts["withdrawn"]:
        # memory.delete_version records the text it removes as refused.
        when = "Loom now refuses" if apply else "With --apply, Loom then refuses"
        print(
            f"{when} the removed text: a later import lists these notes as deleted, "
            "and with --include-deleted writes one again once its text no longer holds what "
            "was removed."
        )
    return 1 if counts["failed"] else 0


# ---- the command -------------------------------------------------------------------------


@run_notes()
def cmd_import_native_memory(args: argparse.Namespace) -> int:
    status = StatusLine()
    try:
        if args.undo and (
            args.project or args.include_personal or args.include_off_record or args.include_deleted
        ):
            print("ERROR: --undo takes no --project or --include-* flag", file=sys.stderr)
            return 2
        if args.undo and not BATCH_RE.match(args.undo):
            print("ERROR: --undo takes a batch id like imp_0123456789abcdef", file=sys.stderr)
            return 2
        token, source = connect(args)
        if refused_for_agent(source):
            return 2
        if not token:
            print(no_token(args), file=sys.stderr)
            return 2
        t = _target(args, token)
        call = OpCaller(t.base, token)
        if args.undo:
            return run_undo(t, call, args.undo, apply=not args.dry_run)
        return _import(args, t, call, status)
    finally:
        status.clear()


def _add_native_import_parser(sub: Any) -> None:
    p = sub.add_parser(
        "import-native-memory",
        help=(
            "Import Claude Code auto memory notes or Codex memories into Loom: listed unless "
            "--apply; a re-import writes what changed; --undo removes one import."
        ),
    )
    p.add_argument("--client", required=True, choices=CLIENTS, help="whose native memory")
    p.add_argument(
        "--project",
        default=None,
        help="the project whose notes to import (default: the git checkout of this directory)",
    )
    p.add_argument(
        "--include-personal",
        action="store_true",
        help="also import notes about you where others can read them",
    )
    p.add_argument(
        "--include-off-record",
        action="store_true",
        help="also import notes an off-the-record session may have written",
    )
    p.add_argument(
        "--include-deleted",
        action="store_true",
        help="also write notes whose key was deleted in Loom, once their text no longer holds "
        "the deleted text; the dry run lists them",
    )
    p.add_argument(
        "--undo",
        default=None,
        metavar="BATCH",
        help="remove what the import with this batch id (imp_…) wrote",
    )
    p.add_argument("--org", default="", help="default: the token's org")
    p.add_argument(
        "--namespace",
        default="",
        help="default: where the plugin hooks write: under LOOM_PROJECT_SCOPE=namespace the "
        "project's own (LOOM_PROJECT_NAME as given, else the checkout's name lowercased with "
        "each run of other characters one hyphen), else LOOM_NAMESPACE, "
        "~/.loom/config.json, the token's saves_to, its first namespace, coding",
    )
    p.add_argument(
        "--agent",
        default="",
        help="default: LOOM_AGENT, ~/.loom/config.json agent, else the client id",
    )
    add_client_options(p)
    add_apply_flags(p, writes="write the entries, or with --undo remove the import's rows")
    p.set_defaults(func=cmd_import_native_memory)
