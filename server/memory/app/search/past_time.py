"""memory.search at a past record time or about a world time.

A search with a time field reads the version history of the addressed namespace and
the history of its shared copies, and nothing else. The set searched is the as-of set
(`server.memory.store.past_time_search`): each key's head at the record bound, chosen,
scoped and fenced in one statement, less every key that may not come back by meaning
(deleted since, redacted or anonymized, `high` in any version, written by a
consolidation). Two legs rank it: the stored vectors whose text is unchanged since the
bound, and the words of each head's text. Their orders are fused by reciprocal rank,
and the candidates then pass the guards of a read of each key
(`server.memory.app.past_time.read_ranked`): the head check, the retention window, the
erasure fence, the rule and the refusal probe. Every field of a hit comes from the
version row.

The namespace's shared copies at the record time asked
(`server.memory.app.past_time.shared_at`) are ranked by the same two legs over
`loom.shared_versions`, enter the same fusion and are served under their own guards
(`serve_shared`): with `scope: "private"` beside the private rows, as a search with no
time field adds the namespace's shared rows, and with `scope: "shared"` alone.

The search has this one ranking. `search_mode` `semantic` and `lexical` select one leg;
no other option that shapes the ranking of a search with no time field is read. The
order, the embedding model and the grants are today's, and the coverage block says so.
The block caps the rows of one key and keeps the key's newest row as a search with no
time field does (`seats`): the cap is the deployment's setting and part of what a block
is, not an option of the request.

It leaves what a search with no time field leaves as the record of a read: the receipt
of each hit served with its text, and one exposure-ledger row. Nothing else is written.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from server.core import tenant_slots
from server.core.background import gather_or_cancel
from server.core.ch import caller_shaped, sequential_reads
from server.core.datetimes import as_aware_utc
from server.core.naming import named
from server.core.past_time import Instants, Kind
from server.core.tag_sql import tags_match
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.identity.app.request_scope import request_scope
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import past_time
from server.memory.app.past_time import (
    NARROW_SEARCH,
    KeyAnswer,
    RankedRead,
    ReadRule,
    SharedServed,
    SharedSet,
)
from server.memory.app.retrieval.fusion import _rrf_lexical_weight
from server.memory.app.retrieval.lexical import _lexical_score_expr
from server.memory.app.search import pg_validation
from server.memory.app.search.payload import _apply_bodies
from server.memory.app.search.request import _apply_top_k_ceiling
from server.memory.app.search.scoring import rows_per_key
from server.memory.app.search.telemetry import _schedule_exposure
from server.memory.domain.context_block import cap_rows_per_key
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.query_intent import parse_query_intent
from server.memory.domain.search_sql import agent_filter_note, hard_tag_filter
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import past_time_search as store
from server.memory.store.past_time import KeyId, ScopeQuery
from server.memory.store.past_time_search import Candidate, SearchSet
from server.memory.store.pg_memory import MEMORY_ROW
from server.memory.store.rows import MemoryRow, version_time
from server.observability import degradations

log = logging.getLogger(__name__)

# The constant of reciprocal-rank fusion, as the `rrf` mode of a search with no time
# field has it.
_RRF_K = 60.0
# The most candidates of a kind one search judges: what one read of keys walks at once.
# not a setting: bounds the versions one search holds in this process
_JUDGED_MAX = 4096
# The kinds memory.search and memory.ask return with no time field and not with one:
# none. Shared copies are returned at the time asked.
MEMORY_KINDS: tuple[Kind, ...] = ()


def asked(op: str, input: Any) -> Instants | None:
    """The instants a search is asked at, or None for a search with no time field. An
    argument a search at another time cannot honour exactly is refused beside a time
    field, by name. `input` is a memory.search or a memory.ask request."""
    return past_time.instants_of(
        op,
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        as_of_basis=input.as_of_basis,
        stated_dates_only=input.stated_dates_only,
        todays={
            "namespace_scope": input.namespace_scope in ("all_mine", "taken_up"),
            "page": getattr(input, "page", ""),
            "legs": "sessions" in (getattr(input, "legs", None) or ()),
            "bodies": input.bodies in ("unit", "source"),
            "entity_filter": getattr(input, "entity_filter", None),
            "category": (
                getattr(input, "category", "") and not getattr(input, "category_soft", False)
            ),
            "quality_filter": getattr(input, "quality_filter", False),
            "min_similarity": getattr(input, "min_similarity", None) is not None,
            "min_body_chars": getattr(input, "min_body_chars", 0),
            "source_span_chars": input.source_span_chars,
            # A window dates today's rows; a search at another time reads versions.
            "since": getattr(input, "since", None) is not None,
            "until": getattr(input, "until", None) is not None,
        },
    )


@dataclass(frozen=True, slots=True)
class _Fused:
    key: KeyId
    # The content hash of the version the legs matched.
    sha: str
    score: float
    # The vector leg's distance; None for a key only the words leg returned.
    distance: float | None


def fuse(
    by_vector: Sequence[Candidate], by_words: Sequence[Candidate], w_lex: float
) -> list[_Fused]:
    """The two legs' orders fused by reciprocal rank: `1 / (60 + vector rank)` plus
    `w_lex / (60 + words rank)`, a missing leg adding 0, ties by key."""
    scores: dict[KeyId, float] = {}
    shas: dict[KeyId, str] = {}
    distances: dict[KeyId, float] = {}
    for rank, c in enumerate(by_vector, 1):
        scores[c.key] = 1.0 / (_RRF_K + rank)
        shas[c.key], distances[c.key] = c.sha, c.measure
    for rank, c in enumerate(by_words, 1):
        scores[c.key] = scores.get(c.key, 0.0) + w_lex / (_RRF_K + rank)
        shas.setdefault(c.key, c.sha)
    order = sorted(scores, key=lambda key: (-scores[key], key))
    return [_Fused(key, shas[key], scores[key], distances.get(key)) for key in order]


def _settled(input: MemorySearchInput) -> tuple[MemorySearchInput, int]:
    """The request with its identity settled as a search with no time field settles it
    (an empty agent reads every agent; the read scope is resolved against the token's;
    the role's ceiling caps `top_k`), and that ceiling."""
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import pin_read_filters

    if not input.agent:
        input = input.model_copy(update={"agent": "*"})
    input, _ = pin_read_filters(input, current_auth())
    input = input.model_copy(update={"run_id": named(input.run_id)})
    return _apply_top_k_ceiling(input)


def _search_set(input: MemorySearchInput, instants: Instants) -> tuple[SearchSet, ReadRule]:
    """The keys the search may match and the rule that judges a candidate: the statuses
    a search with no time field serves, with expiry and validity ends applied."""
    served = served_statuses(
        include_duplicates=input.include_duplicates,
        include_superseded=input.include_superseded,
        include_proposed=input.include_proposed,
    )
    query = ScopeQuery(
        org=input.org,
        namespace=input.namespace,
        agent="*" if input.agent in ("*", "-") else input.agent,
        user_id=input.user_id or "*",
        session_id=input.session_id or "*",
    )
    search = SearchSet(
        query=query,
        served=served if instants.world is None else None,
        memory_type=input.memory_type,
        excluded_types=tuple(excluded_from_unfiltered_search()),
        tag_filter=hard_tag_filter(input),
        run_id=input.run_id,
        session_ids=tuple(str(s) for s in input.session_ids),
        exclude_keys=tuple(str(k) for k in input.exclude_keys),
    )
    return search, ReadRule(served, served, expiry_applies=True, ends_apply=True)


async def _query_vector(input: MemorySearchInput, embedder: Any) -> list[float] | None:
    """The vector of the query as typed, or None when the words leg answers alone: the
    request asked for `lexical`, or the embed failed or timed out. A search at another
    time does not fail with its embedder: the failure is noted, so `degraded` names the
    provider, and the caller lists `cut`."""
    if input.search_mode == "lexical":
        return None
    try:
        return await bounded_embed(embedder, input.query)
    except Exception as e:  # noqa: BLE001 — the words leg answers when the embedder cannot
        log.warning("past-time search: query embed failed, words leg only: %s", type(e).__name__)
        degradations.partial("embedder", "words_leg_only", e)
        return None


def _leg_limit(input: MemorySearchInput, instants: Instants) -> int:
    """The most candidates one leg returns: `max(4 x top_k, 60)`, three times that about
    a world time, where the rule may turn candidates down."""
    return max(4 * int(input.top_k), 60) * (1 if instants.world is None else 3)


def _words_query(input: MemorySearchInput, model: str, mode: str = "") -> SearchQuery:
    """The query the lexical score and the fusion weight are built from; `mode`
    `lexical` for the score, which the request's own mode would leave out."""
    query = SearchQuery(
        org=input.org,
        namespace=input.namespace,
        scope="private",
        agent="*",
        embedding_model=model,
        query_vec=[],
        top_k=int(input.top_k),
        query_text=input.query,
    )
    return replace(query, search_mode=mode) if mode else query


async def _legs(
    input: MemorySearchInput,
    instants: Instants,
    search: SearchSet,
    vector: list[float] | None,
    model: str,
    started_s: int,
    limit: int,
) -> tuple[list[Candidate], list[Candidate]]:
    """The candidates of the vector leg and of the words leg among the private rows,
    each in its order and at most `limit` of them. Neither leg reads the other's rows,
    so they run at once: the search waits for the slower one."""
    from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S

    as_of = store.as_of_set(
        search,
        instants.record_ns,
        scope=request_scope(),
        since_s=started_s,
        margin_s=LEDGER_CLOCK_MARGIN_S,
    )

    async def by_vector() -> list[Candidate]:
        if vector is None:
            return []
        sql, params = store.vector_leg(as_of, input.org, input.namespace, model, vector, limit)
        codes_clause = await store.codes_settings(limit)
        with tenant_slots.vector_scan(input.org):
            return await store.candidates(sql + codes_clause, params, "value_distance")

    async def by_words() -> list[Candidate]:
        if input.search_mode == "semantic":
            return []
        score_params: dict[str, Any] = {}
        score = _lexical_score_expr(_words_query(input, model, "lexical"), score_params)
        sql, params = store.words_leg(as_of, score, limit)
        return await store.candidates(sql, params | score_params, "score")

    with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
        # A refused vector leg stops the words leg too, so nothing reads on after the 429.
        vectors, words = await gather_or_cancel(by_vector(), by_words())
    return vectors, words


def _iso(at: Any) -> str:
    return "" if at is None else as_aware_utc(at).isoformat()


def _text(row: MemoryRow) -> str:
    """The text of a version as its search document held it: the excerpt a write builds
    from the value and the key."""
    import json

    value = row.value if isinstance(row.value, str) else json.dumps(row.value, default=str)
    return build_excerpt(value, memory_key=row.memory_key)


@dataclass(slots=True)
class Seat:
    """A candidate the rule kept as the per-key cap reads it (`cap_rows_per_key`): the
    key it counts, the dates a hit carries and the fused score. On a key's newest row
    that takes a better-ranked row's place the cap writes that place's score and the
    components that say so."""

    key: KeyId
    namespace: str
    memory_key: str
    valid_at: str
    temporal_anchor: str
    created_at: str
    rank_score: float
    score_components: dict[str, float] = field(default_factory=dict)


def seats(
    namespace: str,
    kept: Sequence[tuple[KeyId, MemoryRow]],
    scores: Mapping[KeyId, float],
    cap: int,
) -> dict[KeyId, Seat]:
    """The candidates of `kept` a block serves, in its order: at most `cap` of one key,
    the key's newest among them, by the rule of a search with no time field
    (`cap_rows_per_key`); a cap of 0 leaves out none. `kept` is in rank order, each key
    with the version the rule judged, and `scores` holds each key's fused score. Newest
    is among the kept candidates, so about a world time it is the row valid then."""
    ranked = [
        Seat(
            key,
            namespace,
            row.memory_key,
            _iso(row.valid_at),
            _iso(row.temporal_anchor),
            _iso(row.created_at),
            scores[key],
        )
        for key, row in kept
    ]
    return {seat.key: seat for seat in cap_rows_per_key(ranked, cap)}


def _hit(
    input: MemorySearchInput, answer: KeyAnswer, row: MemoryRow, c: _Fused, seat: Seat
) -> _MemorySearchHit:
    """One hit, every field from the version served, scored as the place it holds
    (`seat`). A refused text is a hit with no text. A key only the words leg returned
    has no vector distance: it carries the distance of no similarity."""
    decision = answer.decision
    by_vector = c.distance is not None
    distance = float(c.distance) if c.distance is not None else 1.0
    hit = _MemorySearchHit(
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        content_excerpt="" if answer.refused else _text(row),
        distance=distance,
        similarity=max(0.0, 1.0 - distance),
        rank_score=seat.rank_score,
        score_components=seat.score_components,
        temporal_anchor=_iso(row.temporal_anchor),
        temporal_confidence=float(row.temporal_confidence or 0.0),
        valid_at=_iso(row.valid_at),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        namespace=input.namespace,
        status=row.status,
        version=row.version,
        created_at=_iso(row.created_at),
        source_class=row.source_class,
        source_resource_id=row.source_resource_id or "",
        tags=list(row.tags) if input.include_tags else None,
        superseded_at=_iso(answer.superseded_at) or None,
        matched_on="vector" if by_vector else "words",
        recorded_at=answer.recorded_at,
        actor=row.actor,
        valid_from=decision.valid_from,
        valid_to=row.valid_to,
        valid_basis=decision.valid_basis,
        since="current" if answer.since == "current" else "changed",
        status_dated=decision.status_dated,
        withheld="refused" if answer.refused else None,
    )
    hit._row_tags = tuple(row.tags)
    hit._row_identity = (row.agent, row.user_id, row.session_id)
    hit._row_content_sha256 = str(row.content_sha256)
    return hit


def _matches(search: SearchSet) -> Any:
    """The search's content filters on a version already read: the as-of set applies
    them to each head, and leaves a head whose rows differ to this test."""

    def matches(row: MemoryRow) -> bool:
        if search.memory_type is not None:
            if row.memory_type != search.memory_type:
                return False
        elif row.memory_type in search.excluded_types:
            return False
        if search.tag_filter is not None and not tags_match(search.tag_filter, row.tags):
            return False
        return search.run_id is None or row.run_id == search.run_id

    return matches


def _shared_key(memory_key: str) -> KeyId:
    return (*store.SHARED_IDENTITY, memory_key)


def _is_shared(key: KeyId) -> bool:
    return key[:3] == store.SHARED_IDENTITY


async def _shared_set(input: MemorySearchInput, search: SearchSet, instants: Instants) -> SharedSet:
    """The namespace's shared copies at the record time asked, less the keys the
    request excludes. A shared copy carries no tag, run, user or session: a request
    that filters by one reads none, and `exclude_tags` leaves every one. A world time does
    not narrow them: a shared copy has no validity columns and is judged by the record time
    alone."""
    query = search.query
    if (
        (search.tag_filter is not None and search.tag_filter.tags)
        or search.run_id is not None
        or search.session_ids
        or query.user_id not in ("*", "-")
        or query.session_id not in ("*", "-")
    ):
        return SharedSet()
    shared = await past_time.shared_at(input.org, input.namespace, instants.record_ns)
    if not search.exclude_keys:
        return shared
    kept = {k: c for k, c in shared.copies.items() if k not in search.exclude_keys}
    return replace(shared, copies=kept)


async def _shared_legs(
    input: MemorySearchInput,
    search: SearchSet,
    shared: SharedSet,
    vector: list[float] | None,
    model: str,
    limit: int,
) -> tuple[list[Candidate], list[Candidate]]:
    """The candidates of the vector leg and of the words leg among `shared`'s copies,
    each in its order and at most `limit` of them. The vector leg ranks the stored
    vector of a copy unchanged since the time asked; the words leg scores the text of
    every copy, so a copy that changed since is found by its words alone. No text of a
    past copy is embedded."""
    pairs = [(c.memory_key, c.version) for c in shared.copies.values()]
    if not pairs:
        return [], []
    org, namespace = input.org, input.namespace
    types = (search.memory_type, search.excluded_types)

    async def by_vector() -> list[Candidate]:
        if vector is None:
            return []
        sql, params = store.shared_vector_leg(org, namespace, model, vector, limit, *types)
        sql += await store.codes_settings(limit)
        # The scan of the shared vectors runs on the request's slot, as the private one.
        with tenant_slots.vector_scan(org):
            return await store.shared_candidates(sql, params, pairs, "value_distance")

    async def by_words() -> list[Candidate]:
        if input.search_mode == "semantic":
            return []
        score_params: dict[str, Any] = {}
        score = _lexical_score_expr(_words_query(input, model, "lexical"), score_params)
        sql, params = store.shared_words_leg(org, namespace, score, limit, *types)
        return await store.shared_candidates(sql, params | score_params, pairs, "score")

    with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
        vectors, words = await gather_or_cancel(by_vector(), by_words())
    return vectors, words


def _shared_hit(input: MemorySearchInput, served: SharedServed, c: _Fused) -> _MemorySearchHit:
    """One hit for a shared copy, every field from the row of the history of shared
    copies: the identity a shared row carries with no time field, the version that was
    current at the time asked and who promoted it. A refused text is a hit with no
    text; a copy only the words leg returned carries the distance of no similarity."""
    copy, row = served.copy, served.row
    by_vector = c.distance is not None
    distance = float(c.distance) if c.distance is not None else 1.0
    agent, user_id, session_id = store.SHARED_IDENTITY
    hit = _MemorySearchHit(
        memory_key=copy.memory_key,
        memory_type=str(row["memory_type"]),
        content_excerpt=(
            "" if served.refused else build_excerpt(str(row["value"]), memory_key=copy.memory_key)
        ),
        distance=distance,
        similarity=max(0.0, 1.0 - distance),
        rank_score=c.score,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        namespace=input.namespace,
        version=copy.version,
        superseded_at=_iso(copy.superseded_at) or None,
        matched_on="vector" if by_vector else "words",
        recorded_at=version_time(copy.version),
        actor=str(row["promoted_by"]),
        since=copy.since,
        withheld="refused" if served.refused else None,
    )
    hit._row_identity = store.SHARED_IDENTITY
    return hit


@dataclass(frozen=True)
class _Ranked:
    """The candidates of a search at another time, fused."""

    fused: list[_Fused]
    # The candidates the guards judge: the first of each kind, the private rows and the
    # shared copies, up to the judged reach.
    judged: list[_Fused]
    # Per kind, when a leg over the kind returned as many candidates as it may: the
    # most a candidate past that leg's limit scores from the leg. None when no leg was
    # full.
    unseen_private: float | None
    unseen_shared: float | None

    def of(self, key: KeyId) -> _Fused:
        """The judged candidate of `key`."""
        return self._by_key[key]

    def unjudged(self, *, shared: bool) -> list[_Fused]:
        """The private candidates, or the shared copies, past the judged reach, in rank
        order."""
        return [c for c in self.fused if _is_shared(c.key) == shared and c.key not in self._by_key]

    @functools.cached_property
    def _by_key(self) -> dict[KeyId, _Fused]:
        return {c.key: c for c in self.judged}


def _past_limit(order: Sequence[Candidate], weight: float, *, shared: bool) -> float:
    """The most a candidate of one kind scores from a leg whose limit left it out: the
    term of the rank after the kind's last candidate in `order`, the leg's merged
    order."""
    last = max((rank for rank, c in enumerate(order, 1) if _is_shared(c.key) == shared), default=0)
    return weight / (_RRF_K + last + 1)


async def _ranked(
    input: MemorySearchInput,
    instants: Instants,
    search: SearchSet,
    shared: SharedSet,
    vector: list[float] | None,
    model: str,
    started_s: int,
) -> _Ranked:
    """The private candidates (none with `scope: "shared"`) and the shared copies of
    `shared`, ranked by the two legs and fused."""
    limit = _leg_limit(input, instants)
    found: list[list[Candidate]] = [[], []]
    if input.scope != "shared":
        found = list(await _legs(input, instants, search, vector, model, started_s, limit))
    found += await _shared_legs(input, search, shared, vector, model, limit)
    # A candidate is told as a shared copy by its identity, which a private row may
    # carry too: a row under that agent with no user and no session. It is not served
    # as a private row and is none of the shared set's copies, so it is no candidate.
    private = [[c for c in leg if not _is_shared(c.key)] for leg in found[:2]]
    # Each leg's order holds the private candidates and the shared copies by one
    # measure: two statements ranked them, over two tables, so they are merged here.
    by_vector = sorted([*private[0], *found[2]], key=lambda c: c.measure)
    by_words = sorted([*private[1], *found[3]], key=lambda c: -c.measure)
    w_lex = _rrf_lexical_weight(_words_query(input, model))
    fused = fuse(by_vector, by_words, w_lex)
    # About the record alone the as-of set has applied the rule, so the guards turn few
    # candidates down; about a world time the rule judges every candidate. Each kind is
    # judged to its own reach: a shared copy takes no judged place from a private row,
    # whether the fence hides the copy or the history no longer serves it.
    reach = _JUDGED_MAX if instants.world is not None else max(2 * input.top_k, input.top_k + 20)
    rows = [c for c in fused if not _is_shared(c.key)]
    copies = [c for c in fused if _is_shared(c.key)]
    orders = ((by_vector, 1.0), (by_words, w_lex))

    def unseen(legs: Sequence[Sequence[Candidate]], *, of_copies: bool) -> float | None:
        # Each full leg bounds its own term for a candidate it left out. The sum of the
        # vector term and the words term is not bounded here: such a candidate is scored
        # by the leg that returned it alone, or not at all.
        terms = [
            _past_limit(order, weight, shared=of_copies)
            for leg, (order, weight) in zip(legs, orders, strict=True)
            if len(leg) >= limit
        ]
        return max(terms, default=None)

    return _Ranked(
        fused,
        [*rows[:reach], *copies[:reach]],
        unseen_private=unseen(found[:2], of_copies=False),
        unseen_shared=unseen(found[2:], of_copies=True),
    )


def _cuts(
    ranked: _Ranked, hits: Sequence[_MemorySearchHit], top_k: int, embed_failed: bool
) -> tuple[bool, bool]:
    """Whether candidates may be missing from `hits`, the answer in rank order: of the
    private rows, and of the shared copies. A kind may miss candidates when the vector
    leg did not run, when fewer than `top_k` hits are left although a leg over the kind
    was full or candidates of it stayed unjudged, when an unjudged candidate of the kind
    ranks at or above the last hit, and when a candidate past the limit of a full leg
    over the kind may score what the last hit scores from that leg alone. Each kind is
    judged to its own reach, so one kind can fill `top_k` while a candidate of the
    other, unjudged or past a leg's limit, outranks those hits."""
    short = len(hits) < top_k
    last = hits[-1].rank_score if hits else 0.0

    def cut(unseen: float | None, unjudged: Sequence[_Fused]) -> bool:
        more = unseen is not None or bool(unjudged)
        outranked = bool(unjudged) and unjudged[0].score >= last
        beyond = unseen is not None and unseen >= last
        return embed_failed or (short and more) or outranked or beyond

    return (
        cut(ranked.unseen_private, ranked.unjudged(shared=False)),
        cut(ranked.unseen_shared, ranked.unjudged(shared=True)),
    )


# A hit, and the version row it serves with its text: the row a receipt is left for.
_Served = tuple[_MemorySearchHit, MemoryRow | None]


async def _private_hits(
    input: MemorySearchInput,
    instants: Instants,
    search: SearchSet,
    rule: ReadRule,
    ranked: _Ranked,
    started_s: int,
) -> tuple[RankedRead, list[_Served]]:
    """The private candidates of `ranked` the guards serve (`past_time.read_ranked`),
    as hits in rank order. The legs rank rows of the history, so a key whose head the
    history holds no row of is no candidate: the read counts each such key of the
    search's scope among those left out (`past_time.heads_behind`)."""
    scores = {c.key: c.score for c in ranked.judged}
    # The cap of a search with no time field: none for a query that reads every row of
    # a key. It runs on the candidates the rule kept, before any text is read.
    intent = parse_query_intent(input.query, input.observation_date or None)
    cap = rows_per_key(intent.query_shape if intent else "")
    block: dict[KeyId, Seat] = {}

    def choose(kept: Sequence[tuple[KeyId, MemoryRow]]) -> list[KeyId]:
        block.update(seats(input.namespace, kept, scores, cap))
        return list(block)

    read = await past_time.read_ranked(
        input.org,
        input.namespace,
        instants,
        [(c.key, c.sha) for c in ranked.judged if not _is_shared(c.key)],
        limit=int(input.top_k),
        stated_dates_only=input.stated_dates_only,
        rule=rule,
        matches=_matches(search),
        choose=choose,
    )
    behind = await past_time.heads_behind(
        search.query, instants, window=read.window, started_s=started_s, narrow=NARROW_SEARCH
    )
    read = replace(read, left_out=read.left_out + behind)
    served: list[_Served] = []
    for key, answer in read.served.items():
        row = answer.row
        if row is not None:
            hit = _hit(input, answer, row, ranked.of(key), block[key])
            served.append((hit, None if answer.refused else row))
    return read, served


async def _shared_hits(
    input: MemorySearchInput, shared: SharedSet, ranked: _Ranked, started_s: int
) -> tuple[SharedSet, list[_Served], int]:
    """The first `top_k` shared copies of `ranked` the guards serve
    (`past_time.serve_shared`), as hits in rank order; `shared` as the coverage states
    it; and the shared copies in the pool. A judged copy the history no longer serves
    takes no place among the hits, the next ranked one does, and it leaves the pool.
    While an erasure may reach the namespace the answer states the copies as for one
    that shares nothing: no hit, no start of history, no gap and no copy in the pool.
    The private hits keep the scores of the fusion the copies ranked in. No receipt is
    left for a shared copy."""
    if shared == SharedSet():
        return shared, [], 0
    top_k = int(input.top_k)
    copies = [shared.copies[c.key[3]] for c in ranked.judged if _is_shared(c.key)]
    served = await past_time.serve_shared(
        input.org, input.namespace, copies, started_s, limit=top_k
    )
    if served is None:
        return SharedSet(), [], 0
    # The copies the statement passed: those it read and did not serve. It read every
    # copy, or with `top_k` served those up to the last one served.
    read = len(copies)
    if len(served) >= top_k:
        read = [c.memory_key for c in copies].index(list(served)[-1]) + 1
    pool = sum(_is_shared(c.key) for c in ranked.fused) - (read - len(served))
    hits: list[_Served] = [
        (_shared_hit(input, s, ranked.of(_shared_key(key))), None) for key, s in served.items()
    ]
    return shared, hits, pool


async def search_at(
    input: MemorySearchInput, instants: Instants, *, searched: Sequence[Kind] = MEMORY_KINDS
) -> MemorySearchOutput:
    """memory.search at `instants`, over the addressed namespace alone, with what it
    covers. `searched` names the kinds the calling op returns with no time field and
    not with one.

    The private scope returns the rows the identity held at the time asked and the
    namespace's shared copies at that time, as a search with no time field adds the
    namespace's shared rows; the shared scope returns the shared copies alone. The
    shared copies enter the two legs' orders beside the private candidates and the one
    fusion, and are then served under their own guards (`past_time.serve_shared`).

    Under the Postgres authority the search first waits until ClickHouse holds the
    namespace's committed revisions, or answers 503 PROJECTION_BEHIND; a parked revision
    is not waited for and is named in `degraded`. A store or a ledger that fails fails
    the request: there is no partial answer. A scope past a ceiling of one request is
    refused, never read in part."""
    from server.memory.app.read_receipts import note_row
    from server.observability.budget_shape import note_budget_shape

    note_budget_shape("past_time")
    started_s = int(time.time())
    input, ceiling = _settled(input)
    await pg_validation.admit(input.org, [input.namespace], owed=MEMORY_ROW, parked="history")
    if input.search_mode != "lexical":  # a words-only search scans no vector
        # The org's scan share is checked before the query is embedded.
        tenant_slots.check_vector_scan(input.org)
    embedder = get_embedder()
    model = str(embedder.model_name)
    vector = await _query_vector(input, embedder)
    embed_failed = vector is None and input.search_mode != "lexical"
    search, rule = _search_set(input, instants)
    shared = await _shared_set(input, search, instants)
    ranked = await _ranked(input, instants, search, shared, vector, model, started_s)
    read: RankedRead | None = None
    served: list[_Served] = []
    if input.scope != "shared":
        read, served = await _private_hits(input, instants, search, rule, ranked, started_s)
    shared, shared_served, shared_pool = await _shared_hits(input, shared, ranked, started_s)
    # The private hits and the shared copies, each in rank order, as one order.
    served = sorted(served + shared_served, key=lambda pair: -pair[0].rank_score)
    served = served[: int(input.top_k)]
    hits = [hit for hit, _ in served]
    for _, row in served:
        if row is not None:
            note_row(row)  # the revision this search served with its text
    _apply_bodies(hits, input)
    # A namespace with no shared copy to rank, or one the fence hides, misses none.
    cut, shared_cut = _cuts(ranked, hits, int(input.top_k), embed_failed)
    shared_cut = shared_cut and bool(shared.copies)
    _schedule_exposure(input, hits)
    if read is None:
        coverage = past_time.shared_coverage(
            instants, input.namespace, shared, searched=searched, cut=shared_cut
        )
    else:
        coverage = read.coverage(
            instants,
            input.namespace,
            searched=searched,
            cut=cut,
            shared=shared,
            shared_cut=shared_cut,
        )
    return MemorySearchOutput(
        results=hits,
        coverage=coverage,
        namespaces_searched=[input.namespace],
        # The pool at the time asked: the judged private candidates the rule kept, the
        # private candidates past the judged reach, which no rule has turned down, and
        # the ranked shared copies less those the history no longer serves.
        candidates_total=(
            (read.pool if read else 0) + len(ranked.unjudged(shared=False)) + shared_pool
        ),
        embedding_model=model,
        top_k_ceiling=ceiling,
        degraded=degradations.current(),
        abstain=not hits,
        abstain_reason=""
        if hits
        else "nothing recorded at the time asked matches the query"
        + agent_filter_note(input.agent, input.scope),
        abstain_code="" if hits else "no_match",
        retrieval_plan="past_time",
    )
