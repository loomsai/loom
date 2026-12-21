"""Facts plane handlers — query the (subject, relation, object) triple graph."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from pydantic import BaseModel

from server.core import governance_journal
from server.core.ch import get_client
from server.core.ch_params import chunks, fitting
from server.core.datetimes import iso_utc_ms, utc_now
from server.core.past_time import kind_coverage, todays_coverage
from server.core.ttl_cache import TtlCache
from server.memory.api.models_facts import (
    FactRow,
    FactsExpireByAdapterInput,
    FactsExpireByAdapterOutput,
    FactsListInput,
    FactsListOutput,
    FactsPathInput,
    FactsPathOutput,
    FactsRelatedInput,
    FactsRelatedOutput,
    FactsTraverseInput,
    FactsTraverseOutput,
    SourceRef,
    _PathEdge,
    _RelatedEntity,
    _TraversalNode,
)
from server.memory.api.models_identity import IdentityEntry
from server.memory.app import identity as identity_app
from server.memory.app.identity import EntityIdentity
from server.memory.app.provenance import writer_actor
from server.memory.domain.entity_identity import not_current_across_names
from server.memory.domain.graph_quality import entity_spellings, fits_entity
from server.memory.store import entity_type_rows, fact_relations
from server.memory.store.fact_graph import (
    _HUB_DEGREE_SQL,
    _edge_set_sql,
    _path_frontier_sql,
    _traverse_hop_sql,
)
from server.observability import degradations, metrics
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.graph_write_marks import LastWrite

log = logging.getLogger(__name__)


def query_relation(raw: str) -> str:
    """Caller-supplied relation, normalized EXACTLY like the write path
    (memory_projections.write_entity_triples: canonicalize_verb -> canonical_relation).
    Falls back to plain lowercase when canonicalization empties the verb
    (pure copula) so an odd query still filters on something."""
    from server.memory.domain.graph_quality import canonical_relation
    from server.memory.domain.search_text import canonicalize_verb

    return canonical_relation(canonicalize_verb(raw)).verb or raw.strip().lower()


def _dated[T: BaseModel](out: T, input: Any) -> T:
    """`out` with the coverage block of a graph read that sent `as_of`: the graph is
    today's, filtered by that date, since the graph keeps no history. `out` itself for a
    read with no `as_of`. The block goes on a copy: a remembered walk is left as it was."""
    if input.as_of is None:
        return out
    block = todays_coverage(
        input.as_of,
        namespace=input.namespace,
        kind=kind_coverage("graph"),
        todays=["graph", "access"],
        now=utc_now(),
    )
    return out.model_copy(update={"coverage": block})


async def handle_facts_list(input: FactsListInput) -> FactsListOutput:
    """The relations of a namespace. A relation is listed only while a live row's
    current value states it (`store.graph_support`), once the relink pass has gone past
    the namespace; inside the replication window after the namespace's last graph write
    the read is sequential, as a walk."""
    out = await _reads_own_graph_writes(
        "facts.list", input.org, input.namespace, lambda: _facts_list(input)
    )
    return _dated(out, input)


async def _reads_own_graph_writes[T](
    op: str, org: str, namespace: str, read: Callable[[], Awaitable[T]]
) -> T:
    """`read()` after the namespace's graph projections in flight, with sequential
    consistency inside the replication window after its last graph write, as a walk
    reads. A read never fails on the marks: unread, it reads at once."""
    from server.core.ch import sequential_reads, sequential_reads_active
    from server.memory.store import read_your_writes_enabled

    settling = False
    try:
        settling = _settling(await _after_own_projections(org, namespace))
    except Exception as e:  # noqa: BLE001 — a graph read never fails on the graph marks
        degradations.partial(op, "graph_marks_unread", e)
        log.warning("%s: graph marks unread (%s); reading now", op, e)
    if settling and read_your_writes_enabled() and not sequential_reads_active():
        with sequential_reads():
            return await read()
    return await read()


def _asked(input: FactsListInput) -> dict[str, str]:
    """The names a `facts.list` filters by, by parameter. `entity` ORs across subject and
    object; when set it overrides them, so the caller cannot write a contradictory
    filter set."""
    if input.entity is not None:
        return {"ent": input.entity}
    return {
        n: raw for n, raw in (("subj", input.subject), ("obj", input.object)) if raw is not None
    }


def _list_filters(
    input: FactsListInput, identity: EntityIdentity
) -> tuple[list[str], dict[str, Any], str] | None:
    """(the predicates over a relation's raw rows, their parameters, the test of its
    summed rows) of a `facts.list`, or None when a name it filters by matches no stored
    name: one with no canonical form is no node, and a hidden one is no entity."""
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "lim": input.limit + 1}
    # A name matches its cluster in the namespace's identity, in every spelling a stored
    # node can have for it (`entity_spellings`): "repos" finds "repo", "Tomas" a row an
    # older version stored as "toma", "sarah" a row stored under "sarah chen" joined to it.
    column = {"subj": "subject", "obj": "object"}
    for name, raw in _asked(input).items():
        if not (names := identity.matching(raw)):
            return None
        params[name] = list(names)
        where.append(
            "(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})"
            if name == "ent"
            else f"{column[name]} IN {{{name}:Array(String)}}"
        )
    if input.relation is not None:
        # Stored relations went through canonicalize_verb and canonical_relation at
        # write time ("works_at" -> "work_at"), so the read normalizes the same way.
        where.append("relation = {rel:String}")
        params["rel"] = query_relation(input.relation)
    where.append(fact_relations.interval_sql(past=input.as_of is not None))
    if input.as_of is not None:
        params["as_of"] = input.as_of
    if input.provenance:
        # An empty provenance reads as inferred.
        tiers: set[str] = set(input.provenance)
        if "inferred" in tiers:
            tiers.add("")
        where.append("provenance IN {prov:Array(String)}")
        params["prov"] = sorted(tiers)
    having = ""
    if input.min_co_occur > 1:
        having = "HAVING co_occur >= {min_co:UInt32}"
        params["min_co"] = int(input.min_co_occur)
    return where, params, having


async def _facts_list(input: FactsListInput) -> FactsListOutput:
    asked = list(_asked(input).values())
    ch = get_client()
    identity = await identity_app.resolve(input.org, input.namespace, asked, op="facts.list", ch=ch)
    identity_app.note_capped("facts.list", identity, asked)
    block = identity.block() or None
    filters = _list_filters(input, identity)
    if filters is None:
        return FactsListOutput(rows=[], identity=block)
    where, params, having = filters
    supported = await _needs_support(input.org, input.namespace)
    cut_short = False
    if supported:
        named = (input.entity, input.subject, input.object, input.relation)
        first, second = fact_relations.list_statements(
            where,
            having=having,
            sort_by=input.sort_by,
            past=input.as_of is not None,
            named=any(name is not None for name in named),
        )
    else:
        sql = fact_relations.list_sql(where, having=having, sort_by=input.sort_by)

    async def relations(lim: int) -> list[dict[str, Any]]:
        nonlocal cut_short
        at = {**params, "lim": lim}
        if not supported:
            return await ch.query_all(sql, params=at)
        rows = await _supported_rows(ch, "facts.list", first, second, at)
        # A read of the whole namespace that is still short found fewer supported
        # relations than a page among the candidates it may test: what it found is
        # served as a truncated answer.
        cut_short = any(r.get("short") for r in rows)
        return [r for r in rows if r.get("ok", True)]

    rows, refill_cut = await _visible(
        relations, input.limit + 1, identity, sides=("subject", "object"), op="facts.list", ch=ch
    )
    has_more = len(rows) > input.limit or refill_cut
    page = rows[: input.limit]

    types = await cluster_types(
        ch,
        input,
        {str(r[side]) for r in page for side in ("subject", "object")},
        identity,
        op="facts.list",
    )
    sources: dict[tuple[str, str, str], list[str]] = {}
    if (input.include_sources or input.include_source_status) and page:
        # A relation read under the support test carries the keys of the rows behind
        # it; one no row link is read for is listed by the keys that name it.
        keyed = [r for r in page if not supported or r.get("facet_only")]
        sources = await _source_keys_for(ch, input, keyed) if keyed else {}
        for r in page:
            if supported and not r.get("facet_only"):
                sources[_triple_of(r)] = [str(k) for k in r.get("source_keys") or []]
    status_of: dict[str, str] = {}
    if input.include_source_status and sources:
        status_of = await _source_statuses_for(ch, input, sources)

    def _row(r: dict[str, Any]) -> FactRow:
        key = _triple_of(r)
        keys = sources.get(key, [])
        refs = (
            [SourceRef(memory_key=k, status=status_of.get(k, "")) for k in keys]
            if input.include_source_status
            else []
        )
        # A relation the support test served has a row behind it. Only one served on its
        # interval alone can be open with no live row.
        unbacked = not supported or bool(r.get("facet_only"))
        return FactRow(
            provenance=str(r.get("provenance_tier") or ""),
            subject=key[0],
            relation=key[1],
            object=key[2],
            co_occur=int(r["co_occur"]),
            last_seen=r["last_seen"],
            subject_type=types.get(key[0], ""),
            object_type=types.get(key[2], ""),
            source_keys=keys if input.include_sources else [],
            sources=refs,
            stale=unbacked and triple_is_stale([ref.status for ref in refs]),
        )

    served = [_row(r) for r in page]
    await _one_current_across_names(input, served, identity)
    return FactsListOutput(rows=served, truncated=has_more or cut_short, identity=block)


# not a setting: the times a page that hidden rows shortened is read again, each time
# with twice the limit
REFILLS: Final = 2


async def _visible(
    read: Callable[[int], Awaitable[list[dict[str, Any]]]],
    lim: int,
    identity: EntityIdentity,
    *,
    sides: tuple[str, ...],
    op: str,
    ch: Any,
) -> tuple[list[dict[str, Any]], bool]:
    """(the first `lim` rows of `read(n)`, a statement cut at `n` rows, that name no name
    a person hides in `sides`; whether the store may hold more of them). Whether a far
    side is hidden is known only once its rows are read, so they take places under the
    statement's limit: when they did and the statement was full, it is read again with
    twice the limit, until `lim` rows are visible or the store has no more, at most
    `REFILLS` times."""
    n = lim
    hidden: set[str] = set()
    checked: set[str] = set()
    visible: list[dict[str, Any]] = []
    for _ in range(REFILLS + 1):
        rows = await read(n)
        names = {str(r[side]) for r in rows for side in sides} - checked
        hidden |= await identity_app.hidden_among(identity, names, op=op, ch=ch)
        checked |= names
        visible = [r for r in rows if not any(str(r[side]) in hidden for side in sides)]
        if len(visible) >= lim or len(rows) < n:
            return visible[:lim], False
        n *= 2
    return visible, True


async def _one_current_across_names(
    input: FactsListInput, rows: list[FactRow], identity: EntityIdentity
) -> None:
    """Mark older values of a single-valued relation that the identity joins under one
    entity as not current: for each (cluster, relation), the value seen last stays
    current, and a different value stated under another stored name of the cluster is
    `current: false`, with the reason. Rows are served under their stored names and
    nothing is written."""
    from server.identity.app.namespace_ontology import load_relation_cardinality
    from server.memory.domain.graph_quality import is_single_valued_relation

    replaced = not_current_across_names(
        ((r.subject, r.relation, r.object, r.last_seen) for r in rows), identity.by_name
    )
    if not replaced:
        return
    declared = await load_relation_cardinality(input.org, input.namespace)
    for row in rows:
        current = replaced.get((row.subject, row.relation, row.object))
        if current is None or not is_single_valued_relation(row.relation, declared):
            continue
        display = identity.display(row.subject)
        other = display if display != row.subject else current[0]
        row.current = False
        row.not_current_reason = f"identity: {row.subject} is the same entity as {other}"


def _triple_of(r: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(r["subject"]), str(r["relation"]), str(r["object"]))


async def _source_keys_for(
    ch: Any, input: FactsListInput, page: list[dict[str, Any]]
) -> dict[tuple[str, str, str], list[str]]:
    """The keys that name each relation of `page`, at most `graph_support.SOURCE_KEYS` a
    relation, in one read (`fact_relations.KEY_SOURCES_SQL`)."""
    triple_tuples = [_triple_of(r) for r in page]
    src_rows = await ch.query_all(
        fact_relations.KEY_SOURCES_SQL,
        params={
            "org": input.org,
            "ns": input.namespace,
            "subjects": list({t[0] for t in triple_tuples}),
            "relations": list({t[1] for t in triple_tuples}),
            "objects": list({t[2] for t in triple_tuples}),
        },
    )
    return {_triple_of(r): list(r.get("source_keys") or []) for r in src_rows}


async def _source_statuses_for(
    ch: Any, input: FactsListInput, sources: dict[tuple[str, str, str], list[str]]
) -> dict[str, str]:
    """The rows behind the relations, by status. A relation listed before the support
    test applies to its namespace can be open while every row behind it is deleted or
    superseded: its sources then say so, and the relation is `stale`."""
    all_keys = sorted({k for ks in sources.values() for k in ks})
    if not all_keys:
        return {}
    st_rows = await ch.query_all(
        fact_relations.SOURCE_STATUSES_SQL,
        params={"org": input.org, "ns": input.namespace, "keys": all_keys},
    )
    return {str(r["memory_key"]): source_status(list(r.get("statuses") or [])) for r in st_rows}


_LIVE_STATUSES = frozenset({"active", "conflicted"})


def source_status(statuses: list[str]) -> str:
    """One status for a key that has several rows (one per session): live
    wins over retired, so a key with any active row reads `active`."""
    ss = [str(x) for x in statuses if x]
    if not ss:
        return ""
    for live in ("active", "conflicted"):
        if live in ss:
            return live
    for retired in ("superseded", "duplicate", "deleted"):
        if retired in ss:
            return retired
    return ss[0]


def triple_is_stale(statuses: list[str]) -> bool:
    """An open triple whose every known source row is retired: the planes
    disagree. No sources, or an unknown status, is not evidence either way."""
    known = [s for s in statuses if s]
    return bool(known) and not any(s in _LIVE_STATUSES for s in known)


async def handle_facts_related(input: FactsRelatedInput) -> FactsRelatedOutput:
    """Return the entities that co-occur with `input.entity` via any
    relation, ranked by total co_occur (DESC). Read as `facts.list` is: a relation
    counts only while a live row's current value states it, and the read is sequential
    inside the replication window after the namespace's last graph write."""
    out = await _reads_own_graph_writes(
        "facts.related", input.org, input.namespace, lambda: _facts_related(input)
    )
    return _dated(out, input)


