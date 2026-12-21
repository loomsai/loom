"""Documents at scale: load a synthetic document corpus straight into ClickHouse, then
measure every `knowledge.search` leg through a running server against fixed bars.

Without `--corpus` the run is offline and free: no provider and no model is called. The
server under test runs the fake 3,072-dimension embedder
(`LOOM_EMBEDDING_MODEL=fake-ngram-3072`); the stored vectors are random. Rows are
generated inside ClickHouse (`INSERT … SELECT FROM numbers()`) under the org
`scale-docs`, and the run refuses a ClickHouse that holds any other organization's rows:
it loads, merges and, in some legs, alters `loom.chunks`.

The shape (`--size full`; `fifth` divides every count by five, for a host with less than
60 GB of free disk or 32 GB of memory):

- a chunk is about 1.6 KB of text from a 50,000-word vocabulary drawn with a Zipf skew, and
  one chunk of every 10,000 carries four planted literals (a UUID, a hyphenated setting
  name, an error code, a quoted log line);
- namespace `a`: 300,000 documents, 1,500,000 live chunks, twelve sources by `uri_prefix`,
  the largest (`src00/`) 100,000 documents and 500,000 chunks;
- namespace `b`: 60,000 documents of class `imported`, 300,000 live chunks, and two retired
  versions of every document (600,000 retired chunk rows, 120,000 supersession rows) whose
  `superseded_at` is 400 days old;
- namespace `b0`: `b` without its retired versions, the baseline the purge leg compares to;
- namespace `c`: 1,000,000 supersession rows and no chunk.

Each leg sends one search a second for `--seconds` (five minutes), `top_k` 10, on fully
merged parts, then ten a second for as long. A bar is judged at one a second; at ten a
second the p95 may be three times the bar, and at either rate no request may fail. A time
bar of the `fifth` size is one fifth plus 150 ms, and a bar on rows or bytes follows the
size's own counts; the hit read does not grow with the corpus, so its 15 ms holds at both
sizes. A leg whose request field the build names in `ignored_args`, whose hit lacks the
field it reads, or whose worker the server does not register prints "not built" and does
not fail the run. A missed bar exits 1.

    PYTHONPATH=$PWD .venv/bin/python -m bench.documents_scale --size fifth \\
        --leg semantic --leg semantic-source --leg lexical --leg hybrid

The `permissioned` leg (`bench/documents_scale_remedy.py`) measures permission-filtered
search on a mirror and picks its remedy by a fixed rule. Mirror reads need a server with
auth on: the run then signs its own tokens with this checkout's `.env` key, and without
auth the leg is "not built". With `--corpus` (`bench/documents_scale_corpus.py`) `a` and
the mirrors hold the corpus's texts and vectors, so the server must embed with the
corpus's model, a provider's, and every leg's searches spend on it:

    PYTHONPATH=$PWD .venv/bin/python -m bench.documents_scale --size full \\
        --leg permissioned --corpus encyclopedia-1536 --corpus-dir <dir>

The `analyst-isolation` leg (`bench/documents_scale_analyst.py`) measures the semantic
search while `insights.query` saturates a separate analyst compute: it needs a server
with `LOOM_CH_ANALYST_HOST` set, and a URL of each compute, which reaches every replica of
its cluster `default` (a server with no such cluster takes one URL per node):

    PYTHONPATH=$PWD .venv/bin/python -m bench.documents_scale --size full \\
        --leg analyst-isolation --serving-ch-url https://loom:<password>@<serving>:8443 \\
        --analyst-ch-url https://loom:<password>@<analyst>:8443
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from bench import documents_scale_corpus as corpus_files
from bench.documents_scale_corpus import ACCESS_KINDS, AccessKind, CorpusSpec
from bench.scale_load import (
    BASE_TS,
    EMBED_DIM,
    EMBED_MODEL,
    MONTH_S,
    LoopResult,
    _env,
    _error_code,
    _pct,
    _save,
    call_outcome,
    ch_client,
    flush_logs,
    op_reads,
    open_loop,
    open_loop_at,
    own_stores,
    schedule,
)

if TYPE_CHECKING:
    from bench.documents_scale_remedy import Distribution

ORG = "scale-docs"
NS_A, NS_B, NS_B0, NS_C, NS_BACKFILL = "a", "b", "b0", "c", "backfill"
LARGEST = "src00/"
SOURCES = 12
CHUNKS_PER_DOC = 5
WORDS_PER_CHUNK = 230  # seven bytes a word with its space: about 1.6 KB
VOCABULARY = 50_000
PLANT_EVERY = 10_000
TOP_K = 10
RATES = (1.0, 10.0)
# Ten a second answered within three times the widest bar (12 s) is 120 searches at once.
MAX_IN_FLIGHT = 128
LIVE_VERSION = 3  # a document's live version; 1 and 2 are its retired ones
RETIRED_AGE_S = 400 * 86400
DATED_SPAN_S = 36 * MONTH_S
# A date filter's lower bound, halfway back through the dated times.
DATED_SINCE = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE_TS - DATED_SPAN_S // 2))
GRANULE = 8192  # loom.chunks and loom.chunk_supersessions index granularity
# 37 syllables: three of them spell each of 37^3 = 50,653 words.
SYLLABLES = [c + v for c in "bdfgklmn" for v in "aeiou"][:37]
VECTOR = "ORDER BY distance ASC"  # the vector leg's statement
LEXICAL = "ORDER BY lexical DESC"  # the ranked lexical leg's statement
SEARCH = "knowledge.search"
PURGE_WORKER = "knowledge_retired_purge"
# The purge's first pass starts up to an hour after the server did. A pass deletes about
# 16,000 of `b`'s 120,000 retired versions (16 statements of 64 KiB of version keys),
# and the next follows five minutes later: eight passes in all.
PURGE_DRAIN_S = 2 * 3600
UPLOAD_OP = "knowledge.source.worker.put"
BULK_ADD = "knowledge.bulk_add"


@dataclass(frozen=True)
class Shape:
    """One size of the corpus: the counts the loader writes and the bars follow."""

    name: str
    a_docs: int
    a_largest_docs: int
    b_docs: int
    c_supersessions: int

    @property
    def a_chunks(self) -> int:
        return self.a_docs * CHUNKS_PER_DOC

    @property
    def largest_chunks(self) -> int:
        return self.a_largest_docs * CHUNKS_PER_DOC

    @property
    def b_chunks(self) -> int:
        return self.b_docs * CHUNKS_PER_DOC

    @property
    def b_supersessions(self) -> int:
        return self.b_docs * (LIVE_VERSION - 1)

    @property
    def chunk_rows(self) -> int:
        """Every loom.chunks row of the load: a, b with its retired versions, b0."""
        return self.a_chunks + self.b_chunks * LIVE_VERSION + self.b_chunks

    def time_bar(self, full_ms: float) -> float:
        return full_ms if self.name == "full" else full_ms / 5 + 150


SIZES = {
    "full": Shape("full", 300_000, 100_000, 60_000, 1_000_000),
    "fifth": Shape("fifth", 60_000, 20_000, 12_000, 200_000),
}


# --- the corpus --------------------------------------------------------------------------


def word(i: int) -> str:
    """Word `i` of the vocabulary, as `_WORD_SQL` spells it."""
    return SYLLABLES[i % 37] + SYLLABLES[i // 37 % 37] + SYLLABLES[i // 1369 % 37]


def query_text(rng: random.Random, n: int = 6) -> str:
    """`n` words drawn with the corpus's skew: rank floor((V + 1)^u) - 1, u uniform."""
    return " ".join(word(math.floor((VOCABULARY + 1) ** rng.random()) - 1) for _ in range(n))


