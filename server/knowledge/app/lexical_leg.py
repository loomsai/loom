"""knowledge.search's ranked lexical leg: rank first, read rows second.

A ranking statement orders the candidates by BM25 and returns keys; it reads no vector
and no stored text. The page rule (`domain.ranked_page`) then says which keys make the
page, and their hit columns and exact distances are read at those keys
(`source_candidates.chunks_at`). Two rows of one score are ordered by distance, so
only a tie group the page's cut splits needs distances to pick its rows.

Two statements rank, and a namespace takes one of them (`bm25.postings_namespaces`):

- A namespace whose postings are complete is ranked from `loom.chunk_terms`
  (`store.chunk_terms.ranked`): the statement reads the rows of the query's terms and
  returns version ids, whose keys one read of the chunk rows gives. The postings only
  rank: `loom.chunks` decides what is returned, so an id whose row the request's scope
  does not hold is skipped and, when that leaves the page short, the ranking's next
  window is read.
- Every other namespace is ranked over the two lower-case text columns of its chunks
  (`store.lexical.ranked`).

Both score a chunk by the same expression over the same counts and length, so a request
that reads namespaces of both kinds merges the two pages in the leg's order.

A postings ranking over a namespace of at least `knowledge_bm25_prune_min_chunks` live
chunks (`bm25.pruned_namespaces`) reads only the postings that can reach each window
(`domain.bm25_prune`): an exact seed bounds the window's score, and the rows are those
scoring every posting returns. A needed word with more postings in a namespace than
`knowledge_bm25_capped_blocks_max` blocks makes the ranking read the postings below a
horizon of the namespace, a sample: the page is `capped`, and the answer names
`knowledge: lexical_capped` in `degraded`.

A fused search (`q.rows_after_fusion`) takes the leg's order and no row: the hits are
keys and scores, and the only vectors read are those of hits that share a score, whose
distances order them. The rows of the hits the fused page keeps are read afterwards
(`read`).

The exact-key leg takes the same three steps over its own statements (`keys_page`): it
ranks by how many of the query's keys a chunk holds, and its page is cut by the same
rule."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from server.core import request_work
from server.core.background import gather_or_cancel
from server.core.ch import stops_when_cut
from server.core.repo_base import _default_client
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import copy_freshness, coverage_tally, search
from server.knowledge.domain import bm25_prune, ranked_page
from server.knowledge.domain.assigned_source import counted_columns, stale_column
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.store import chunk_terms, lexical, source_candidates
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The ranking returns this many times the page: a tie group that ends inside it is
# ordered by exact distance, and it bounds the row read at that many keys.
_PAGES_RANKED = 2
# The windows a postings ranking reads at most, each twice the one before: 62 times
# the page in all. Past them the page is returned short. The postings worker removes
# the ids whose chunks are gone, at most 500 versions of a namespace every two minutes.
_WINDOWS = 5  # not a setting: bounds the statements of one search
# What the row read returns beside a hit's columns.
_FIELDS = (
    source_candidates.HIT_FIELDS + ", cosineDistance(embedding, {q:Array(Float32)}) AS distance"
)

# What the exact-key leg's row read returns: the query's keys the chunk holds too.
_KEY_FIELDS = f"{_FIELDS}, {lexical.KEYS_MATCHED} AS matched"

# What the read of a tie group's distances returns beside the keys: no text.
_DISTANCE = "cosineDistance(embedding, {q:Array(Float32)}) AS distance"
# The distance of a hit ranked without its row, until a tie or the page needs the exact one.
_UNREAD_DISTANCE = float("inf")

# A ranked chunk of the postings: its version id and its position in the version.
_Id = tuple[int, int]

# How a lexical page scored its candidates: `pruned` (from the postings that can reach
# the page, with the rows scoring every posting returns), `exhaustive` (every posting or
# every chunk's text) or `capped` (a sample of a namespace's postings). The first held
# names a merged page or a request.
LexicalPath = Literal["capped", "pruned", "exhaustive"]
_PATHS: tuple[LexicalPath, ...] = ("capped", "pruned", "exhaustive")


def first_path(paths: Iterable[str | None]) -> LexicalPath | None:
    """Of the `paths` of pages or searches merged into one, the one that read least:
    one that read a sample leaves the answer incomplete, and one that pruned names it.
    None when none ranked."""
    held = set(paths)
    return next((path for path in _PATHS if path in held), None)


@dataclass(frozen=True)
class LexicalPage:
    hits: list[search.ChunkHit]
    # The tie group at the page's cut ran past the ranked rows and was ordered through
    # the compact-code read's short list: exact when the group fits in it.
    shortlisted: bool = False
    # What ranked the page's namespaces: `postings`, `text` or both, in that order; none
    # when no ranking statement ran. `keys` for the exact-key leg's page.
    methods: tuple[str, ...] = ()
    # How the page scored its candidates; none for the exact-key leg's page and when no
    # ranking statement ran.
    lexical: LexicalPath | None = None


@dataclass
class Report:
    """The pages the lexical legs of one request returned, by the namespaces each
    ranked. A later leg over the same namespaces replaces the earlier one: a search
    that fetches a deeper page serves that page alone. It is the request's one report
    of its legs, so the literal leg records its failure here too."""

    pages: dict[tuple[str, ...], LexicalPage] = field(default_factory=dict)
    # The pages the exact-key legs returned, kept the same way.
    key_pages: dict[tuple[str, ...], LexicalPage] = field(default_factory=dict)
    # A literal leg failed and its search went on without it (`search.literal_dropped`),
    # over the ordinary scan or the mirrored copies.
    literal_dropped: bool = False

    def lexical_methods(self) -> list[str]:
        return sorted({method for page in self.pages.values() for method in page.methods})

    def lexical_path(self) -> LexicalPath | None:
        """How the lexical legs scored: `capped` when a page ranked a sample, else
        `pruned`, else `exhaustive`; none when no lexical page was ranked."""
        return first_path(page.lexical for page in self.pages.values())

    def tie_shortlisted_legs(self) -> list[str]:
        """The legs whose tie group at the page's cut was ordered through the short list."""
        legs = {"lexical": self.pages, "keys": self.key_pages}
        return [
            leg for leg, pages in legs.items() if any(page.shortlisted for page in pages.values())
        ]


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_lexical_leg_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record the page of every lexical leg run inside the block, in the report it
    yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


