"""Namespace-scoped entity resolution: the alias map's automatic joins.

`resolve_entities_for_write` maps each name a write stores that the alias map has never
seen, once: to the head of a stored name it shares a blocking key with
(`server.memory.domain.entity_blocking`), or to itself. A name with a map row is never
mapped again, and nothing a write stores is rewritten by the map: rows hold names as
written, and every read resolves them through `server.memory.app.identity`. It never
reads or writes aliases across namespaces: a shared memory product must treat
cross-namespace over-merge as a privacy bug.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Final

from server.core import namespace_write_marks
from server.core.background import bounded_gather
from server.core.ch import get_client, plain_reads, sequential_reads
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.repo_base import _CHClient
from server.memory.domain.entity_blocking import (
    WINDOW_KINDS,
    QueryKey,
    matched,
    prefix_range,
    query_keys,
)
from server.memory.domain.entity_identity import (
    HOPS,
    Decision,
    Facts,
    MapRow,
    cut,
    decisions,
    star,
)
from server.memory.domain.graph_quality import (
    canonical_entity_text,
    compact_canonical,
    compact_entity_text,
    identifier_key,
    identifier_kind,
    identifier_mismatch,
    is_lexical_junk_entity,
)
from server.memory.store import entity_identity as store
from server.memory.store import read_your_writes_enabled
from server.observability.otel import traced
from server.settings import settings

log = logging.getLogger(__name__)

_MIN_FUZZY_SCORE = 0.95
_MAX_NORMALIZED_ENTROPY = 0.55
_MIN_TOP_GAP = 0.02
# not a setting: statements one resolution has in flight at once
_READS_AT_ONCE: Final = 4


@dataclass(frozen=True)
class EntityResolutionDecision:
    mention_text: str
    canonical_text: str
    confidence: float
    strategy: str


def entity_similarity(a: str, b: str) -> float:
    """The score `choose_canonical_candidate` gates on, for one pair of raw names: the
    oracle the blocking keys and the prefilter are tested against."""

    a_canon = canonical_entity_text(a)
    b_canon = canonical_entity_text(b)
    if not a_canon or not b_canon:
        return 0.0
    if a_canon == b_canon:
        return 1.0
    compact_a = compact_canonical(a_canon)
    compact_b = compact_canonical(b_canon)
    return _prepared_similarity(a_canon, b_canon, compact_a, compact_b)


def _prepared_similarity(a_canon: str, b_canon: str, compact_a: str, compact_b: str) -> float:
    """Score unequal, nonempty canonical names with their already prepared compact forms."""
    ratios = [
        SequenceMatcher(None, a_canon, b_canon).ratio(),
        SequenceMatcher(None, compact_a, compact_b).ratio() if compact_a and compact_b else 0.0,
    ]
    return float(max(ratios))


def _short_name_mismatch(a: str, b: str) -> bool:
    """Guard against high-similarity merges of genuinely distinct SHORT
    names, where a one-character edit flips the referent. Pure
    separator/punctuation variants (identical compact forms) are always
    safe; otherwise reject when the whole compacted surface, or any
    aligned differing token, is <= 4 chars (the length where SequenceMatcher
    scores stay above the fuzzy gate for distinct names)."""

    compact_a = compact_entity_text(a)
    compact_b = compact_entity_text(b)
    if compact_a == compact_b:
        return False
    if min(len(compact_a), len(compact_b)) <= 4:
        return True
    tokens_a = canonical_entity_text(a).split()
    tokens_b = canonical_entity_text(b).split()
    if len(tokens_a) == len(tokens_b):
        for ta, tb in zip(tokens_a, tokens_b, strict=True):
            if ta != tb and min(len(ta), len(tb)) <= 4:
                return True
    return False


def normalized_entropy(scores: list[float]) -> float:
    """Return Shannon entropy in [0, 1] for candidate scores."""

    positive = [max(0.0, s) for s in scores if s > 0.0]
    if len(positive) <= 1:
        return 0.0
    total = sum(positive)
    if total <= 0.0:
        return 1.0
    entropy = -sum((s / total) * math.log(s / total) for s in positive)
    return float(entropy / math.log(len(positive)))


# `(canonical, compact, len(canonical), len(compact))` — see _prepare_candidates.
# Character multisets for the overlap bound live on PreparedCandidates, built
# lazily for the few candidates the length index admits.
PreparedCandidate = tuple[str, str, int, int]


# --- candidate prefilter -------------------------------------------------------
# `choose_canonical_candidate` scores a mention against every candidate it is given,
# each score two `SequenceMatcher` passes, so a long candidate list (the heads of
# every stored name a new name's keys hold) costs seconds without the prefilter below.
# The prefilter is EXACT, not heuristic. `SequenceMatcher.ratio()` is 2*M/T where
# M is matched characters and T the combined length, so it is bounded above by
# 2*min(la, lb) / (la + lb). If that bound is below `min_score` the pair cannot
# clear the gate, so skipping it cannot change a decision. At min_score=0.95 the
# admissible length window is roughly +/-10%.
# Decision-preservation also holds for the two gates that look at OTHER
# candidates, which is the part worth being careful about:
#   * `min_gap`: removing candidates can only LOWER the runner-up score, which
#     widens the gap. A runner-up that closes the gap scores above
#     best - min_gap, which for a best of at least min_score + min_gap is above
#     min_score, inside the bounds. Under that, the runner-up can score below
#     min_score (ten characters score 0.952 against one more and 0.947 against
#     one fewer), so a best in [min_score, min_score + min_gap) takes a second
#     pass over what the bounds admit down to best - min_gap. A mention whose
#     best is outside that band skips it.
#   * `normalized_entropy`: computed only over scores >= min_score, every one of
#     which the filter provably keeps.
# Blocking: two more steps, both exact, on top of the length bound above:
#   1. The length bound is applied as an INDEX, not a scan. Solving
#      2*min(m, c) / (m + c) >= s for c gives the admissible window
#      [ceil(s*m / (2-s)), floor(m*(2-s) / s)] — at 0.95 that is ±~5% of the
#      mention's length. Candidates are bucketed by canonical length and by
#      compact length once (`_prepare_candidates`), and a mention visits only
#      the buckets inside its two windows instead of every candidate. 5,000
#      candidates become a few hundred before any per-pair work.
#   2. A character-overlap bound on what the windows admit. M — the matched
#      characters — is a common sub-multiset of both strings (matching blocks
#      are equal substrings at disjoint positions), so
#          M <= sum_c min(count_a[c], count_b[c])
#      and ratio <= 2 * that / (la + lb). At 0.95 a candidate must share 95% of
#      the mention's characters as a multiset; one that differs by a word
#      cannot. Exact for the same reason as the length bound (it IS the length
#      bound with the intersection in place of min(la, lb), and the
#      intersection never exceeds min(la, lb)).
# On a 20 x 5,000 cold write (every mention new, names 1-3 tokens from a
# 60-word vocabulary), decisions are identical on all 40 probes (20 new, 20
# near-duplicates of which 9 merge either way):
#     length scan                     725 ms   15,043 pairs reach SequenceMatcher
#     + overlap bound, still a scan   216 ms        0 pairs reach it
#     + length index (this file)       73 ms
# Preparing the candidates costs ~36 ms either way: the indexes
# are two dicts of positions and the multisets are built lazily, only for
# candidates a mention's window admits.


class PreparedCandidates(list[PreparedCandidate]):
    """The prepared list plus two length indexes (positions bucketed by
    canonical length and by compact length) so a mention can visit only the
    buckets its admissible window covers, a lazy cache of character
    multisets for the overlap bound, and a lazy index of identifiers by
    kind and identity key. Behaves as a plain list."""

    by_len: dict[int, list[int]]
    by_clen: dict[int, list[int]]
    _chars: dict[int, tuple[Counter[str], Counter[str]]]
    _identities: dict[tuple[str, str], str] | None

    def __init__(self, items: Iterable[PreparedCandidate] = ()) -> None:
        super().__init__(items)
        self.by_len = {}
        self.by_clen = {}
        self._chars = {}
        self._identities = None
        for pos, (_canon, _compact, c_len, c_clen) in enumerate(self):
            self.by_len.setdefault(c_len, []).append(pos)
            self.by_clen.setdefault(c_clen, []).append(pos)

    def chars(self, pos: int) -> tuple[Counter[str], Counter[str]]:
        """Character multisets of the candidate at `pos` (canonical, compact),
        computed on first use — building them for a whole namespace up front
        costs more than the scan they save."""
        got = self._chars.get(pos)
        if got is None:
            canon, compact, _l, _cl = self[pos]
            got = (Counter(canon), Counter(compact))
            self._chars[pos] = got
        return got

    def candidate_with_key(self, kind: str, key: str) -> str | None:
        """The candidate of this kind with this identity key, the shortest (the
        plain `src/x.py` over `/src/x.py`, `a/src/x.py` or `src/x.py:9`), the first in
        sort order on a tie; the index is built on the first identifier-shaped mention."""
        if self._identities is None:
            self._identities = {}
            for canon, _compact, _l, _cl in self:
                if found := identifier_kind(canon):
                    identity = (found, identifier_key(canon))
                    held = self._identities.get(identity)
                    if held is None or len(canon) < len(held):
                        self._identities[identity] = canon
        return self._identities.get((kind, key))


def _prepare_candidates(candidates: Iterable[str]) -> PreparedCandidates:
    """Each candidate's (canonical, compact, len(canonical), len(compact)), once per
    canonical name, sorted, with the length indexes built."""
    prepared: dict[str, PreparedCandidate] = {}
    for raw in candidates:
        canon = canonical_entity_text(raw) if raw else ""
        if canon and canon not in prepared:
            compact = compact_canonical(canon)
            prepared[canon] = (canon, compact, len(canon), len(compact))
    return PreparedCandidates(prepared[k] for k in sorted(prepared))


def _length_window(m_len: int, min_score: float) -> tuple[int, int]:
    """Inclusive candidate-length window inside which `_ratio_upper_bound`
    can still reach `min_score`; empty (hi < lo) for a zero-length mention."""
    if m_len <= 0 or min_score <= 0.0:
        return (1, 0) if m_len <= 0 else (1, 10**9)
    lo = math.ceil(min_score * m_len / (2.0 - min_score) - 1e-9)
    hi = math.floor(m_len * (2.0 - min_score) / min_score + 1e-9)
    return max(1, lo), hi


def _overlap_admits(
    prepared: PreparedCandidates,
    pos: int,
    m_len: int,
    m_clen: int,
    m_chars: Counter[str],
    m_cchars: Counter[str],
    min_score: float,
) -> bool:
    """Keep the candidate if EITHER surface (canonical or compact) can still
    reach `min_score` under both the length and the character-overlap bound.
    Length first (integer arithmetic), multisets only when it passes."""
    _canon, _compact, c_len, c_clen = prepared[pos]
    if _ratio_upper_bound(m_len, c_len) >= min_score:
        c_chars, _ = prepared.chars(pos)
        if _overlap_upper_bound(m_chars, m_len, c_chars, c_len) >= min_score:
            return True
    if _ratio_upper_bound(m_clen, c_clen) >= min_score:
        _, c_cchars = prepared.chars(pos)
        if _overlap_upper_bound(m_cchars, m_clen, c_cchars, c_clen) >= min_score:
            return True
    return False


def _blocked_positions(
    prepared: PreparedCandidates, m_len: int, m_clen: int, min_score: float
) -> list[int]:
    """Positions of every candidate whose canonical OR compact length falls in
    the mention's admissible window — exactly the set the length scan kept,
    found by bucket instead of by visiting all candidates. Ascending, so the
    downstream stable sort breaks score ties alphabetically."""
    lo, hi = _length_window(m_len, min_score)
    clo, chi = _length_window(m_clen, min_score)
    # A gate at or under zero admits every length: stop at the longest name held.
    hi = min(hi, max(prepared.by_len, default=0))
    chi = min(chi, max(prepared.by_clen, default=0))
    positions: set[int] = set()
    for length in range(lo, hi + 1):
        positions.update(prepared.by_len.get(length, ()))
    for length in range(clo, chi + 1):
        positions.update(prepared.by_clen.get(length, ()))
    return sorted(positions)


def _ratio_upper_bound(la: int, lb: int) -> float:
    """Largest `SequenceMatcher.ratio()` two strings of these lengths can reach."""
    if la <= 0 or lb <= 0:
        return 0.0
    return 2.0 * min(la, lb) / (la + lb)


def _overlap_upper_bound(chars_a: Counter[str], la: int, chars_b: Counter[str], lb: int) -> float:
    """Largest `SequenceMatcher.ratio()` two strings with these character
    multisets can reach: matched blocks are a common sub-multiset, so
    2 * |a ∩ b| / (la + lb) bounds 2 * M / T from above."""
    if la <= 0 or lb <= 0:
        return 0.0
    shared = 0
    for char, count in chars_a.items():
        if char in chars_b:
            other = chars_b[char]
            shared += count if count <= other else other
    return 2.0 * shared / (la + lb)


def choose_canonical_candidate(
    mention_text: str,
    candidates: Sequence[str],
    *,
    min_score: float = _MIN_FUZZY_SCORE,
    max_entropy: float = _MAX_NORMALIZED_ENTROPY,
    min_gap: float = _MIN_TOP_GAP,
) -> EntityResolutionDecision:
    """Resolve one mention against namespace-local candidates.

    The gate is intentionally conservative: a candidate must be very similar,
    the top score must dominate the runner-up, and the score distribution must
    be low-entropy. Ambiguous short names therefore become self-canonical.
    An identifier joins a candidate of its kind with an equal identity key at any
    score; otherwise the score gates decide, and `identifier_mismatch` can only
    refuse their winner.
    """

    mention = canonical_entity_text(mention_text)
    if not mention:
        return EntityResolutionDecision("", "", 0.0, "empty")
    prepared = _prepare_candidates(candidates)
    if any(c[0] == mention for c in prepared):
        return EntityResolutionDecision(mention, mention, 1.0, "exact")
    kind = identifier_kind(mention)
    if kind and (same := prepared.candidate_with_key(kind, identifier_key(mention))) is not None:
        return EntityResolutionDecision(mention, same, 1.0, "fuzzy")
    m_compact = compact_entity_text(mention)
    m_len, m_clen = len(mention), len(m_compact)
    m_chars, m_cchars = Counter(mention), Counter(m_compact)
    # Block by length (index), then bound by character overlap, then — only
    # for what survives both — run the real similarity. Both bounds are exact
    # (see the note above), so this decides exactly what the full scan would.
    scored: list[tuple[str, float]] = []
    gap_blockers = 0
    entropy_blockers = 0
    # Qualifying probabilities contain at least min_score uniform mass.
    # Reserve 64 ulps per candidate for normalization and entropy summation.
    entropy_floor = min_score - 64.0 * math.ulp(1.0) * len(prepared)
    two_scores_refuse = 0.0 < min_score <= 1.0 and 0.0 <= max_entropy < entropy_floor
    for i in _blocked_positions(prepared, m_len, m_clen, min_score):
        if prepared[i][0] == mention or not _overlap_admits(
            prepared, i, m_len, m_clen, m_chars, m_cchars, min_score
        ):
            continue
        score = _prepared_similarity(mention, prepared[i][0], m_compact, prepared[i][1])
        scored.append((prepared[i][0], score))
        if two_scores_refuse and score >= min_score:
            entropy_blockers += 1
            if entropy_blockers == 2:
                return EntityResolutionDecision(mention, mention, 1.0, "self")
        if 1.0 - score < min_gap:
            gap_blockers += 1
            # Two scores this close to one leave no room for the required winner gap.
            if gap_blockers == 2:
                return EntityResolutionDecision(mention, mention, 1.0, "self")
    scored.sort(key=lambda item: item[1], reverse=True)
    if not scored:
        return EntityResolutionDecision(mention, mention, 1.0, "self")
    best, best_score = scored[0]
    second = scored[1][1] if len(scored) > 1 else 0.0
    # A runner-up within min_gap of a best under min_score + min_gap can itself score
    # under min_score, where the bounds dropped it: score what they admit down to
    # best - min_gap, less a rounding margin.
    floor = best_score - min_gap - 1e-9
    if min_score <= best_score and floor < min_score and best_score - second >= min_gap:
        kept = {name for name, _ in scored}
        for i in _blocked_positions(prepared, m_len, m_clen, floor):
            if prepared[i][0] not in kept and _overlap_admits(
                prepared, i, m_len, m_clen, m_chars, m_cchars, floor
            ):
                score = _prepared_similarity(mention, prepared[i][0], m_compact, prepared[i][1])
                if best_score - score < min_gap:
                    return EntityResolutionDecision(mention, mention, 1.0, "self")
    entropy = normalized_entropy([score for _, score in scored if score >= min_score])
    if (
        best_score >= min_score
        and (best_score - second) >= min_gap
        and entropy <= max_entropy
        and not _short_name_mismatch(mention, best)
        and not identifier_mismatch(mention, best)
    ):
        return EntityResolutionDecision(mention, best, best_score, "fuzzy")
    return EntityResolutionDecision(mention, mention, 1.0, "self")


async def resolve_entities_for_write(
    org: str, namespace: str, mentions: Iterable[str], *, ch: _CHClient | None = None
) -> None:
    """Map each name of `mentions` the alias map has never seen, once its blocking keys
    are filed; a name with a map row keeps it. The map is all it maintains: the write
    stores its names as written. A failure is logged and leaves the names unmapped, for
    the next write that names them."""
    names = sorted(
        {n for m in mentions if (n := canonical_entity_text(m)) and not is_lexical_junk_entity(n)}
    )
    if not names:
        return
    reads = _Reads(ch or get_client(), org, namespace)
    try:
        with traced("entity.resolve", mentions=len(names)), plain_reads():
            await _map_new_names(reads, names)
    except Exception as e:  # noqa: BLE001 — the map is upkeep: the write stands, its names wait
        log.warning("entity resolution failed, names left unmapped: %s", type(e).__name__)


@dataclass(frozen=True, slots=True)
class _Reads:
    """The resolver's statements on one namespace. A list a statement binds is cut to fit
    one parameter, and at most `_READS_AT_ONCE` statements are in flight."""

    ch: Any
    org: str
    namespace: str

    async def _parts[T](
        self, read: Callable[[list[str]], Awaitable[T]], names: Iterable[str]
    ) -> list[T]:
        return await bounded_gather(_READS_AT_ONCE, (read(p) for p in chunks(sorted(names))))

    async def _merged[V](
        self, read: Callable[[list[str]], Awaitable[dict[str, V]]], names: Iterable[str]
    ) -> dict[str, V]:
        return {k: v for found in await self._parts(read, names) for k, v in found.items()}

    async def forward(self, names: Iterable[str]) -> dict[str, MapRow]:
        return await self._merged(
            lambda part: store.map_rows(
                self.ch, org=self.org, namespace=self.namespace, names=part
            ),
            names,
        )

    async def decisions(self, names: Iterable[str], *, sequential: bool) -> list[Decision]:
        with sequential_reads() if sequential else plain_reads():
            parts = await self._parts(
                lambda part: store.decisions_naming(
                    self.ch, org=self.org, namespace=self.namespace, names=part
                ),
                names,
            )
        return [r.decision() for rows in parts for r in rows]

    async def members(self, heads: Iterable[str]) -> dict[str, list[str]]:
        async def read(part: list[str]) -> dict[str, list[str]]:
            found, _capped = await store.members_of(
                self.ch, org=self.org, namespace=self.namespace, heads=part
            )
            return found

        return await self._merged(read, heads)

    async def degree(self, names: Iterable[str]) -> dict[str, int]:
        return await self._merged(
            lambda part: store.degree(self.ch, org=self.org, namespace=self.namespace, names=part),
            names,
        )

    async def filed(
        self, wanted: dict[str, list[QueryKey]]
    ) -> tuple[list[tuple[str, str, int, str]], bool]:
        """The (kind, key, clen, name) rows filed under the keys the new names read, and
        whether a key held more names than one read answers."""

        def bound(names: list[str]) -> tuple[list[tuple[str, str, int]], list[tuple[str, str]]]:
            keys = [k for n in names for k in wanted[n]]
            windowed = {
                (k.kind, k.key, clen) for k in keys if k.windowed for clen in range(k.lo, k.hi + 1)
            }
            return sorted(windowed), sorted({(k.kind, k.key) for k in keys if not k.windowed})

        def widths(name: str) -> tuple[int, int]:
            windowed, plain = bound([name])
            return sum(map(rendered_width, windowed)), sum(map(rendered_width, plain))

        async def read(names: list[str]) -> list[tuple[str, str, int, str]]:
            windowed, plain = bound(names)
            return await store.candidates_by_point(
                self.ch, org=self.org, namespace=self.namespace, windowed=windowed, plain=plain
            )

        parts = await bounded_gather(
            _READS_AT_ONCE, (read(p) for p in chunks_multi(sorted(wanted), widths=widths))
        )
        cut_short = any(
            count >= store.PER_KEY
            for part in parts
            for count in Counter(
                (kind, key, clen if kind in WINDOW_KINDS else 0) for kind, key, clen, _ in part
            ).values()
        )
        return [row for part in parts for row in part], cut_short

    async def ranges(self, prefixes: dict[str, str]) -> tuple[dict[str, list[str]], bool]:
        """The longer file names each new name's prefix range holds, and whether a range
        held more than one read answers."""
        names = sorted(prefixes)
        found = await bounded_gather(
            _READS_AT_ONCE,
            (
                store.candidates_by_range(
                    self.ch, org=self.org, namespace=self.namespace, prefix=prefixes[n]
                )
                for n in names
            ),
        )
        cut_short = any(len(longer) >= store.RANGE_CAP for longer in found)
        return dict(zip(names, found, strict=True)), cut_short


async def _map_new_names(reads: _Reads, names: list[str]) -> None:
    """Map the names no map row holds: keys first, then one map row per name."""
    own, named = await asyncio.gather(
        reads.forward(names), reads.decisions(names, sequential=False)
    )
    new = [n for n in names if n not in own]
    if not new:
        return
    # A name a person decision names maps to itself: the machine never joins it.
    person = {n for d in named for n in d.names()}
    plain = [n for n in new if n not in person]
    joined = await _joins(reads, plain) if plain else {}
    rows = [
        store.map_row(
            reads.org,
            reads.namespace,
            d.mention_text,
            d.canonical_text,
            strategy=d.strategy,
            confidence=d.confidence,
        )
        for d in (joined.get(n) or EntityResolutionDecision(n, n, 1.0, "self") for n in new)
    ]
    # Keys before map rows: a name a map row holds is never mapped again, so it must be
    # findable by then; keys without a map row make no candidate.
    await store.insert_keys(reads.ch, store.key_rows(reads.org, reads.namespace, new))
    await store.insert_map_rows(reads.ch, rows)


async def sharing_a_key(ch: Any, org: str, namespace: str, name: str) -> set[str]:
    """The stored names that share a blocking key with `name` at a length its key
    allows, read as the resolver reads a new name's candidates."""
    keys = query_keys(name)
    filed, _cut = await _Reads(ch, org, namespace).filed({name: keys})
    return matched(keys, filed)


