"""The follow leg of the `ontology_code_refs` worker: every configured repository with a
live ref row or an owed item, one slice at a time under its refs lease
(docs/architecture/team-vocabulary.md#the-worker).

A slice holds the lease for at most `REPO_SLICE_S`: the entries registers left owed,
the follow to the indexed head, the parked paths, the owed baselines and a catch-up page,
each stopping at the slice's end, then the owed entries again. A repository released with
work left is taken again no sooner than `REPO_YIELD_S` later, so a confirm waiting on its
lease gets it in between.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Final

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.anchor_reads import RepoReads
from server.code.app.index import erasing, shards
from server.code.domain.index.repos import derived_once, registry_unread, repo_for_namespace
from server.core import leases, org_registry
from server.core.ch import query_tag, sequential_reads
from server.identity.app import ontology_refs
from server.identity.app.ontology_refs import lease_name
from server.identity.app.ontology_refs_follow import (
    CATCH_UP_BATCH,
    CHECKED_MARK,
    MIRROR_LIMITS,
    OntologyRefs,
    settle_owed,
)
from server.identity.store import ontology_refs as store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# the query tag of the follow, in system.query_log.log_comment
TAG: Final = "identity.ontology_refs.follow"
# not settings: the takeover wait once a pass's holder dies, as the document anchors'
LEASE_TTL_S: Final = 900
# seconds one repository's lease is held for at a time
REPO_SLICE_S: Final = 20
# seconds a released repository is not taken again: longer than a waiting writer's 2 s
# poll ceiling (leases._POLL_MAX_S)
REPO_YIELD_S: Final = 3
# the most the last owed settle adds to a slice: an owed entry is one registry read, one
# rows read and one insert
OWED_TAIL_S: Final = 5

# follow_all passes so far: each starts one repository further on
_passes = itertools.count()


@dataclass
class RefsResult:
    repositories: int = 0
    rechecked: int = 0
    baselined: int = 0
    baselined_at_head: int = 0  # baselines taken at the head: their commit left the mirror
    rehashed: int = 0
    quiet: int = 0  # changes that moved the baseline and flagged nothing
    flagged: int = 0  # refs that became renamed, changed or missing
    owed_entries: int = 0  # entries a busy register left, reconciled
    backlog: int = 0  # repositories released with work left
    errors: list[str] = field(default_factory=list)
    # repositories left alone (no mirror here, a held lease, an erasure), each with why
    skipped: list[str] = field(default_factory=list)

    def failed(self, error: str, e: BaseException, leg: str) -> None:
        """A repository that raised: `error` joins the errors and `e` is noted on the
        worker's pass under `leg`, so the pass counts as partial."""
        self.errors.append(error)
        pass_context.note_failure(e, leg)

    def as_dict(self) -> dict[str, Any]:
        counts = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        return counts | {"skipped": self.skipped[:5], "errors": len(self.errors)}


async def follow_all(result: RefsResult, *, until: float) -> None:
    """Every configured repository with a live ref row or an owed item, each a slice in
    turn, its start moved by one each pass; while the budget lasts, again over those
    released with work left, none sooner than `REPO_YIELD_S` after its release. Nothing
    while the code registry is unread or this process may pick no org."""
    if registry_unread():
        return
    refused = await org_registry.work_refused()
    if refused is None:
        return
    owed = await ontology_refs.owed_code_namespaces()
    listed = set(await store.code_namespaces()) | owed
    # a repository no longer configured keeps its rows as last checked
    repos = await shards.owned_namespaces(sorted(k for k in listed if repo_for_namespace(*k)))
    start = next(_passes) % max(1, len(repos))
    repos = repos[start:] + repos[:start]
    released: dict[tuple[str, str], float] = {}
    for org, cns in repos:
        if time.monotonic() >= until:
            return
        if org_registry.takes_work(org, refused):
            await _turn(org, cns, (org, cns) in owed, result, until, released)
    while released and time.monotonic() < until:
        key = min(released, key=released.__getitem__)
        wait = released.pop(key) + REPO_YIELD_S - time.monotonic()
        if wait > 0:
            await asyncio.sleep(min(wait, max(0.0, until - time.monotonic())))
        if time.monotonic() < until:
            await _turn(*key, True, result, until, released)


