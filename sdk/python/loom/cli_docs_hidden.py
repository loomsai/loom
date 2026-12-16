"""`loom docs recheck-hidden`: documents re-extracted from their stored originals to check
them for hidden text."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from collections import Counter, deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.cli_docs import EXIT_NEGATIVE, EXIT_OK, add_command, say, warn
from loom.cli_output import notes, print_note_lines
from loom.errors import AuthInsufficient, NotAppliedError, NotFound, Overloaded, PreconditionFailed
from loom.errors import ValidationError as LoomValidationError

if TYPE_CHECKING:
    from loom.agent import Agent

DESCRIPTION = """Re-extract documents from their stored originals to check them for hidden
text (white text, hidden runs, invisible PDF text): the DOCX, HTML and PDF documents Loom
extracted before its extractor checked for it, or through one that does not. Without
--apply it prints how many are not checked in each namespace. Not `loom reextract`, which
replays memory evidence into another namespace.

With --namespace it acts in that namespace; without, in every namespace of the org you
can write in. --resume continues a run that stopped, from ~/.loom/recheck-hidden/. With
--json it prints one JSON object per namespace, its counts or with --apply its outcomes,
and every other line on standard error.

Exit 0 when every document was checked, left as it is because its text changed, has no
stored original or was deleted since it was listed; 1 when a call or a job failed or a
count could not be read; 2 when it could not run or the server does not support it."""

_IN_FLIGHT = 4  # not a flag: jobs queued at once, so one caller never floods the queue
_POLL_S = 2.0  # not a flag: between two reads of the open jobs
_POLLS_MAX = 900  # not a flag: a job still open after half an hour of polls is failed here
_PAGE = 500  # not a flag: the list page the not-checked documents are read in
_PROGRESS_EVERY = 20  # not a flag: documents between two progress lines
PROGRESS_DIR = Path.home() / ".loom" / "recheck-hidden"
_OPEN = frozenset({"pending", "processing"})
_OUTCOMES = ("checked", "text_changed", "no_original", "gone", "conflict", "failed")


def add_parser(actions: Any, common: argparse.ArgumentParser) -> None:
    p = add_command(
        actions,
        common,
        "recheck-hidden",
        "re-extract documents from their stored originals to check them for hidden text",
        description=DESCRIPTION,
    )
    p.add_argument("--apply", action="store_true", help="queue the rechecks (default: count)")
    p.add_argument("--resume", action="store_true", help="continue the last run's progress file")


def _say(args: argparse.Namespace, key: str, /, **fields: object) -> None:
    """A line that is not a namespace's answer: on standard error under --json."""
    (warn if args.json else say)(key, **fields)


class _Progress:
    """What a run did, one entry per document, written after each change (0600, replaced
    atomically): `--resume` skips the finished documents and polls the open jobs."""

    def __init__(self, path: Path, entries: list[dict[str, str]]) -> None:
        self.path = path
        self.entries = {(e["namespace"], e["source_uri"]): e for e in entries}

    @classmethod
    def open(cls, args: argparse.Namespace, org: str) -> _Progress:
        path = PROGRESS_DIR / f"{org}.json"
        if args.resume and path.exists():
            return cls(path, json.loads(path.read_text()))
        if path.exists():
            _say(args, "cli.hidden.replaced")
        return cls(path, [])

    def of(self, namespace: str) -> list[dict[str, str]]:
        return [e for (ns, _), e in self.entries.items() if ns == namespace]

    def record(self, namespace: str, uri: str, ingestion_id: str, outcome: str) -> None:
        self.entries[(namespace, uri)] = {
            "namespace": namespace,
            "source_uri": uri,
            "ingestion_id": ingestion_id,
            "outcome": outcome,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".recheck-")
        with os.fdopen(fd, "w") as f:  # mkstemp creates it 0600
            json.dump(list(self.entries.values()), f)
        os.replace(tmp, self.path)