async def _joins(reads: _Reads, plain: list[str]) -> dict[str, EntityResolutionDecision]:
    """The new names that join a head, and how: the heads of the stored names sharing a
    blocking key with each, less a candidate a `different` cut from its head, a hidden
    head and a head the identifier gate refuses; then a spelling variant's largest
    star, else `choose_canonical_candidate`. Spellings of one name that join no stored
    head join each other (`_variants_of_each_other`)."""
    wanted = {n: query_keys(n) for n in plain}
    prefixes = {n: prefix for n in plain if (prefix := prefix_range(n))}
    (filed, keys_cut), (longer, ranges_cut), fresh = await asyncio.gather(
        reads.filed(wanted), reads.ranges(prefixes), _in_window(reads)
    )
    if keys_cut or ranges_cut:
        # The cut is in key order, the same on every replica: what was read is judged.
        log.info("entity resolution: a blocking key held more names than one read answers")
    shared = {n: matched(wanted[n], filed) | set(longer.get(n, ())) for n in plain}
    facts = await _candidate_facts(reads, set().union(*shared.values()), sequential=fresh)
    # A key without a map row is no candidate.
    held = sorted(c for c in set().union(*shared.values()) if c in facts.forward)
    after_cuts = cut(facts, held)
    hidden = facts.decisions.hidden
    out: dict[str, EntityResolutionDecision] = {}
    for n in plain:
        heads = {
            after_cuts[c] for c in shared[n] if c in after_cuts and after_cuts[c] == star(facts, c)
        }
        joinable = sorted(
            h for h in heads - {n} if h not in hidden and not identifier_mismatch(n, h)
        )
        decision = await _decide(reads, n, joinable)
        if decision.canonical_text != n:
            out[n] = decision
    out.update(_variants_of_each_other([n for n in plain if n not in out]))
    return out