def note_literal_dropped() -> None:
    """Record in the open report that a literal leg failed; outside a report, nothing."""
    report = _report.get()
    if report is not None:
        report.literal_dropped = True


def _key(row: dict[str, Any]) -> source_candidates.VersionKey:
    return (row["namespace"], row["source_uri"], int(row["chunk_idx"]), int(row["doc_version"]))


def _order(hit: search.ChunkHit) -> tuple[float, float, str, str, int, int]:
    """The leg's order: score descending, then distance, then key."""
    return (
        -hit.lexical_score,
        hit.distance,
        hit.namespace,
        hit.source_uri,
        hit.chunk_idx,
        hit.doc_version,
    )


async def rank(q: search.HybridSearchQuery, *, ch: search._CHClient | None = None) -> LexicalPage:
    """The `q.top_k` best chunks by `(BM25 DESC, distance ASC, key)` among those in
    which a query token has a positive count. A query token above `TERM_MAX_BYTES` is
    dropped: the postings hold no such term, so neither statement counts it. Nothing
    without tokens, corpus statistics or a namespace, before any statement.

    The namespaces whose postings are complete are ranked from them and the others from
    their text; with both kinds, each gives its page and the two merge in the leg's
    order. A search at a past record time ranks from text alone: the postings name the
    versions retired now. The page says what ranked it (`methods`) and, inside
    `reporting()`, is recorded for the answer.

    With `q.rows_after_fusion` the page is in the same order and no row is read: each
    hit is its key and score (`ChunkHit.unread`), and a hit that shares its score with
    another carries the exact distance that orders the two (`_tie_ordered`)."""
    if not q.tokens or not q.idfs or len(q.idfs) != len(q.tokens) or q.avgdl <= 0:
        return LexicalPage([])
    scored = [
        (token, idf)
        for token, idf in zip(q.tokens, q.idfs, strict=True)
        if len(token.encode()) <= TERM_MAX_BYTES
    ]
    if not scored or not q.namespaces:
        return LexicalPage([])
    q = dataclasses.replace(
        q, tokens=[token for token, _ in scored], idfs=[idf for _, idf in scored]
    )
    ch = ch or _default_client()
    posted: frozenset[str] = frozenset()
    if q.record_ns is None:
        posted = await knowledge_bm25.postings_namespaces(
            ch, org=q.org, namespaces=list(q.namespaces), embedding_model=q.embedding_model
        )
    from_postings = tuple(ns for ns in q.namespaces if ns in posted)
    from_text = tuple(ns for ns in q.namespaces if ns not in posted)
    _count_ranked("postings", len(from_postings))
    _count_ranked("text", len(from_text))
    pruned: tuple[str, ...] = ()
    if from_postings:
        # The corpus read `postings_namespaces` made is kept: no statement.
        large = await knowledge_bm25.pruned_namespaces(
            ch, org=q.org, namespaces=list(from_postings), embedding_model=q.embedding_model
        )
        pruned = tuple(ns for ns in from_postings if ns in large)
    if not from_postings:
        parts = [await _text_page(q, ch)]
    elif not from_text:
        parts = [await _postings_page(q, ch, pruned)]
    else:
        parts = list(
            await asyncio.gather(
                _postings_page(dataclasses.replace(q, namespaces=from_postings), ch, pruned),
                _text_page(dataclasses.replace(q, namespaces=from_text), ch),
            )
        )
    if len(parts) == 1 and not q.rows_after_fusion:
        (page,) = parts
    else:
        hits = [hit for part in parts for hit in part.hits]
        if q.rows_after_fusion:
            hits = await _tie_ordered(q, ch, hits)
        hits = sorted(hits, key=_order)[: q.top_k]
        page = LexicalPage(
            hits,
            shortlisted=any(_group_served(part, hits) for part in parts),
            methods=tuple(method for part in parts for method in part.methods),
            lexical=first_path(part.lexical for part in parts),
        )
    report = _report.get()
    if report is not None:
        report.pages[tuple(q.namespaces)] = page
    return page