async def _turn(
    org: str,
    cns: str,
    owed: bool,
    result: RefsResult,
    until: float,
    released: dict[tuple[str, str], float],
) -> None:
    """One slice of a repository; noted in `released` when it left work. A repository
    listed from the superset gets nothing when it holds no live row and no owed item."""
    try:
        if not owed and not await store.holds_live(org, cns):
            return
        if await _repository(org, cns, result, until):
            released[(org, cns)] = time.monotonic()
    except Exception as e:  # noqa: BLE001 — one repository's failure never stops the pass
        log.warning("ontology refs: %s/%s failed: %s: %s", org, cns, type(e).__name__, e)
        result.failed(f"refs {org}/{cns}: {type(e).__name__}", e, f"{cns}:ontology_refs")


async def follow_repository(org: str, cns: str) -> RefsResult | None:
    """One repository's slice now, for `code.refresh`: None when the worker is off or the
    repository holds no live ref row and no owed item. LeaseBusy while a pass holds it."""
    if not settings.ontology_code_refs_enabled:
        return None
    result = RefsResult()
    with query_tag(TAG), derived_once():
        owed = (org, cns) in await ontology_refs.owed_code_namespaces()
        if not owed and not await store.holds_live(org, cns):
            return None
        await _repository(org, cns, result, math.inf, raise_busy=True)
    return result


async def _repository(
    org: str,
    cns: str,
    result: RefsResult,
    until: float,
    *,
    raise_busy: bool = False,
) -> bool | None:
    """One slice of the repository under its lease: whether work is left; None when
    another holder keeps the lease (`raise_busy` lets LeaseBusy through). A repository
    this host has no mirror of gets nothing; the callers check that it holds a live row
    or an owed item."""
    gap = await code.mirror_gap(org, cns)
    if gap:
        result.skipped.append(f"{org}/{cns}: {gap}")
        return False
    result.repositories += 1
    try:
        with sequential_reads():
            async with leases.cluster_lease(lease_name(org, cns), ttl_s=LEASE_TTL_S, wait_s=0):
                left = await _under_lease(org, cns, result, until)
    except leases.LeaseBusy:
        if raise_busy:
            raise
        result.skipped.append(f"{org}/{cns}: busy")
        return None
    result.backlog += int(left)
    return left


async def _under_lease(org: str, cns: str, result: RefsResult, until: float) -> bool:
    if await erasing.being_erased(org, cns):  # its rows are being deleted
        result.skipped.append(f"{org}/{cns}: being erased")
        return False
    slice_end = min(until, time.monotonic() + REPO_SLICE_S)
    files = RepoReads(org, cns, limits=MIRROR_LIMITS, label="vocabulary refs")
    head = await code.indexed_head(org, cns)
    subject = OntologyRefs(org, cns, head, files, result)
    result.owed_entries += await ontology_refs.settle_owed_entries(org, cns, until=slice_end)
    left = await _slice(subject, org, cns, head, files, result, slice_end)
    # a register that found the lease held during the slice left owed items: settled
    # before the release, so its rows are written within this slice
    result.owed_entries += await ontology_refs.settle_owed_entries(
        org, cns, until=slice_end + OWED_TAIL_S
    )
    return left


async def _slice(
    subject: OntologyRefs,
    org: str,
    cns: str,
    head: str,
    files: RepoReads,
    result: RefsResult,
    slice_end: float,
) -> bool:
    """The follow work of one slice; whether work is left. Rows of another fingerprint
    version park their paths, so the follow runs before the owed baselines, as the
    document anchors' pass does."""
    checked = await code.checked_head(org, cns, mark=CHECKED_MARK)
    if head and head != checked:
        if not await anchor_follow.follow_to(
            subject, org, cns, checked, head, files, result, until=slice_end
        ):
            return True  # cut between two chunks: resumes from its cursor
    if not head:
        return False
    await anchor_follow.retry_unparsed(subject, org, cns, head, files, result, until=slice_end)
    if time.monotonic() >= slice_end:
        return True  # parked paths left for the next slice
    if not await settle_owed(subject, until=slice_end):
        return True  # the owed rows go on next slice
    if time.monotonic() >= slice_end:
        return True
    await anchor_follow.catch_up(subject, org, cns, head, files, result, batch=CATCH_UP_BATCH)
    return subject.uncovered_left
