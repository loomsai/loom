"""The statements of knowledge.search's ranked lexical leg over `loom.chunks`: the
ranking, which reads the two lower-case text columns and no vector, and the read that
orders one tie group by distance. The exact-key leg's two statements of the same kind:
its ranking reads the chunks' keys and no vector. The rows of a page are read at their
keys (`source_candidates.chunks_at`). Also the terms of the two exact matches every leg
filters by: every word of the query, and a literal string."""

from __future__ import annotations

from typing import Any, Protocol

from server.core import bm25
from server.core.vectors.search_settings import vector_search_settings

# The words a chunk is scored in: its context's and its text's, split once.
WORDS = "arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc))"
# A chunk is a lexical candidate when a query token has a positive count in the words
# the score counts, so no candidate scores 0 and no chunk that scores is left out.
CANDIDATE = "hasAny(words, {toks:Array(String)})"
# A chunk with no text is left out of the corpus statistics and the document
# frequencies, so it is no lexical candidate either, whatever its context.
HAS_TEXT = "content_lc != ''"
KEY = "namespace, source_uri, chunk_idx, doc_version"
# A chunk holds the needle when its lower-case text does, so the match ignores case and
# ClickHouse folds both sides. The needle is a bound parameter.
HOLDS_NEEDLE = "position(content_lc, lowerUTF8({needle:String})) > 0"
# The exact-key leg. A chunk is a candidate when its `keys` hold one of the query's
# keys, and it is scored by how many of them it holds. The query's keys are not bound
# as `keys`: the row read binds a page's chunk keys under that name
# (`source_candidates.chunks_at`).
KEY_CANDIDATE = "hasAny(keys, {query_keys:Array(String)})"
KEYS_MATCHED = "arrayIntersect(keys, {query_keys:Array(String)})"
KEYS_MATCHED_N = f"length({KEYS_MATCHED})"
# The rows the compact-code read rescores to order the leg's tie group, for each row
# of the leg's page. Measured on 5,000 chunks that hold one key, with distinct vectors
# of 3,072 dimensions around five centres, against the exact order: of the nearest 20,
# the deployment's default multiplier of 3 kept 0.84, 6 kept 0.95 and 10 kept every
# one, as it did for pages of 30 to 300 (`tests/integration/test_keys_leg_ch.py`).
KEYS_GROUP_SHORTLIST = 10.0  # not a setting: the value that holds the leg's recall bar
# A statement that names a text-index function reads the index as a skip index only:
# its direct read can drop rows under ORDER BY ... LIMIT.
_DIRECT_READ_OFF = {"query_plan_direct_read_from_text_index": 0}


class _Reader(Protocol):
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


def every_token(tokens: list[str]) -> tuple[list[str], dict[str, Any]]:
    """One term for each of `tokens`, with its parameter: the chunk's text or its
    context holds the token. Each is a text-index function over one token, so a part
    that has the index is pruned by every term."""
    where = [
        f"(hasAnyTokens(content_lc, {{every{i}:Array(String)}}) "
        f"OR hasAnyTokens(context_lc, {{every{i}:Array(String)}}))"
        for i in range(len(tokens))
    ]
    return where, {f"every{i}": [token] for i, token in enumerate(tokens)}


def holds(needle: str, inner: list[str]) -> tuple[list[str], dict[str, Any]]:
    """The terms that keep the chunks whose text holds `needle` in any case, with their
    parameters. `inner` are the needle's whole inner tokens
    (`search_match.inner_tokens`): a text that holds the needle holds each, so with any
    the statement also asks the text index for all of them and a part that has the
    index is pruned. A part without the index reads `content_lc` of the scope."""
    if not inner:
        return [HOLDS_NEEDLE], {"needle": needle}
    guard = "hasAllTokens(content_lc, {inner:Array(String)})"
    return [guard, HOLDS_NEEDLE], {"needle": needle, "inner": list(inner)}


def text_index_settings(where: list[str]) -> dict[str, Any]:
    """The `query_all` arguments of a statement filtered by `where`: direct read from
    the text index off when a term names a text-index function, and nothing otherwise."""
    if any("hasAnyTokens(" in term or "hasAllTokens(" in term for term in where):
        return {"settings": dict(_DIRECT_READ_OFF)}
    return {}


def score_sql() -> str:
    """Okapi BM25 of a chunk over `{toks}` and `{idfs}`, tf and the length both counted
    in `words`: the array is split for tf already, so its length costs no second read."""
    return bm25.bm25_sum_sql(
        bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
        "{idfs:Array(Float32)}",
        dl="length(words)",
        avgdl="{avgdl:Float32}",
    )


