"""Post each finished Loom task's result to the GitHub or Linear issue its `origin` names.

Loom announces an inbox's task events, by a signed webhook notice (`--listen PORT`)
or to a `task.updates` long poll (`--poll`). This process reads each finished task
with a Loom token, and posts one comment with the team's own GitHub token
(`GITHUB_TOKEN`) or Linear API key (`LINEAR_API_KEY`). Loom holds neither. A task's
poster sets its `origin`, so the process comments only in the GitHub repositories
(`--repo`) and Linear teams (`--linear-team`) it is given.

Every finished event is queued under its (inbox, seq) key in a SQLite file before
anything is posted, and the posts are made from that queue. A notice Loom sends
again, or a batch that grew while Loom retried it, queues each event once. The file
must outlive the process, and one process uses it. The guide:
docs/guides/post-task-results.md.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal, NamedTuple

import httpx
from loom import Agent, BackendUnavailable, LoomError

log = logging.getLogger("task_result_receiver")

FINISHED = frozenset({"done", "failed", "wont_do"})
DISCLOSURES = ("public_ok", "internal", "confidential")  # least to most sensitive
WORDS = {"done": "done", "failed": "failed", "wont_do": "won't do"}
TOKENS = {"github": "GITHUB_TOKEN", "linear": "LINEAR_API_KEY"}
TEXT_LIMIT = 1_000  # characters of the outcome and of the reason a comment quotes
MAX_TRIES = 6  # a post that failed this often is left as `failed`, with an error logged
RETRY_SECONDS = 60  # the wait after a failed post, doubled after each later one
DRAIN_SECONDS = 10  # webhook mode posts at least this often, and at once on a notice
# An event takes at most about 155 bytes of a notice: the default batch of 200 events is
# about 30 KB, and this holds about 6,700.
MAX_NOTICE_BYTES = 1 << 20
POLL_LIMIT = 1_000  # the most events one `task.updates` call returns
# A task's `updated_at` is in whole seconds on Loom's clock, so "finished before the
# receiver first saw its inbox" allows this much for the rounding and for clock skew.
HISTORY_GRACE_SECONDS = 300

# The owner and repository go into an API path, so they take GitHub's own name characters
# only, and a repository is never `.` or `..`: a `?`, `#`, `%` or dot segment would move
# the post to another path.
_GITHUB = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+/(?!\.\.?/)[A-Za-z0-9._-]+)"
    r"/(?:issues|pull)/(\d+)(?:[/?#]|$)"
)
_LINEAR = re.compile(r"https://linear\.app/[^/\s]+/issue/([A-Z][A-Z0-9]*-\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class Target:
    host: Literal["github", "linear"]
    ref: str  # "owner/repo" or "ENG-123"
    number: int = 0  # GitHub issue or pull request number

    def __str__(self) -> str:
        return f"github {self.ref}#{self.number}" if self.host == "github" else f"linear {self.ref}"


@dataclass(frozen=True)
class Allow:
    """Where the team's token may comment: GitHub repositories (`owner/name`, or
    `owner/*` for all of an owner's) and Linear team keys (`ENG`). A task's poster sets
    its `origin`, so this list, not the task, decides where the token writes."""

    repos: frozenset[str] = frozenset()  # lower case: GitHub ignores the case of names
    teams: frozenset[str] = frozenset()

    def __contains__(self, to: Target) -> bool:
        if to.host == "linear":
            return to.ref.partition("-")[0] in self.teams
        ref = to.ref.lower()
        return ref in self.repos or f"{ref.partition('/')[0]}/*" in self.repos


class Pending(NamedTuple):
    inbox: str
    seq: int
    task_id: str
    status: str


class NotPosted(Exception):
    """The tracker answered without creating the comment."""


class Skip(Exception):
    """Why an event is not posted."""


def _key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        return base64.b64decode("".join(secret[len("whsec_") :].split()), validate=True)
    return secret.encode()


def verify(
    secret: str, headers: Mapping[str, str], body: bytes, *, now: int, tolerance_s: int = 300
) -> bool:
    """Standard Webhooks: an HMAC-SHA256 over "{webhook-id}.{webhook-timestamp}." and the
    body, base64, matching any `v1,<sig>` of the space-separated `webhook-signature`
    (`headers` keyed by lower-case names). A `whsec_` secret is base64 (whitespace
    dropped), any other its UTF-8 text. A timestamp more than `tolerance_s` from `now`
    is refused, so a recorded notice cannot be replayed later."""
    msg_id = headers.get("webhook-id") or ""
    stamp = headers.get("webhook-timestamp") or ""
    signatures = headers.get("webhook-signature") or ""
    # `int` refuses a string of over 4,300 digits; a Unix time in seconds has 10.
    if not (msg_id and signatures and len(stamp) <= 12 and stamp.isascii() and stamp.isdigit()):
        return False
    if abs(now - int(stamp)) > tolerance_s:
        return False
    digest = hmac.new(_key(secret), f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256)
    expected = base64.b64encode(digest.digest())
    return any(
        version == "v1" and hmac.compare_digest(sig.encode(), expected)
        for version, _, sig in (s.partition(",") for s in signatures.split())
    )


def target(origin: str) -> Target | None:
    """The GitHub issue or pull request, or the Linear issue, that `origin` names; None
    for any other value, an `http://` address included."""
    if m := _GITHUB.match(origin):
        return Target("github", m[1], int(m[2]))
    if m := _LINEAR.match(origin):
        return Target("linear", m[1])
    return None


def comment(task: Mapping[str, Any], status: str, seq: int) -> str:
    """The comment for one finished event: the outcome's `summary` when it is text,
    else the outcome as JSON, and the reason a task failed or was declined. Never the
    brief. The last line names the task and the event."""
    lines = [f'Loom task "{task["title"]}" is {WORDS[status]}.']
    outcome = task.get("outcome") or {}
    summary = outcome.get("summary")
    if isinstance(summary, str) and summary.strip():
        lines.append(summary.strip()[:TEXT_LIMIT])
    elif outcome:
        lines.append(json.dumps(outcome, sort_keys=True, separators=(",", ":"))[:TEXT_LIMIT])
    if task.get("reason"):
        lines.append(f"Reason: {str(task['reason'])[:TEXT_LIMIT]}")
    lines.append(f"loom-task: {task['task_id']} event {seq}")
    return "\n\n".join(lines)


class Store:
    """The queue of finished events, the poll cursor and when each inbox was first
    seen, in one SQLite file. Its (inbox, seq) key is what keeps an event Loom
    announces twice from posting twice, so the file must survive restarts."""

    def __init__(self, path: Path | str) -> None:
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS pending (inbox TEXT, seq INTEGER, task_id TEXT,"
                " status TEXT, state TEXT DEFAULT 'queued', tries INTEGER DEFAULT 0,"
                " next_try REAL DEFAULT 0, PRIMARY KEY (inbox, seq))"
            )
            # Posted and skipped rows stay, for their key; `due` reads the queued ones.
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pending_due ON pending (next_try, seq)"
                " WHERE state = 'queued'"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS cursor (inbox TEXT PRIMARY KEY, seq INTEGER)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS first_seen (inbox TEXT PRIMARY KEY, at REAL)"
            )

    def close(self) -> None:
        self.db.close()

    def _see(self, inbox: str, now: float | None) -> float:
        at = time.time() if now is None else now
        self.db.execute("INSERT OR IGNORE INTO first_seen (inbox, at) VALUES (?, ?)", (inbox, at))
        return at

    def first_seen(self, inbox: str, *, now: float | None = None) -> float:
        """When this file first saw the inbox. `queue` records it at the inbox's first
        notice; for an inbox not seen yet, such as at its first poll, this records `now`.
        Loom's first notice for an inbox, and a first poll, start at the inbox's first
        event, so a task that finished well before then is history and is not posted."""
        if row := self.db.execute("SELECT at FROM first_seen WHERE inbox = ?", (inbox,)).fetchone():
            return float(row[0])
        with self.db:
            return self._see(inbox, now)

    def queue(
        self, inbox: str, events: Iterable[Mapping[str, Any]], *, now: float | None = None
    ) -> int:
        """Queue the events that finished a task; returns how many were not queued yet.
        A task declined in triage is left out: its owner never took it on, and its
        poster chose its title and `origin`. The first call for an inbox records `now`
        as when the file first saw it, whatever its events."""
        rows = [
            (inbox, int(e["seq"]), str(e["task_id"]), str(e["to_status"]))
            for e in events
            if e.get("to_status") in FINISHED
            and e.get("from_status") not in {"triage", e["to_status"]}
        ]
        with self.db:
            self._see(inbox, now)
            before = self.db.total_changes
            self.db.executemany(
                "INSERT OR IGNORE INTO pending (inbox, seq, task_id, status) VALUES (?, ?, ?, ?)",
                rows,
            )
        return self.db.total_changes - before

    def due(self, limit: int = 20, *, now: float | None = None) -> list[Pending]:
        rows = self.db.execute(
            "SELECT inbox, seq, task_id, status FROM pending"
            " WHERE state = 'queued' AND next_try <= ? ORDER BY seq LIMIT ?",
            (time.time() if now is None else now, limit),
        )
        return [Pending(*row) for row in rows]

    def mark(self, inbox: str, seq: int, state: Literal["posted", "skipped"]) -> None:
        with self.db:
            self.db.execute(
                "UPDATE pending SET state = ? WHERE inbox = ? AND seq = ?", (state, inbox, seq)
            )

    def failed(self, inbox: str, seq: int, *, now: float | None = None) -> bool:
        """Count a failed post: the event is due again after a wait that doubles with
        each try, and is left as `failed` after MAX_TRIES. Returns True when the event is
        now `failed`."""
        with self.db:
            self.db.execute(
                "UPDATE pending SET tries = tries + 1, next_try = ? + ? * (1 << tries),"
                " state = CASE WHEN tries + 1 >= ? THEN 'failed' ELSE state END"
                " WHERE inbox = ? AND seq = ?",
                (time.time() if now is None else now, RETRY_SECONDS, MAX_TRIES, inbox, seq),
            )
            (gave_up,) = self.db.execute(
                "SELECT state = 'failed' FROM pending WHERE inbox = ? AND seq = ?", (inbox, seq)
            ).fetchone()
        return bool(gave_up)

    def cursor(self, inbox: str) -> int:
        row = self.db.execute("SELECT seq FROM cursor WHERE inbox = ?", (inbox,)).fetchone()
        return int(row[0]) if row else 0

    def advance(self, inbox: str, seq: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO cursor (inbox, seq) VALUES (?, ?)", (inbox, seq)
            )


async def post_github(http: httpx.AsyncClient, t: Target, body: str, token: str) -> None:
    response = await http.post(
        f"https://api.github.com/repos/{t.ref}/issues/{t.number}/comments",
        json={"body": body},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    response.raise_for_status()


async def _linear(
    http: httpx.AsyncClient, key: str, query: str, **variables: Any
) -> dict[str, Any]:
    response = await http.post(
        "https://api.linear.app/graphql",
        json={"query": query, "variables": variables},
        headers={"Authorization": key},
    )
    response.raise_for_status()
    out = response.json()
    if out.get("errors") or not out.get("data"):
        raise NotPosted(f"Linear answered {response.status_code} with errors")
    data: dict[str, Any] = out["data"]
    return data


async def post_linear(http: httpx.AsyncClient, t: Target, body: str, key: str) -> None:
    # The comment takes the issue's id, which the issue's identifier (ENG-123) looks up.
    found = await _linear(http, key, "query($id: String!) { issue(id: $id) { id } }", id=t.ref)
    if not (found.get("issue") or {}).get("id"):
        raise NotPosted("no such Linear issue")
    made = await _linear(
        http,
        key,
        "mutation($input: CommentCreateInput!) { commentCreate(input: $input) { success } }",
        input={"issueId": found["issue"]["id"], "body": body},
    )
    if not (made.get("commentCreate") or {}).get("success"):
        raise NotPosted("Linear did not create the comment")


POSTERS: dict[str, Callable[[httpx.AsyncClient, Target, str, str], Awaitable[None]]] = {
    "github": post_github,
    "linear": post_linear,
}


def _epoch(at: str) -> float:
    when = datetime.fromisoformat(at)
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


def _destination(
    task: Mapping[str, Any],
    row: Pending,
    *,
    allow: Allow,
    max_disclosure: str,
    first_seen: float,
) -> Target:
    """The issue to post the event on. Raises Skip, with the reason, for an event it
    does not post."""
    if not task:
        raise Skip("the task is not readable with this token")
    to = target(str(task.get("origin") or ""))
    if to is None:
        raise Skip("its origin is not a GitHub or Linear issue address")
    if to not in allow:
        raise Skip(f"{to} is not in --repo or --linear-team")
    if task["status"] != row.status:
        raise Skip(f"the task is {task['status']} now")
    # A task's version is the seq of the event that last wrote it. A later one finished
    # it again after a reopen; that event has its own comment.
    if int(task["version"]) > row.seq:
        raise Skip("a later event finished it again")
    # A level this file does not know counts as above every level it does.
    if task["disclosure"] not in DISCLOSURES[: DISCLOSURES.index(max_disclosure) + 1]:
        raise Skip(f"its disclosure {task['disclosure']} is above {max_disclosure}")
    if _epoch(task["updated_at"]) < first_seen - HISTORY_GRACE_SECONDS:
        raise Skip("it finished before the receiver first saw its inbox")
    return to


def _failure(e: Exception) -> str:
    """What the log says of a failed post: the HTTP status, the tracker's refusal, or
    the error's type only. An error's text can quote the request's headers, and so the
    token: httpx refuses a token with a line break or a character outside ASCII in a
    message that holds the header."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, NotPosted):
        return str(e)
    return type(e).__name__


