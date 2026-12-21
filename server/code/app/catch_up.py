"""code.catch_up: what merged in an area of a repository since the caller last caught up
there. The merged pull requests that touched a file, a folder or a symbol's definition
files after the caller's position (or a date, a commit or a `next_since` token), oldest
first and grouped by module, each with its stored review brief's headline and most
called changed definitions, the runs linked to it that the caller reads or sees as
presence, its decisions and a summary of those runs' checks.

A position is a read receipt (`server.memory.app.read_receipts.note_catch_up`), written
only when the call asks with `remember`; a read moves nothing. The list starts after the
pair `(merged_at, pr_number)` of the position, so a page that ends between two pull
requests merged in one second loses neither (`server.code.domain.catch_up`).

Like `code.why`, the op is gated in the handler: a repository whose code namespace the
caller cannot read answers as one that is not indexed, and a linked run in a namespace
the caller cannot read is listed as presence when the caller sees its presence
(`views_for_links`), and otherwise left out and not counted. Only stored review briefs
are read: a brief is never built on this read."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import TypeAdapter

from server.code.api.models_common import CodeDecisionRef
from server.code.api.models_history import (
    CatchUpCoverage,
    CatchUpGroup,
    CodeCatchUpInput,
    CodeCatchUpOutput,
)
from server.code.app import run_links
from server.code.app.common import (
    new_trace_run_id,
    require_code_intel,
    schedule_code_trace,
)
from server.code.app.index import gitrepo, mirrors
from server.code.app.index.review_brief import row_kind
from server.code.app.repo_scope import ReadableRepository, requested_repository
from server.code.app.spans import code_span, set_code_span_attributes, span_attrs
from server.code.app.symbol.resolve import _resolve_symbols
from server.code.app.why import ledger_start
from server.code.domain import catch_up as cu
from server.code.domain.index.remote import pr_web_url
from server.code.domain.time_window import iso_z
from server.code.store.index import CodeRepo
from server.core.datetimes import naive_utc_now_seconds as _now
from server.core.errors import ValidationError
from server.identity.app.policy_gate import gate_row
from server.memory.app.code_plane_reads import PER_PATH_ROWS, decisions_for_paths
from server.memory.app.read_receipts import catch_up_watermark, note_catch_up
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.settings import settings
from server.tasks.api.models_run import LinkedRun
from server.tasks.app.linked_runs import LinkedViews

logger = logging.getLogger(__name__)

_OP = cu.OP
# The bounds of one answer, not settings, as code.why keeps its own: the runs listed for
# one pull request and in all, the runs whose newest decisions are read and how many of
# each, the decisions one pull request lists, the files whose linked decisions are read
# (those the most listed pull requests changed first), the changed definitions and the
# check names one pull request lists, and the definition files of a symbol.
_RUNS_PER_PR = 5
_RUNS = 200
_DECISION_RUNS = 40
_DECISIONS_PER_RUN = 5
_DECISIONS = 5
_DECISION_PATHS = 20
# Every row the files' reads can return, so all of them are served: the cap is a pull
# request's (`_DECISIONS`), over the rows linked to its own files.
_PATH_ROWS = _DECISION_PATHS * PER_PATH_ROWS
_CALLERS = 10
_CHECK_NAMES = 10
_SYMBOL_FILES = 20
# What the optional reads leave of the op's budget: the answer's assembly and the
# position's insert.
# not a setting: a share of the op's budget, which is the knob
_MARGIN_S = 0.3
_GROUPS = TypeAdapter(list[CatchUpGroup])
# The parts `views_for_links` leaves out, as this answer names them: its own
# `decisions_unread` is the runs' decisions, apart from the files' decisions.
_RUN_CAUSES = {"decisions_cut": "run_decisions_cut", "decisions_unread": "run_decisions_unread"}
# The parts of a run this answer lists at the pull request instead (goal form).
_RUN_PARTS_LISTED_AT_PR = {"checks": None, "decisions": None}
_FAILED = frozenset({"fail", "error"})
Resolved = Literal["receipt", "date", "commit", "default"]


async def handle_code_catch_up(input: CodeCatchUpInput) -> CodeCatchUpOutput:
    require_code_intel()
    started = time.monotonic()
    since, until = cu.parse_since(input.since), cu.parse_until(input.until)
    org, target = await requested_repository(input)
    now = _now()
    out = CodeCatchUpOutput(
        since_at=iso_z(cu.default_since(now)),
        until_at=iso_z(now),
        coverage=CatchUpCoverage(
            pr_history="on" if settings.code_pr_history_enabled else "off",
            indexed=target is not None,
            receipts="on" if settings.read_receipts_enabled else "off",
        ),
        remember_cause="nothing_returned" if input.remember else "not_requested",
    )
    if target is None:
        # Nothing about the repository: an unknown one, an unread registry and one the
        # caller cannot read answer alike.
        return out
    await gate_row("code.catch_up")
    # The scope is checked after the repository answers, so it never changes that answer.
    kind, scope = _scope(input)
    out.repo, out.namespace = target.repository.name, target.namespace
    out.trace_run_id = new_trace_run_id()
    key = cu.scope_key(kind, scope)
    if not settings.code_pr_history_enabled:
        return _traced(out, input, org, key, [], [], started)
    repo = CodeRepo()
    # Three reads that need nothing of each other; a refused commit cancels the others.
    try:
        async with asyncio.TaskGroup() as tg:
            starting = tg.create_task(_since(org, target, key, since, now))
            ending = tg.create_task(_until(target, until))
            scoping = tg.create_task(_scope_paths(repo, org, target.namespace, kind, scope))
    except ExceptionGroup as eg:
        raise eg.exceptions[0] from None
    since_at, since_pr, out.since_resolved = starting.result()
    until_at = ending.result()
    paths, dirs, files_cut = scoping.result()
    out.since_at, out.until_at = iso_z(since_at), iso_z(until_at or now)
    rows: list[dict[str, Any]] = []
    if paths or dirs:
        with code_span("catch_up.prs") as sp:
            rows = await repo.prs_merged_after(
                org,
                target.namespace,
                paths=paths,
                dirs=dirs,
                since_at=since_at,
                since_pr=since_pr,
                until_at=until_at,
                branch=str(target.cfg.git_branch or ""),
                limit=input.limit + 1,
            )
            span_attrs(sp, results=len(rows))
    out.truncated = len(rows) > input.limit
    rows = rows[: input.limit]
    await _fill(out, repo, org, target, kind, scope, rows)
    if files_cut:
        out.causes.append("symbol_files_cut")
    if rows:
        last = rows[-1]
        if out.truncated:
            out.next_since = cu.cursor_token(last["merged_at"], last["pr_number"])
        if input.remember:
            # A list from the caller's position ends past it; one from a date or a commit
            # can end before it.
            position = cu.encode_cursor(last["merged_at"], last["pr_number"])
            out.remembered, out.remember_cause = await note_catch_up(
                input, org, target.namespace, key, position, past_kept=since.kind == "last"
            )
    # The file or folder the list read, or the symbol's definition files.
    read = paths if kind == "symbol" else [scope]
    return _traced(out, input, org, key, read, rows, started)


def _scope(input: CodeCatchUpInput) -> tuple[cu.ScopeKind, str]:
    """(kind, scope) of the one scope the call names; 422 for none, several, or a path
    or symbol that names nothing."""
    given: tuple[tuple[cu.ScopeKind, str], ...] = (
        ("path", input.path),
        ("prefix", input.prefix),
        ("symbol", input.symbol),
    )
    named = [(kind, value) for kind, value in given if value.strip()]
    if len(named) != 1:
        raise ValidationError(f"{_OP}: name exactly one of path, prefix or symbol")
    kind, value = named[0]
    scope = cu.normal_scope(kind, value)
    if not scope:
        raise ValidationError(f"{_OP}: path names a file, not the repository's root")
    return kind, scope


async def _since(
    org: str, target: ReadableRepository, key: str, since: cu.Bound, now: datetime
) -> tuple[datetime, int, Resolved]:
    """(the time and pull request the list starts after, `since_resolved`). The caller's
    position needs a read; without one the default window starts the list."""
    if since.kind == "last":
        position = await catch_up_watermark(org, target.namespace, key)
        if position:
            at, pr = cu.decode_cursor(position)
            return at, pr, "receipt"
        return cu.default_since(now), 0, "default"
    if since.kind == "commit":
        return await _commit_at(target, since.sha), cu.AFTER_SECOND, "commit"
    assert since.at is not None  # a date or a cursor names its time
    return since.at, since.pr, "date"


async def _until(target: ReadableRepository, until: cu.Bound) -> datetime | None:
    """The last merge time listed; None for the indexed head."""
    if until.kind == "commit":
        return await _commit_at(target, until.sha)
    return until.at


async def _commit_at(target: ReadableRepository, sha: str) -> datetime:
    """The commit time (naive UTC) of the commit `sha` names on the repository's mirror;
    422 when the mirror cannot be read here or does not hold it."""
    git_dir, gap = await mirrors.history_dir(target.cfg, op=_OP)
    if not git_dir:
        raise ValidationError(
            f"{_OP}: {sha} names a commit, and the repository's git mirror cannot be read "
            f"here ({gap}); pass a date"
        )
    try:
        full = await gitrepo.resolve_commit(git_dir, sha)
        seconds = await gitrepo.commit_time(git_dir, full)
    except (ValueError, gitrepo.GitError):
        raise ValidationError(
            f"{_OP}: {sha} is not a commit the repository's mirror holds; pass a date"
        ) from None
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


async def _scope_paths(
    repo: CodeRepo, org: str, ns: str, kind: cu.ScopeKind, scope: str
) -> tuple[list[str], list[str], bool]:
    """(files, folders) the list reads, and whether definition files were left out: the
    file; the folder ('' for the whole repository); or the files that define the symbol,
    at most `_SYMBOL_FILES`, none for a symbol the index does not hold."""
    if kind == "path":
        return [scope], [], False
    if kind == "prefix":
        return [], ["" if scope == "/" else scope], False
    with code_span("catch_up.resolve"):
        rows = await _resolve_symbols(repo, org, ns, symbol_id="", name=scope)
    files = list(dict.fromkeys(str(r["path"]) for r in rows if r.get("path")))
    return files[:_SYMBOL_FILES], [], len(files) > _SYMBOL_FILES


async def _optional[T](effect: str, read: Awaitable[T], deadline: float | None) -> T | None:
    """`read`'s answer, or None when it fails or runs past `deadline` (noted `effect`)."""
    try:
        async with asyncio.timeout_at(deadline):
            return await read
    except Exception as e:  # noqa: BLE001 — the list serves without this part
        degradations.partial("code_catch_up", effect, e)
        logger.warning("code.catch_up: %s: %s", effect, e)
        return None