def _group_served(part: LexicalPage, served: list[search.ChunkHit]) -> bool:
    """Whether the short list chose a row of `served`, the merged page: `part`'s tie
    group was ordered through it, and a chunk of the group, which holds the lowest
    score of the part's page, is among `served`."""
    if not part.shortlisted or not part.hits:
        return False
    tied = part.hits[-1].lexical_score
    group = {search.key_of(hit) for hit in part.hits if hit.lexical_score == tied}
    return any(search.key_of(hit) in group for hit in served)


async def _tie_ordered(
    q: search.HybridSearchQuery, ch: search._CHClient, hits: list[search.ChunkHit]
) -> list[search.ChunkHit]:
    """`hits` ranked without rows, each one that shares its score with another carrying
    its exact distance, which orders the two: one read of the distances alone, at the
    keys of those hits that have none yet. A hit of such a group whose row the scope no
    longer holds is left out. A hit whose score no other has is ordered by the score
    and reads nothing, and so does one the group statement gave its distance (`_page`)."""
    shared = Counter(hit.lexical_score for hit in hits)
    tied = {
        search.key_of(hit)
        for hit in hits
        if shared[hit.lexical_score] > 1 and hit.distance == _UNREAD_DISTANCE
    }
    if not tied:
        return hits
    near = await distances(q, [hit for hit in hits if search.key_of(hit) in tied], ch=ch)
    ordered = []
    for hit in hits:
        if (key := search.key_of(hit)) not in tied:
            ordered.append(hit)
        elif (distance := near.get(key)) is not None:
            ordered.append(dataclasses.replace(hit, distance=distance))
    return ordered


async def distances(
    q: search.HybridSearchQuery,
    hits: Sequence[search.ChunkHit],
    *,
    ch: search._CHClient | None = None,
) -> dict[source_candidates.VersionKey, float]:
    """The exact distance of each of `hits` whose row the request's scope holds
    (`search._where`), read at the hits' keys: the vector is read and no text."""
    ch = ch or _default_client()
    where, common = await search._where(q, ch)
    rows = await _rows(ch, [search.key_of(hit) for hit in hits], where, common, _DISTANCE)
    return {key: float(row["distance"]) for key, row in rows.items()}


async def read(
    q: search.HybridSearchQuery,
    hits: Sequence[search.ChunkHit],
    *,
    ch: search._CHClient | None = None,
) -> dict[source_candidates.VersionKey, search.ChunkHit]:
    """Each of `hits`, ranked without its row, as the hit its row makes: the hit columns
    and the exact distance at its key under the request's scope (`search._where`), with
    the scores and match kinds the hit has. A hit whose row the scope does not hold (a
    chunk retired since the ranking) has no entry, and no other version stands in. A hit
    that a tie gave its distance keeps it: its vector is not read a second time. The rows
    of the hits without a distance and the text of the others are two statements, sent at
    once."""
    ch = ch or _default_client()
    where, common = await search._where(q, ch)
    near = {search.key_of(hit): hit.distance for hit in hits if hit.distance != _UNREAD_DISTANCE}
    lacking = [key for hit in hits if (key := search.key_of(hit)) not in near]
    rows, text = await asyncio.gather(
        _rows(ch, lacking, where, common),
        _rows(ch, list(near), where, common, source_candidates.HIT_FIELDS),
    )
    rows |= {key: {**row, "distance": near[key]} for key, row in text.items()}
    return {
        key: dataclasses.replace(
            _hit(key, rows[key], hit.lexical_score), score=hit.score, matched=hit.matched
        )
        for hit in hits
        if (key := search.key_of(hit)) in rows
    }


async def keys_page(
    q: search.HybridSearchQuery, *, ch: search._CHClient | None = None
) -> LexicalPage:
    """The exact-key leg's page: the `q.top_k` best chunks by `(keys matched DESC,
    distance ASC, key)` among those whose `keys` hold one of `q.keys`. One ranking
    statement, which reads no vector and no text (`lexical.keys_ranked`), and one row
    read when the cut splits no tie group; a group that runs past the ranked rows adds
    one statement that orders it by distance (`lexical.keys_tie_group`). Every hit
    carries its row, its exact distance and the query's keys it holds. Inside
    `reporting()` the page is recorded for the answer."""
    ch = ch or _default_client()
    where, common = await search._where(q, ch)
    named = {**common, "query_keys": list(q.keys)}
    top_k = int(q.top_k)
    window = _PAGES_RANKED * top_k
    ranking = await lexical.keys_ranked(ch, where, named, window=window)
    plan = ranked_page.plan([int(r["matched_n"]) for r in ranking], top_k=top_k, window=window)
    _count_keys(plan.resolution)

    async def group() -> list[dict[str, Any]]:
        return await lexical.keys_tie_group(
            ch, where, named, matched_n=plan.bits, places=plan.places, page_rows=top_k
        )

    page = await _page(
        ch,
        plan,
        method="keys",
        head=[_key(r) for r in ranking[: plan.head]],
        tied=[_key(r) for r in ranking[plan.start : plan.end]],
        scores={_key(r): float(r["matched_n"]) for r in ranking},
        group_score=float(plan.bits),
        group=group,
        rows={},
        scope=(where, named),
        unread=False,
        fields=_KEY_FIELDS,
        hit=_key_hit,
    )
    report = _report.get()
    if report is not None:
        report.key_pages[tuple(q.namespaces)] = page
    return page