async def _facts_related(input: FactsRelatedInput) -> FactsRelatedOutput:
    """The neighbours `handle_facts_related` returns, with no coverage block.

    The statement reads `entity_triples` in both directions, subject=entity and
    object=entity, and answers one row a neighbour, ranked and cut at `top_k`: its
    `co_occur` summed over both directions and the direction it appeared in (`role`),
    so callers can distinguish "alice WORKS_AT acme" (acme is object) from "acme
    EMPLOYS alice" (acme is subject); `both` when both are stated.
    """

    spellings = entity_spellings(input.entity)
    if not spellings:
        return FactsRelatedOutput(entity="", related=[])  # no canonical form, no node
    ch = get_client()
    identity = await identity_app.resolve(
        input.org, input.namespace, [input.entity], op="facts.related", ch=ch
    )
    identity_app.note_capped("facts.related", identity, [input.entity])
    block = identity.block() or None
    names = identity.matching(input.entity)
    if not names:
        return FactsRelatedOutput(entity=spellings[0], related=[], identity=block)
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "ent": list(names),
        "lim": input.top_k,
    }
    if input.as_of is not None:
        params["as_of"] = input.as_of
    past = input.as_of is not None
    supported = await _needs_support(input.org, input.namespace)
    first, second = fact_relations.related_statements(past=past) if supported else ("", "")

    async def neighbours(lim: int) -> list[dict[str, Any]]:
        at = {**params, "lim": lim}
        if supported:
            return await _supported_rows(ch, "facts.related", first, second, at)
        return await ch.query_all(fact_relations.related_sql(past=past), params=at)

    # A list whose refills ran out is served short: more than three in four of the
    # strongest four times `top_k` neighbours are hidden.
    rows, _ = await _visible(
        neighbours, input.top_k, identity, sides=("neighbor",), op="facts.related", ch=ch
    )
    related = [
        _RelatedEntity(entity=str(r["neighbor"]), co_occur=int(r["co_occur"]), role=r["role"])
        for r in rows
    ]

    # The type of the entity returned, from its cluster's votes: another spelling can be
    # another entity ("mar").
    types = await cluster_types(ch, input, spellings[:1], identity, op="facts.related")
    return FactsRelatedOutput(
        entity=spellings[0],
        entity_type=types.get(spellings[0], ""),
        related=related,
        identity=block,
    )


