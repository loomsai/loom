"""A document vector search through a namespace's vector index: which namespaces of
a request it reads, the read's two statements, and the record of what ranked the leg.

The index proposes keys with exact distances, and `loom.chunks` decides what is
returned: the keyed read applies the leg's own scope again, so a wrong or stale index
row can cost recall or a fallback and cannot add a row. Any search the index cannot
answer in full is answered by the scan of `loom.chunks`, and the answer says so.

**A namespace's index is read** when the cached state says its method is `hnsw` and a
`ready` row vouches for it (`IndexState.refusal`), and this process saw no read of it
fail in the last 30 s. **A request reads an index** when it carries no filter, does not
ask for brute force, asks for no more candidates than ClickHouse searches a graph for,
and the rows its indexes rescore for that many candidates stay under the bound. A
filter is applied to the rows a graph returned, which gives short, wrong pages, and a
source prefix is a sort-key range, which turns ClickHouse's index off: the scan filters
before it ranks. The copies a read leaves out (`copy_freshness`) are such a filter, so a
namespace that holds a withheld source, or whose stamps could not be read, is scanned.

**The read.** The candidate statement returns the nearest index rows of the request's
indexed namespaces with their exact distances, each flagged when its version is
retired. The process drops the flagged rows and a key's second row and keeps the
nearest page and some spare keys. The keyed read fetches those keys from `loom.chunks`
under the leg's scope; each row takes its distance from the candidate statement. The
page is whole when it is full, or when the index returned fewer rows than asked for
and every unflagged key was read. When a full page of live rows is among the nearest
candidates, every live chunk nearer than the last of them is among those candidates
too: an index row whose chunk is gone costs a spare key or a fallback, never a miss.
Fewer rows than asked for, and fewer than the builds counted when they vouched for the
indexes, are no page: the index table loses rows only by a partition drop, so such an
index is empty or being filled again, and the scan answers.

A process keeps the namespaces it skips in memory and can lose them: the next read of
a broken index fails again and is answered by the scan.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import NamedTuple

from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import copy_freshness, search
from server.knowledge.domain.vector_index import (
    CANDIDATE_SPARE_KEYS,
    DOCUMENT_INDEX,
    nearest_unretired,
)
from server.knowledge.store import source_candidates
from server.knowledge.store import vector_index as repo
from server.observability import degradations

log = logging.getLogger(__name__)


@dataclass
class Report:
    """What ranked the vector legs of one request, by namespace. A later leg over a
    namespace replaces the earlier one: a search that fetches a deeper page of the
    same namespaces serves that page alone."""

    # The method that ranked each searched namespace.
    ranked: dict[str, str] = field(default_factory=dict)
    # Each namespace whose method is `hnsw` that the scan ranked, with the reason.
    skipped: dict[str, str] = field(default_factory=dict)

    def vector_methods(self) -> list[str]:
        return sorted(set(self.ranked.values()))

    def vector_index_skipped(self) -> list[tuple[str, str]]:
        return sorted(self.skipped.items())


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_vector_index_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record what ranks every vector leg run inside the block, in the report it
    yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


class Plan(NamedTuple):
    """How one vector leg ranks its namespaces."""

    # The namespaces read through their index.
    indexed: tuple[str, ...]
    # The namespaces whose method is `hnsw` that the scan ranks, each with the reason.
    skipped: dict[str, str]
    # The index rows the builds counted when they vouched for the indexes read.
    rows: int = 0

    def failed(self) -> Plan:
        """The plan once the read through the indexes failed: the scan ranks them."""
        return Plan((), self.skipped | dict.fromkeys(self.indexed, vi.SKIP_FAILED))


# The namespaces whose index this process does not read for `INDEX_SKIP_SECONDS`.
_skips: TtlCache[tuple[str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="knowledge.index_skips", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()


def _skipped(org: str, namespace: str) -> bool:
    return (org, namespace) in _skips


def _request_refusal(q: search.HybridSearchQuery) -> str:
    """Why this request reads no index, whatever its namespaces' state; '' when it may."""
    if q.brute_force:
        return vi.SKIP_REQUESTED
    # The index holds no hidden chunk (`vector_index._INDEXABLE`): a read of them scans.
    if search.filtered(q) or q.include_hidden:
        return vi.SKIP_FILTERED
    if vi.candidate_count(int(q.top_k)) > vi.CANDIDATE_CEILING:
        return vi.SKIP_PAGE_SIZE
    return ""