async def ranked(
    ch: _Reader, where: list[str], params: dict[str, Any], *, window: int
) -> list[dict[str, Any]]:
    """The first `window` candidate keys under `where` by score, then by key: each
    one's key, its score and the score's bits, which say whether two keys tie. The
    table is a plain MergeTree, so one key can hold several rows; the statement keeps
    the best-scored row of each, so a key takes one place of the window. It names
    neither the vector nor `content`, and a text-index function only in a `match` or
    `contains` term of `where`."""
    return await ch.query_all(
        f"""
        WITH {WORDS} AS words
        SELECT {KEY}, {score_sql()} AS lexical,
            reinterpretAsUInt64(lexical) AS lexical_bits
        FROM loom.chunks
        WHERE {" AND ".join([*where, CANDIDATE, HAS_TEXT])}
        ORDER BY lexical DESC, {KEY}
        LIMIT 1 BY {KEY}
        LIMIT {{window:UInt32}}
        """,
        # The ranking names no vector: the query's is not sent with it.
        params={**_without(params, "q", "top_k"), "window": int(window)},
        **text_index_settings(where),
    )


async def tie_group(
    ch: _Reader, where: list[str], params: dict[str, Any], *, bits: int, places: int
) -> list[dict[str, Any]]:
    """The `places` nearest candidates under `where` whose score has exactly `bits`:
    the tie group at a page's cut, ordered by distance alone, which is the one order
    the compact-code read serves. The order is exact when the group is no larger than
    that read's short list, and the vector leg's order otherwise. It returns rows, not
    keys: a `LIMIT 1 BY` the key between the order and the limit is a shape that read
    does not serve, so a key that holds several rows among the nearest is returned
    once a row and its caller keeps the first."""
    tied = f"reinterpretAsUInt64({score_sql()}) = {{bits:UInt64}}"
    return await ch.query_all(
        f"""
        WITH {WORDS} AS words
        SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.chunks
        WHERE {" AND ".join([*where, CANDIDATE, HAS_TEXT, tied])}
        ORDER BY distance ASC
        LIMIT {{places:UInt32}}
        {vector_search_settings(limit=places, table="loom.chunks")}
        """,
        params={**_without(params, "top_k"), "bits": int(bits), "places": int(places)},
        **text_index_settings(where),
    )


async def keys_ranked(
    ch: _Reader, where: list[str], params: dict[str, Any], *, window: int
) -> list[dict[str, Any]]:
    """The exact-key leg's ranking: the first `window` chunk keys under `where` whose
    `keys` hold one of `{query_keys}`, by how many of them they hold, then by key. Each
    row is a key and that count, `matched_n`, which says whether two keys tie. One row
    a key, as in `ranked`. It reads `keys` and what `where` filters on: no vector and no
    text. The `keys` bloom index skips the granules that hold none of the query's."""
    return await ch.query_all(
        f"""
        SELECT {KEY}, {KEYS_MATCHED_N} AS matched_n
        FROM loom.chunks
        WHERE {" AND ".join([*where, KEY_CANDIDATE])}
        ORDER BY matched_n DESC, {KEY}
        LIMIT 1 BY {KEY}
        LIMIT {{window:UInt32}}
        """,
        # The ranking names no vector: the query's is not sent with it.
        params={**_without(params, "q", "top_k"), "window": int(window)},
        **text_index_settings(where),
    )


async def keys_tie_group(
    ch: _Reader,
    where: list[str],
    params: dict[str, Any],
    *,
    matched_n: int,
    places: int,
    page_rows: int,
) -> list[dict[str, Any]]:
    """The `places` nearest chunks under `where` that hold exactly `matched_n` of
    `{query_keys}`: the exact-key leg's tie group at a page's cut, ordered by distance
    alone, as `tie_group` orders the lexical leg's. It returns rows, not keys, for the
    same reason.

    The compact-code read's short list is `KEYS_GROUP_SHORTLIST` rows for each row of
    `page_rows`, the leg's page, whatever part of that page the group fills: a group
    that fills three places of twenty is cut from the short list a group that fills all
    twenty is. ClickHouse's largest multiplier caps it at 1,000 rows a place. The order
    is exact when the group is no larger than the short list."""
    tied = f"{KEYS_MATCHED_N} = {{matched_n:UInt32}}"
    # Half a row over survives ClickHouse's Float32 rounding of the multiplier, and
    # ClickHouse refuses one above 1000.
    multiplier = min((KEYS_GROUP_SHORTLIST * page_rows + 0.5) / places, 1000.0)
    codes = vector_search_settings(limit=places, fetch_multiplier=multiplier, table="loom.chunks")
    return await ch.query_all(
        f"""
        SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.chunks
        WHERE {" AND ".join([*where, KEY_CANDIDATE, tied])}
        ORDER BY distance ASC
        LIMIT {{places:UInt32}}
        {codes}
        """,
        params={
            **_without(params, "top_k"),
            "matched_n": int(matched_n),
            "places": int(places),
        },
        **text_index_settings(where),
    )


def _without(params: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: value for name, value in params.items() if name not in names}