def literals(n: int) -> list[str]:
    """The four literals planted in chunk `n` when `n % PLANT_EVERY == 0`, as
    `_LITERALS_SQL` writes them; for any other `n` they are in no chunk."""
    h = hashlib.md5(str(n).encode()).hexdigest()
    return [
        f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}",
        f"max-retry-window-{n}",
        f"ERR_SCALE_{n}",
        f'"worker {n} stopped after {n % 97} retries"',
    ]


_SYL_SQL = "[" + ",".join(f"'{s}'" for s in SYLLABLES) + "]"
_WORD_SQL = (
    f"concat({_SYL_SQL}[1 + i % 37], {_SYL_SQL}[1 + intDiv(i, 37) % 37], "
    f"{_SYL_SQL}[1 + intDiv(i, 1369) % 37])"
)
_RANK_SQL = f"toUInt32(floor(pow({VOCABULARY + 1}, (cityHash64(n, v, j) % 1000000) / 1000000))) - 1"
_LITERALS_SQL = (
    "concat(' ', substring(h, 1, 8), '-', substring(h, 9, 4), '-', substring(h, 13, 4), '-', "
    "substring(h, 17, 4), '-', substring(h, 21), ' max-retry-window-', toString(n), "
    "' ERR_SCALE_', toString(n), ' \"worker ', toString(n), ' stopped after ', "
    "toString(n % 97), ' retries\"')"
)
_TITLE_SQL = "concat('Document ', toString(d))"
_VERSION_SQL = f"toUInt64({BASE_TS}) * 1000000000 + v"
_META_SQL = (
    f'concat(\'{{"source_modified_at": "\', formatDateTime(toDateTime({BASE_TS} - '
    f"(d * 7919) % {DATED_SPAN_S}, 'UTC'), '%Y-%m-%dT%H:%i:%SZ'), '\"}}')"
)
# Each loom.chunks column `build_chunk_rows` writes, as the loader generates it from one
# row of `_rows_sql` (document `d`, chunk `c`, version `v`, chunk number `n`).
CHUNK_COLUMNS = {
    "org": "{org:String}",
    "namespace": "{ns:String}",
    "source_uri": "uri",
    "chunk_idx": "c",
    "content": "text",
    "context": _TITLE_SQL,
    "tags": "['scale']",
    "doc_metadata": _META_SQL,
    "chunk_metadata": 'concat(\'{"format": "", "revision": \', toString(v), \'}\')',
    "ingested_at": f"toDateTime({BASE_TS})",
    "doc_superseded_at": "CAST(NULL AS Nullable(DateTime))",
    "doc_version": _VERSION_SQL,
    "embedding_model": f"'{EMBED_MODEL}'",
    "embedding_dim": str(EMBED_DIM),
    "embedding": f"arrayMap(j -> toBFloat16(randNormal(0, 1)), range({EMBED_DIM}))",
    "created_at": f"toDateTime({BASE_TS})",
    "content_sha256": "lower(hex(SHA256(text)))",
    "agent": "'-'",
    "user_id": "'-'",
    "session_id": "'-'",
    "source_class": "{cls:String}",
    "keys": "CAST([] AS Array(String))",
    "embed_input_sha256": f"lower(hex(SHA256(concat({_TITLE_SQL}, '\\n', text))))",
    "hidden_reason": "''",
    "hidden_passage": "''",
    "hidden": "0",
    "embed_last_error": "''",
}


def _rows_sql(first: int, count: int, largest: int, versions: int, corpus: str = "") -> str:
    """One row per chunk of documents `first` to `first + count - 1` in each of
    `versions` versions (the live one, then the retired ones): its address, version and
    text. The first `largest` documents are the source `src00/`; the rest spread evenly
    over the other eleven. With `corpus` (a numbered corpus table) chunk `n` takes the
    text of corpus row `n` in place of drawn words, and its vector as `vec`."""
    uri = (
        f"concat('src', leftPad(toString(if(d < {largest}, 0, 1 + (d - {largest}) % "
        f"{SOURCES - 1})), 2, '0'), '/doc', toString(d))"
    )
    words = (
        f"arrayStringConcat(arrayMap(i -> {_WORD_SQL}, "
        f"arrayMap(j -> {_RANK_SQL}, range({WORDS_PER_CHUNK}))), ' ')"
    )
    chunks = f"""
            SELECT number AS d, x % {CHUNKS_PER_DOC} AS c,
                {LIVE_VERSION} - intDiv(x, {CHUNKS_PER_DOC}) AS v, d * {CHUNKS_PER_DOC} + c AS n
            FROM numbers({first}, {count}) ARRAY JOIN range({CHUNKS_PER_DOC * versions}) AS x"""
    vec = ""
    if corpus:
        lo, hi = first * CHUNKS_PER_DOC, (first + count) * CHUNKS_PER_DOC
        words, vec = "corpus_text", ", corpus_vec AS vec"
        chunks = f"""
            SELECT g.d AS d, g.c AS c, g.v AS v, g.n AS n, k.text AS corpus_text,
                k.embedding AS corpus_vec
            FROM ({chunks}) AS g INNER JOIN (
                SELECT r, text, embedding FROM {corpus} WHERE r >= {lo} AND r < {hi}
            ) AS k ON k.r = g.n"""
    return f"""
        SELECT d, c, v, n, {uri} AS uri, lower(hex(MD5(toString(n)))) AS h,
            concat({words}, if(n % {PLANT_EVERY} = 0 AND v = {LIVE_VERSION}, {_LITERALS_SQL}, ''))
                AS text{vec}
        FROM ({chunks}
        )
    """


def own_document_stores(ch: Any) -> None:
    """Refuse a ClickHouse that holds any other organization's rows: memory
    (`scale_load.own_stores`) or a document, chunk or supersession outside `scale-…`."""
    own_stores(ch)
    for table in ("documents", "chunks", "chunk_supersessions"):
        other = ch.query(
            f"SELECT count() FROM loom.{table} WHERE NOT startsWith(org, 'scale-')"
        ).result_rows[0][0]
        if other:
            raise SystemExit(
                f"this ClickHouse holds {other} loom.{table} rows of other orgs: point the "
                "harness only at stores of its own"
            )


# Each loom.documents column the loader writes, as it generates it from one row of
# `_rows_sql`: the document of a live first chunk.
DOCUMENT_COLUMNS = {
    "org": "{org:String}",
    "namespace": "{ns:String}",
    "source_uri": "uri",
    "title": _TITLE_SQL,
    "content": _TITLE_SQL,
    "tags": "['scale']",
    "metadata": _META_SQL,
    "version": _VERSION_SQL,
    "ingested_at": f"toDateTime({BASE_TS})",
    "content_sha256": f"lower(hex(SHA256({_TITLE_SQL})))",
    "actor": "'scale-load'",
    "source_class": "{cls:String}",
    "revision": "v",
}


