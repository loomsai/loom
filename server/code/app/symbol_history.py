"""code.symbol_history: the regression history of one function, assembled at read time from
the PR record and the tracker record.

Resolve the symbol (name, `path:symbol`, `path:line`, or symbol_id) to its definition; read
the merged PRs that touched its file (with linked issues, reverts and inline review comments
inside the span); when the tracker namespace bound to this code namespace admits the current
principal, ask it which of those PRs' diffs actually name the function, their test presence,
CI result and first release, the issues traced back to them, and the open issues that name
the function now. Without a tracker, the answer is the file-level floor and says so.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, cast

from server.code.api.models_history import CodeSymbolHistoryOutput
from server.code.app.common import (
    new_trace_run_id,
    require_code_intel,
    resolve_code_identity,
    schedule_code_trace,
)
from server.code.app.spans import code_span, set_code_span_attributes
from server.code.domain.index import symbol_history as sh
from server.code.domain.time_window import iso_z, parse_when
from server.code.store.index import CodeRepo
from server.core.datetimes import fits_datetime_column, to_naive_utc
from server.core.errors import ValidationError
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import bisect as bi

logger = logging.getLogger(__name__)

_COMMENT_WINDOW = 120


def _before_of(raw: str) -> datetime | None:
    """The `before` input as naive UTC (`time_window`'s forms) in whole seconds, as the SQL
    bind applies it; None when unset."""
    when = parse_when(raw)
    if when is None:
        return None
    if not fits_datetime_column(when):
        raise ValidationError(f"{raw!r} is outside 1970-2106", code="BAD_TIME")
    return when.replace(microsecond=0)


async def _tracker_side(
    org: str,
    ns: str,
    pr_numbers: list[int],
    frames: list[str],
    path: str = "",
    before: datetime | None = None,
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str, bool]:
    """(pr facts, edges, open issues naming the frames, qa namespace, ok).
    Unbound → ({}, [], [], "", False); unavailable → the same with the
    namespace named, so the caller can say `tracker_unavailable`. With `before`, no open
    issues or incidents: those are today's."""
    from server.tracker.app.binding import authorized_tracker_namespace
    from server.tracker.app.source import tracker_source
    from server.tracker.domain.errors import TrackerUnavailable

    tracker_ns = await authorized_tracker_namespace(org, ns, hides_answer=False)
    if not tracker_ns:
        return {}, [], [], "", False
    source = tracker_source(org, tracker_ns)
    try:
        facts, issues = await asyncio.gather(
            source.prs_facts(org, tracker_ns, pr_numbers, names=frames),
            source.open_issues_naming(org, tracker_ns, frames, limit=5)
            if frames and before is None
            else _empty(),
        )
        refs = [f"{f['repo']}#{n}" for n, f in facts.items() if f.get("repo")]
        edges = (
            await source.edges_from(org, tracker_ns, refs, ["fixes", "caused_by"]) if refs else []
        )
        # Production incidents whose crashing frame sits in the symbol's file: the restricted
        # namespace's contribution.
        cfg = getattr(source, "cfg", None)
        if path and before is None and cfg is not None and getattr(cfg, "restricted", False):
            incidents = await source.incidents_in_area(
                org, tracker_ns, path_prefix=path, days=365, limit=5
            )
            issues = [*incidents, *issues]
    except TrackerUnavailable as e:
        degradations.partial("tracker", "symbol_facts_unread", e)  # beside tracker_unavailable
        logger.info("symbol_history: qa unavailable on %s (%s)", tracker_ns, e)
        return {}, [], [], tracker_ns, False
    return facts, edges, issues, tracker_ns, True


async def _links_before(
    repo: CodeRepo, org: str, ns: str, edges: list[dict[str, Any]], before: datetime | None
) -> tuple[list[dict[str, Any]], bool]:
    """(edges, ok): every edge without `before`; with it, the PR's fixes and the issues of
    its repository traced to it that the items sync has opened before it, of the first 64
    numbers. ok is False when the opening times were not read: no traced issue is kept."""
    if before is None:
        return edges, True
    traced = [e for e in edges if _traced(e) and _same_repo(e)]
    ok = True
    opened: dict[int, dict[str, Any]] = {}
    numbers = sorted({sh.ref_number(e["dst_ref"]) for e in traced})
    if numbers:
        try:
            opened = await repo.items_by_number(org, ns, numbers, within_head=False)
        except Exception as e:  # noqa: BLE001 — an unread issue time drops only its links
            degradations.partial("code_index", "issue_times_unread", e)
            logger.info("symbol_history: issue opening times read failed: %s", e)
            ok = False

    def opened_before(e: dict[str, Any]) -> bool:
        at = (opened.get(sh.ref_number(e["dst_ref"])) or {}).get("opened_at")
        return isinstance(at, datetime) and to_naive_utc(at) < before

    fixes = [e for e in edges if e.get("rel_type") == "fixes" and e.get("direction") == "out"]
    return fixes + [e for e in traced if opened_before(e)], ok


def _traced(edge: dict[str, Any]) -> bool:
    """An issue traced to the PR: the only `caused_by` edge the record counts."""
    return edge.get("rel_type") == "caused_by" and edge.get("direction") == "in"


def _same_repo(edge: dict[str, Any]) -> bool:
    return str(edge.get("src_ref")).partition("#")[0] == str(edge.get("dst_ref")).partition("#")[0]


async def _empty() -> list[Any]:
    return []


def _ambiguous_answer(seeds: list[dict[str, Any]]) -> Any:
    """The code.callers answer for a name that names several definitions: no history is
    read (picking one would attach another definition's PRs), `candidates` say which.
    Several rows of ONE definition (tiers, declaration + definition, a registration's
    methods) are not an ambiguity. None = proceed."""
    from server.code.app.index.symbol_forms import resolved_by_of

    distinct = list(dict.fromkeys(str(r.get("qualified_name") or "") for r in seeds))
    if len(distinct) <= 1 or resolved_by_of(seeds) == "registration":
        return None
    return CodeSymbolHistoryOutput(
        verdict=sh.UNKNOWN,
        causes=["symbol_ambiguous"],
        ambiguous=True,
        candidates=distinct[:20],
        summary={
            "note": f"the name resolves to {len(distinct)} distinct definitions; qualify it "
            "(Class::method) or pass symbol_id"
        },
    )


async def handle_code_symbol_history(input: Any) -> Any:
    from server.code.app.symbol import _resolve_symbols

    require_code_intel()
    started = time.monotonic()
    org, ns = resolve_code_identity(input.org, input.namespace)
    if not (input.name.strip() or input.symbol_id.strip()):
        # Checked after the gate, so a refused principal never learns the input shape.
        raise ValidationError("name or symbol_id is required")
    before = _before_of(input.before)
    repo = CodeRepo()
    with code_span("symbol_history.resolve"):
        seeds = await _resolve_symbols(repo, org, ns, symbol_id=input.symbol_id, name=input.name)
    ambiguous = _ambiguous_answer(seeds)
    if ambiguous is not None:
        return ambiguous
    seed = seeds[0] if seeds else None
    if seed is None:
        return CodeSymbolHistoryOutput(
            verdict=sh.UNKNOWN,
            causes=["symbol_unresolved"],
            symbol={},
            prs=[],
            summary={"note": "the symbol did not resolve in this index."},
        )
    path = str(seed.get("path") or "")
    qname = str(seed.get("qualified_name") or "")
    span = (int(seed.get("start_line") or 0), int(seed.get("end_line") or 0))
    frames = bi.frame_names([qname]) if qname else []
    with code_span("symbol_history.loom", seeds=1):
        prs, comments = await asyncio.gather(
            repo.pr_history_for(org, ns, paths=[path], limit=sh.PR_WINDOW, before=before),
            repo.review_comments_for(
                org, ns, [path], limit=_COMMENT_WINDOW, humans_only=True, before=before
            ),
        )
    pr_numbers = [int(r.get("pr_number") or 0) for r in prs]
    linked = sorted({int(x) for r in prs for x in (r.get("linked_issues") or []) if int(x) > 0})
    with code_span("symbol_history.facts", seeds=len(pr_numbers)):
        gathered = await asyncio.gather(
            repo.items_by_number(org, ns, linked[:64]) if linked else _empty_dict(),
            _tracker_side(org, ns, pr_numbers, frames, path, before),
            return_exceptions=True,
        )
    issue_facts: dict[int, dict[str, Any]] = {}
    if isinstance(gathered[0], BaseException):
        degradations.partial("code_index", "issue_facts_unread", gathered[0])
        logger.info("symbol_history: linked issues read failed (open): %s", gathered[0])
    else:
        issue_facts = cast(dict[int, dict[str, Any]], gathered[0])
    if isinstance(gathered[1], BaseException):
        degradations.partial("tracker", "symbol_facts_unread", gathered[1])
        logger.info("symbol_history: qa side failed (open): %s", gathered[1])
        tracker_facts, tracker_edges, open_issues, tracker_ns, qa_ok = {}, [], [], "", False
        # a side that raised did not say which namespace it read: unavailable all the same
        tracker_unavailable = True
    else:
        tracker_facts, tracker_edges, open_issues, tracker_ns, qa_ok = gathered[1]
        tracker_unavailable = bool(tracker_ns) and not qa_ok
    tracker_edges, times_ok = await _links_before(repo, org, ns, tracker_edges, before)
    rows = sh.build_rows(
        prs,
        issue_facts={k: _issue_view(v) for k, v in issue_facts.items()},
        comments=comments,
        span=span,
        tracker_facts=tracker_facts,
        tracker_edges=tracker_edges,
        frames=frames,
    )
    summary = sh.summarize(rows, window_prs=sh.PR_WINDOW, open_issues=len(open_issues), qa_ok=qa_ok)
    verdict, causes = sh.verdict_of(rows, resolved=True)
    if tracker_unavailable:
        causes = [*causes, "tracker_unavailable"]
    if not times_ok:
        causes = [*causes, "issue_times_unread"]
    span_comments = [
        {
            "pr_number": int(c.get("pr_number") or 0),
            "line": int(c.get("line") or 0),
            "author": str(c.get("author") or ""),
            "excerpt": str(c.get("body") or "")[:160],
            "at": sh._iso(c.get("comment_created_at")),
        }
        for c in comments
        if sh.in_span(int(c.get("line") or 0), span[0], span[1])
    ][:5]
    trace_run_id = new_trace_run_id()
    schedule_code_trace(
        org=org,
        ns=ns,
        op="code.symbol_history",
        query=qname or input.name or input.symbol_id,
        route="symbol_history",
        returned_ids=[f"pr:{r.pr_number}" for r in rows[: input.limit]],
        returned_paths=[path],
        returned_scores=[],
        top_k=input.limit,
        tokens_returned=0,
        abstain=verdict == sh.UNKNOWN,
        retrieval_risk="low",
        embedding_model="",
        started_monotonic=started,
        trace_run_id=trace_run_id,
        consumer=input.consumer,
        agent=input.agent,
        user_id=input.user_id,
        verdict=verdict,
    )
    set_code_span_attributes(route="symbol_history", results=len(rows), consumer=input.consumer)
    return CodeSymbolHistoryOutput(
        verdict=verdict,
        causes=causes,
        epistemic="lower_bound",
        symbol={
            "qualified_name": qname,
            "path": path,
            "start_line": span[0],
            "end_line": span[1],
            "tier": str(seed.get("tier") or ""),
        },
        prs=[r.as_dict() for r in rows[: input.limit]],
        review_comments=span_comments,
        open_issues_naming=[_open_issue_view(r) for r in open_issues[:5]],
        summary=summary,
        regression_prs=sh.regression_prs(
            rows, org=org, namespace=ns, run_templates=str(settings.code_test_gate_run_templates)
        ),
        tracker_namespace=tracker_ns,
        tracker_unavailable=tracker_unavailable,
        before=iso_z(before),
        trace_run_id=trace_run_id,
    )


async def _empty_dict() -> dict[int, dict[str, Any]]:
    return {}


def _issue_view(row: dict[str, Any]) -> dict[str, Any]:
    return {"title": str(row.get("title") or "")[:120], "state": str(row.get("state") or "")}


def _open_issue_view(r: dict[str, Any]) -> dict[str, Any]:
    if r.get("source") == "core_incident":
        return {
            "source": "core_incident",
            "source_id": str(r.get("source_id") or ""),
            "title": str(r.get("title") or "")[:120],
            "severity": str(r.get("severity") or ""),
            "error_type": str(r.get("error_type") or ""),
            "top_function": str(r.get("top_function") or ""),
            "url": str(r.get("url") or ""),
        }
    return {
        "number": int(r.get("number") or 0),
        "title": str(r.get("title") or "")[:120],
        "severity": str(r.get("severity_level") or ""),
        "component": str(r.get("primary_component") or ""),
        "bisect_outcome": str(r.get("bisect_outcome") or ""),
        "url": str(r.get("url") or ""),
    }