async def drain(
    agent: Agent,
    http: httpx.AsyncClient,
    store: Store,
    *,
    allow: Allow,
    max_disclosure: str,
    env: Mapping[str, str],
) -> int:
    """Post every queued event that is due; returns how many comments were posted.
    `env` holds the token of each host `allow` names. A post that failed, for whatever
    reason, is due again later. A Loom call that fails raises, and the event stays
    queued."""
    posted = 0
    while rows := store.due():
        for row in rows:
            task = await agent.tasks.get(row.task_id) or {}
            try:
                to = _destination(
                    task,
                    row,
                    allow=allow,
                    max_disclosure=max_disclosure,
                    first_seen=store.first_seen(row.inbox),
                )
            except Skip as why:
                store.mark(row.inbox, row.seq, "skipped")
                log.info("task %s event %d skipped: %s", row.task_id, row.seq, why)
                continue
            token = env[TOKENS[to.host]]
            try:
                await POSTERS[to.host](http, to, comment(task, row.status, row.seq), token)
            except Exception as e:  # noqa: BLE001 — one row's bad address or answer must not stop the queue
                gave_up = store.failed(row.inbox, row.seq)
                log.log(
                    logging.ERROR if gave_up else logging.WARNING,
                    "task %s event %d not posted to %s: %s; %s",
                    row.task_id,
                    row.seq,
                    to,
                    _failure(e),
                    f"gave up after {MAX_TRIES} tries" if gave_up else "tried again later",
                )
                continue
            store.mark(row.inbox, row.seq, "posted")
            posted += 1
            log.info("task %s event %d posted to %s", row.task_id, row.seq, to)
    return posted