def insert_rows(
    ch: Any,
    namespace: str,
    rows: str,
    *,
    source_class: str = "asserted",
    chunk_columns: dict[str, str] | None = None,
    document_columns: dict[str, str] | None = None,
) -> None:
    """The chunk of each row `rows` selects (the columns of `_rows_sql`) and the document
    of each live first chunk, into `namespace`. `chunk_columns` and `document_columns`
    replace or add columns of `CHUNK_COLUMNS` and `DOCUMENT_COLUMNS`."""
    params = {"org": ORG, "ns": namespace, "cls": source_class}
    settings = {"max_insert_threads": 2, "max_threads": 4}
    for table, columns, where in (
        ("chunks", {**CHUNK_COLUMNS, **(chunk_columns or {})}, ""),
        (
            "documents",
            {**DOCUMENT_COLUMNS, **(document_columns or {})},
            f" WHERE c = 0 AND v = {LIVE_VERSION}",
        ),
    ):
        ch.command(
            f"INSERT INTO loom.{table} ({', '.join(columns)}) "
            f"SELECT {', '.join(columns.values())} FROM ({rows}){where}",
            parameters=params,
            settings=settings,
        )


def corpus_chunk_columns(corpus: CorpusSpec) -> dict[str, str]:
    """The chunk columns of a row that carries a corpus vector as `vec`."""
    return {
        "embedding_model": f"'{corpus.model}'",
        "embedding_dim": str(corpus.dims),
        "embedding": "CAST(vec AS Array(BFloat16))",
    }


def load_documents(
    ch: Any,
    namespace: str,
    docs: int,
    *,
    largest: int | None = None,
    versions: int = 1,
    source_class: str = "asserted",
    batch: int = 5_000,
    corpus: CorpusSpec | None = None,
) -> None:
    """`docs` documents of `CHUNKS_PER_DOC` chunks into `namespace`: each live chunk and
    document row and, with `versions` above 1, the retired versions' chunks and their
    supersession rows. `largest`: the documents of `src00/` (every one when None).
    `corpus`: chunk `n` takes corpus row `n`'s text and vector."""
    big = docs if largest is None else largest
    over = corpus_chunk_columns(corpus) if corpus else None
    for first in range(0, docs, batch):
        rows = _rows_sql(
            first, min(batch, docs - first), big, versions, corpus.numbered if corpus else ""
        )
        insert_rows(ch, namespace, rows, source_class=source_class, chunk_columns=over)
        print(f"  {namespace}: {min(docs, first + batch):,}/{docs:,} documents", flush=True)
    if versions > 1:
        load_supersessions(ch, namespace, docs, versions - 1)


def load_supersessions(ch: Any, namespace: str, docs: int, versions: int) -> None:
    """Supersession rows for versions 1 to `versions` of `docs` documents of `src00/`,
    retired `RETIRED_AGE_S` before the load's base time."""
    ch.command(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at, created_at) "
        f"SELECT {{org:String}}, {{ns:String}}, '{EMBED_MODEL}', "
        f"concat('{LARGEST}doc', toString(number)), {_VERSION_SQL}, "
        f"toDateTime({BASE_TS - RETIRED_AGE_S}), toDateTime({BASE_TS - RETIRED_AGE_S}) "
        f"FROM numbers({docs}) ARRAY JOIN range(1, {versions + 1}) AS v",
        parameters={"org": ORG, "ns": namespace},
    )


def partitions(ch: Any) -> list[dict[str, Any]]:
    """Each loom.chunks partition's rows and active parts."""
    rows = ch.query(
        "SELECT partition, sum(rows), count() FROM system.parts WHERE database = 'loom' "
        "AND table = 'chunks' AND active GROUP BY partition ORDER BY partition"
    ).result_rows
    return [{"partition": r[0], "chunks": int(r[1]), "parts": int(r[2])} for r in rows]


def _most_parts(ch: Any) -> int:
    return max((p["parts"] for p in partitions(ch)), default=0)


def text_index_bytes(ch: Any) -> int:
    """The bytes loom.chunks' two text indexes hold on disk."""
    return int(
        ch.query(
            "SELECT sum(data_compressed_bytes) FROM system.data_skipping_indices "
            "WHERE database = 'loom' AND table = 'chunks' AND type = 'text'"
        ).result_rows[0][0]
        or 0
    )


def ensure_loaded(ch: Any, shape: Shape, corpus: CorpusSpec | None = None) -> dict[str, Any] | None:
    """Load the corpus of `shape` and merge it, unless this ClickHouse already holds it
    (None then). A partial load, or one of another size, is refused: so is one that holds
    every chunk row but not its supersession rows, or whose chunk rows are not merged
    into one part. Parts that hold no row of `a`, `b` or `b0` are not counted, so writes
    into a namespace the load does not use (the `backfill` leg's, or a source worker's
    uploads to a source there) leave a later call runnable. With `corpus`, `a`'s chunk
    `n` holds corpus row `n` (its text and vector, of the corpus's model), and a load of
    `a` with other vectors is refused."""

    def count(table: str, namespaces: list[str], what: str = "count()") -> int:
        return int(
            ch.query(
                f"SELECT {what} FROM loom.{table} WHERE org = {{org:String}} "
                "AND namespace IN {nss:Array(String)}",
                parameters={"org": ORG, "nss": namespaces},
            ).result_rows[0][0]
        )

    loaded = [NS_A, NS_B, NS_B0]
    held = count("chunks", loaded)
    if held == shape.chunk_rows:
        retired = count("chunk_supersessions", [NS_B, NS_C])
        parts = count("chunks", loaded, "uniqExact(_part)")
        model = corpus.model if corpus else EMBED_MODEL
        models = count("chunks", [NS_A], f"groupUniqArray(embedding_model) = ['{model}']")
        if not models:
            raise SystemExit(
                f"this ClickHouse holds a's chunks of another model than {model}: start from "
                "an empty store"
            )
        if retired == shape.b_supersessions + shape.c_supersessions and parts == 1:
            return None
        raise SystemExit(
            f"this ClickHouse holds the chunks of --size {shape.name} in {parts} active parts "
            f"with {retired:,} of their {shape.b_supersessions + shape.c_supersessions:,} "
            "supersession rows, so the load did not finish: start from an empty store"
        )
    if held:
        raise SystemExit(
            f"this ClickHouse holds {held:,} chunks of {ORG}, not the {shape.chunk_rows:,} of "
            f"--size {shape.name}: start from an empty store"
        )
    t0 = time.monotonic()
    load_documents(ch, NS_A, shape.a_docs, largest=shape.a_largest_docs, corpus=corpus)
    load_documents(ch, NS_B, shape.b_docs, versions=LIVE_VERSION, source_class="imported")
    load_documents(ch, NS_B0, shape.b_docs, source_class="imported")
    load_supersessions(ch, NS_C, shape.c_supersessions, 1)
    out: dict[str, Any] = {
        "load_s": round(time.monotonic() - t0, 1),
        "as_inserted": {"partitions": partitions(ch), "text_index_bytes": text_index_bytes(ch)},
    }
    t0 = time.monotonic()
    for table in ("chunks", "chunk_supersessions", "documents", "chunk_term_freq"):
        ch.command(f"OPTIMIZE TABLE loom.{table} FINAL", settings={"alter_sync": 2})
    out["merge_s"] = round(time.monotonic() - t0, 1)
    out["merged"] = {"partitions": partitions(ch), "text_index_bytes": text_index_bytes(ch)}
    return out