async def run_recheck(args: argparse.Namespace, agent: Agent) -> int:
    """Count the documents not checked for hidden text, or with --apply recheck them.
    Then, once each, what the answers the counts were read from say they are missing:
    the object --json prints for a namespace is built here and holds neither key."""
    namespaces = await _namespaces(args, agent)
    said: list[str] = []
    if not args.apply:
        counted = [await _count(args, agent, ns, said) for ns in namespaces]
        _say(args, "cli.hidden.effect")
        print_note_lines(said)
        return EXIT_OK if all(counted) else EXIT_NEGATIVE
    progress = _Progress.open(args, agent.org)
    failed = False
    for ns in namespaces:
        try:
            outcomes = await _apply(args, agent, ns, progress)
        except AuthInsufficient as e:
            _say(args, "cli.hidden.skipped", namespace=ns, message=e.detail.get("message") or e)
            continue
        failed = failed or bool(outcomes["failed"] or outcomes["conflict"])
        if args.json:
            print(json.dumps({"namespace": ns, **outcomes}))
        failed = not await _left(args, agent, ns, outcomes["text_changed"], said) or failed
    print_note_lines(said)
    return EXIT_NEGATIVE if failed else EXIT_OK


async def _namespaces(args: argparse.Namespace, agent: Agent) -> list[str]:
    """`--namespace`, else every namespace of the org the caller can write in, or holds by
    its token alone (tried; a refusal skips it)."""
    if args.namespace:
        return [args.namespace]
    rows = (await agent.call("namespace.list_mine", {})).get("rows") or []
    return sorted(
        {
            r["namespace"]
            for r in rows
            if r.get("status") == "active" and r.get("role") in ("writer", "admin", "jwt")
        }
    )


async def _not_checked(
    args: argparse.Namespace, agent: Agent, namespace: str, said: list[str]
) -> tuple[int, int] | bool:
    """(not checked, of those without a stored original) in `namespace`; True when the
    namespace is skipped (refused), False when the server could not count them, each said.
    A server without the counts answers no `hidden_text` section. The notes of the answer
    read join `said`."""
    try:
        answer = await agent.call("knowledge.inspect", {"namespace": namespace, "sample_limit": 0})
    except AuthInsufficient as e:
        _say(args, "cli.hidden.skipped", namespace=namespace, message=e.detail.get("message") or e)
        return True
    totals = answer.get("hidden_text")
    if totals is None:
        raise NotAppliedError("", ("hidden_text",))
    said += notes(answer)
    n, k = totals.get("not_checked"), totals.get("not_checked_no_original")
    if n is None or k is None:  # the server's read failed: no count, never a zero
        _say(args, "cli.hidden.unread", namespace=namespace)
        return False
    return int(n), int(k)


async def _count(args: argparse.Namespace, agent: Agent, namespace: str, said: list[str]) -> bool:
    """Print `namespace`'s not-checked count, under --json as its JSON object; False when it
    could not be read."""
    counts = await _not_checked(args, agent, namespace, said)
    if not isinstance(counts, tuple):
        return counts
    n, k = counts
    if args.json:
        print(json.dumps({"namespace": namespace, "not_checked": n, "not_checked_no_original": k}))
    else:
        say("cli.hidden.counts", namespace=namespace, n=n, m=n - k, k=k)
    return True


async def _left(
    args: argparse.Namespace, agent: Agent, namespace: str, text_changed: int, said: list[str]
) -> bool:
    """Print what a run left not checked in `namespace`; False when it could not be read."""
    counts = await _not_checked(args, agent, namespace, said)
    if isinstance(counts, tuple):
        n, k = counts
        _say(args, "cli.hidden.left", namespace=namespace, n=n, k=k, t=text_changed)
        return True
    return counts