async def read_cluster_types(
    ch: Any, input: Any, entities: Collection[str], identity: EntityIdentity
) -> dict[str, str]:
    """The type of each of `entities` that has one (`entity_type_rows.entity_types`), from
    the votes of every name of its cluster that `identity` gathered; no read when the
    namespace accepts no entity type. Raises when a read fails."""
    from server.identity.app.namespace_ontology import load_ontology

    if not entities:
        return {}
    ontology = await load_ontology(input.org, input.namespace)
    if not any(e.kind == "entity_type" for e in ontology):
        return {}
    return await entity_type_rows.entity_types(
        ch,
        org=input.org,
        namespace=input.namespace,
        entities=entities,
        clusters={e: identity.names_for(e) for e in entities},
    )


async def cluster_types(
    ch: Any, input: Any, entities: Collection[str], identity: EntityIdentity, *, op: str
) -> dict[str, str]:
    """`read_cluster_types`, and none when a read fails."""
    try:
        return await read_cluster_types(ch, input, entities, identity)
    except Exception as e:  # noqa: BLE001 — a type labels a fact; the read answers without it
        degradations.partial(op, "entity_types_unread", e)
        log.warning("%s: entity types unread (%s); answering without them", op, e)
        return {}


async def _needs_support(org: str, namespace: str) -> bool:
    """Whether a graph read serves a pair or a relation only while a row stands behind
    it (`store.graph_support`): once a sweep of the relink pass that keys the
    namespace's links has gone past it. Before that the namespace reads every open
    fact. Raises when the pass's cursor cannot be read: the read fails, as on any
    failed statement."""
    from server.memory.app import graph_support

    return await graph_support.applies(org, namespace)