async def _text_page(q: search.HybridSearchQuery, ch: search._CHClient) -> LexicalPage:
    """The page of namespaces ranked over their chunks' text. One ranking statement and
    one row read when the cut splits no tie group; a group that runs past the ranked
    rows adds one statement that orders it by distance. A key the ranking returned that
    the row read does not (a chunk retired between the two) is dropped.

    A key that holds several rows is one hit: the ranking keeps one row of a key, with
    the best of its scores, and the row read returns one row of it. The group
    statement returns rows, so a key repeated among a group's nearest rows fills its
    places once and the page is shorter by the repeats."""
    # served: hidden_text.served
    scope, common, held = await search._held_where(q, ch)
    where = search._leaving_out(scope, common, held)
    scored = _scored(q, common)
    window = _PAGES_RANKED * int(q.top_k)

    async def rank(counted: tuple[str, str] | None) -> list[dict[str, Any]]:
        # served: hidden_text.served
        return await lexical.ranked(
            ch,
            where if counted is None else scope,
            scored,
            window=window,
            counted=counted_columns(counted),
        )

    # An answer that reports coverage counts the copies the ranking withheld.
    ranking, held_rows = await copy_freshness.counted_read(held, scored, window, rank)
    plan = ranked_page.plan(
        [int(r["lexical_bits"]) for r in ranking], top_k=int(q.top_k), window=window
    )
    _count(plan.resolution)

    async def group() -> list[dict[str, Any]]:
        # served: hidden_text.served
        return await lexical.tie_group(ch, where, scored, bits=plan.bits, places=plan.places)

    page = await _page(
        ch,
        plan,
        method="text",
        head=[_key(r) for r in ranking[: plan.head]],
        tied=[_key(r) for r in ranking[plan.start : plan.end]],
        # A key the ranking returned keeps the score it has there: the best of its
        # rows, which is above the group's when another row of it is in the group.
        scores={_key(r): float(r["lexical"]) for r in ranking},
        group_score=float(ranking[plan.start]["lexical"]) if plan.places else 0.0,
        group=group,
        rows={},
        scope=(where, common),
        unread=q.rows_after_fusion,
        lexical="exhaustive",
    )
    _count_ahead(held_rows, page, int(q.top_k))
    return page


def _scored(q: search.HybridSearchQuery, common: dict[str, Any]) -> dict[str, Any]:
    """`common` with what the text ranking binds to score `q`: its tokens and their BM25
    statistics. The postings ranking binds the same, beside each token on its own."""
    return {
        **common,
        "toks": q.tokens,
        "idfs": [float(x) for x in q.idfs],
        "avgdl": float(q.avgdl),
    }


def _count_ahead(held: Iterable[dict[str, Any]], page: LexicalPage, top_k: int) -> None:
    """Count into the open tally the copies of the `held` rows a ranking left out, each
    with its score, that rank ahead of `page`'s last hit: those that score at least its
    score, or every one when the page is short."""
    scores = [hit.lexical_score for hit in page.hits]
    floor = min(scores) if len(scores) >= top_k else float("-inf")
    copy_freshness.count_held(row for row in held if float(row["lexical"]) >= floor)