def _variants_of_each_other(selves: list[str]) -> dict[str, EntityResolutionDecision]:
    """The joins among `selves`, the sorted new names that joined no stored head: each
    one that is no identifier joins the smallest spelling variant of it among them that
    the identifier gate allows, as it would had that one been written first."""
    heads: dict[str, list[str]] = {}
    out: dict[str, EntityResolutionDecision] = {}
    for n in selves:
        if identifier_kind(n):
            continue
        variants = heads.setdefault(compact_canonical(n), [])
        head = next((h for h in variants if not identifier_mismatch(n, h)), None)
        if head is None:
            variants.append(n)
        else:
            out[n] = EntityResolutionDecision(n, head, 1.0, "variant")
    return out


async def _decide(reads: _Reads, name: str, heads: list[str]) -> EntityResolutionDecision:
    """`name`'s join among `heads`: a spelling variant of a name that is no identifier
    joins the variant head whose star has the highest summed graph degree (the smaller
    name on a tie); otherwise the fuzzy gate picks one or none."""
    if not identifier_kind(name):
        variants = [h for h in heads if compact_canonical(h) == compact_canonical(name)]
        if variants:
            head = variants[0] if len(variants) == 1 else await _largest_star(reads, variants)
            return EntityResolutionDecision(name, head, 1.0, "variant")
    if not heads:
        return EntityResolutionDecision(name, name, 1.0, "self")
    return choose_canonical_candidate(name, heads)