async def _supported_rows(
    ch: Any, op: str, windowed: str, whole: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """The rows of one hop, one path frontier, one page of relations or the neighbours
    of one entity under the support test. `windowed` tests only the facts the read can
    keep (`store.graph_support.window_sql`, `store.fact_relations.list_sql`,
    `store.fact_relations.related_window_sql`) and is the answer unless a row is
    `short`: supported facts may then lie past the window, and the read is made again by
    `whole`. Those second reads are counted (`loom.memory.graph.support_rereads`)."""
    rows: list[dict[str, Any]] = await ch.query_all(windowed, params=params)
    if any(r.get("short") for r in rows):
        metrics.record_graph_support_reread(op=op)
        rows = await ch.query_all(whole, params=params)
    return rows


def _settling(marks: LastWrite) -> bool:
    """Whether a graph read reads with sequential consistency: a write that counts at the
    read (`write_now`) settles it exactly when the window is open, and the last graph
    write settles it inside the replication window of its store's clock."""
    window = timedelta(seconds=float(settings.ch_read_your_writes_window_s))
    return (marks.write_now and window > timedelta(0)) or (
        marks.written is not None and marks.started - marks.written < window
    )


async def _after_own_projections(org: str, ns: str) -> LastWrite:
    """Wait (at most `memory_facts_projection_wait_s`) for the graph projections of
    (org, ns) in flight, so a walk sees the edges a write just made. Returns
    `graph_write_marks.last_write`'s marks."""
    import time

    from server.memory.app import after_write
    from server.memory.app import graph_write_marks as marks

    t0 = time.monotonic()
    await after_write.settle(org, ns, timeout_s=settings.memory_facts_projection_wait_s)
    return await marks.last_write(
        org, ns, wait_s=settings.memory_facts_projection_wait_s - (time.monotonic() - t0)
    )


class _Walked(NamedTuple):
    expires: datetime
    started: datetime
    generation: int | None
    walk: FactsTraverseOutput


# Walks remembered per seed and arguments, checked against the graph-write marks. The
# expiry and the start are the marks' store's clock, as its stamps are, and the start is
# read before the walk is; the generation is Postgres's, None under the ClickHouse
# authority.
_walks: TtlCache[tuple[Any, ...], _Walked] = TtlCache(
    lambda: settings.memory_facts_traverse_ttl_s, name="memory.facts_walks", maxsize=512
)


async def _remembered_walk(input: FactsTraverseInput) -> FactsTraverseOutput:
    from server.core.ch import sequential_reads, sequential_reads_active
    from server.memory.store import read_your_writes_enabled

    org, ns = input.org, input.namespace
    try:
        marks = await _after_own_projections(org, ns)
    except Exception as e:  # noqa: BLE001 — a walk never fails on its memo's marks
        degradations.partial("facts.traverse", "graph_marks_unread", e)
        log.warning("facts.traverse: graph marks unread (%s); walking without the memo", e)
        return await _handle_facts_traverse_uncached(input)
    started = marks.started
    key = _traverse_key(input)
    hit = _walks.get(key)
    if (
        hit is not None
        and not marks.write_now
        and hit.expires > started
        and hit.generation == marks.generation
        # A write in the walk's own millisecond retires it (`>`).
        and (marks.written is None or hit.started > marks.written)
    ):
        return hit.walk.model_copy(deep=True)
    settling = _settling(marks)
    with degradations.unit():
        if settling and read_your_writes_enabled() and not sequential_reads_active():
            with sequential_reads():
                out = await _handle_facts_traverse_uncached(input)
        else:
            out = await _handle_facts_traverse_uncached(input)
        whole = degradations.keepable()  # a walk a read left smaller is not kept
    # A seed too long to be an entity is not kept either: no writer stores a node of that
    # length, and the walk answers the seed as sent.
    if settling or marks.write_now or not whole or not fits_entity(input.seed_entity):
        return out
    expires = started + timedelta(seconds=settings.memory_facts_traverse_ttl_s)
    _walks.put(key, _Walked(expires, started, marks.generation, out.model_copy(deep=True)))
    return out


def reset_traverse_cache() -> None:
    """Tests: forget remembered walks."""
    _walks.clear()


# A closure walks the field's cap unless it sends fewer hops: its node cap, not the hop
# count, bounds what it reads.
CLOSURE_HOPS = 4


def walk_hops(input: FactsTraverseInput) -> int:
    """The hops a walk takes: `max_hops`, whose default is 2, except for a closure that
    did not send it, which walks `CLOSURE_HOPS`."""
    if input.closure and "max_hops" not in input.model_fields_set:
        return CLOSURE_HOPS
    return int(input.max_hops)


def _traverse_key(input: FactsTraverseInput) -> tuple[Any, ...]:
    """A digest of the walk's seed and arguments, so the key does not follow the arguments
    a request sent; the org and the namespace stay as text. The hops are those the walk
    takes, so a closure that sent no `max_hops` and one that sent 4 share an entry. A
    closure keeps no per-parent top-K, stops at no hub and ranks by `co_occur` alone, so
    closures that differ only in those fields share an entry too."""
    trim: tuple[Any, ...] = ()
    if not input.closure:
        # The EFFECTIVE hub thresholds: a request that leaves them unset must not read a
        # walk cached under others.
        trim = (int(input.top_k_per_hop), _hub_policy_for(input), _rank_by_for(input))
    walk = (
        input.seed_entity.strip().lower(),
        walk_hops(input),
        int(input.min_co_occur),
        int(input.max_nodes),
        input.as_of.isoformat() if input.as_of is not None else "",
        tuple(sorted(query_relation(r) for r in input.relations)),
        bool(input.labeled),
        trim,
        input.closure or "",
    )
    digest = hashlib.blake2b(repr(walk).encode(), digest_size=16)
    return (input.org, input.namespace, digest.hexdigest())


async def handle_facts_traverse(input: FactsTraverseInput) -> FactsTraverseOutput:
    """A walk is remembered for a minute per seed and arguments. The Graph page re-walks the
    same seed on every hover and re-click, and a two-hop walk reads tens of MB of
    entity_triples (26–54 MB measured). Same seed, same minute, no graph write between: the
    same nodes.

    Read-your-writes, across the server's processes: a walk first waits (bounded) for the
    graph projections of its namespace that began before it and are still being written
    beside a `memory.set` response, in this process and in the others that share the marks
    (server/memory/app/graph_write_marks.py); one still in flight after the wait counts as a
    write. A remembered walk read before the namespace's last graph write is not served, a
    walk inside the replication window after that write reads with sequential consistency,
    and such a walk is not remembered — its edges may still be landing.

    A closure's relation is checked first, against the namespace's ontology snapshot: a
    relation unmarked or retired is refused at once, never served from the memo, and the
    refusal neither waits for the graph projections nor reads the seed."""
    if input.closure:
        # Imported here: the closure module imports this one.
        from server.memory.app.facts_closure import require_transitive

        await require_transitive(input)
    return _dated(await _remembered_walk(input), input)


async def _handle_facts_traverse_uncached(input: FactsTraverseInput) -> FactsTraverseOutput:
    """N-hop entity graph walk, one bounded ClickHouse query per hop; a hop under the
    support test whose window cannot answer is read a second time (`_supported_rows`).

    The walk trims BEFORE it expands. Each hop sends the current frontier (at most
    `top_k_per_hop` entities per parent of the previous hop) as an IN list, aggregates the
    bidirectional edge set per (src, dst) pair, drops anything already visited, and keeps the
    top-K strongest pairs per parent with `LIMIT K BY src`. Only those K children become the
    next frontier, each with the names of its cluster (at most `READABLE_CAP` a node), so
    a hop-h frontier has at most K^h nodes per name of the seed's cluster (the first
    frontier) and the whole walk at most `max_nodes` rows. A single WITH RECURSIVE CTE
    that expands every qualifying neighbour and trims afterwards returns tens of thousands
    of nodes for a two-hop walk from a hub, and exceeds the ClickHouse memory limit at
    three hops on a graph of ~1.7M edges.

    entity_edges is plain MergeTree holding one raw row per observation
    (the write path inserts co_occur=1 each time; the engine never
    collapses them), so the edge set aggregates sum(co_occur) per
    (src, dst) pair at read time: `min_co_occur` compares against the
    pair's observation total, `via_co_occur` reports that total. The
    validity filter applies to the raw rows BEFORE the sum — valid_from /
    valid_to vary per row, so an engine-level merge could not honor the
    `as_of` window.

    The visited set is global to the walk (an entity is reported once, at
    the first hop that reaches it, via its strongest parent), so `path` is
    the shortest chain the walk found and a reader can draw the result as
    a tree.

    A `closure` follows one transitive relation in one direction instead
    (`facts_closure.closure_walk`).
    """
    ch = get_client()
    if input.closure:
        # Imported here: the closure module imports this one.
        from server.memory.app.facts_closure import closure_walk

        return await closure_walk(input, ch)
    setup = await walk_setup(input, ch)
    if setup.hidden:
        return setup.unwalked()
    params, supported = setup.params, setup.supported
    # Typed walk: the edge set comes from entity_triples, carrying the relation and its
    # direction, with an optional label filter. Same aggregation, same trim: only the
    # edge source changes.
    hop: dict[str, Any] = {
        "typed": bool(input.labeled or input.relations),
        "relation_predicate": RELATIONS_SQL if input.relations else "",
        "validity_predicate": setup.validity,
        "rank_by": _rank_by_for(input),
        "supported": supported,
        "past": setup.past,
    }
    sql = _traverse_hop_sql(**hop)
    windowed = _traverse_hop_sql(**hop, windowed=True) if supported else ""

    async def _hop(frontier: list[str], visited: list[str]) -> list[dict[str, Any]]:
        # A cluster's names make long lists. Each part of the frontier fits one form field
        # and reads its own parents' top-K. `visited` only spares the statement rows the
        # walk drops anyway, so past one field its first names are bound.
        skip = fitting(visited)

        async def part(names: list[str]) -> list[dict[str, Any]]:
            at = {**params, "frontier": names, "visited": skip}
            if supported:
                return await _supported_rows(ch, "facts.traverse", windowed, sql, at)
            return await ch.query_all(sql, params=at)

        found = await asyncio.gather(*(part(names) for names in chunks(frontier)))
        return [r for rows in found for r in rows]

    hub_degree, hub_share = _hub_policy_for(input)
    seed, nodes, truncated, hubs = await _walk(
        _hop,
        seed_spellings=setup.seeds,
        max_hops=int(input.max_hops),
        max_nodes=int(input.max_nodes),
        hub_fn=(
            _hub_lookup(ch, input.org, input.namespace, hub_degree, hub_share)
            if (hub_degree or hub_share)
            else None
        ),
        see=setup.see,
    )
    seed_cid = await colour_by_community(ch, input.org, input.namespace, seed, nodes)
    return FactsTraverseOutput(
        seed=seed,
        seed_community_id=seed_cid,
        nodes=nodes,
        truncated=truncated,
        hubs=hubs,
        identity=setup.block,
    )


# The relation filter of a typed walk over `params["rels"]`, the write path's canonical
# verbs (`query_relation`), as facts.path and facts.list filter it: a plain lower-case
# form would miss every inflected verb (`works_at` is stored `work_at`).
RELATIONS_SQL = "AND relation IN {rels:Array(String)}"


@dataclass
class WalkSetup:
    """What a walk and a closure share before their first hop: the seed in the namespace's
    identity, and the parameters and predicates of the hop statement."""

    seed: str  # the seed's canonical form
    hidden: bool  # a person hides the seed: the walk answers no node
    block: list[IdentityEntry] | None  # the answer's identity block
    seeds: list[str]  # the names the first hop leaves from: the seed's cluster
    # Each name a hop reached with its cluster's names, the display name first; the hidden
    # ones left out.
    see: Callable[[list[str]], Awaitable[dict[str, tuple[str, ...]]]]
    params: dict[str, Any]
    validity: str  # the validity predicate of the edge rows
    supported: bool  # a fact is followed only while a row stands behind it
    past: bool  # `as_of` was sent

    def unwalked(self) -> FactsTraverseOutput:
        """The answer for a hidden seed: no node."""
        return FactsTraverseOutput(seed=self.seed, nodes=[], identity=self.block)


async def walk_setup(input: FactsTraverseInput, ch: Any) -> WalkSetup:
    """The seed and its identity, and the hop statement's parameters.

    The seed is canonicalised the way the WRITE path stores entities (articles and
    possessives stripped, head noun singularised, first person -> "user"), exactly as
    facts.path does: a bare lower() would make "Alice's" and "The user" miss the rows
    written for "alice" and "user", and memory.ask's expansion step passes seeds in the
    question's own words. The walk leaves from every name of the seed's cluster in the
    namespace's identity, in every spelling a node can have for it."""
    raw = input.seed_entity.strip().lower()
    spellings = entity_spellings(input.seed_entity) or [raw]
    identity = await identity_app.resolve(
        input.org, input.namespace, [input.seed_entity], op="facts.traverse", ch=ch
    )
    identity_app.note_capped("facts.traverse", identity, [input.seed_entity])
    block = identity.block() or None
    hidden = identity.hidden(spellings[0])
    seeds = list(identity.matching(input.seed_entity)) or spellings

    async def see(names: list[str]) -> dict[str, tuple[str, ...]]:
        """Each name a hop reached with its cluster's names, the display name first;
        the hidden ones left out. One more round of the identity for each hop."""
        nonlocal identity
        identity = await identity_app.widen(identity, names, op="facts.traverse", ch=ch)
        hidden = await identity_app.hidden_among(identity, names, op="facts.traverse", ch=ch)
        return {
            n: tuple(dict.fromkeys((identity.display(n), *identity.names_for(n))))
            for n in names
            if n not in hidden
        }

    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "top_k_per_hop": int(input.top_k_per_hop),
        "min_co": int(input.min_co_occur),
    }
    if input.as_of is not None:
        params["as_of"] = input.as_of
    if input.relations:
        params["rels"] = [query_relation(r) for r in input.relations]
    # Both typed and untyped edges use half-open validity intervals.
    interval = fact_relations.interval_sql(past=input.as_of is not None)
    validity_predicate = f"""
              AND {interval}
    """
    return WalkSetup(
        seed=spellings[0],
        hidden=hidden,
        block=block,
        seeds=seeds,
        see=see,
        params=params,
        validity=validity_predicate,
        # A hidden seed is walked no further: its support is not read.
        supported=not hidden and await _needs_support(input.org, input.namespace),
        past=input.as_of is not None,
    )