@dataclass
class _Postings:
    """One request's reads behind a postings ranking: the windows of the ranking, the
    key of each ranked id and the rows of loom.chunks at those keys."""

    q: search.HybridSearchQuery
    ch: search._CHClient
    # The request's WHERE over loom.chunks and its parameters, and those of the ranking.
    where: list[str]
    common: dict[str, Any]
    params: dict[str, Any]
    # The WHERE holds a term the postings do not carry: the ranking takes it as a key set.
    narrowed: bool
    # The namespaces large enough to prune: with any, each window reads only the
    # postings that can reach it, and these give its seed and its horizons.
    pruned: tuple[str, ...] = ()
    # The copies the WHERE leaves out for their state, and the WHERE without that term,
    # which the count of those copies reads (`_count_held`).
    held: copy_freshness.Withheld = field(default_factory=copy_freshness.Withheld)
    scope: list[str] = field(default_factory=list)
    # The size of the next window, and whether the last one was full: rows may follow it.
    window: int = 0
    windows: int = 0
    full: bool = True
    after: chunk_terms.RankedRow | None = None
    # The rows the windows read so far, the last one's included: its bound's depth.
    depth: int = 0
    # The last window's plan, which the tie group's statement reads under.
    pruning: bm25_prune.Pruning | None = None
    # Each namespace's horizon, read the first time a window is capped and kept, so
    # every later window ranks the same sample; empty when no term held more postings
    # than the cap after all.
    horizons: dict[str, tuple[int, int]] | None = None
    # Each token's frequency in each pruned namespace and its bound, read for the first
    # window: the statistics do not change between the windows of one search.
    dfs: dict[tuple[str, str], int] | None = None
    bounds: list[bm25_prune.TermBound] = field(default_factory=list)
    keys: dict[_Id, source_candidates.VersionKey] = field(default_factory=dict)
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = field(default_factory=dict)

    def more(self) -> bool:
        """Whether the ranking may hold rows after the last window and may be asked."""
        return self.full and self.windows < _WINDOWS

    @property
    def key_set(self) -> Sequence[str]:
        return self.where if self.narrowed else ()

    @property
    def lexical(self) -> LexicalPath:
        if self.horizons:
            return "capped"
        return "pruned" if self.pruned else "exhaustive"

    async def next(self) -> list[dict[str, Any]]:
        """The ranking's next window: twice the page first, then twice the one before,
        after the last row of that one."""
        self.window = 2 * self.window or _PAGES_RANKED * int(self.q.top_k)
        self.depth += self.window
        if self.pruned:
            self.pruning = await self._prune()
        rows = await chunk_terms.ranked(
            self.ch,
            self.params,
            tokens=len(self.q.tokens),
            window=self.window,
            shared_only=self.q.shared_only,
            include_hidden=self.q.include_hidden,
            key_set=self.key_set,
            after=self.after,
            pruning=self.pruning,
        )
        self.windows += 1
        self.full = len(rows) == self.window
        if rows:
            last = rows[-1]
            self.after = (int(last["lexical_bits"]), *_id(last))
        return rows

    async def _prune(self) -> bm25_prune.Pruning:
        """The plan of the next window, whose last row is at `depth`: each token's bound
        and largest frequency in a pruned namespace (kept from the statistics read),
        the seed's exact scores, and the horizons the first time an essential token
        holds more postings than the cap. Once the horizons are read, a window ranks
        below them and reads under no plan: it sends no seed."""
        if self.horizons and self.pruning is not None:
            return self.pruning
        q = self.q
        cap = settings.knowledge_bm25_capped_blocks_max * bm25_prune.POSTINGS_PER_BLOCK
        if self.dfs is None:
            self.dfs = dfs = await knowledge_bm25.dfs(
                self.ch, org=q.org, namespaces=list(self.pruned), tokens=q.tokens
            )
            self.bounds = [
                bm25_prune.TermBound(
                    i, bm25_prune.upper_bound(idf), max(dfs[ns, token] for ns in self.pruned)
                )
                for i, (token, idf) in enumerate(zip(q.tokens, q.idfs, strict=True))
            ]
        dfs, bounds = self.dfs, self.bounds
        seeds = bm25_prune.seed_terms(bounds, self.depth, cap)
        scores = await chunk_terms.seed_scores(
            self.ch,
            self.params,
            tokens=len(q.tokens),
            seeds=[(ns, i) for ns in self.pruned for i in seeds],
            depth=self.depth,
            seed_rows=bm25_prune.SEED_PER_PLACE * self.depth,
            shared_only=q.shared_only,
            include_hidden=q.include_hidden,
            key_set=self.key_set,
        )
        plan = bm25_prune.plan(bounds, bm25_prune.theta_from(scores, self.depth), cap)
        if plan.capped and self.horizons is None:
            # The horizon bounds every token past the cap, so a later window with
            # other essential tokens reads at most the cap of each.
            over = [
                (ns, i)
                for i, token in enumerate(q.tokens)
                for ns in self.pruned
                if dfs[ns, token] > cap
            ]
            self.horizons = await chunk_terms.horizons(self.ch, self.params, terms=over, cap=cap)
        log.debug(
            "pruned keyword window at depth %d: theta %.6g, %d of %d tokens essential, capped %s",
            self.depth,
            plan.theta,
            len(plan.essential),
            len(bounds),
            bool(self.horizons),
        )
        return bm25_prune.Pruning(plan, self.horizons or None)

    async def read(self, ranked: list[dict[str, Any]]) -> None:
        """Read the key of each of `ranked` not read yet, then the rows at those keys
        under the request's scope."""
        ids = [_id(r) for r in ranked if _id(r) not in self.keys]
        found = await chunk_terms.keys(self.ch, self.q.org, self.q.namespaces, ids)
        # An id with no chunk row is asked once.
        self.keys |= dict.fromkeys(ids, ("", "", 0, 0)) | found
        # A fused search asks which keys the scope holds: no text and no vector of them.
        fields = "" if self.q.rows_after_fusion else _FIELDS
        self.rows |= await _rows(self.ch, list(found.values()), self.where, self.common, fields)

    def live(self, ranked: dict[str, Any]) -> bool:
        """Whether the request's scope holds the row of a ranked id that was read."""
        return self.keys[_id(ranked)] in self.rows

    def key(self, ranked: dict[str, Any]) -> source_candidates.VersionKey:
        return self.keys[_id(ranked)]