def serve(
    port: int, secret: str, store_path: Path, on_notice: Callable[[], object]
) -> ThreadingHTTPServer:
    """An HTTP server that queues each verified notice, answers 204 and calls
    `on_notice`, or answers 401 to a notice it cannot verify. It makes no network call,
    so it answers well inside the 10 seconds Loom waits; `drain` posts."""

    class Notices(BaseHTTPRequestHandler):
        timeout = 30  # seconds a stalled client may hold its thread

        def do_POST(self) -> None:
            size = self.headers.get("content-length") or ""
            if not (size.isascii() and size.isdigit()):
                self.send_error(411)
                return
            # `int` refuses a string of over 4,300 digits: count them first.
            if len(size) > len(str(MAX_NOTICE_BYTES)) or int(size) > MAX_NOTICE_BYTES:
                self.send_error(413)
                return
            body = self.rfile.read(int(size))
            headers = {name.lower(): value for name, value in self.headers.items()}
            if not verify(secret, headers, body, now=int(time.time())):
                self.send_error(401)
                return
            notice = json.loads(body)
            if notice.get("type") == "task.inbox.events":
                with closing(Store(store_path)) as store:
                    store.queue(str(notice["inbox"]), notice["events"])
            self.send_response(204)
            self.end_headers()
            on_notice()

        def log_message(self, format: str, *args: Any) -> None:
            log.debug(format, *args)

    return ThreadingHTTPServer(("", port), Notices)