def _rank_by_for(input: FactsTraverseInput) -> str:
    """What this walk's trim ranks by: the request's `rank_by` when given, else the
    deployment default."""
    if input.rank_by:
        return str(input.rank_by)
    from server.settings import settings

    return settings.facts_traverse_rank_by


def _hub_policy_for(input: FactsTraverseInput) -> tuple[int, float]:
    """The hub thresholds this walk applies: the request's values when given,
    else the deployment default share (the absolute `hub_degree` rule runs only
    when the request asks for it). (0, 0.0) = expand all."""
    from server.settings import settings

    degree = max(0, int(input.hub_degree or 0))
    if input.hub_share is not None:
        share = float(input.hub_share)
    else:
        share = max(0.0, float(settings.facts_traverse_hub_share))
    return degree, share


def is_hub(pair_co_occur: int, degree: int, *, hub_degree: int, hub_share: float) -> bool:
    """The hub decision for one reached node: its degree is at or above `hub_degree`, or the
    edge that reached it is at most `hub_share` of that degree. A node the degree table does
    not know (degree 0) is never a hub. Pure."""
    if degree <= 0:
        return False
    if hub_degree > 0 and degree >= hub_degree:
        return True
    return hub_share > 0 and (float(pair_co_occur) / float(degree)) <= hub_share