def _id(ranked: dict[str, Any]) -> _Id:
    return int(ranked["version_id"]), int(ranked["chunk_idx"])


def _narrowed(q: search.HybridSearchQuery, held: copy_freshness.Withheld) -> bool:
    """Whether the request's WHERE over loom.chunks holds a term beside its scope's,
    `shared_only`'s and `hidden = 0`, which the postings carry: a filter of the request,
    whichever `search._filters` renders, or the copies of a source that are withheld
    (`held`)."""
    filters, _ = search._filters(dataclasses.replace(q, shared_only=False))
    return bool(filters) or bool(held)


def _plan(ranked: list[dict[str, Any]], top_k: int, *, full: bool) -> ranked_page.Plan:
    """The page rule over `ranked`; rows may follow them when the last window was `full`."""
    bits = [int(r["lexical_bits"]) for r in ranked]
    return ranked_page.plan(bits, top_k=top_k, window=len(bits) + (0 if full else 1))


async def _postings_reads(
    q: search.HybridSearchQuery, ch: search._CHClient, pruned: tuple[str, ...]
) -> _Postings:
    """The reads of a postings ranking of `q`, none sent yet: the request's scope over
    loom.chunks and the ranking's parameters."""
    scope, common, held = await search._held_where(q, ch)
    where = search._leaving_out(scope, common, held)
    params = _scored(q, common) | chunk_terms.token_params(q.tokens)
    return _Postings(
        q, ch, where, common, params, _narrowed(q, held), pruned=pruned, held=held, scope=scope
    )


async def _postings_page(
    q: search.HybridSearchQuery, ch: search._CHClient, pruned: tuple[str, ...] = ()
) -> LexicalPage:
    """The page of namespaces ranked from their postings. One ranking statement, one
    key read and one row read when every id the page needs has its row; a tie group
    that runs past the ranked ids adds the statement that orders it by distance. With
    `pruned`, the namespaces large enough to prune, each window adds its seed and the
    first capped one the horizons' read.

    An id the row read does not return (a chunk under another model, a version retired
    since, a posting whose chunk is gone) is skipped: every id of the window is then
    read, and while the rows found do not decide a full page and the last window was
    full, the next window is read after it, `_WINDOWS` at most. Past that the page is
    returned short, counted and named in the answer's `degraded`
    (`knowledge: lexical_page_short`). The text ranking of the whole scope is never
    sent for these namespaces.

    An answer that reports coverage counts the copies the ranking withheld: they are
    ranked from their text beside the ranking (`_held_rows`), and those ahead of the
    page's last hit are counted, as the text ranking counts its own. A ranking that
    fails stops that count; a count that fails leaves the page served."""
    reads = await _postings_reads(q, ch, pruned)
    if not reads.held or not coverage_tally.counting():
        return await _ranked_postings(reads)
    beside: tuple[Awaitable[Any], ...] = (_ranked_postings(reads), _held_rows(reads))
    page: LexicalPage
    page, held = await gather_or_cancel(*beside)
    _count_ahead(held, page, int(q.top_k))
    return page


async def _ranked_postings(reads: _Postings) -> LexicalPage:
    """The page `_postings_page` serves, ranked from the postings under `reads`."""
    q, ch = reads.q, reads.ch
    where, common, params = reads.where, reads.common, reads.params
    top_k = int(q.top_k)

    async def group(plan: ranked_page.Plan) -> list[dict[str, Any]]:
        return await chunk_terms.group_nearest(
            ch,
            where,
            params,
            tokens=len(q.tokens),
            bits=plan.bits,
            places=plan.places,
            shared_only=q.shared_only,
            include_hidden=q.include_hidden,
            pruning=reads.pruning,
        )

    ranked = await reads.next()
    plan = _plan(ranked, top_k, full=reads.full)
    needed = ranked[: plan.head]
    if plan.resolution == "rows":
        needed = needed + ranked[plan.start : plan.end]
    await reads.read(needed)
    decided = all(reads.live(r) for r in needed)
    nearest: list[dict[str, Any]] | None = None
    if decided and plan.resolution == "shortlist":
        # Fewer rows than the group's places: ids of the group have no row.
        nearest = await group(plan)
        decided = len(nearest) >= plan.places
    if not decided:
        nearest = None
        await reads.read(ranked)
        ranked = [r for r in ranked if reads.live(r)]
        while len(ranked) <= top_k and reads.more():
            window = await reads.next()
            await reads.read(window)
            ranked += [r for r in window if reads.live(r)]
        plan = _plan(ranked, top_k, full=reads.full)
        if len(ranked) < top_k and reads.full:
            _count_short()
            # A state of the namespace's postings, no provider's failure.
            degradations.partial("knowledge", "lexical_page_short")
    _count(plan.resolution)
    if reads.horizons:
        # A ranking of a sample, no provider's failure.
        degradations.partial("knowledge", "lexical_capped")

    async def tie_group() -> list[dict[str, Any]]:
        return nearest if nearest is not None else await group(plan)

    tied = ranked[plan.start : plan.end] if plan.resolution == "rows" else []
    return await _page(
        ch,
        plan,
        method="postings",
        head=[reads.key(r) for r in ranked[: plan.head]],
        tied=[reads.key(r) for r in tied],
        scores={reads.key(r): float(r["lexical"]) for r in [*ranked[: plan.head], *tied]},
        group_score=float(ranked[plan.start]["lexical"]) if plan.places else 0.0,
        group=tie_group,
        rows=reads.rows,
        scope=(where, common),
        unread=q.rows_after_fusion,
        lexical=reads.lexical,
    )


