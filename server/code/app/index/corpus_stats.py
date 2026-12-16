"""code.search keeps the corpus statistics its BM25 leg needs.

Every lexical leg opens with the document frequency of each query token and the
namespace's chunk count and mean length. `CodeRepo.code_corpus_stats` reads them from
`code_term_df`, an hourly snapshot of plain numbers, in one statement; a namespace the
snapshot does not hold yet is read from `code_term_freq` (a `uniqExactMerge` over each
token's aggregate states, a granule of object storage per token on a cold cache) and
`code_doc_stats`. The numbers change only as the index changes and matter only through
idf and avgdl.

This module keeps them in the process for `settings.code_corpus_stats_ttl_s`
seconds from their read's start: the namespace block (N, avgdl) per (org, namespace) and
the df per (org, namespace, term), a term the corpus does not know cached as 0 so it
is not asked for again. A search reads only the terms it has not seen; a
search whose terms are all known opens the lexical leg with no statistics
read at all, and says so in `retrieval_work.corpus_stats_cached`. Bounded
(`code_corpus_stats_max_terms` terms, least recently read out); TTL 0 bypasses the cache.
Per process: each web worker warms its own.
"""

from __future__ import annotations

import time
from typing import Any

from server.core.ttl_cache import TtlCache
from server.settings import settings

hits = 0
misses = 0


def _ttl_s() -> float:
    return float(settings.code_corpus_stats_ttl_s)


# (org, namespace) -> (n_chunks, avgdl)
_NS: TtlCache[tuple[str, str], tuple[int, float]] = TtlCache(
    _ttl_s, name="code.corpus_namespaces", maxsize=10_000
)
# (org, namespace, term) -> df, expiring with its namespace block
_DF: TtlCache[tuple[str, str, str], int] = TtlCache(
    _ttl_s, name="code.corpus_df", maxsize=lambda: settings.code_corpus_stats_max_terms
)


async def stats(
    repo: Any,
    org: str,
    ns: str,
    tokens: list[str],
    work: dict[str, int] | None = None,
) -> tuple[dict[str, int], int, float]:
    """`(df per known token, N chunks, avgdl)` with the shape of
    `CodeRepo.code_corpus_stats`: only tokens the corpus knows appear in the
    dict. Reads the repo for the tokens the cache lacks (and the namespace
    block with them, the way the repo's read already pairs them); a
    namespace block alone re-reads one token. A repo failure propagates
    and the lexical leg degrades."""
    global hits, misses
    ttl = _ttl_s()
    if ttl <= 0 or not tokens:
        direct: tuple[dict[str, int], int, float] = await repo.code_corpus_stats(org, ns, tokens)
        return direct
    t = time.monotonic()
    df: dict[str, int] = {}
    missing: list[str] = []
    for term in dict.fromkeys(tokens):
        hit = _DF.get((org, ns, term))
        if hit is None:
            missing.append(term)
        elif hit > 0:
            df[term] = hit
    block = _NS.get((org, ns))
    if not missing and block is not None:
        hits += 1
        if work is not None:
            work["corpus_stats_cached"] = 1
        return df, block[0], block[1]
    misses += 1
    probe = missing or [tokens[0]]
    got, n_chunks, avgdl = await repo.code_corpus_stats(org, ns, probe)
    if work is not None:
        work["corpus_stats_terms_read"] = len(probe)
    n_chunks, avgdl = int(n_chunks), float(avgdl)
    for term in probe:
        v = int(got.get(term, 0))
        if v > 0:
            df[term] = v
        elif term in df:
            del df[term]
    # a namespace with nothing indexed yet is not a fact worth keeping: its
    # first pass changes N every second
    if n_chunks > 0:
        for term in probe:
            _DF.put((org, ns, term), int(got.get(term, 0)), started=t)
        _NS.put((org, ns), (n_chunks, avgdl), started=t)
    return df, n_chunks, avgdl


def size() -> tuple[int, int]:
    """(namespace blocks, terms) held — for tests and `loom doctor`."""
    return len(_NS), len(_DF)


def reset_for_tests() -> None:
    global hits, misses
    hits = misses = 0
    _NS.clear()
    _DF.clear()