def _hub_lookup(ch: Any, org: str, namespace: str, hub_degree: int, hub_share: float) -> Any:
    """Hub policy: which of the entities a hop
    reached are hubs, and every one's degree. One read per hop, over the
    hop's new nodes only. Fails open — a namespace whose degree table is
    missing or unreadable walks as if the policy were off, and says so in
    the log."""

    async def _hubs(
        pairs: list[tuple[str, int, int | None]],
    ) -> tuple[set[str], dict[str, int]]:
        # A hop ranked by specificity already joined the degrees; only the nodes that arrived
        # without one are read.
        degree_of = {e: int(d) for e, _, d in pairs if d is not None}
        missing = [e for e, _, d in pairs if d is None]
        if missing:
            try:
                rows = await ch.query_all(
                    _HUB_DEGREE_SQL, params={"org": org, "ns": namespace, "ents": missing}
                )
            except Exception as e:  # noqa: BLE001 — the policy is additive
                degradations.partial("facts.traverse", "hub_policy_off", e)
                log.warning("facts.traverse: hub degree lookup failed (open): %s", e)
                rows = []
            degree_of.update({str(r["entity"]): int(r["d"] or 0) for r in rows})
        held = {
            e
            for e, w, _ in pairs
            if is_hub(int(w), degree_of.get(e, 0), hub_degree=hub_degree, hub_share=hub_share)
        }
        return held, degree_of

    return _hubs


def _new_nodes(rows: list[dict[str, Any]], *, seen: Collection[str]) -> list[dict[str, Any]]:
    """One row per entity a hop reached for the first time: the strongest
    edge that reached it wins, strongest first, name as the tie-break."""
    best: dict[str, dict[str, Any]] = {}
    for r in rows:
        dst = str(r["dst"])
        if dst in seen:
            continue
        cur = best.get(dst)
        if cur is None or int(r["pair_co_occur"]) > int(cur["pair_co_occur"]):
            best[dst] = r
    return sorted(best.values(), key=lambda r: (-int(r["pair_co_occur"]), str(r["dst"])))


@dataclass
class _Reached:
    """The stored names a walk reached, each with its node's weight and path, and in
    `visited` the names it left out too: the hop SQL skips them all."""

    visited: dict[str, None]
    weight_of: dict[str, float]
    path_of: dict[str, list[str]]

    @classmethod
    def seeds(cls, names: list[str]) -> _Reached:
        return cls(dict.fromkeys(names), dict.fromkeys(names, 1.0), {s: [s] for s in names})

    def mark(self, names: Iterable[str], weight: float, path: list[str]) -> list[str]:
        """Record `names` as reached at `weight` along `path`; the ones new to the walk."""
        new = [n for n in dict.fromkeys(names) if n not in self.weight_of]
        for name in new:
            self.weight_of[name] = weight
            self.path_of[name] = path
            self.visited[name] = None
        return new


def _by_cluster(
    rows: list[dict[str, Any]],
    names: Mapping[str, tuple[str, ...]],
    nodes: Collection[str],
    room: int,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]], bool]:
    """A hop's new rows, strongest first, by cluster: the row that makes each new node
    (its cluster's strongest, while there is `room` for nodes), the (entity, stored
    name) of each row whose cluster already is a node, and whether a node was left out
    for room."""
    fresh: dict[str, dict[str, Any]] = {}
    merged: list[tuple[str, str]] = []
    capped = False
    for r in rows:
        dst = str(r["dst"])
        entity = names.get(dst, (dst,))[0]
        if entity in nodes or entity in fresh:
            merged.append((entity, dst))
        elif len(fresh) < room:
            fresh[entity] = r
        else:
            capped = True
    return fresh, merged, capped