async def plan(q: search.HybridSearchQuery, ch: search._CHClient) -> Plan:
    """Which of the request's namespaces the vector leg reads through their index, and
    why it scans the others whose method is `hnsw`. A namespace with no such method is
    in neither. With no state to read, no namespace has an index."""
    asked = await index_state.indexed_namespaces(DOCUMENT_INDEX, q.org)
    asked = asked.intersection(q.namespaces)
    if not asked:
        return Plan((), {})
    refusal = _request_refusal(q)
    if refusal:
        return Plan((), dict.fromkeys(sorted(asked), refusal))
    verified = await index_state.verified_states(DOCUMENT_INDEX, q.org)
    if verified is None:
        return Plan((), dict.fromkeys(sorted(asked), vi.SKIP_UNVERIFIED))
    # The term that leaves withheld copies out is a filter on the rows a graph returned:
    # the namespaces it names are scanned. The leg's WHERE reads the same kept stamps.
    held = await copy_freshness.withheld(q.org, q.namespaces, ch=ch)
    narrowed = {namespace for namespace, _source in held.pairs} | held.unread
    skipped: dict[str, str] = {}
    indexed: list[str] = []
    # The state read for the search says which namespaces have the method now.
    for namespace in dict.fromkeys(ns for ns in q.namespaces if verified.indexed(ns)):
        reason = verified.refusal(namespace, model=q.embedding_model, width=len(q.query_vec))
        if not reason and namespace in narrowed:
            reason = vi.SKIP_FILTERED
        if not reason and _skipped(q.org, namespace):
            reason = vi.SKIP_FAILED
        if reason:
            skipped[namespace] = reason
        else:
            indexed.append(namespace)
    # The builds recorded the estimate for their own candidate count; this read's is larger.
    estimate = sum(verified.states[ns].rescored_rows() for ns in indexed)
    if vi.rescored_by(estimate, vi.candidate_count(int(q.top_k))) >= vi.RESCORING_BOUND_ROWS:
        skipped.update(dict.fromkeys(indexed, vi.SKIP_MERGING))
        indexed = []
    rows = sum(verified.states[ns].counted_rows() for ns in indexed)
    return Plan(tuple(indexed), skipped, rows)


async def default_search_skip(
    org: str, namespace: str, *, model: str, width: int, ch: search._CHClient
) -> str:
    """Why a search of the namespace that sets no field but its query is ranked by
    brute force now; '' when it reads the index. The answer is `plan`'s for the rows
    that search asks its vector leg for, so the status of an index and a search decide
    by one function."""
    # Here, not at the top: `knowledge_search` imports this module.
    from server.knowledge.app.knowledge_search import default_vector_leg_rows

    q = search.HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=model,
        query_vec=[0.0] * width,
        top_k=default_vector_leg_rows(org, namespace),
    )
    found = await plan(q, ch)
    if namespace in found.indexed:
        return ""
    return found.skipped.get(namespace, vi.SKIP_BUILDING)


def record(plan: Plan, namespaces: tuple[str, ...]) -> None:
    """Record how a vector leg over `namespaces` was ranked, in the request's report:
    `hnsw` for a namespace read through its index, `brute_force` for a scanned one,
    and the reason for each of the plan's skipped namespaces. A skip that is no part
    of how the method works is named in `degraded`, without counting against a
    provider: one namespace's index does not mark the deployment. Nothing outside
    `reporting()`."""
    report = _report.get()
    if report is None:
        return
    for namespace in namespaces:
        report.ranked[namespace] = vi.HNSW if namespace in plan.indexed else vi.BRUTE_FORCE
        report.skipped.pop(namespace, None)
    report.skipped.update(plan.skipped)
    for reason in sorted(vi.NOTED_SKIPS.intersection(plan.skipped.values())):
        degradations.partial("knowledge", "vector_index_fallback", reason)


async def _whole_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, rows: int
) -> list[search.ChunkHit] | None:
    """The two statements of `page`: the live chunks among the nearest candidates,
    nearest first; None when they are not a whole page."""
    limit = int(q.top_k)
    count = vi.candidate_count(limit)
    candidates = await repo.candidates(
        q.org,
        namespaces,
        model=q.embedding_model,
        vector=q.query_vec,
        count=count,
        candidate_list=max(vi.SEARCH_CANDIDATE_LIST, count),
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    if len(candidates) < min(count, rows):
        return None  # a partition was dropped since the builds counted `rows`
    nearest, more = nearest_unretired(candidates, limit + CANDIDATE_SPARE_KEYS)
    where, params = await search._where(dataclasses.replace(q, namespaces=namespaces), ch)
    # The keyed read ranks nothing: it takes no query vector and no limit of the leg.
    params = {name: value for name, value in params.items() if name not in ("q", "top_k")}
    keys = list(nearest)
    batches = await asyncio.gather(
        *(
            source_candidates.chunks_at(
                keys[at : at + 64], source_candidates.HIT_FIELDS, where, params, ch=ch
            )
            for at in range(0, len(keys), 64)
        )
    )
    hits = [
        search.vector_hit(row, nearest[source_candidates.chunk_key(row)[:4]])
        for batch in batches
        for row in batch
    ]
    hits.sort(key=lambda h: (h.distance, h.namespace, h.source_uri, h.chunk_idx, h.doc_version))
    # Fewer candidates than asked for are the whole of the indexes.
    if len(hits) < limit and (more or len(candidates) >= count):
        return None
    return hits


async def page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, *, rows: int = 0
) -> list[search.ChunkHit] | None:
    """The request's page over `namespaces`, read through their indexes: the top-K
    live chunks by cosine distance, then by key. `rows` is what the builds counted
    when they vouched for those indexes. None when a statement failed or passed its
    time limit, or the page is not whole; the process then skips those namespaces'
    indexes for `INDEX_SKIP_SECONDS`, and the caller scans."""
    try:
        hits = await _whole_page(q, namespaces, ch, rows)
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "vector index read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        hits = None
    if hits is None:
        for ns in namespaces:
            _skips.put((q.org, ns), True)
        return None
    return hits[: int(q.top_k)]