# --- a leg --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tokens:
    """The bearer headers a run sends to a server with auth on: an admin of the org on
    its ops, a platform admin on the deployment's admin routes. Empty with auth off."""

    ops: dict[str, str] = field(default_factory=dict)
    admin: dict[str, str] = field(default_factory=dict)

    @property
    def on(self) -> bool:
        return bool(self.ops)


# The mirror rows below which no row of the leg is evidence: 3,000,000 chunks in one
# namespace, until an operator passes a deployment's own count with `--target-rows`.
TARGET_ROWS = 3_000_000
TOKEN_TTL_S = 7 * 86400  # a run of every leg takes days at its longest


@dataclass(frozen=True)
class Permissioned:
    """The options of the `permissioned` leg."""

    corpus: CorpusSpec | None = None
    access: tuple[AccessKind, ...] = ACCESS_KINDS
    distribution: Distribution | None = None  # None: the corpora's own readers
    mirror_rows: int = TARGET_ROWS
    target_rows: int = TARGET_ROWS
    queries: int = 100
    c_min_set_rows: int = 100_000
    keep_remedy_tables: bool = False
    index_wait_s: float = 7200
    keep_index: bool = False


@dataclass
class Run:
    base_url: str
    env: dict[str, str]
    ch: Any
    shape: Shape
    seconds: float
    rng: random.Random
    load: dict[str, Any]
    tokens: Tokens = field(default_factory=Tokens)
    permissioned: Permissioned = field(default_factory=Permissioned)
    # Clients of the serving compute and of the analyst compute (`--serving-ch-url`,
    # `--analyst-ch-url`), whose replicas' query logs the analyst leg reads.
    serving_ch: tuple[Any, ...] = ()
    analyst_ch: tuple[Any, ...] = ()


Reads = dict[str, Any]
# Saves a row as it is measured, so a run cut short keeps what it measured.
Keep = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class Case:
    """One measured row of a leg: the search it sends and the bars it is held to."""

    name: str
    namespace: str
    mode: str = "semantic"
    # Request fields beyond the search itself, each a value or a function of the run.
    extra: tuple[tuple[str, Any], ...] = ()
    # The full-size bar on the op's p95 at one a second; None: reported, no bar.
    p95_ms: float | None = None
    # The text that marks the statement whose reads are reported and judged.
    statement: str = VECTOR
    # The misses of that statement's reads, at one a second.
    reads: Callable[[Shape, Reads], list[str]] | None = None
    # A hit must carry these fields, or the leg is not built.
    hit_fields: tuple[str, ...] = ()
    # This worker must be registered, or the leg is not built.
    worker: str = ""
    # Runs before the case is measured; returns a miss that stops it, or ''.
    setup: Callable[[Run], str] | None = None
    # The case this one is judged against in place of fixed bars: its rows times 1.05 and
    # its p95 times 1.2.
    baseline: Case | None = None

    def body(self, run: Run) -> dict[str, Any]:
        extra = {k: v(run) if callable(v) else v for k, v in self.extra}
        return {
            "org": ORG,
            "namespace": self.namespace,
            "query": query_text(run.rng),
            "top_k": TOP_K,
            "search_mode": self.mode,
            "namespace_scope": "this",
            # Not the deployment's default reranker: it may be a provider's model, and it
            # widens the fetch the bars are on.
            "rerank": "none",
            **extra,
        }


def registered_workers(base_url: str, headers: dict[str, str] | None = None) -> set[str]:
    """The names of the workers the server under test registers."""
    r = httpx.get(f"{base_url}/v1/admin/workers.status", timeout=30, headers=headers or {})
    r.raise_for_status()
    return set(r.json()["workers"])


def not_built(case: Case, answer: dict[str, Any], workers: set[str]) -> str:
    """Why the build that gave `answer` to the case's request has not built the leg, or
    ''."""
    ignored = sorted({k for k, _v in case.extra} & set(answer.get("ignored_args") or []))
    if ignored:
        return f"the build ignores {', '.join(ignored)}"
    hits = answer.get("results") or []
    missing = [f for f in case.hit_fields if hits and f not in hits[0]]
    if missing:
        return f"a hit carries no {', '.join(missing)}"
    if case.worker and case.worker not in workers:
        return f"the worker {case.worker} is not registered"
    return ""