async def _walk(
    hop_fn: Any,
    *,
    seed_spellings: list[str],
    max_hops: int,
    max_nodes: int,
    hub_fn: Any = None,
    see: Callable[[list[str]], Awaitable[Mapping[str, tuple[str, ...]]]] | None = None,
) -> tuple[str, list[Any], bool, list[str]]:
    """The hop loop of facts.traverse: the first hop leaves from every name of the seed
    at once (each one a parent, none of them reported as a node), then the walk expands
    frontier by frontier until max_hops, an empty frontier, or the node ceiling.
    Returns (the seed: the first name with an edge, else the first; nodes ordered by
    hop then weight; truncated; hubs). A path starts at the stored name its first edge
    is stored on, which is another entity when two names share a spelling ("mars",
    "mar"), and then names each node by its `entity`.

    `hub_fn`, when given, takes the hop's new (entity, via_co_occur) pairs and names which
    are hubs, with every node's degree; hubs are reported like any other node but leave the
    frontier, so the walk does not continue through them. The seed is never asked about: the
    caller chose it. None = every node expands.

    `see`, when given, maps each name a hop reached to its cluster's names, the display
    name first, and leaves out the hidden ones: a hidden name is no node, and joins
    `visited` so later hops spend no place on it. The names of one cluster are one node,
    shown under the display name and listing the stored names the walk reached in
    `spellings`; the cluster's other names join the frontier and are not reported
    again."""

    rows: list[dict[str, Any]] = await hop_fn(list(seed_spellings), list(seed_spellings))
    with_edges = {str(r["src"]) for r in rows}
    seed = next((s for s in seed_spellings if s in with_edges), seed_spellings[0])
    nodes: list[Any] = []
    by_entity: dict[str, Any] = {}
    hubs: list[str] = []
    reached = _Reached.seeds(seed_spellings)
    hop = 1
    capped = False
    while True:
        new_rows = _new_nodes(rows, seen=reached.visited)
        names: Mapping[str, tuple[str, ...]] = {}
        if see is not None and new_rows:
            dsts = [str(r["dst"]) for r in new_rows]
            names = await see(dsts)
            reached.visited.update(dict.fromkeys(n for n in dsts if n not in names))
            new_rows = [r for r in new_rows if str(r["dst"]) in names]
        fresh, merged, capped = _by_cluster(new_rows, names, by_entity, max_nodes - len(nodes))
        held, degree_of = await _hubs_of(list(fresh.values()), hub_fn)
        frontier: dict[str, None] = {}
        for entity, r in fresh.items():
            parent, dst = str(r["src"]), str(r["dst"])
            cw = reached.weight_of.get(parent, 1.0) + 1.0 / float(hop)
            path = [*reached.path_of.get(parent, [parent]), entity]
            new_names = reached.mark((dst, *names.get(dst, ())), cw, path)
            held_here = dst in held
            if held_here:
                hubs.append(entity)
            else:
                frontier.update(dict.fromkeys(new_names))
            node = _TraversalNode(
                entity=entity,
                spellings=[dst],
                hop=hop,
                cumulative_weight=cw,
                via_co_occur=int(r["pair_co_occur"]),
                via_relation=str(r.get("relation") or ""),
                via_direction=str(r.get("direction") or ""),
                via_provenance=str(r.get("provenance") or ""),
                valid_from=iso_utc_ms(r.get("valid_from")),
                valid_to=iso_utc_ms(r.get("valid_to")),
                hub=held_here,
                degree=int(degree_of.get(dst, 0)),
                path=path,
            )
            by_entity[entity] = node
            nodes.append(node)
        for entity, dst in merged:
            node = by_entity[entity]
            if dst not in node.spellings:
                node.spellings.append(dst)
            new_names = reached.mark([dst], node.cumulative_weight, node.path)
            if new_names and entity in fresh and not node.hub:
                frontier[dst] = None  # a node of this hop leaves from all its names
        if capped or not frontier or hop >= max_hops:
            break
        hop += 1
        rows = await hop_fn(list(frontier), list(reached.visited))
    nodes.sort(key=lambda n: (n.hop, -n.cumulative_weight, n.entity))
    return seed, nodes, capped, hubs


async def _hubs_of(kept: list[dict[str, Any]], hub_fn: Any) -> tuple[set[str], dict[str, int]]:
    """The hubs among a hop's kept rows and every node's degree: the degrees the hop SQL
    joined, and those `hub_fn` read. No hub without `hub_fn`."""
    degree_of = {str(r["dst"]): int(r["degree"]) for r in kept if r.get("degree") is not None}
    if hub_fn is None or not kept:
        return set(), degree_of
    held, more = await hub_fn(
        [(str(r["dst"]), int(r["pair_co_occur"]), degree_of.get(str(r["dst"]))) for r in kept]
    )
    degree_of.update(more)
    return set(held), degree_of


async def colour_by_community(
    ch: Any, org: str, namespace: str, seed: str, nodes: list[Any]
) -> int | None:
    """Colour by community: one lookup for the seed and every node, fail-open; a namespace
    the communities worker has not visited answers with None everywhere."""
    if not nodes:
        return None
    try:
        from server.memory.app.entity_communities import community_assignment

        assignment = await community_assignment(
            ch, org=org, namespaces=[namespace], entities=[seed, *(n.entity for n in nodes)]
        )
        for n in nodes:
            n.community_id = assignment.get(n.entity)
        return assignment.get(seed)
    except Exception as e:  # noqa: BLE001 — communities are additive
        degradations.partial("facts.traverse", "communities_dropped", e)
        log.debug("facts.traverse: community lookup skipped: %s", e)
        return None


async def handle_facts_path(input: FactsPathInput) -> FactsPathOutput:
    return _dated(await _facts_path(input), input)


async def _facts_path(input: FactsPathInput) -> FactsPathOutput:
    """A path between two entities: bidirectional bounded BFS.

    Each step fetches ONE frontier from ClickHouse — the neighbours of the
    smaller side's frontier over the aggregated, validity-filtered edge set
    facts.traverse walks (sum of raw observation rows per pair, `min_co_occur`
    against the total, per-src top-k trim) — and the meeting test runs in
    Python (memory/domain/graph_path). `max_hops` bounds the total path length, so
    each side explores at most ceil(max_hops / 2) hops: the explored set is
    ~2·b^(d/2) instead of b^d.

    Validity mirrors facts.traverse exactly: `as_of` = interval containment;
    default = edges whose valid_to is open or in the future. Both entities are
    canonicalised the way the write path stores them (canonical_entity_text),
    so "Alice's" finds "alice" and "error:Timeouts" finds "error:timeouts", and each
    side starts from every spelling a stored node can have for its name
    (`entity_spellings`): "repos" leaves from "repo" too, "Tomas" from a stored "toma".
    `path` names each node by its cluster's display name, so it can start or end in such
    a spelling. Two names with one canonical form are one entity, a zero-hop path; two
    that only offer each other as a spelling ("Mars", "Mar") are two, each searched from
    its own form.

    A path over co-occurrence pairs crosses a pair only while a row stands behind it,
    as a walk follows it (`store.graph_support`), now and with `as_of`. Every path,
    typed or not, reads with sequential consistency inside the replication window after
    the namespace's last graph write, as a walk does.
    """
    return await _reads_own_graph_writes(
        "facts.path", input.org, input.namespace, lambda: _path_between(input)
    )


async def _path_between(input: FactsPathInput) -> FactsPathOutput:
    """`_facts_path` once the graph projections in flight landed: each end is its
    cluster in the namespace's identity, and a hidden end is no node."""
    a_spellings = entity_spellings(input.entity_a) or [input.entity_a.strip().lower()]
    b_spellings = entity_spellings(input.entity_b) or [input.entity_b.strip().lower()]
    a_text, b_text = a_spellings[0], b_spellings[0]
    asked = [input.entity_a, input.entity_b]
    identity = await identity_app.resolve(
        input.org, input.namespace, asked, op="facts.path", ch=get_client()
    )
    identity_app.note_capped("facts.path", identity, asked)
    block = identity.block() or None
    a_names = list(identity.matching(input.entity_a)) or a_spellings
    b_names = list(identity.matching(input.entity_b)) or b_spellings
    ends = FactsPathOutput(
        entity_a=a_text,
        entity_b=b_text,
        found=False,
        path=[],
        edges=[],
        hops=0,
        truncated=False,
        identity=block,
    )
    if identity.hidden(a_text) or identity.hidden(b_text):
        return ends
    if identity.display(a_text) == identity.display(b_text):
        # one canonical form, or one cluster: one entity, a zero-hop path
        return ends.model_copy(update={"found": True, "path": [identity.display(a_text)]})
    return await _path_search(input, a_names, b_names, identity)