async def _held_rows(reads: _Postings) -> list[dict[str, Any]]:
    """The copies a postings ranking withheld, ranked from their text. Its candidates
    leave them out (`_narrowed`), so none of them is ranked there: one statement over
    the ranking's first window (`lexical.ranked`) ranks the copies `reads.held` names
    under the request's scope, selecting `stale` as a counted statement does. The
    copies' chunks are a range of the table's key, read where they hold a query token.
    The statement stops when the ranking fails (`stops_when_cut`). A failed read counts
    nothing and is noted `withheld_copies_uncounted`."""
    # not served: only the withheld copies' addresses are counted; no text leaves here
    q = reads.q
    scored = _scored(q, reads.common)
    held, stale = reads.held.held_sql(scored)
    try:
        with stops_when_cut():
            return await lexical.ranked(
                reads.ch,
                [*reads.scope, held],
                scored,
                window=_PAGES_RANKED * int(q.top_k),
                counted=stale_column(stale),
            )
    except Exception as e:  # noqa: BLE001 — a count that fails must not fail the page it counts for
        degradations.partial("knowledge", "withheld_copies_uncounted", e)
        return []


async def _page(
    ch: search._CHClient,
    plan: ranked_page.Plan,
    *,
    method: str,
    head: list[source_candidates.VersionKey],
    tied: list[source_candidates.VersionKey],
    scores: dict[source_candidates.VersionKey, float],
    group_score: float,
    group: Callable[[], Awaitable[list[dict[str, Any]]]],
    rows: dict[source_candidates.VersionKey, dict[str, Any]],
    scope: tuple[list[str], dict[str, Any]],
    unread: bool,
    fields: str = _FIELDS,
    hit: Callable[[source_candidates.VersionKey, dict[str, Any], float], search.ChunkHit]
    | None = None,
    lexical: LexicalPath | None = None,
) -> LexicalPage:
    """The hits of a page `method` ranked: the keys of `head`, and the tie group's places
    filled from `tied` (the group's ranked keys) by exact distance, or from the rows
    the `group` statement returns when the group ran past the ranked keys. `rows` are
    the rows already read; the others are read at their keys under `scope`, each with
    `fields`, and `hit` makes a row the leg's hit (the lexical leg's unless named). The
    page is in the order `(score DESC, distance ASC, key)`, by the scores of `scores`.

    `unread` reads none: the hits are the keys of `head` and of the whole tie group with
    their scores, and the caller, which reads the distances of the hits that share a
    score, cuts the page (`rank`). A key the `group` statement returned at the group's
    score carries the distance that statement computed. `lexical` is how the ranking
    scored, which the page carries."""
    near: dict[source_candidates.VersionKey, float] = {}
    if plan.resolution == "shortlist":
        nearest = await group()
        tied = [_key(r) for r in nearest]
        scores = dict.fromkeys(tied, group_score) | scores
        # Nearest first: a key repeated among the rows keeps its nearest row's distance.
        near = {
            key: float(r["distance"])
            for r in reversed(nearest)
            if scores[key := _key(r)] == group_score
        }
    if unread:
        return LexicalPage(
            [
                _unread_hit(key, scores[key], near.get(key, _UNREAD_DISTANCE))
                for key in dict.fromkeys([*head, *tied])
            ],
            shortlisted=plan.resolution == "shortlist",
            methods=(method,),
            lexical=lexical,
        )
    wanted = [key for key in dict.fromkeys([*head, *tied]) if key not in rows]
    rows = rows | await _rows(ch, wanted, *scope, fields)
    if plan.resolution == "rows":
        # The whole group was read: its nearest rows fill its places.
        distances = [(float(rows[key]["distance"]), key) for key in tied if key in rows]
        tied = ranked_page.nearest(distances, plan.places)
    kept = [key for key in dict.fromkeys([*head, *tied]) if key in rows]
    kept.sort(key=lambda key: (-scores[key], float(rows[key]["distance"]), key))
    make = hit or _hit
    hits = [make(key, rows[key], scores[key]) for key in kept]
    return LexicalPage(
        hits, shortlisted=plan.resolution == "shortlist", methods=(method,), lexical=lexical
    )


