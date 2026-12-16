"""The runs linked to pull requests and direct pushes, as one caller may see them: the one
builder of a `LinkedRun`, which every code answer that lists a PR's runs calls.

A link row comes from `server.code.app.run_links` (`for_prs`, `direct_for_shas`): one row
a (PR, run), its source, person, client and presence already aggregated. Each run is
tiered for the caller in the pull request's repository, under the presence its link
carries (`run_visibility.tiers`): it is listed whole to a reader of its namespace, as its
presence (`project_linked`) to the repository's presence audience, and left out for
anyone else, uncounted on the wire. A run shown as presence is read with no free text.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import TypeAdapter, ValidationError

from server.core.ch import get_client
from server.core.datetimes import iso_utc_ms
from server.memory.app.decision import decisions_for_runs
from server.observability import degradations
from server.settings import settings
from server.tasks.api.models_run import LinkedRun, RunSummary
from server.tasks.app import run_visibility
from server.tasks.domain.run_states import (
    CheckSummary,
    check_summaries,
    check_summary_views,
    coverage,
    known_presence,
    requirement_views,
)
from server.tasks.domain.run_visibility import PresenceScope, Tier, project_linked
from server.tasks.store import run_checks as checks_store
from server.tasks.store import runs as runs_store

# Slices of a pair list read at once by the run and check reads.
_CONCURRENCY = 4  # not a setting: one request's fan-out; the ClickHouse pool bounds the total
_LINKED = TypeAdapter(list[LinkedRun])
_SUMMARY = TypeAdapter(RunSummary)


@dataclass(frozen=True, slots=True)
class LinkedViews:
    """The linked runs a caller may see, by PR number (0 for direct pushes), each a
    `LinkedRun` dump, whole or as its presence; how many linked runs were left out for
    the caller (telemetry, never on the wire); why a part is missing (`checks_unread`,
    `decisions_unread`, `decisions_cut`); and, by PR, how many runs the caller sees the
    per-PR and total bounds left out (a PR with none is absent)."""

    by_pr: dict[int, list[dict[str, Any]]]
    hidden: int
    causes: tuple[str, ...]
    left_out: Mapping[int, int] = field(default_factory=dict)


Pair = tuple[str, str]
# A link: (pr_number, namespace, run_id).
Key = tuple[int, str, str]
# The tiers a linked run is listed at; a run at any other is left out, and not counted.
_LISTED = (Tier.FULL, Tier.PRESENCE)


async def views_for_links(
    org: str,
    repo_id: str,
    links: Sequence[Mapping[str, Any]],
    *,
    with_checks: bool = False,
    with_summary: bool = False,
    decisions_per_run: int = 0,
    decision_runs: int | None = None,
    per_pr: int = 5,
    most: int = 20,
) -> LinkedViews:
    """The runs `links` names in repository `repo_id` that the caller sees, at most
    `per_pr` a PR and `most` in all, kept in (PR, namespace, run) order after the runs it
    may not see are left out, so such a run never pushes a seen one out; each PR's runs
    ordered by start. A run the caller reads is listed whole, and one it sees as presence
    (`link_tiers`) with its presence fields alone, read with no free text and given no
    decisions. `with_summary` adds each run's summary and requirements with their
    coverage, `with_checks` its check summaries, and `decisions_per_run` its newest
    decisions, for the first `decision_runs` runs listed whole (all when None). The run
    rows are required: a failed read raises. A failed optional read leaves its part out
    and names it in `causes`."""
    by_key: dict[Key, Mapping[str, Any]] = {}
    for link in links:
        by_key.setdefault(link_key(link), link)
    tiers = await link_tiers(org, repo_id, by_key, scope=settings.run_presence_scope)
    kept = sorted(key for key in by_key if tiers[key] in _LISTED)
    listed = _cut(kept, per_pr=per_pr, most=most)
    hidden = len(by_key) - len(kept)
    left_out = Counter(pr for pr, _, _ in kept) - Counter(pr for pr, _, _ in listed)
    if not listed:
        return LinkedViews({}, hidden, (), left_out)
    # A run's tier is one on each of its listed links: FULL is decided by its namespace.
    tier_by_pair = {(ns, rid): tiers[(pr, ns, rid)] for pr, ns, rid in listed}
    pairs = list(tier_by_pair)
    full_pairs = [pair for pair in pairs if tier_by_pair[pair] is Tier.FULL]
    presence_pairs = [pair for pair in pairs if tier_by_pair[pair] is Tier.PRESENCE]
    ch, causes = get_client(), list[str]()
    heads = await _heads(ch, org, full_pairs, presence_pairs)
    # None when the read failed: the runs then carry no `checks`, and no requirement
    # reads as covered.
    checks: dict[Pair, list[CheckSummary]] | None = {}
    if with_checks or with_summary:
        found = await _optional(
            "checks_unread",
            causes,
            checks_store.summaries(ch, org, pairs, concurrency=_CONCURRENCY),
            None,
        )
        checks = None if found is None else check_summaries(found)
    decisions: dict[Pair, list[Any]] = {}
    if decisions_per_run > 0 and full_pairs:
        decisions = await _decisions(org, full_pairs, decisions_per_run, decision_runs, causes)
    rows: list[dict[str, Any]] = []
    for pr, ns, rid in listed:
        head = heads.get((ns, rid))
        if head is None:  # erased since it was linked
            continue
        tier = tier_by_pair[(ns, rid)]
        view = _view(
            pr,
            by_key[(pr, ns, rid)],
            head,
            tier,
            None if checks is None else checks.get((ns, rid), []),
            decisions.get((ns, rid)),
            with_checks=with_checks,
            with_summary=with_summary,
        )
        if (projected := project_linked(view, tier)) is not None:
            rows.append(projected)
    rows.sort(key=lambda r: (r["pr_number"], r["started_at"]))
    by_pr: dict[int, list[dict[str, Any]]] = {}
    for run in _LINKED.validate_python(rows):
        by_pr.setdefault(run.pr_number, []).append(run.model_dump(mode="json"))
    return LinkedViews(by_pr, hidden, tuple(causes), left_out)


def link_key(link: Mapping[str, Any]) -> Key:
    """A link row's `(pr_number, namespace, run_id)`."""
    return int(link["pr_number"]), str(link["namespace"]), str(link["run_id"])