def _deadline() -> float | None:
    """When the optional reads stop: what the op's budget leaves them; None unbounded."""
    left = request_time_left_s(_OP)
    if math.isinf(left):
        return None
    return asyncio.get_running_loop().time() + max(left - _MARGIN_S, 0.1)


async def _fill(
    out: CodeCatchUpOutput,
    repo: CodeRepo,
    org: str,
    target: ReadableRepository,
    kind: cu.ScopeKind,
    scope: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """`out`'s groups, causes and `pr_history_from`, from the optional reads made at once:
    the stored briefs, the linked runs and the decisions of the listed pull requests'
    files, and when the PR history begins. Each part that fails is left out and named."""
    deadline = _deadline()
    prs = [int(r["pr_number"]) for r in rows]
    top_paths, paths_cut = _top_paths(rows)
    start_read = _optional("ledger_unread", ledger_start(repo, org, target), deadline)
    if not rows:
        start = await start_read
        out.coverage.pr_history_from = start.date().isoformat() if start else ""
        return
    trunk = target.repository.code_namespace
    heads, views, decisions, start = await asyncio.gather(
        _optional("briefs_unread", repo.review_brief_heads(org, target.namespace, prs), deadline),
        _optional(
            "runs_unread",
            run_links.linked_runs(
                org,
                target.repository.repo_id,
                prs=prs,
                with_checks=True,
                decisions_per_run=_DECISIONS_PER_RUN,
                decision_runs=_DECISION_RUNS,
                per_pr=_RUNS_PER_PR,
                most=_RUNS,
            ),
            deadline,
        ),
        _optional(
            "decisions_unread",
            decisions_for_paths(org, trunk, top_paths, limit=_PATH_ROWS),
            deadline,
        ),
        start_read,
    )
    out.coverage.pr_history_from = start.date().isoformat() if start else ""
    runs = views or LinkedViews({}, 0, ())
    linked = _Linked.of(decisions.served if decisions is not None else [])
    causes = [
        *(["briefs_unread"] if heads is None else []),
        *(["runs_unread"] if views is None else []),
        *(_RUN_CAUSES.get(c, c) for c in runs.causes),
        *(["decisions_unread"] if decisions is None else []),
        *(["decision_paths_cut"] if paths_cut else []),
    ]
    out.causes = list(dict.fromkeys(causes))
    listed = [
        _pr(row, target, (heads or {}).get(int(row["pr_number"])), runs, linked, trunk)
        for row in rows
    ]
    modules = {int(r["pr_number"]): cu.module_of(kind, scope, r["scope_files"]) for r in rows}
    out.groups = _GROUPS.validate_python(
        [{"module": module, "prs": group} for module, group in cu.group(listed, modules)]
    )


def _top_paths(rows: Sequence[Mapping[str, Any]]) -> tuple[list[str], bool]:
    """The files of the listed pull requests whose linked decisions are read, those the
    most of them changed first, then by name; and whether files were left out."""
    counts = Counter(str(f) for r in rows for f in r["scope_files"])
    ranked = sorted(counts, key=lambda f: (-counts[f], f))
    return ranked[:_DECISION_PATHS], len(ranked) > _DECISION_PATHS


@dataclass(frozen=True, slots=True)
class _Linked:
    """The decisions read for the listed pull requests' files, in the order read, and the
    places of those linked to each file: a pull request walks its own files' rows."""

    rows: Sequence[dict[str, Any]]
    places: Mapping[str, Sequence[int]]

    @classmethod
    def of(cls, rows: Sequence[dict[str, Any]]) -> _Linked:
        places: dict[str, list[int]] = defaultdict(list)
        for place, row in enumerate(rows):
            for path in row.get("found_on") or ():
                places[str(path)].append(place)
        return cls(rows, places)

    def to(self, files: Iterable[str]) -> list[dict[str, Any]]:
        """The rows linked to any of `files`, each once, in the order read."""
        found = {place for f in files for place in self.places.get(f, ())}
        return [self.rows[place] for place in sorted(found)]


def _pr(
    row: Mapping[str, Any],
    target: ReadableRepository,
    head: Mapping[str, Any] | None,
    views: LinkedViews,
    linked: _Linked,
    trunk: str,
) -> dict[str, Any]:
    """One listed pull request as a `CatchUpPr` dict: the ledger's row, its stored brief's
    headline and changed definitions, its runs in goal form with how many the bounds left
    out, its decisions and checks."""
    number, cfg = int(row["pr_number"]), target.cfg
    runs = [LinkedRun.model_validate(run) for run in views.by_pr.get(number, ())]
    return {
        "pr_number": number,
        "title": str(row.get("title") or ""),
        "author": str(row.get("author") or ""),
        "merged_at": iso_z(row["merged_at"]),
        "url": pr_web_url(
            str(cfg.repo or ""), number, git_remote=cfg.git_remote, pr_source=cfg.pr_source
        ),
        "headline": str(head.get("symbols_note") or "") if head else "",
        "brief_stored": head is not None,
        "callers_changed": _callers(head.get("symbol_rows") if head else ""),
        "runs": [run.model_copy(update=_RUN_PARTS_LISTED_AT_PR) for run in runs],
        "runs_left_out": views.left_out.get(number, 0),
        "decisions": _decisions(linked.to(row["scope_files"]), runs, trunk),
        "checks": _checks(runs),
    }


def _callers(raw: object) -> list[dict[str, Any]]:
    """The changed definitions others call, from a stored brief's symbol rows (raw JSON):
    the most called first, then by name, at most `_CALLERS`. A row no caller reaches, and
    rows that do not parse, are left out."""
    try:
        rows = json.loads(str(raw)) if raw else []
    except ValueError:
        return []
    called = [
        (int(r.get("fan_in") or 0), str(r.get("qualified_name") or ""), str(r.get("path") or ""))
        for r in rows
        if isinstance(r, dict) and int(r.get("fan_in") or 0) > 0
    ]
    called.sort(key=lambda c: (-c[0], c[1]))
    return [
        {"symbol": symbol, "path": path, "fan_in": fan_in}
        for fan_in, symbol, path in called[:_CALLERS]
    ]


def _decisions(
    path_rows: Sequence[dict[str, Any]], runs: Sequence[LinkedRun], trunk: str
) -> list[dict[str, Any]]:
    """The decisions a pull request lists: those of the trunk code namespace linked to
    one of its files in the area (`path_rows`), then those its runs recorded
    (`run_links.run_decision_refs`), each (namespace, key) once, at most `_DECISIONS`."""
    seen: set[tuple[str, str]] = set()
    refs: list[dict[str, Any]] = []
    for d in path_rows:
        key = (trunk, str(d["memory_key"]))
        if key in seen:
            continue
        if len(refs) >= _DECISIONS:
            return refs
        seen.add(key)
        ref = CodeDecisionRef(
            memory_key=key[1],
            namespace=trunk,
            kind=row_kind(d),
            line=str(d.get("line") or "")[:300],
        )
        refs.append(ref.model_dump())
    return [*refs, *run_links.run_decision_refs(runs, seen, _DECISIONS - len(refs))]


def _checks(runs: Sequence[LinkedRun]) -> dict[str, Any]:
    """The checks of a pull request's runs: how many of each run's check names last
    passed and failed, and the names, at most `_CHECK_NAMES`."""
    summaries = [c for run in runs for c in run.checks or ()]
    names = list(dict.fromkeys(c.name for c in summaries))
    return {
        "passed": sum(1 for c in summaries if c.latest == "pass"),
        "failed": sum(1 for c in summaries if c.latest in _FAILED),
        "names": names[:_CHECK_NAMES],
    }


def _traced(
    out: CodeCatchUpOutput,
    input: CodeCatchUpInput,
    org: str,
    key: str,
    paths: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    started: float,
) -> CodeCatchUpOutput:
    """`out`, traced: the paths the list read and the pull requests it lists, never a
    run."""
    schedule_code_trace(
        org=org,
        ns=out.namespace,
        op=_OP,
        query=key,
        route="catch_up",
        returned_ids=[f"pr:{int(r['pr_number'])}" for r in rows],
        returned_paths=list(paths),
        returned_scores=[],
        top_k=input.limit,
        tokens_returned=0,
        abstain=not rows,
        retrieval_risk="low",
        embedding_model="",
        started_monotonic=started,
        trace_run_id=out.trace_run_id,
        consumer=input.consumer,
        agent=input.agent,
        user_id=input.user_id,
    )
    set_code_span_attributes(route="catch_up", results=len(rows), consumer=input.consumer)
    return out