async def _to_recheck(agent: Agent, namespace: str) -> list[str]:
    """The not-checked documents of `namespace` with a stored original, every page read
    before a job is queued: a checked document leaves the listing."""
    uris: list[str] = []
    cursor: str | None = None
    while True:
        body: dict[str, Any] = {
            "namespace": namespace,
            "hidden_not_checked": True,
            "fields": ["source_uri", "has_blob"],
            "limit": _PAGE,
            **({"cursor": cursor} if cursor else {}),
        }
        page = await agent.call("knowledge.list", body)
        uris += [r["source_uri"] for r in page.get("rows") or [] if r.get("has_blob")]
        cursor = page.get("next_cursor")
        if not cursor:
            return uris


async def _queue(agent: Agent, namespace: str, uri: str) -> tuple[str, str]:
    """(ingestion_id, '') of the recheck job queued for `uri`, or ('', outcome) when the
    server refused it, `gone` for a document deleted since it was listed. A server that
    does not take the recheck ends the run."""
    try:
        job = await agent.call(
            "knowledge.ingest", {"namespace": namespace, "source_uri": uri, "recheck_hidden": True}
        )
    except PreconditionFailed:
        return "", "no_original"
    except NotFound:
        return "", "gone"
    except LoomValidationError as e:
        if _needs_upload(e):
            raise NotAppliedError("", ("recheck_hidden",)) from e
        return "", "failed"
    except Overloaded as e:
        if e.detail.get("reason") == "rollout_incomplete":
            raise NotAppliedError("", ("recheck_hidden",)) from e
        raise
    return str(job["ingestion_id"]), ""


def _needs_upload(e: LoomValidationError) -> bool:
    """Whether a 422 is a build's that requires `upload_id`: one that has no recheck."""
    return any(
        err.get("type") == "missing" and err.get("loc") == ["upload_id"]
        for err in e.detail.get("errors") or ()
    )


def _outcome(status: dict[str, Any]) -> str:
    if status.get("state") == "ready" or status.get("state") == "partial":
        return "checked"
    code = str(status.get("error_code") or "")
    return {"text_changed": "text_changed", "revision_conflict": "conflict"}.get(code, "failed")


async def _apply(
    args: argparse.Namespace, agent: Agent, namespace: str, progress: _Progress
) -> Counter[str]:
    """Recheck the not-checked documents of `namespace`, at most `_IN_FLIGHT` jobs open at
    once; the outcomes counted."""
    outcomes: Counter[str] = Counter({o: 0 for o in _OUTCOMES})
    earlier = progress.of(namespace)
    opened = {e["ingestion_id"]: e["source_uri"] for e in earlier if e["outcome"] == "queued"}
    seen = {e["source_uri"] for e in earlier}
    queue = deque(u for u in await _to_recheck(agent, namespace) if u not in seen)
    polls: Counter[str] = Counter()
    done = 0

    def finish(uri: str, job: str, outcome: str) -> None:
        nonlocal done
        progress.record(namespace, uri, job, outcome)
        outcomes[outcome] += 1
        done += 1
        if done % _PROGRESS_EVERY == 0:
            _say(args, "cli.hidden.progress", namespace=namespace, done=done, **outcomes)

    while queue or opened:
        while queue and len(opened) < _IN_FLIGHT:
            uri = queue.popleft()
            job, refused = await _queue(agent, namespace, uri)
            if refused:
                finish(uri, "", refused)
                continue
            opened[job] = uri
            progress.record(namespace, uri, job, "queued")
        await asyncio.sleep(_POLL_S)
        for job, uri in list(opened.items()):
            status = await agent.call(
                "knowledge.ingest_status", {"namespace": namespace, "ingestion_id": job}
            )
            polls[job] += 1
            if status.get("state") in _OPEN and polls[job] < _POLLS_MAX:
                continue
            del opened[job]
            finish(uri, job, "failed" if status.get("state") in _OPEN else _outcome(status))
    _say(args, "cli.hidden.progress", namespace=namespace, done=done, **outcomes)
    return outcomes