async def link_tiers(
    org: str, repo_id: str, links: Mapping[Key, Mapping[str, Any]], *, scope: PresenceScope
) -> dict[Key, Tier]:
    """The one rule that decides how a caller sees each linked run, by its link's key: its
    run's tier (`run_visibility.tiers`) under `scope` in the pull request's repository
    `repo_id`, with the presence the link carries. A link without presence, such as one
    only a trailer made, shows its run to a reader of the run's namespace and to no one
    else, so a run is tiered as presence `on` only when one of its links carries it, and
    a link without it keeps only a FULL tier. The caller asked for these runs, so a
    namespace verdict that could not be verified marks the request the server's
    (`hides_answer`)."""
    on = {key for key, link in links.items() if known_presence(link.get("link_presence")) == "on"}
    presence = {key[1:]: "off" for key in links} | {key[1:]: "on" for key in on}
    run_tiers = await run_visibility.tiers(
        org,
        (run_visibility.TierInput(ns, rid, repo_id, p) for (ns, rid), p in presence.items()),
        scope=scope,
        hides_answer=True,
    )
    out: dict[Key, Tier] = {}
    for key in links:
        tier = run_tiers[key[1:]]
        out[key] = tier if tier is Tier.FULL or key in on else Tier.NONE
    return out


async def _heads(
    ch: Any, org: str, full_pairs: Sequence[Pair], presence_pairs: Sequence[Pair]
) -> dict[Pair, Mapping[str, Any]]:
    """The run rows of the runs listed whole (`full_pairs`, `RUN_HEAD_COLUMNS`) and of
    those shown as presence (`presence_pairs`), which are read with no free text
    (`LINKED_PRESENCE_HEAD_COLUMNS`), the two reads at once, by `(namespace, run_id)`."""
    reads = [
        runs_store.run_heads(ch, org, pairs, columns=columns, concurrency=_CONCURRENCY)
        for pairs, columns in (
            (full_pairs, runs_store.RUN_HEAD_COLUMNS),
            (presence_pairs, runs_store.LINKED_PRESENCE_HEAD_COLUMNS),
        )
        if pairs
    ]
    return {
        (str(r["namespace"]), str(r["run_id"])): r
        for part in await asyncio.gather(*reads)
        for r in part
    }


