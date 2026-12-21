"""A lexical candidate of knowledge.search is a chunk in which a query token has a
positive count among the words the score counts. The ranking statement and the
candidate statement of the pass over a mirrored source's copies run on clickhouse-local
against the real `loom.chunks`, over texts whose bytes the text tokenizer and the
score's `splitByNonAlpha` split differently."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app.search import HybridSearchQuery, _common_where
from server.knowledge.store import lexical, source_candidates
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"

# The parity alphabet of the lexical statements: name -> (context, text). `~`, NUL and
# the control bytes are no separators of `splitByNonAlpha`, so each stays inside its
# word; `_` and the other ASCII punctuation split; digits and non-ASCII bytes are word
# bytes; a word may be shorter than the three bytes a query token has at least.
ALPHABET: dict[str, tuple[str, str]] = {
    "tilde": ("", "git reset head~1 now"),
    "control-byte": ("", "one\x01two three"),
    "unit-separator": ("", "left\x1fright"),
    "del": ("", "x\x7fy z"),
    # A word made only of bytes the text indexes split at: no index token stands for it.
    "tildes": ("", "see ~~~ here"),
    "underscore": ("snake_case", "__init__ name_"),
    "digits": ("v2", "k8s 2024 a1b2"),
    "non-ascii": ("Über", "naïve café 東京"),
    "short-tokens": ("", "ab cd xyz go"),
    "context-only": ("deploy guide", "window"),
    "mixed-case": ("", "Deploy WINDOW"),
    # A chunk with no text is no candidate, whatever its context holds.
    "no-text": ("head deploy three", ""),
}

# query tokens -> the chunks in which one of them has a positive count
CASES: list[tuple[list[str], set[str]]] = [
    # `head~1` is one word: the token `head` is not in the chunk, `head~1` is.
    (["head"], set()),
    (["head~1"], {"tilde"}),
    (["one"], set()),
    (["one\x01two"], {"control-byte"}),
    (["left"], set()),
    (["left\x1fright"], {"unit-separator"}),
    (["x\x7fy"], {"del"}),
    (["~~~"], {"tildes"}),
    (["~~~", "window"], {"tildes", "context-only", "mixed-case"}),
    (["init"], {"underscore"}),
    (["snake"], {"underscore"}),
    (["snake_case"], set()),
    (["k8s"], {"digits"}),
    (["2024", "a1b2"], {"digits"}),
    (["café"], {"non-ascii"}),
    (["東京"], {"non-ascii"}),
    (["über"], {"non-ascii"}),
    (["ab"], {"short-tokens"}),
    (["xyz", "three"], {"short-tokens", "control-byte"}),
    (["deploy"], {"context-only", "mixed-case"}),
    (["window", "guide"], {"context-only", "mixed-case"}),
    (["absent"], set()),
]


def _insert() -> str:
    """Every chunk of the alphabet, embedded; the bytes go as hex, so a control byte
    is stored as written."""
    values = ", ".join(
        f"('o', 'ns', '{name}', 0, unhex('{text.encode().hex()}'), "
        f"unhex('{context.encode().hex()}'), 1, '{MODEL}', 3072, "
        "arrayWithConstant(3072, toBFloat16(0.1)))"
        for name, (context, text) in ALPHABET.items()
    )
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        f"doc_version, embedding_model, embedding_dim, embedding) VALUES {values}"
    )


class _Kept(KeptCH):
    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[Any]:
        # The client names the output format itself.
        return await super().query_all(
            sql.replace("FORMAT JSONEachRow", ""), params, settings=settings
        )


@pytest.fixture(scope="module")
def chunks(tmp_path_factory: pytest.TempPathFactory) -> _Kept:
    kept = _Kept(
        tmp_path_factory.mktemp("lexical-candidates"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
    )
    asyncio.run(kept.execute(_insert()))
    return kept


def _scope(tokens: list[str]) -> tuple[list[str], dict[str, Any]]:
    query = HybridSearchQuery(
        org="o", namespaces=("ns",), embedding_model=MODEL, query_vec=[0.1] * 3072, top_k=20
    )
    where, params = _common_where(query)
    return where, {**params, "toks": tokens, "idfs": [1.0] * len(tokens), "avgdl": 4.0}


def _ranked(chunks: _Kept, tokens: list[str]) -> dict[str, float]:
    rows = asyncio.run(lexical.ranked(chunks, *_scope(tokens), window=40))
    return {r["source_uri"]: float(r["lexical"]) for r in rows}


def test_a_candidate_has_a_positive_count_of_a_query_token(chunks: _Kept) -> None:
    """Fails when the candidate test and the score split a chunk differently: a chunk
    whose only match is inside a word with `~` or a control byte would be a hit that
    scores 0, and a query token that holds such a byte would find nothing. Fails too
    when the ranking's token guard, on the query's tokens as the text indexes split
    them, drops a candidate."""
    counts_sql = (
        f"WITH {lexical.WORDS} AS words SELECT source_uri, "
        "arraySum(arrayMap(tok -> countEqual(words, tok), {toks:Array(String)})) AS n "
        "FROM loom.chunks WHERE content != ''"
    )
    for tokens, expected in CASES:
        ranked = _ranked(chunks, tokens)
        assert set(ranked) == expected, tokens
        # No candidate scores 0, and every chunk with a positive count is a candidate.
        assert all(score > 0 for score in ranked.values()), tokens
        counted = asyncio.run(chunks.query_all(counts_sql, {"toks": tokens}))
        assert {r["source_uri"] for r in counted if int(r["n"]) > 0} == expected, tokens


def test_the_group_statement_keeps_the_candidates_of_one_score(chunks: _Kept) -> None:
    """Fails when the statement that orders a tie group applies another candidate test
    or another score than the ranking: it would order rows the ranking never tied."""
    for tokens, _expected in CASES:
        ranked = asyncio.run(lexical.ranked(chunks, *_scope(tokens), window=40))
        by_bits: dict[int, set[str]] = {}
        for row in ranked:
            by_bits.setdefault(int(row["lexical_bits"]), set()).add(row["source_uri"])
        for bits, sources in by_bits.items():
            group = asyncio.run(lexical.tie_group(chunks, *_scope(tokens), bits=bits, places=40))
            assert {r["source_uri"] for r in group} == sources, tokens
    assert asyncio.run(lexical.tie_group(chunks, *_scope(["deploy"]), bits=1, places=40)) == []


def test_the_mirrored_candidate_statement_uses_the_same_rule(chunks: _Kept) -> None:
    """Fails when the pass over a mirrored source's copies keeps a candidate the ranked
    leg drops, or drops one it keeps: both statements share one candidate test."""
    for tokens, expected in CASES:
        where, params = _scope(tokens)
        sql, bound = source_candidates.statement(where, params, leg="lexical", access_keys=None)
        assert lexical.CANDIDATE in sql and "hasAnyTokens" not in sql
        rows = asyncio.run(chunks.query_all(sql, bound))
        assert {r["source_uri"] for r in rows} == expected, tokens
        assert all(float(r["lexical"]) > 0 for r in rows), tokens