def statement_reads(ch: Any, marker: str, since: float, until: float) -> Reads:
    """What the knowledge.search statements containing `marker` read in the window, from
    system.query_log: rows and bytes (the largest and the mean), the duration's p95, and
    the columns read."""
    r = ch.query(
        "SELECT count(), max(read_rows), avg(read_rows), max(read_bytes), avg(read_bytes), "
        "quantile(0.95)(query_duration_ms), groupUniqArrayArray(columns), "
        "groupUniqArray(Settings['use_query_condition_cache']) "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {op:String}) AND position(query, {m:String}) > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={"op": SEARCH, "m": marker, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows[0]
    return {
        "statements": int(r[0]),
        "max_read_rows": int(r[1] or 0),
        "mean_read_rows": round(float(r[2] or 0)),
        "max_read_bytes": int(r[3] or 0),
        "mean_read_bytes": round(float(r[4] or 0)),
        "p95_ms": round(float(r[5] or 0), 1),
        "columns": sorted(r[6] or []),
        "condition_cache": sorted(r[7] or []),
    }


def measure_case(run: Run, case: Case, rate: float) -> dict[str, Any]:
    """`case` at `rate` searches a second for `run.seconds`, open loop: the op's p95 and
    failures, what the op's statements read and used (`scale_load.op_reads`), and the
    case's own statement."""
    bodies = [case.body(run) for _ in range(max(1, int(rate * run.seconds)))]
    lat: list[float] = []
    errors: Counter[str] = Counter()

    async def drive() -> int:
        async with httpx.AsyncClient(
            base_url=run.base_url, timeout=120, headers=run.tokens.ops
        ) as http:

            async def one(i: int) -> None:
                t = time.perf_counter()
                try:
                    r = await http.post(f"/v1/{SEARCH}", json=bodies[i])
                except httpx.HTTPError as e:
                    errors[type(e).__name__] += 1
                    return
                if r.status_code == 200:
                    lat.append((time.perf_counter() - t) * 1000)
                else:
                    errors[f"{r.status_code}:{_error_code(r)}"] += 1

            skipped, _took = await open_loop(len(bodies), rate, MAX_IN_FLIGHT, one)
            return skipped

    t0 = time.time()
    skipped = asyncio.run(drive())
    t1 = time.time()
    if skipped:
        errors["not sent at the in-flight cap"] = skipped
    flush_logs(run.ch, log="query_log")
    return {
        "rate": rate,
        "sent": len(bodies),
        "failed": dict(errors),
        "p50_ms": round(_pct(lat, 0.50), 1),
        "p95_ms": round(_pct(lat, 0.95), 1),
        "p99_ms": round(_pct(lat, 0.99), 1),
        "clickhouse": op_reads(run.ch, SEARCH, t0, t1, len(bodies)),
        "statement": statement_reads(run.ch, case.statement, t0, t1),
        "host_load_1m": round(os.getloadavg()[0], 1),
    }


def judge(
    case: Case, shape: Shape, measured: dict[str, Any], base: dict[str, Any] | None = None
) -> list[str]:
    """The bars `measured` misses. At one a second: the p95 bar and the statement's
    reads. Above it: three times the p95 bar. At either rate no request may fail: the p95
    is of the answered ones. With `base` (the case's baseline at the same rate) the p95
    bar is 1.2 times the baseline's and the rows bar 1.05 times."""
    above = measured["rate"] > RATES[0]
    times = 3 if above else 1
    misses: list[str] = []
    bar = shape.time_bar(case.p95_ms) if case.p95_ms is not None else None
    if base is not None:
        bar = 1.2 * base["p95_ms"]
        rows, most = (
            measured["statement"]["max_read_rows"],
            1.05 * base["statement"]["max_read_rows"],
        )
        if rows > most:
            misses.append(f"read_rows {rows:,} is over 1.05 times the baseline's ({most:,.0f})")
    if bar is not None and measured["p95_ms"] > bar * times:
        misses.append(f"p95 {measured['p95_ms']} ms is over {bar * times:,.0f} ms")
    if measured["failed"]:
        misses.append(f"requests failed: {measured['failed']}")
    if not above and case.reads is not None:
        misses += case.reads(shape, measured["statement"])
    if not above and not measured["statement"]["statements"]:
        misses.append(f"no statement with `{case.statement}` ran")
    return misses


def run_case(
    run: Run, case: Case, workers: set[str], keep: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    """One case: "not built" when the build lacks it, else its setup and both rates.
    `keep` gets the row after each rate, so a run cut short keeps what it measured."""
    with httpx.Client(base_url=run.base_url, timeout=120, headers=run.tokens.ops) as http:
        r = http.post(f"/v1/{SEARCH}", json=case.body(run))
    if r.status_code != 200:
        return {"misses": [f"the probe search answered {r.status_code}: {r.text[:200]}"]}
    reason = not_built(case, r.json(), workers)
    if reason:
        return {"not_built": reason}
    blocked = case.setup(run) if case.setup else ""
    if blocked:
        return {"misses": [blocked]}
    out: dict[str, Any] = {"rates": [], "misses": []}
    for rate in RATES:
        base = measure_case(run, case.baseline, rate) if case.baseline else None
        measured = measure_case(run, case, rate)
        if base is not None:
            measured["baseline"] = base
        out["rates"].append(measured)
        out["misses"] += [
            f"at {rate:g} a second: {m}" for m in judge(case, run.shape, measured, base)
        ]
        keep(out)
    return out


def free_server(base_url: str, corpus: CorpusSpec | None = None) -> dict[str, Any]:
    """The build and embedder of the server under test. Without `corpus` its embedder
    must be the fake one the random vectors are loaded for, so the run calls no provider.
    With `corpus` it must be the corpus's model at the corpus's width: the server embeds
    the held-out query texts, and a fake embedder would rank nothing the corpus holds."""
    health = httpx.get(f"{base_url}/v1/health", timeout=30).json()
    model = health.get("embedding_model")
    if corpus is None:
        if model != EMBED_MODEL:
            raise SystemExit(
                f"the server embeds with {model!r}: start it with "
                f"LOOM_EMBEDDING_MODEL={EMBED_MODEL}"
            )
        return {"build": health.get("build_commit"), "embedding_model": EMBED_MODEL}
    dims = health.get("embedding_dim_configured")
    if health.get("fake_embedding") or (model, dims) != (corpus.model, corpus.dims):
        raise SystemExit(
            f"the server embeds with {model!r} at {dims} dimensions"
            f"{' (a fake embedder)' if health.get('fake_embedding') else ''}; corpus "
            f"{corpus.name} holds {corpus.model!r} at {corpus.dims}"
        )
    return {"build": health.get("build_commit"), "embedding_model": model, "embedding_dim": dims}


def auth_on(base_url: str) -> bool:
    """Whether the server refuses a search that carries no token."""
    body = {"org": ORG, "namespace": NS_A, "query": word(0), "top_k": 1, "rerank": "none"}
    return httpx.post(f"{base_url}/v1/{SEARCH}", json=body, timeout=120).status_code == 401


def bearer(org: str, role: str) -> dict[str, str]:
    """The header of a `role` of `org` over every namespace, signed with the key
    `bench_tokens` loaded."""
    from server.auth.jwt import mint_token

    token = mint_token(f"bench-{role}", org, ["*"], [role], ttl_seconds=TOKEN_TTL_S)
    return {"Authorization": f"Bearer {token}"}


def bench_tokens(base_url: str) -> Tokens:
    """The run's tokens: none with auth off, else an admin of the org and a platform
    admin, signed with the key of this checkout's `.env`."""
    if not auth_on(base_url):
        return Tokens()
    from server.auth import keyring

    keyring.load_for_offline_mint()
    return Tokens(ops=bearer(ORG, "admin"), admin=bearer("*", "platform_admin"))


def serves_loaded_store(base_url: str, headers: dict[str, str] | None = None) -> None:
    """Refuse a server that does not read the ClickHouse this run loaded: a semantic
    search in `a` returns a hit there. The run sets rate limits and, in `backfill`, writes
    documents through the server, into whatever store it is on."""
    body = {
        "org": ORG,
        "namespace": NS_A,
        "query": word(0),
        "top_k": 1,
        "search_mode": "semantic",
        "namespace_scope": "this",
        "rerank": "none",
    }
    r = httpx.post(f"{base_url}/v1/{SEARCH}", json=body, timeout=120, headers=headers or {})
    if r.status_code != 200:
        raise SystemExit(
            f"a search in {ORG}/{NS_A} through {base_url} answered {r.status_code}: {r.text[:200]}"
        )
    if not r.json().get("results"):
        raise SystemExit(
            f"a search in {ORG}/{NS_A} through {base_url} returned no hit: the server does "
            "not read the store this run loaded"
        )


def allow_rate(base_url: str, rate: float, headers: dict[str, str] | None = None) -> None:
    """Raise the search rate limit of the harness's namespaces and org to carry `rate`
    searches a second: the default sustains three a second in one namespace."""
    limit = {"op_class": SEARCH, "capacity": 4 * rate, "rate": 2 * rate}
    namespaces = (NS_A, NS_B, NS_B0, *map(corpus_files.mirror_namespace, ACCESS_KINDS))
    with httpx.Client(base_url=base_url, timeout=30, headers=headers or {}) as http:
        for scope in ({"org": ORG}, *({"namespace": ns} for ns in namespaces)):
            http.post("/v1/admin/ratelimit.set", json={**scope, **limit}).raise_for_status()


# --- the bars -----------------------------------------------------------------------------


def _at_most(what: str, got: int, bar: float) -> list[str]:
    return [f"{what} {got:,} is over {bar:,.0f}"] if got > bar else []


def _semantic_reads(shape: Shape, r: Reads) -> list[str]:
    # 1.0 KB and 1.1 rows a live chunk: the codes-first scan, not the full vectors.
    return _at_most("read_bytes", r["max_read_bytes"], 1024 * shape.a_chunks) + _at_most(
        "read_rows", r["max_read_rows"], 1.1 * shape.a_chunks
    )


def _source_reads(shape: Shape, r: Reads) -> list[str]:
    return _at_most("read_rows", r["max_read_rows"], 1.1 * shape.largest_chunks)


def _hit_reads(shape: Shape, r: Reads) -> list[str]:
    # 15 ms at both sizes: reading the hits' documents does not grow with the corpus.
    return _at_most("read_rows", r["max_read_rows"], 64 * TOP_K) + (
        [f"the read's p95 {r['p95_ms']} ms is over 15 ms"] if r["p95_ms"] > 15 else []
    )


def _recent_reads(shape: Shape, r: Reads) -> list[str]:
    heavy = [c for c in r["columns"] if c.rsplit(".", 1)[-1] in ("embedding", "content")]
    return [f"the statement read {', '.join(heavy)}"] if heavy else []


def _retired_reads(shape: Shape, r: Reads) -> list[str]:
    # b's chunks and b's supersession rows, with a granule of slack at each end of the
    # two ranges: c's rows would put it far over.
    own = shape.b_chunks * LIVE_VERSION + shape.b_supersessions
    return _at_most("read_rows", r["max_read_rows"], own + 4 * GRANULE)


def _literal_reads(shape: Shape, r: Reads) -> list[str]:
    # A cached condition would answer a repeated needle without the scan the bar is on.
    on = [v for v in r["condition_cache"] if v != "0"]
    return ["the statement ran with use_query_condition_cache on"] if on else []


def _needle(chunks: Callable[[Shape], int]) -> Callable[[Run], str]:
    """A literal for a `contains` search over the first `chunks(shape)` chunks of `a`:
    half planted, half absent. A planted needle repeats over a leg's searches: there are
    four per planted chunk. An absent one is fresh each search: the UUID or the quoted
    line of a chunk number that carries no literal, which no planted literal contains."""

    def draw(run: Run) -> str:
        rng = run.rng
        if rng.random() < 0.5:
            planted = PLANT_EVERY * rng.randrange(chunks(run.shape) // PLANT_EVERY)
            return rng.choice(literals(planted))
        uuid, _setting, _code, line = literals(
            PLANT_EVERY * rng.randrange(10**9) + 1 + rng.randrange(PLANT_EVERY - 1)
        )
        return rng.choice((uuid, line))

    return draw


def _alter_dated_at(action: str) -> Callable[[Run], str]:
    def setup(run: Run) -> str:
        run.ch.command(
            f"ALTER TABLE loom.chunks {action} COLUMN dated_at", settings={"mutations_sync": 2}
        )
        return ""

    return setup


def _merged_text_indexes(run: Run) -> str:
    """The literal leg's index bars: text index bytes above zero as inserted, and zero on
    the merged parts the searches run on."""
    inserted = (run.load.get("as_inserted") or {}).get("text_index_bytes")
    now = text_index_bytes(run.ch)
    run.load["text_index_bytes_now"] = now
    if now:
        return f"text index bytes are {now:,} on merged parts, not zero"
    if inserted == 0:
        return "text index bytes were zero as inserted"
    return ""


def _drained(run: Run) -> str:
    """Wait for the purge to drain `b`'s supersession rows, up to `PURGE_DRAIN_S`."""
    waited = 0
    while True:
        left = run.ch.query(
            "SELECT count() FROM loom.chunk_supersessions FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": NS_B},
        ).result_rows[0][0]
        if not left:
            return ""
        if waited >= PURGE_DRAIN_S:
            break
        time.sleep(10)
        waited += 10
    return f"the purge left {left:,} supersession rows of b after {PURGE_DRAIN_S // 60} minutes"


def _mask_applied(run: Run) -> str:
    run.ch.command("OPTIMIZE TABLE loom.chunks FINAL", settings={"alter_sync": 2})
    return ""


_SEMANTIC = Case("semantic", NS_A, p95_ms=2500, reads=_semantic_reads)
_LARGEST = (("uri_prefix", [LARGEST]),)
_PLAIN_B = Case("semantic in b0", NS_B0)
CASES: dict[str, tuple[Case, ...]] = {
    "semantic": (_SEMANTIC,),
    "semantic-source": (
        Case("semantic-source", NS_A, extra=_LARGEST, p95_ms=1000, reads=_source_reads),
    ),
    "lexical": (Case("lexical", NS_A, "lexical", p95_ms=2500, statement=LEXICAL),),
    "hybrid": (Case("hybrid", NS_A, "hybrid", p95_ms=4000),),
    "hit-read": (
        Case(
            "hit-read",
            NS_A,
            statement="FROM loom.documents FINAL",
            reads=_hit_reads,
            hit_fields=("source_modified_at",),
        ),
    ),
    "date-filter": (
        Case(
            "date-filter, column not stored",
            NS_A,
            extra=(("since", DATED_SINCE),),
            setup=_alter_dated_at("CLEAR"),
        ),
        Case(
            "date-filter, column stored",
            NS_A,
            extra=(("since", DATED_SINCE),),
            setup=_alter_dated_at("MATERIALIZE"),
        ),
    ),
    "recent": (
        Case(
            "recent",
            NS_A,
            "lexical",
            extra=(("order", "recent"),),
            p95_ms=1500,
            statement="ORDER BY dated_at DESC",
            reads=_recent_reads,
        ),
    ),
    "literal": (
        Case(
            "literal, contains over a",
            NS_A,
            "lexical",
            extra=(("contains", _needle(lambda shape: shape.a_chunks)),),
            p95_ms=1500,
            statement="position(content_lc",
            reads=_literal_reads,
            setup=_merged_text_indexes,
        ),
        Case(
            "literal, contains in the largest source",
            NS_A,
            "lexical",
            extra=(("contains", _needle(lambda shape: shape.largest_chunks)), *_LARGEST),
            p95_ms=500,
            statement="position(content_lc",
            reads=_literal_reads,
        ),
        Case(
            "literal, match all over a",
            NS_A,
            "lexical",
            extra=(("match", "all"),),
            statement="hasAnyTokens(content_lc",
        ),
    ),
    "retired": (Case("retired", NS_B, reads=_retired_reads),),
    "purge": (
        Case("purge, mask only", NS_B, worker=PURGE_WORKER, setup=_drained),
        Case(
            "purge, mask applied", NS_B, worker=PURGE_WORKER, setup=_mask_applied, baseline=_PLAIN_B
        ),
    ),
}


# --- the legs that are not a search at a rate ------------------------------------------


def upload(run: Run, _keep: Keep) -> dict[str, Any]:
    """A source worker's uploads over `run.seconds`, read from system.query_log: the most
    rows one of their statements read, against the copies the sync holds plus 1,000. The
    worker is the operator's: with no upload in the window the leg is not built."""
    t0 = time.time()
    time.sleep(run.seconds)
    flush_logs(run.ch, log="query_log")
    n, most = run.ch.query(
        "SELECT count(), max(read_rows) FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {op:String}) "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64})",
        parameters={"op": UPLOAD_OP, "a": int(t0 * 1e6)},
    ).result_rows[0]
    if not n:
        return {"not_built": f"no {UPLOAD_OP} ran in the window"}
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    copies = run.ch.query(
        "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
        "AND actor = {actor:String} AND superseded_at IS NULL",
        parameters={"org": ORG, "actor": SYNC_WORKER_ACTOR},
    ).result_rows[0][0]
    return {
        "statements": int(n),
        "max_read_rows": int(most),
        "copies": int(copies),
        "misses": _at_most("read_rows", int(most), int(copies) + 1000),
    }