async def _rows(
    ch: search._CHClient,
    keys: list[source_candidates.VersionKey],
    where: list[str],
    common: dict[str, Any],
    fields: str = _FIELDS,
) -> dict[source_candidates.VersionKey, dict[str, Any]]:
    """`fields` of each of `keys` the leg's scope still holds, 64 keys a statement: the
    hit columns and the exact distance unless the caller names others. The query's
    vector is sent only with a read that names it."""
    unnamed = ("top_k",) if "{q:" in fields else ("top_k", "q")
    params = {name: value for name, value in common.items() if name not in unnamed}
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = {}
    for at in range(0, len(keys), 64):
        batch = keys[at : at + 64]
        for row in await source_candidates.chunks_at(batch, fields, where, params, ch=ch):
            rows.setdefault(_key(row), row)
    return rows


def _unread_hit(
    key: source_candidates.VersionKey, score: float, distance: float
) -> search.ChunkHit:
    """A ranked key as a hit without its row, at `distance`: `_UNREAD_DISTANCE` when no
    statement has computed it."""
    return search.ChunkHit(
        namespace=key[0],
        source_uri=key[1],
        chunk_idx=key[2],
        doc_version=key[3],
        content="",
        tags=[],
        distance=distance,
        lexical_score=score,
        score=score,
        unread=True,
    )


def _hit(key: source_candidates.VersionKey, row: dict[str, Any], score: float) -> search.ChunkHit:
    return search.ChunkHit(
        namespace=key[0],
        source_uri=key[1],
        chunk_idx=key[2],
        doc_version=key[3],
        content=row["content"],
        context=row["context"],
        tags=list(row["tags"] or []),
        distance=float(row["distance"]),
        **search._structure(row),
        lexical_score=score,
        ingested_at=row.get("ingested_at"),
        score=score,
        **search._provenance(row),
    )


def _key_hit(
    key: source_candidates.VersionKey, row: dict[str, Any], matched_n: float
) -> search.ChunkHit:
    """A hit of the exact-key leg: the vector leg's hit of the row, scored by its
    distance, with the query's keys the chunk holds."""
    return dataclasses.replace(
        search.vector_hit(row, float(row["distance"])),
        keys_matched=tuple(str(k) for k in row.get("matched") or []),
    )


_COUNTERS: dict[str, Any] = {}
_DESCRIPTIONS = {
    "loom.knowledge.lexical_tie_group": "Ranked lexical pages of knowledge.search, by how "
    "the tie group at the page's cut was ordered (none|rows|shortlist)",
    "loom.knowledge.keys_tie_group": "Ranked exact-key pages of knowledge.search, by how "
    "the tie group at the page's cut was ordered (none|rows|shortlist)",
    "loom.knowledge.lexical_rank": "Namespaces the lexical leg of knowledge.search ranked, "
    "by what ranked them (postings|text)",
    "loom.knowledge.lexical_page_short": "Lexical pages of knowledge.search returned short: "
    "the postings ranked more ids without a row than the windows of one search read",
    "loom.search.lexical_capped": "Searches whose keyword ranking read a sample: a needed "
    "word held more postings in a namespace than knowledge_bm25_capped_blocks_max blocks",
}


def _add(
    name: str,
    n: int,
    attributes: dict[str, str] | None = None,
    *,
    meter: str = "loom.knowledge",
    unit: str = "1",
) -> None:
    """Add `n` to the counter `<meter>.<name>`, made in `unit` the first time. Never
    raises."""
    counter = f"{meter}.{name}"
    try:
        if counter not in _COUNTERS:
            from opentelemetry import metrics as _metrics

            _COUNTERS[counter] = _metrics.get_meter(meter).create_counter(
                name=counter, description=_DESCRIPTIONS[counter], unit=unit
            )
        _COUNTERS[counter].add(n, attributes=attributes)
    except Exception:  # noqa: BLE001 — telemetry must never fail the search
        pass


def _count(resolution: ranked_page.Resolution) -> None:
    """One `loom.knowledge.lexical_tie_group` count for a ranked page, by how the tie
    group at its cut was ordered."""
    _add("lexical_tie_group", 1, {"resolution": resolution})


def _count_keys(resolution: ranked_page.Resolution) -> None:
    """One `loom.knowledge.keys_tie_group` count for a ranked exact-key page, by how
    the tie group at its cut was ordered."""
    _add("keys_tie_group", 1, {"resolution": resolution})


def _count_ranked(method: str, namespaces: int) -> None:
    """`loom.knowledge.lexical_rank`: the namespaces of one request `method` ranked."""
    if namespaces:
        _add("lexical_rank", namespaces, {"method": method})


def _count_short() -> None:
    """One `loom.knowledge.lexical_page_short` count."""
    _add("lexical_page_short", 1)


def count_lexical_capped() -> None:
    """One `loom.search.lexical_capped` count for the request: a search whose keyword
    ranking read a sample of a namespace's postings, counted once however many of the
    request's searches did (`request_work.count_once`). Never raises."""
    if request_work.count_once("loom.search.lexical_capped"):
        _add("lexical_capped", 1, meter="loom.search", unit="{search}")