async def _largest_star(reads: _Reads, heads: list[str]) -> str:
    """The head whose star (it and the members the map points at it) has the highest
    summed graph degree, the smaller name on a tie."""
    members = await reads.members(heads)
    degree = await reads.degree({*heads, *(m for ms in members.values() for m in ms)})

    def weight(head: str) -> int:
        return sum(degree.get(n, 0) for n in (head, *members.get(head, ())))

    return min(heads, key=lambda h: (-weight(h), h))


async def _candidate_facts(reads: _Reads, candidates: set[str], *, sequential: bool) -> Facts:
    """What `star` and `cut` need for `candidates`: rounds of map rows and decisions from
    the candidates to the names their rows point at (a round a hop) and the names their
    decisions name, until none is new; one round past `HOPS` reads the decisions of a
    head that far away. `sequential` reads the decisions with sequential consistency."""
    forward: dict[str, MapRow] = {}
    fetched: list[Decision] = []
    read: set[str] = set()
    todo = set(candidates)
    for _ in range(HOPS + 1):
        if not todo:
            break
        fwd, dec = await asyncio.gather(
            reads.forward(todo), reads.decisions(todo, sequential=sequential)
        )
        read |= todo
        forward.update(fwd)
        fetched += dec
        todo = ({r.canonical for r in fwd.values()} | {n for d in dec for n in d.names()}) - read
    return Facts(forward=forward, decisions=decisions(fetched))


async def _in_window(reads: _Reads) -> bool:
    """Whether the candidates' decisions are read with sequential consistency: the
    namespace's identity key, which `entity.decide` lands before its rows, landed within
    the read-your-writes window, or could not be read."""
    if not read_your_writes_enabled():
        return False
    try:
        landed = await namespace_write_marks.identity_keys_within(
            reads.org,
            [reads.namespace],
            float(settings.ch_read_your_writes_window_s),
            ch=reads.ch,
        )
    except Exception as e:  # noqa: BLE001 — an unread key counts as in the window
        log.debug("identity key unread: %s", type(e).__name__)
        return True
    return reads.namespace in landed