async def poll(agent: Agent, store: Store, inbox: str) -> None:
    """One long poll of the inbox's events. An event from before the receiver first
    polled the inbox is not queued, so its task is not read. The cursor moves only after
    the events are queued, so a crash in between reads them again and queues each once."""
    since = store.first_seen(inbox) - HISTORY_GRACE_SECONDS
    out = await agent.tasks.updates(
        inbox=inbox, since_seq=store.cursor(inbox), limit=POLL_LIMIT, wait_seconds=30
    )
    store.queue(inbox, (e for e in out["events"] if _epoch(e["ts"]) >= since))
    store.advance(inbox, int(out["next_seq"]))


async def _run(args: argparse.Namespace, secret: str, env: Mapping[str, str]) -> None:
    store = Store(args.db)
    allow = Allow(frozenset(args.repo), frozenset(args.linear_team))
    loop, noticed = asyncio.get_running_loop(), asyncio.Event()
    if args.listen is not None:
        server = serve(args.listen, secret, args.db, lambda: loop.call_soon_threadsafe(noticed.set))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("taking notices on port %d", args.listen)
    async with (
        Agent(args.org, args.namespace, "task-result-receiver") as agent,
        httpx.AsyncClient(timeout=30) as http,
    ):
        while True:
            try:
                if args.poll:
                    await poll(agent, store, args.inbox)
                await drain(
                    agent, http, store, allow=allow, max_disclosure=args.max_disclosure, env=env
                )
            except BackendUnavailable as e:
                log.warning("Loom did not answer (%s); trying again in %d s", e, DRAIN_SECONDS)
                await asyncio.sleep(DRAIN_SECONDS)
            if args.listen is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(noticed.wait(), DRAIN_SECONDS)
                noticed.clear()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--org", default=os.environ.get("LOOM_ORG", ""))
    ap.add_argument(
        "--namespace",
        default=os.environ.get("LOOM_NAMESPACE", ""),
        help="the inbox's owner namespace",
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen", type=int, metavar="PORT", help="take Loom's webhook notices")
    mode.add_argument("--poll", action="store_true", help="long-poll the inbox named by --inbox")
    ap.add_argument("--inbox", help="the inbox --poll reads")
    ap.add_argument(
        "--repo",
        action="append",
        default=[],
        type=str.lower,
        metavar="OWNER/NAME",
        help="a GitHub repository it may comment in, or OWNER/* for all of an owner's",
    )
    ap.add_argument(
        "--linear-team",
        action="append",
        default=[],
        type=str.upper,
        metavar="KEY",
        help="a Linear team key, such as ENG, whose issues it may comment on",
    )
    ap.add_argument("--db", type=Path, default=Path("receiver.sqlite"), help="the queue file")
    ap.add_argument(
        "--max-disclosure",
        choices=DISCLOSURES,
        default="public_ok",
        help="post tasks up to this disclosure (default public_ok: comments may be public)",
    )
    args = ap.parse_args(argv)
    secret = os.environ.get("RECEIVER_WEBHOOK_SECRET", "").strip()
    # A secret file or a CRLF env file ends a token with a line break, which no header takes.
    tokens = {name: os.environ.get(name, "").strip() for name in TOKENS.values()}
    if args.poll and not args.inbox:
        ap.error("--poll needs --inbox")
    if not (args.repo or args.linear_team):
        ap.error("name where it may comment: --repo OWNER/NAME or --linear-team KEY")
    if any(repo.count("/") != 1 for repo in args.repo):
        ap.error("--repo takes OWNER/NAME or OWNER/*")
    if args.listen is not None:
        try:
            if not _key(secret):
                ap.error("--listen needs RECEIVER_WEBHOOK_SECRET")
        except ValueError:  # binascii.Error
            ap.error("RECEIVER_WEBHOOK_SECRET starts with whsec_ and is not base64")
    # Refused at start: each post without its token would fail until the receiver gave up.
    if args.repo and not tokens["GITHUB_TOKEN"]:
        ap.error("--repo needs GITHUB_TOKEN")
    if args.linear_team and not tokens["LINEAR_API_KEY"]:
        ap.error("--linear-team needs LINEAR_API_KEY")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(_run(args, secret, tokens))
    except LoomError as e:  # a refused token or namespace: retrying changes nothing
        log.error("Loom refused the receiver: %s", e)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