def _cut(keys: Sequence[Key], *, per_pr: int, most: int) -> list[Key]:
    """`keys`, in order, at most `per_pr` of one PR and `most` in all."""
    out: list[Key] = []
    taken: dict[int, int] = {}
    for key in keys:
        if len(out) >= most:
            break
        if taken.get(key[0], 0) < per_pr:
            taken[key[0]] = taken.get(key[0], 0) + 1
            out.append(key)
    return out


async def _optional[T](cause: str, causes: list[str], read: Awaitable[T], empty: T) -> T:
    """`read`'s answer, or `empty` with `cause` noted when it fails."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — the runs serve without this part
        degradations.partial("code_runs", cause, e)
        causes.append(cause)
        return empty


async def _decisions(
    org: str, pairs: Sequence[Pair], per_run: int, runs: int | None, causes: list[str]
) -> dict[Pair, list[Any]]:
    """The newest `per_run` decisions of each of the first `runs` of `pairs` (all when
    None), one read per namespace, the namespaces at once; `decisions_cut` when runs were
    left out. Empty when the reads fail (`decisions_unread`)."""
    read = list(pairs) if runs is None else list(pairs)[: max(runs, 0)]
    if len(read) < len(pairs):
        causes.append("decisions_cut")
    by_ns: dict[str, list[str]] = {}
    for ns, rid in read:
        by_ns.setdefault(ns, []).append(rid)
    spaces = sorted(by_ns)
    found = await _optional(
        "decisions_unread",
        causes,
        asyncio.gather(*(decisions_for_runs(org, ns, by_ns[ns], per_run=per_run) for ns in spaces)),
        None,
    )
    if found is None:
        return {}
    got = dict(zip(spaces, found, strict=True))
    return {(ns, rid): got[ns].get(rid, []) for ns, rid in read}


def _view(
    pr: int,
    link: Mapping[str, Any],
    head: Mapping[str, Any],
    tier: Tier,
    checks: Sequence[CheckSummary] | None,
    decisions: list[Any] | None,
    *,
    with_checks: bool,
    with_summary: bool,
) -> dict[str, Any]:
    """One `LinkedRun` dict, before the projection to `tier`, which decided the columns
    `head` was read with: the run's head row and its link's person, client and source;
    the parts the flags ask for, `checks` left out when they were not read."""
    view: dict[str, Any] = {
        "run_id": str(head["run_id"]),
        "namespace": str(head["namespace"]),
        "pr_number": pr,
        "agent": str(head.get("agent") or ""),
        "client": str(link.get("link_client") or head.get("environment") or ""),
        "started_by": str(link.get("link_actor") or ""),
        "started_at": iso_utc_ms(head.get("started_at")),
        "outcome": str(head.get("status") or ""),
        "link_source": str(link.get("link_source") or ""),
        "goal": str(head.get("goal_head") or ""),
    }
    if with_summary:
        view["summary"] = stored_summary(head.get("summary"))
        view["requirements"] = _requirements(head, tier, checks or [])
    if with_checks and checks is not None:
        view["checks"] = check_summary_views(checks)
    if decisions is not None:
        view["decisions"] = decisions
    return view


def _requirements(
    head: Mapping[str, Any], tier: Tier, checks: Sequence[CheckSummary]
) -> list[dict[str, Any]]:
    """The run's requirements with their coverage by `checks`: each `{id, text, covered}`
    from the requirements a FULL run's row stores, or `{id, covered}` from the ids alone
    that the presence read takes (`requirement_ids`)."""
    if tier is Tier.FULL:
        return requirement_views(head.get("requirements"), checks)
    ids = [str(rid) for rid in head["requirement_ids"]]
    covered = coverage(ids, checks)
    return [{"id": rid, "covered": covered[rid]} for rid in ids]


def stored_summary(stored: object) -> RunSummary | None:
    """The summary a run's `summary` column holds; None for none and for one that does not
    parse, so a malformed row never fails the read."""
    if not stored:
        return None
    try:
        return _SUMMARY.validate_json(str(stored))
    except ValidationError:
        return None