def backfill_batch(
    rng: random.Random, i: int, size: int, addresses: int | None = None
) -> dict[str, Any]:
    """Call `i` of a back-fill: `knowledge.bulk_add` with `replace` of `size` documents of
    `CHUNKS_PER_DOC` chunks of drawn words into `backfill`, at the addresses from
    `i * size` on, wrapped at `addresses` when set."""

    def text() -> str:
        return "\n\n".join(query_text(rng, WORDS_PER_CHUNK) for _ in range(CHUNKS_PER_DOC))

    first = i * size
    numbers = (first + j for j in range(size))
    return {
        "org": ORG,
        "namespace": NS_BACKFILL,
        "replace": True,
        "entries": [
            {"source_uri": f"{LARGEST}doc{n % addresses if addresses else n}", "content": text()}
            for n in numbers
        ],
    }


async def backfill_writer(
    http: httpx.AsyncClient,
    rng: random.Random,
    docs_per_s: float,
    seconds: float,
    *,
    batch: int = 20,
    addresses: int | None = None,
    answered: Callable[[str, float], None] | None = None,
    stop: asyncio.Event | None = None,
    max_in_flight: int = MAX_IN_FLIGHT,
) -> LoopResult:
    """A back-fill at `docs_per_s` documents a second for `seconds`, open loop: calls of
    `backfill_batch` of `batch` documents each on `http`, which carries the server and the
    writer's token, at most `max_in_flight` at once. `addresses` wraps the addresses, so
    most calls replace documents an earlier one wrote; None writes new ones.
    `answered(outcome, ms)` gets each call's outcome (`scale_load.call_outcome`, or the
    transport error's name) and its time. Call `i`'s body is drawn in a thread, so drawing
    it delays no other send of the event loop, from a generator of its own seeded by `i`
    and one draw of `rng`: the bodies follow from `rng` whatever order the threads run
    in. Once `stop` is set no further call starts."""
    note = answered or (lambda _outcome, _ms: None)
    seed = rng.getrandbits(64)

    async def write(i: int) -> None:
        drawn = random.Random(f"{seed}:{i}")
        body = await asyncio.to_thread(backfill_batch, drawn, i, batch, addresses)
        t = time.perf_counter()
        try:
            r = await http.post(f"/v1/{BULK_ADD}", json=body)
        except httpx.HTTPError as e:
            note(type(e).__name__, (time.perf_counter() - t) * 1000)
            return
        note(call_outcome(r), (time.perf_counter() - t) * 1000)

    times = schedule([(seconds, docs_per_s / batch)])
    return await open_loop_at(times, max_in_flight, write, span_s=seconds, stop=stop)