async def _path_search(
    input: FactsPathInput,
    a_spellings: list[str],
    b_spellings: list[str],
    identity: EntityIdentity,
) -> FactsPathOutput:
    """The search of `_facts_path` between two different entities, each given as the
    names of its cluster, every spelling a stored node can have for them included, the
    canonical form first. Each name a step reaches brings the other names of its
    cluster, reached the same way, and `path` names each node by its cluster's display
    name; `edges` keep the stored names. A name a person hides is crossed by no path."""
    from server.memory.domain import graph_path as gp

    a_text, b_text = a_spellings[0], b_spellings[0]
    block = identity.block() or None

    ch = get_client()
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "top_k_per_hop": int(input.top_k_per_hop),
        "min_co": int(input.min_co_occur),
    }
    if input.as_of is not None:
        params["as_of"] = input.as_of

    interval = fact_relations.interval_sql(past=input.as_of is not None)
    validity_predicate = f"""
              AND {interval}
    """
    typed = bool(input.labeled or input.relations)
    relation_predicate = ""
    if input.relations:
        params["rels"] = [query_relation(r) for r in input.relations]
        relation_predicate = "AND relation IN {rels:Array(String)}"
    supported = not typed and await _needs_support(input.org, input.namespace)
    past = input.as_of is not None
    edge_union = _edge_set_sql(
        typed=typed,
        relation_predicate=relation_predicate,
        validity_predicate=validity_predicate,
        open_ended=supported and past,
    )
    frontier_sql = _path_frontier_sql(edge_union, supported=supported, past=past)
    windowed = (
        _path_frontier_sql(edge_union, supported=True, past=past, windowed=True)
        if supported
        else ""
    )

    # A spelling both names can have ("mars" and "mar" each offer the other) belongs to
    # neither side: the ends are two entities, and only the stored edges can join them.
    a = gp.Side(root=a_text, spellings=tuple(s for s in a_spellings[1:] if s not in b_spellings))
    b = gp.Side(root=b_text, spellings=tuple(s for s in b_spellings[1:] if s not in a_spellings))

    async def part(names: list[str]) -> list[dict[str, Any]]:
        at = {**params, "frontier": names}
        if supported:
            return await _supported_rows(ch, "facts.path", windowed, frontier_sql, at)
        return await ch.query_all(frontier_sql, params=at)

    trimmed = False
    hops_explored = 0
    while a.depth + b.depth < int(input.max_hops):
        side = gp.pick_side(a, b)
        if not side.frontier:
            break
        # A cluster's names make long frontiers. Each part fits one form field and reads
        # its own parents' top-K; the rows are taken in src order, as one statement
        # orders them, so a name two parents reach keeps the same parent.
        found = await asyncio.gather(*(part(names) for names in chunks(side.frontier)))
        rows = sorted((r for got in found for r in got), key=lambda r: str(r["src"]))
        if any(int(r.get("degree") or 0) > int(input.top_k_per_hop) for r in rows):
            trimmed = True
        # Each name reached brings its cluster: one more read of the identity per step.
        reached = {str(r["dst"]) for r in rows}
        identity = await identity_app.widen(identity, reached, op="facts.path", ch=ch)
        hidden = await identity_app.hidden_among(identity, reached, op="facts.path", ch=ch)
        new = gp.absorb(side, [r for r in rows if str(r["dst"]) not in hidden])
        new = gp.join(side, {n: identity.names_for(n) for n in new})
        hops_explored += 1
        other = b if side is a else a
        hit = gp.meet(a, b, (n for n in new if n in other.visited))
        if hit is not None:
            nodes, edges = hit
            return FactsPathOutput(
                entity_a=a_text,
                entity_b=b_text,
                found=True,
                path=[identity.display(n) for n in nodes],
                edges=[
                    _PathEdge(
                        entity_a=e.entity_a,
                        entity_b=e.entity_b,
                        relation=e.relation,
                        direction=e.direction,
                        co_occur=e.co_occur,
                        valid_from=e.valid_from,
                        valid_to=e.valid_to,
                    )
                    for e in edges
                ],
                hops=len(edges),
                truncated=False,
                identity=block,
            )
    exhausted_budget = bool(a.frontier and b.frontier)
    return FactsPathOutput(
        entity_a=a_text,
        entity_b=b_text,
        found=False,
        path=[],
        edges=[],
        hops=hops_explored,
        truncated=exhausted_budget or trimmed,
        identity=block,
    )


async def handle_facts_expire_by_adapter(
    input: FactsExpireByAdapterInput,
) -> FactsExpireByAdapterOutput:
    ch = get_client()
    conf_threshold = float(input.max_confidence) + 1e-6
    params = {
        "org": input.org,
        "ns": input.namespace,
        "adapter": input.adapter_name,
        "conf": conf_threshold,
    }

    cnt_row = await ch.query_one(
        """
        SELECT
            (SELECT count() FROM loom.entity_triples
             WHERE org = {org:String} AND namespace = {ns:String}
               AND adapter_name = {adapter:String}
               AND confidence < {conf:Float32}) AS t_count,
            (SELECT count() FROM loom.entity_triple_memories
             WHERE org = {org:String} AND namespace = {ns:String}
               AND adapter_name = {adapter:String}
               AND confidence < {conf:Float32}) AS tm_count
        """,
        params=params,
    )
    t_count = int(cnt_row["t_count"] if cnt_row else 0)
    tm_count = int(cnt_row["tm_count"] if cnt_row else 0)

    if t_count == 0 and tm_count == 0:
        return FactsExpireByAdapterOutput(expired_triples=0, expired_triple_memories=0)
    async with governance_journal.removal(
        "facts.expire_by_adapter",
        org=input.org,
        namespace=input.namespace,
        body={"adapter": input.adapter_name, "below_confidence": conf_threshold},
        actor=writer_actor(),
    ):
        if t_count > 0:
            await ch.execute(
                "ALTER TABLE loom.entity_triples "
                "DELETE WHERE org = {org:String} "
                "  AND namespace = {ns:String} "
                "  AND adapter_name = {adapter:String} "
                "  AND confidence < {conf:Float32}",
                params=params,
            )
        if tm_count > 0:
            await ch.execute(
                "ALTER TABLE loom.entity_triple_memories "
                "DELETE WHERE org = {org:String} "
                "  AND namespace = {ns:String} "
                "  AND adapter_name = {adapter:String} "
                "  AND confidence < {conf:Float32}",
                params=params,
            )
        # A mutation is no INSERT, so the client's graph-write mark does not see it; without
        # the mark a walk remembered before the delete keeps serving the expired triples.
        from server.memory.app import graph_write_marks as _graph_marks

        _graph_marks.note_write(input.org, input.namespace)

    return FactsExpireByAdapterOutput(
        expired_triples=t_count,
        expired_triple_memories=tm_count,
    )
