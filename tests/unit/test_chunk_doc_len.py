"""`loom.chunks.doc_len` holds a chunk's length in words: the count the ranked lexical
statement scores with, which the corpus statistics average. The migration's own
statement runs on clickhouse-local over rows written before it (the column is computed
on read) and after it (computed by an insert that does not name it, as a build that
predates it makes)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, migration, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

MIGRATION = "152_chunk_doc_len.sql"
# The ranked statement's split of a chunk; its `length(words)` is the document length.
WORDS = "arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc))"

# name -> (context, text, the words the two hold)
CASES: dict[str, tuple[str, str, int]] = {
    "plain": ("Guide > Setup", "Install the server and run it", 8),
    "mixed-case": ("RELEASE Notes", "MiXeD Case WORDS", 5),
    # `~` and a control byte are no separators: each stays inside its word, and a lone
    # `~` is a word.
    "tilde": ("", "~ home ~/loom/config~backup", 5),
    "control-byte": ("", "one\x01two\ttab\nline\x7fend", 3),
    "underscore": ("snake_case", "__init__ _private name_", 5),
    "digits": ("v2", "k8s 2024 0x7f 3.14 a1b2", 7),
    "non-ascii": ("Über", "naïve café 東京 данные straße", 6),
    "short-tokens": ("a", "b cd e fg hi j k9", 8),
    "punctuation-only": ("---", "... !!! ???", 0),
    "no-context": ("", "text alone", 2),
    "no-text": ("Title Only", "", 2),
    "empty": ("", "", 0),
}


def _hex(text: str) -> str:
    return text.encode().hex()


def _insert(prefix: str) -> str:
    """An insert of every case that names the context and the text alone; the bytes go
    as hex, so a control byte is stored as written."""
    values = ", ".join(
        f"('{prefix}/{name}', unhex('{_hex(context)}'), unhex('{_hex(text)}'))"
        for name, (context, text, _) in CASES.items()
    )
    return f"INSERT INTO loom.chunks (source_uri, context, content) VALUES {values}"


def _setup() -> list[str]:
    created = (
        "CREATE TABLE loom.chunks (source_uri String, content String, "
        "context String DEFAULT '', context_lc String MATERIALIZED lowerUTF8(context), "
        "content_lc String MATERIALIZED lowerUTF8(content)) "
        "ENGINE MergeTree ORDER BY source_uri"
    )
    # Twice: a boot that runs the migration again changes nothing.
    return [created, _insert("before"), *migration(MIGRATION), *migration(MIGRATION)] + [
        _insert("after")
    ]


class _Recorder:
    def __init__(self) -> None:
        self.sqls: list[str] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[Any]:
        self.sqls.append(" ".join(sql.split()))
        return []


def test_the_stored_length_equals_the_statement_s_word_count() -> None:
    """Fails when the column counts a chunk's words differently from the ranked
    statement (another split, another case, one of the two columns left out), so the
    mean length the statistics read is not the mean of the lengths the leg scores."""
    from server.knowledge.app.search import HybridSearchQuery, lexical_search

    ch = _Recorder()
    query = HybridSearchQuery(
        org="o",
        namespaces=("n",),
        embedding_model="m",
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["server"],
        idfs=[1.0],
        avgdl=4.0,
    )
    asyncio.run(lexical_search(query, ch=ch))
    assert f"WITH {WORDS} AS words SELECT" in ch.sqls[0]
    assert "* length(words) / {avgdl:Float32}" in ch.sqls[0]

    rows = run(
        _setup(),
        f"WITH {WORDS} AS words SELECT source_uri, doc_len, length(words) AS dl, "
        "toTypeName(doc_len) AS type FROM loom.chunks WHERE source_uri LIKE 'after/%'",
    )
    assert {r["source_uri"]: (r["doc_len"], r["type"]) for r in rows} == {
        f"after/{name}": (words, "UInt32") for name, (_, _, words) in CASES.items()
    }
    assert all(r["doc_len"] == r["dl"] for r in rows)


def test_a_part_written_before_the_column_returns_the_same_value() -> None:
    """Fails when a chunk written before the migration reads another length than one
    written after it, or when the column becomes one a writer must name: a build that
    predates it does not, and `SELECT *` (a move's copy) must leave it out."""
    rows = run(_setup(), "SELECT source_uri, doc_len FROM loom.chunks")
    assert {r["source_uri"]: r["doc_len"] for r in rows} == {
        f"{prefix}/{name}": words
        for prefix in ("before", "after")
        for name, (_, _, words) in CASES.items()
    }
    # The two inserts are two parts, and only the later one stores the column.
    parts = run(
        _setup(),
        "SELECT countIf(column = 'doc_len') AS stored FROM system.parts_columns "
        "WHERE database = 'loom' AND table = 'chunks' AND active GROUP BY name ORDER BY name",
    )
    assert [p["stored"] for p in parts] == [0, 1]
    [column] = run(
        _setup(),
        "SELECT type, default_kind FROM system.columns "
        "WHERE database = 'loom' AND table = 'chunks' AND name = 'doc_len'",
    )
    assert column == {"type": "UInt32", "default_kind": "MATERIALIZED"}
    [star] = run(_setup(), "SELECT * FROM loom.chunks ORDER BY source_uri LIMIT 1")
    assert sorted(star) == ["content", "context", "source_uri"]