def backfill(run: Run, _keep: Keep) -> dict[str, Any]:
    """Ten minutes of `knowledge.bulk_add` with `replace` at the op's rate class beside
    one semantic search a second: the search's p95 against twice its bar, the most active
    parts one loom.chunks partition reached (bar 300), and the parts thirty minutes
    after the end without an OPTIMIZE (bar 30)."""
    from server.core.ratelimit import DEFAULT_LIMITS, op_class_for

    rate = DEFAULT_LIMITS[op_class_for(BULK_ADD)].rate
    seconds = 2 * run.seconds  # both rates' time: ten minutes by default
    stop = threading.Event()
    failed: Counter[str] = Counter()

    def sample() -> None:
        sampler = ch_client(run.env)  # its own client: the search's reads use run.ch
        while not stop.wait(1.0):
            peak.append(_most_parts(sampler))

    probe = httpx.post(
        f"{run.base_url}/v1/{BULK_ADD}",
        json=backfill_batch(run.rng, 0, 1),
        timeout=120,
        headers=run.tokens.ops,
    )
    if "replace" in (probe.json().get("ignored_args") or []):
        return {"not_built": "the build ignores replace"}
    peak = [_most_parts(run.ch)]

    def write_failed(outcome: str, _ms: float) -> None:
        if outcome != "ok":
            failed[outcome] += 1

    rng = random.Random(run.rng.random())  # the writer's own: the search draws from run.rng

    async def writes() -> None:
        async with httpx.AsyncClient(
            base_url=run.base_url, timeout=120, headers=run.tokens.ops
        ) as http:
            # 2,000 addresses, so most calls replace documents an earlier call wrote.
            await backfill_writer(
                http, rng, 20 * rate, seconds, addresses=2000, answered=write_failed
            )

    writer = threading.Thread(target=lambda: asyncio.run(writes()), daemon=True)
    watcher = threading.Thread(target=sample, daemon=True)
    writer.start()
    watcher.start()
    search = measure_case(replace(run, seconds=seconds), _SEMANTIC, RATES[0])
    writer.join()
    stop.set()
    watcher.join()
    after = _most_parts(run.ch)
    waited = 0
    while after > 30 and waited < 1800:
        time.sleep(30)
        waited += 30
        after = _most_parts(run.ch)
    bar = 2 * run.shape.time_bar(_SEMANTIC.p95_ms or 0)
    misses = _at_most("the active parts in one partition", max(peak), 300)
    misses += _at_most(f"the active parts {waited} s after the end", after, 30)
    if search["p95_ms"] > bar:
        misses.append(f"the search p95 {search['p95_ms']} ms is over {bar:,.0f} ms")
    if search["failed"]:
        misses.append(f"searches failed: {search['failed']}")
    if failed:
        misses.append(f"writes failed: {dict(failed)}")
    return {
        "search": search,
        "writes_a_second": rate,
        "max_parts_in_a_partition": max(peak),
        "parts_after": after,
        "settled_after_s": waited,
        "misses": misses,
    }


def permissioned(run: Run, keep: Keep) -> dict[str, Any]:
    """Permission-filtered search at four shares on two access models
    (`bench/documents_scale_remedy.py`)."""
    from bench.documents_scale_remedy import permissioned_leg

    return permissioned_leg(run, keep)


def analyst_isolation(run: Run, keep: Keep) -> dict[str, Any]:
    """Search with insights.query saturating a separate analyst compute
    (`bench/documents_scale_analyst.py`)."""
    from bench.documents_scale_analyst import analyst_isolation as leg

    return leg(run, keep)


SPECIAL: dict[str, Callable[[Run, Keep], dict[str, Any]]] = {
    "upload": upload,
    "backfill": backfill,
    "permissioned": permissioned,
    "analyst-isolation": analyst_isolation,
}
LEGS = (
    "semantic",
    "semantic-source",
    "lexical",
    "hybrid",
    "hit-read",
    "date-filter",
    "recent",
    "literal",
    "upload",
    "retired",
    "purge",
    "backfill",
    "permissioned",
    "analyst-isolation",
)


def run_legs(run: Run, legs: list[str], out: str, result: dict[str, Any]) -> int:
    """Run `legs` in order, saving each row as it is measured; the number of rows that
    missed a bar."""
    workers = registered_workers(run.base_url, run.tokens.admin)
    missed = 0

    def keep(name: str) -> Callable[[dict[str, Any]], None]:
        def save(row: dict[str, Any]) -> None:
            result["legs"][name] = row
            _save(out, result)

        return save

    for leg in legs:
        rows = (
            {leg: SPECIAL[leg](run, keep(leg))}
            if leg in SPECIAL
            else {c.name: run_case(run, c, workers, keep(c.name)) for c in CASES[leg]}
        )
        for name, row in rows.items():
            keep(name)(row)
            if "not_built" in row:
                print(f"{name}: not built ({row['not_built']})", flush=True)
                continue
            for m in row.get("rates", []):
                s = m["statement"]
                print(
                    f"{name} at {m['rate']:g}/s: p95 {m['p95_ms']} ms, failed {m['failed']}; "
                    f"its statement: {s['max_read_rows']:,} rows, {s['max_read_bytes']:,} bytes, "
                    f"p95 {s['p95_ms']} ms",
                    flush=True,
                )
            for miss in row["misses"]:
                print(f"{name}: MISS {miss}", flush=True)
            missed += bool(row["misses"])
    return missed


def _permissioned_args(p: argparse.ArgumentParser) -> None:
    default = Permissioned()
    g = p.add_argument_group("the permissioned leg")
    g.add_argument("--corpus", help="a corpus of bench/corpora/documents_scale.json")
    g.add_argument("--corpus-dir", type=Path, help="the directory holding the corpus's files")
    g.add_argument(
        "--access", action="append", choices=ACCESS_KINDS, help="an access model; default: both"
    )
    g.add_argument(
        "--distribution",
        type=Path,
        help="the deployment's readers as JSON (counts only); default: the corpora's own",
    )
    g.add_argument(
        "--mirror-rows", type=int, default=default.mirror_rows, help="rows of each mirror"
    )
    g.add_argument(
        "--target-rows",
        type=int,
        default=default.target_rows,
        help="the mirror size below which no row is evidence",
    )
    g.add_argument(
        "--queries", type=int, default=default.queries, help="held-out queries a cell sends"
    )
    g.add_argument(
        "--c-min-set-rows",
        type=int,
        default=default.c_min_set_rows,
        help="the rows of an access set that gets a graph partition of its own",
    )
    g.add_argument(
        "--keep-remedy-tables", action="store_true", help="leave the bench_remedy database"
    )
    g.add_argument(
        "--index-wait",
        type=float,
        default=default.index_wait_s,
        help="seconds to wait for a's graph to serve",
    )
    g.add_argument("--keep-index", action="store_true", help="leave a's method at hnsw")


def _permissioned(args: argparse.Namespace, corpus: CorpusSpec | None) -> Permissioned:
    """The leg's options; a `--distribution` file that is not one stops the run here,
    before anything is loaded."""
    from bench.documents_scale_remedy import read_distribution

    return Permissioned(
        corpus=corpus,
        access=tuple(dict.fromkeys(args.access or ACCESS_KINDS)),
        distribution=read_distribution(args.distribution) if args.distribution else None,
        mirror_rows=args.mirror_rows,
        target_rows=args.target_rows,
        queries=args.queries,
        c_min_set_rows=args.c_min_set_rows,
        keep_remedy_tables=args.keep_remedy_tables,
        index_wait_s=args.index_wait,
        keep_index=args.keep_index,
    )


def _ch_at(url: str) -> Any:
    """A client of the ClickHouse replica `url` names."""
    import clickhouse_connect

    return clickhouse_connect.get_client(dsn=url, settings={"max_execution_time": 0})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--size", choices=tuple(SIZES), required=True)
    p.add_argument("--leg", action="append", choices=LEGS, help="a leg to run; default: all")
    p.add_argument("--env", default=".env")
    p.add_argument("--base-url", help="the server under test; default: LOOM_BASE_URL")
    p.add_argument("--seconds", type=float, default=300, help="seconds at each rate")
    p.add_argument("--out", help="default: bench/out/documents_scale/<size>.json")
    g = p.add_argument_group("the analyst-isolation leg")
    g.add_argument(
        "--serving-ch-url",
        action="append",
        default=[],
        help="the serving compute, as http(s)://user:password@host:port; it reaches every "
        "replica of its cluster `default`: repeat it for each node of a server with none",
    )
    g.add_argument(
        "--analyst-ch-url",
        action="append",
        default=[],
        help="the analyst compute (LOOM_CH_ANALYST_HOST), as above",
    )
    _permissioned_args(p)
    args = p.parse_args(argv)
    env = _env(args.env)
    base_url = args.base_url or env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SystemExit("no server: pass --base-url or set LOOM_BASE_URL")
    if args.corpus and not args.corpus_dir:
        raise SystemExit("--corpus needs --corpus-dir, the directory holding its files")
    legs = args.leg or list(LEGS)
    corpus = corpus_files.check(args.corpus, args.corpus_dir) if args.corpus else None
    options = _permissioned(args, corpus)
    out = args.out or f"bench/out/documents_scale/{args.size}.json"
    server = free_server(base_url, corpus)
    ch = ch_client(env)
    own_document_stores(ch)
    shape = SIZES[args.size]
    if corpus is not None:
        corpus_files.stage(ch, corpus, args.corpus_dir)
        mirror = options.mirror_rows if "permissioned" in legs else 0
        corpus_files.require_rows(
            ch, corpus, max(shape.a_chunks, mirror), f"--size {shape.name} with this mirror"
        )
    # An earlier run's file of this size keeps its load figures and the legs it ran.
    result: dict[str, Any] = json.loads(Path(out).read_text()) if Path(out).exists() else {}
    loaded = ensure_loaded(ch, shape, corpus)
    if loaded is not None or result.get("size", shape.name) != shape.name:
        result = {"load": loaded or {}}
    result.setdefault("legs", {})
    result["size"] = shape.name
    result["server"] = server
    result["host"] = {
        "cores": os.cpu_count(),
        "memory_gb": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30),
    }
    _save(out, result)
    tokens = bench_tokens(base_url)
    serves_loaded_store(base_url, tokens.ops)
    allow_rate(base_url, max(RATES), tokens.admin)
    run = Run(
        base_url,
        env,
        ch,
        shape,
        args.seconds,
        random.Random(),
        result.setdefault("load", {}),
        tokens,
        options,
        tuple(_ch_at(url) for url in args.serving_ch_url),
        tuple(_ch_at(url) for url in args.analyst_ch_url),
    )
    missed = run_legs(run, legs, out, result)
    print(f"--size {shape.name}: {missed} rows missed a bar; wrote {out}")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
