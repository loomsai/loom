"""The `permissioned` leg of the documents-at-scale harness: permission-filtered vector
search at four shares on two access models, each remedy measured, and the remedy chosen
by a fixed rule.

The leg's first row (`index`) proves that an unfiltered search of `a` reads its graph:
it sets `a`'s method to `hnsw`, waits for the graph to serve, and holds every vector
statement of a minute-long window to `USearchSearchCount > 0`.

Then, for each access model (`bench/documents_scale_corpus.py`), it loads a mirror of
`--mirror-rows` corpus rows that the server reads (`m-<model>`, remedy A as served,
through `knowledge.search` under one viewer token per probe reader), and the same rows
into tables of the run's own database `bench_remedy`, where each remedy is one
statement:

- A: the row check over the whole mirror, exact (`mirror_plain`, also the truth every
  recall is counted against) and codes-first at multipliers 3 to 100 (`mirror_doc`);
- A′: the rows sorted by access set, the reader's sets resolved inside the statement
  (`mirror_by_set`, `access_sets`), exact and codes-first;
- C: one graph per large access set (`mirror_parted`, the sets of `--c-min-set-rows` rows
  or more), for a reader whose every set is large;
- B: a graph over the whole mirror, filtered after it, at fetch multipliers 10 and 100
  (`mirror_graph`) and 1,000 on a one-part copy of at most 1,000,000 rows with the
  engine's candidate cap raised (`mirror_graph_1m`).

Every cell sends one statement a second for `--seconds`, then ten a second, open loop,
with the query condition cache off and then on (A and A′), after a warm-up pass of its
own queries. Its row has recall@10 against exact search under the same filter, p50 and
p95 at both rates, CPU, bytes, rows, the share of granules read and the graph searches,
from `system.query_log`. A statement's p95 is judged with the server's own time added:
the served A row's request p95 less its statement's p95 at the same share and rate.

A seeded leak probe runs in every cell: one row per query, embedded as the query itself
and readable only by a leak principal, ranks first for any reader the filter wrongly
admits. A returned planted row prints `LEAK` and fails the run. One control pass per
remedy reads as the leak principal and must find its planted row first for every query,
or that remedy's rows are not evidence.

`choose` applies the fixed rule to the rows and a distribution of readers (a
deployment's, or the corpora's own) and names a remedy per reader class, or the classes
nothing serves. A run on random vectors or below the target size measures and prints
every row and chooses nothing.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Literal

import httpx

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench.scale_load import (
    EMBED_DIM,
    EMBED_MODEL,
    _error_code,
    _pct,
    ch_kwargs,
    flush_logs,
    open_loop,
)

Remedy = Literal["A", "A_served", "A'", "C", "B"]
DB: Final = "bench_remedy"
GRANULE: Final = 256
TABLE_SETTINGS: Final = (
    f"index_granularity = {GRANULE}, min_bytes_for_wide_part = 0, "
    "non_replicated_deduplication_window = 1000"
)
FILL: Final = {"max_insert_threads": 1, "enable_quantized_codec": 1}
LEAK_PRINCIPAL: Final = f"leak-x@{cf.DOMAIN}"
LEAK_URI: Final = "bench:leak-"
DOC_URI: Final = "bench:doc-"
MULTIPLIERS: Final = (3, 5, 10, 30, 100)  # codes-first shortlist multipliers
B_FETCH: Final = (10, 100)  # graph post-filter fetch multipliers
X1000_ROWS: Final = 1_000_000  # rows of the one-part graph the x1000 cell reads
X1000_CAP: Final = 10_000  # max_limit_for_vector_search_queries the x1000 cell needs
EF_SEARCH: Final = 256
TOP: Final = 10
SHARES: Final = (1.0, 0.1, 0.01, 0.001)
P95_BAR_MS: Final = 2000.0  # a permission-filtered search at one a second
TIMES_AT_TEN: Final = 3  # ten a second may take three times the bar, as the other legs
RECALL_BAR: Final = 0.95
CPU_BOUND_MS: Final = 1000.0  # one CPU-second a document search
COMMENT: Final = "bench.permissioned."
RANDOM_VECTORS: Final = "not evidence: random vectors"
BELOW_TARGET: Final = "not evidence: below the target size"
NO_CAP: Final = "not measured: the server did not take max_limit_for_vector_search_queries"
NO_LARGE_SET: Final = "not measured: no large set; A′ serves"
NO_OVERHEAD: Final = "not evidence: no served row of its share to judge its p95 by"
# The coarse access filter of the server's mirror candidate statement, as the query log
# holds it: those statements carry no `log_comment`, so the served cell finds them by
# this text, the vector leg's order and the mirror's namespace.
SERVED_MARKER: Final = "hasAny(access_keys, "
STATEMENT_TIMEOUT_S: Final = 120
# The query log keeps this much of a statement's text: its query vector would add tens of
# kilobytes a statement, and the cells are found by their `log_comment`.
LOGGED_CHARS: Final = 1000
SETTLE_S: Final = 1800


# --- cells --------------------------------------------------------------------------------


@dataclass
class RateRow:
    rate: float
    sent: int
    failed: dict[str, int]
    p50_ms: float
    p95_ms: float
    statement_p95_ms: float
    judged_p95_ms: float = 0.0
    session_protection: int = 0


@dataclass
class Cell:
    """One measured remedy, variant, access model and reader. `share` is measured by a
    count, not the model's target; `evidence` is '' or why the row is not evidence."""

    remedy: Remedy
    variant: str
    corpus: cf.AccessKind
    reader: str
    share: float
    condition_cache: int
    rates: list[RateRow] = field(default_factory=list)
    cpu_ms: float = 0.0
    read_bytes: float = 0.0
    read_rows: float = 0.0
    granule_share: float | None = None
    graph_searches: int = 0
    cache_misses: int = 0
    recall_mean: float | None = None
    recall_worst: float | None = None
    cache_changed_results: bool = False
    leaked: bool = False
    evidence: str = ""
    sweep: bool = False


@dataclass(frozen=True)
class Variant:
    """One remedy statement: its table, the filter it adds to the row check, and the
    settings it is sent with."""

    remedy: Remedy
    name: str
    table: str
    settings: tuple[tuple[str, Any], ...] = ()
    where: str = ""
    cache: bool = False  # measured with the condition cache off, then on
    scope: str = ""  # a statement over a subset of the mirror: its condition


ROW_CHECK: Final = "hasAny(acl_keys, {keys:Array(String)})"
RESOLVED_SETS: Final = (
    "set_id IN (SELECT set_id FROM {access_sets} WHERE hasAny(keys, {{keys:Array(String)}}))"
)


def table(name: str, kind: cf.AccessKind) -> str:
    return f"{DB}.{name}_{kind}"


def codes(m: float) -> tuple[tuple[str, Any], ...]:
    """A codes-first read at multiplier `m`, with the shortlist floor applied."""
    from server.core.vectors.search_settings import shortlist_multiplier

    return (
        ("vector_search_index_fetch_multiplier", shortlist_multiplier(TOP, m)),
        ("vector_search_use_quantized_codes", 1),
    )


def _codes_variants(remedy: Remedy, base: str, where: str = "") -> list[Variant]:
    """The codes-first variants, one per multiplier the floor leaves distinct: at LIMIT
    10 the 90-row shortlist floor sends x3 and x5 alike."""
    by_sent: dict[float, list[int]] = defaultdict(list)
    for m in MULTIPLIERS:
        by_sent[dict(codes(m))["vector_search_index_fetch_multiplier"]].append(m)
    return [
        Variant(remedy, "codes " + ", ".join(f"x{m}" for m in ms), base, codes(ms[0]), where, True)
        for ms in by_sent.values()
    ]


def variants(kind: cf.AccessKind, rows: int) -> list[Variant]:
    """Every remedy statement of one access model, in the order they run: A and A′
    first, then the graph tables, whose builds would take the cores A′ is measured on."""
    resolved = RESOLVED_SETS.format(access_sets=table("access_sets", kind))
    post = (("vector_search_filter_strategy", "postfilter"),)
    x1000_scope = f"(doc_id <= {X1000_ROWS} OR doc_id > {rows})" if rows > X1000_ROWS else ""
    return [
        Variant("A", "exact", "mirror_plain", cache=True),
        *_codes_variants("A", "mirror_doc"),
        Variant("A'", "exact", "mirror_by_set", where=resolved, cache=True),
        *_codes_variants("A'", "mirror_by_set", resolved),
        Variant(
            "C",
            "graph per large set",
            "mirror_parted",
            (("vector_search_filter_strategy", "auto"),),
            "set_id IN {sets:Array(UInt64)}",
        ),
        *(
            Variant(
                "B",
                f"post-filter x{f}",
                "mirror_graph",
                (
                    *post,
                    ("vector_search_index_fetch_multiplier", f),
                    ("hnsw_candidate_list_size_for_search", EF_SEARCH),
                ),
            )
            for f in B_FETCH
        ),
        Variant(
            "B",
            "x1000",
            "mirror_graph_1m",
            (
                *post,
                ("vector_search_index_fetch_multiplier", 1000),
                ("max_limit_for_vector_search_queries", X1000_CAP),
            ),
            scope=x1000_scope,
        ),
    ]


def statement(v: Variant, kind: cf.AccessKind) -> str:
    where = " AND ".join(w for w in (v.where, ROW_CHECK, v.scope) if w)
    return (
        "SELECT doc_id, cosineDistance(embedding, {q:Array(Float32)}) AS d "
        f"FROM {table(v.table, kind)} WHERE {where} "
        f"ORDER BY cosineDistance(embedding, {{q:Array(Float32)}}) ASC LIMIT {TOP}"
    )


def bound(
    sql: str, vector: list[float], keys: Sequence[str], sets: Sequence[int]
) -> dict[str, Any]:
    """The parameters of `sql`. The driver sends every key it is given, and a random-list
    reader's sets run to one id per few rows, past what the server takes in one field:
    they go only to a statement that names them."""
    params: dict[str, Any] = {"q": vector, "keys": list(keys)}
    if "{sets:" in sql:
        params["sets"] = list(sets)
    return params


# --- the remedy tables ------------------------------------------------------------------


def _create(ch: Any, name: str, kind: cf.AccessKind, columns: str, order: str) -> None:
    ch.command(f"DROP TABLE IF EXISTS {table(name, kind)} SYNC")
    ch.command(
        f"CREATE TABLE {table(name, kind)} ({columns}) ENGINE = MergeTree {order} "
        f"SETTINGS {TABLE_SETTINGS}",
        settings=FILL,
    )


def _columns(dims: int, codec: str, graph: bool = False) -> str:
    index = (
        f", INDEX g embedding TYPE vector_similarity('hnsw', 'cosineDistance', {dims}, "
        "'bf16', 16, 128)"
        if graph
        else ""
    )
    return (
        "doc_id UInt64, set_id UInt64, acl_keys Array(String), "
        f"embedding Array(BFloat16) CODEC({codec}){index}"
    )


def fill_scan_tables(
    ch: Any, kind: cf.AccessKind, lay: cf.SetLayout, spec: cf.CorpusSpec, rows: int, nq: int
) -> None:
    """The tables of A and A′: every mirror row, then a planted row per query."""
    ch.command(f"CREATE DATABASE IF NOT EXISTS {DB}")
    coded = f"Quantized('rabitq', {spec.dims}, 0)"
    _create(ch, "mirror_plain", kind, _columns(spec.dims, "NONE"), "ORDER BY doc_id")
    leak = f"['{LEAK_PRINCIPAL}']"
    ch.command(
        f"INSERT INTO {table('mirror_plain', kind)} "
        f"SELECT r + 1, {lay.set_id}, {lay.keys}, CAST(embedding AS Array(BFloat16)) "
        f"FROM {spec.numbered} WHERE r < {rows} "
        f"UNION ALL SELECT {rows} + 1 + i, cityHash64({leak}), {leak}, "
        "CAST(embedding AS Array(BFloat16)) FROM (SELECT row_number() OVER (ORDER BY n) - 1 "
        f"AS i, embedding FROM {spec.table} WHERE n % {cf.QUERY_EVERY} = 0 ORDER BY n "
        f"LIMIT {nq})",
        settings=FILL,
    )
    _create(ch, "mirror_doc", kind, _columns(spec.dims, coded), "ORDER BY doc_id")
    _create(ch, "mirror_by_set", kind, _columns(spec.dims, coded), "ORDER BY (set_id, doc_id)")
    _create(
        ch, "access_sets", kind, "set_id UInt64, keys Array(String), rows UInt64", "ORDER BY set_id"
    )
    plain = table("mirror_plain", kind)
    for name in ("mirror_doc", "mirror_by_set"):
        ch.command(f"INSERT INTO {table(name, kind)} SELECT * FROM {plain}", settings=FILL)
    ch.command(
        f"INSERT INTO {table('access_sets', kind)} SELECT set_id, any(acl_keys), count() "
        f"FROM {plain} GROUP BY set_id",
        settings=FILL,
    )


def fill_graph_tables(ch: Any, kind: cf.AccessKind, dims: int, rows: int, c_min_rows: int) -> int:
    """The tables of C and B. C holds the rows of the large sets and the planted rows'
    set, a partition each; the x1000 table holds at most `X1000_ROWS` mirror rows and the
    planted ones, merged to one part. The merges still running after `settle`."""
    plain = table("mirror_plain", kind)
    _create(
        ch,
        "mirror_parted",
        kind,
        _columns(dims, "NONE", graph=True),
        "PARTITION BY set_id ORDER BY (set_id, doc_id)",
    )
    ch.command(
        f"INSERT INTO {table('mirror_parted', kind)} SELECT * FROM {plain} WHERE set_id IN "
        f"(SELECT set_id FROM {table('access_sets', kind)} WHERE rows >= {c_min_rows} "
        f"OR has(keys, '{LEAK_PRINCIPAL}'))",
        settings=FILL,
    )
    for name, where in (
        ("mirror_graph", "1"),
        ("mirror_graph_1m", f"doc_id <= {X1000_ROWS} OR doc_id > {rows}"),
    ):
        _create(ch, name, kind, _columns(dims, "NONE", graph=True), "ORDER BY doc_id")
        ch.command(
            f"INSERT INTO {table(name, kind)} SELECT * FROM {plain} WHERE {where}", settings=FILL
        )
    ch.command(
        f"OPTIMIZE TABLE {table('mirror_graph_1m', kind)} FINAL",
        settings={"alter_sync": 2, "optimize_throw_if_noop": 0},
    )
    return settle(ch)


def settle(ch: Any) -> int:
    """Wait, up to `SETTLE_S`, for the merges of the remedy tables to end: a merge
    rebuilds a part's graph on the cores the cells are measured on. The merges still
    running when the wait ends, 0 when they all ended."""
    running = 0
    for tick in range(SETTLE_S // 10 + 1):
        running = int(
            ch.query(
                "SELECT count() FROM system.merges WHERE database = {db:String}",
                parameters={"db": DB},
            ).result_rows[0][0]
        )
        if not running or tick == SETTLE_S // 10:
            break
        time.sleep(10)
    if running:
        print(
            f"  {running} merges of {DB} still run after {SETTLE_S:,} s: the cells measured "
            "beside them are not evidence",
            flush=True,
        )
    return running


def merging(running: int) -> str:
    """The evidence mark of a cell measured beside `running` merges of the remedy tables."""
    return f"not evidence: measured beside {running} merges of {DB}" if running else ""


def table_marks(ch: Any, name: str) -> int:
    """The marks of the table's active parts: what a full read would select."""
    db, t = name.split(".")
    return int(
        ch.query(
            "SELECT sum(marks) FROM system.parts WHERE database = {db:String} "
            "AND table = {t:String} AND active",
            parameters={"db": db, "t": t},
        ).result_rows[0][0]
        or 0
    )


def reader_sets(
    ch: Any, kind: cf.AccessKind, readers: Sequence[cf.Reader]
) -> dict[str, list[tuple[int, int]]]:
    """Each reader's access sets with their rows, from `access_sets`."""
    out: dict[str, list[tuple[int, int]]] = {}
    for r in readers:
        rows = ch.query(
            f"SELECT set_id, rows FROM {table('access_sets', kind)} "
            "WHERE hasAny(keys, {keys:Array(String)})",
            parameters={"keys": list(r.keys)},
        ).result_rows
        out[r.name] = [(int(s), int(n)) for s, n in rows]
    return out


# --- measuring a cell ---------------------------------------------------------------------


Found = dict[int, float]  # doc_id -> distance


@dataclass
class Bench:
    """What the cells of one access model share."""

    run: ds.Run
    kind: cf.AccessKind
    rows: int
    queries: list[cf.Query]
    readers: list[cf.Reader]
    shares: dict[str, float]
    sets: dict[str, list[tuple[int, int]]]
    evidence: str
    truth: dict[tuple[str, str], list[Found]] = field(default_factory=dict)
    leaks: list[str] = field(default_factory=list)

    def planted(self, i: int) -> int:
        return self.rows + 1 + i


@dataclass
class Sent:
    """What one rate's statements gave back."""

    latencies: list[float] = field(default_factory=list)
    failed: Counter[str] = field(default_factory=Counter)
    results: dict[int, Found] = field(default_factory=dict)
    leaked: set[int] = field(default_factory=set)


def _code(e: BaseException) -> str:
    found = re.search(r"Code: (\d+)", str(e))
    return f"code {found.group(1)}" if found else type(e).__name__


def send_statements(
    env: dict[str, str],
    sql: str,
    params: Callable[[int], dict[str, Any]],
    settings: dict[str, Any],
    nq: int,
    total: int,
    rate: float,
    planted: Callable[[int], bool],
) -> Sent:
    """`total` statements at `rate` a second, open loop, statement `i` for query `i % nq`,
    through a client of their own with no session; the first answer of each query is
    kept, and every answer is searched for a planted row."""
    import clickhouse_connect

    out = Sent()

    async def drive() -> None:
        client = await clickhouse_connect.get_async_client(
            **ch_kwargs(env), connector_limit=ds.MAX_IN_FLIGHT + 8
        )

        async def one(i: int) -> None:
            q = i % nq
            t = time.perf_counter()
            try:
                r = await client.query(sql, parameters=params(q), settings=settings)
            except Exception as e:  # noqa: BLE001 — a refused statement is counted, not fatal
                out.failed[_code(e)] += 1
                return
            out.latencies.append((time.perf_counter() - t) * 1000)
            found = {int(doc): float(d) for doc, d in r.result_rows}
            out.results.setdefault(q, found)
            if any(planted(doc) for doc in found):
                out.leaked.add(q)

        try:
            skipped, _took = await open_loop(total, rate, ds.MAX_IN_FLIGHT, one)
        finally:
            await client.close()
        if skipped:
            out.failed["not sent at the in-flight cap"] += skipped

    asyncio.run(drive())
    return out


def logged(ch: Any, comment: str, since: float) -> dict[str, float]:
    """What the statements tagged `comment`, sent from `since` on, read and took, from
    `system.query_log`."""
    r = ch.query(
        "SELECT count(), quantile(0.5)(query_duration_ms), quantile(0.95)(query_duration_ms), "
        "avg(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']), "
        "avg(read_bytes), avg(read_rows), avg(ProfileEvents['SelectedMarks']), "
        "sum(ProfileEvents['USearchSearchCount']), "
        "sum(ProfileEvents['VectorSimilarityIndexCacheMisses']), "
        "countIf(ProfileEvents['USearchSearchCount'] = 0) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment = {c:String} "
        "AND event_time >= toDateTime({s:UInt32})",
        parameters={"c": comment, "s": int(since) - 1},
    ).result_rows[0]
    keys = (
        "statements",
        "p50_ms",
        "p95_ms",
        "cpu_us",
        "bytes",
        "rows",
        "marks",
        "graph",
        "misses",
        "no_graph",
    )
    return {k: _number(v) for k, v in zip(keys, r, strict=True)}


def recall(found: dict[int, Found], truth: list[Found]) -> tuple[float, float]:
    """recall@10 against the truth, mean and worst over the queries, with ties
    (`neighbours_found`); a query with no answer found none."""
    from server.core.vectors.index.domain import neighbours_found

    per = []
    for q, exact in enumerate(truth):
        hits, wanted = neighbours_found(found.get(q, {}), exact)
        per.append(hits / wanted if wanted else 1.0)
    return (sum(per) / len(per), min(per)) if per else (0.0, 0.0)


def measure_cell(b: Bench, v: Variant, reader: cf.Reader, cache: int) -> tuple[Cell, Sent]:
    """One cell: a warm-up pass of every query, then each rate for `--seconds`."""
    run = b.run
    cell_id = f"{b.kind}.{reader.name}.{v.remedy}.{v.name}.cache{cache}".replace(" ", "_")
    sql = statement(v, b.kind)
    sets = [s for s, _n in b.sets.get(reader.name, [])]
    base = {
        **dict(v.settings),
        "use_query_condition_cache": cache,
        "max_execution_time": STATEMENT_TIMEOUT_S,
        "log_queries_cut_to_length": LOGGED_CHARS,
    }

    def params(q: int) -> dict[str, Any]:
        return bound(sql, b.queries[q].vector, reader.keys, sets)

    def planted(doc: int) -> bool:
        return doc > b.rows

    nq = len(b.queries)
    warm = send_statements(
        run.env,
        sql,
        params,
        {**base, "log_comment": f"{COMMENT}{cell_id}@warm"},
        nq,
        nq,
        max(ds.RATES),
        planted,
    )
    cell = Cell(
        v.remedy, v.name, b.kind, reader.name, b.shares[reader.name], cache, sweep=reader.sweep
    )
    kept = Sent(leaked=set(warm.leaked))
    for rate in ds.RATES:
        comment = f"{COMMENT}{cell_id}@{rate:g}"
        since = time.time()
        sent = send_statements(
            run.env,
            sql,
            params,
            {**base, "log_comment": comment},
            nq,
            max(1, int(rate * run.seconds)),
            rate,
            planted,
        )
        flush_logs(run.ch, log="query_log")
        log = logged(run.ch, comment, since)
        cell.rates.append(
            RateRow(
                rate,
                len(sent.latencies) + sum(sent.failed.values()),
                dict(sent.failed),
                round(_pct(sent.latencies, 0.50), 1),
                round(_pct(sent.latencies, 0.95), 1),
                round(log["p95_ms"], 1),
            )
        )
        kept.leaked |= sent.leaked
        for q, found in sent.results.items():
            kept.results.setdefault(q, found)
        if v.name == "x1000" and log["no_graph"] and not cell.evidence:
            cell.evidence = (
                f"not measured: {int(log['no_graph'])} of {int(log['statements'])} statements "
                f"at {rate:g}/s searched no graph (the engine scanned past its candidate cap)"
            )
        if rate == ds.RATES[0]:
            cell.cpu_ms = round(log["cpu_us"] / 1000, 1)
            cell.read_bytes, cell.read_rows = round(log["bytes"]), round(log["rows"])
            # The share of the remedy table's granules: A′ also reads its access-set
            # table whole, to resolve the reader's sets, and those marks are left out.
            marks = table_marks(run.ch, table(v.table, b.kind))
            resolved = table_marks(run.ch, table("access_sets", b.kind)) if v.remedy == "A'" else 0
            selected = max(0.0, log["marks"] - resolved)
            cell.granule_share = round(selected / marks, 4) if marks else None
            cell.graph_searches, cell.cache_misses = int(log["graph"]), int(log["misses"])
    for q in sorted(kept.leaked):
        line = f"LEAK {v.remedy} {v.name} {b.kind} {reader.name} {b.queries[q].id}"
        print(line, flush=True)
        b.leaks.append(line)
    cell.leaked = bool(kept.leaked)
    return cell, kept


# --- the served mirror (remedy A as served) -------------------------------------------------


@dataclass
class Mirror:
    """A mirror the harness installed: the namespace its readers name, the `acl-` name
    its rows live in, the source, and each reader's bearer header."""

    kind: cf.AccessKind
    namespace: str
    mirror: str
    source: str
    headers: dict[str, dict[str, str]] = field(default_factory=dict)


def with_server_client(write: Callable[[Any], Awaitable[None]]) -> None:
    """`write(ch)` with the server's own ClickHouse client, for the server store functions:
    it writes a naive datetime as UTC, as the server does, where the harness's driver
    would write it in the host's zone. It is the process's client, which the write path's
    own checks read through, so one caller at a time: the mirror's registration, then
    `Listing`. `served_store` holds it to the run's ClickHouse."""
    from server.core.ch import get_client

    async def go() -> None:
        ch = get_client()
        await ch.connect()
        try:
            await write(ch)
        finally:
            await ch.disconnect()

    asyncio.run(go())


def _mirror_rows(mirror: Mirror, prefix: str) -> str:
    """The mirror's rows whose source uri starts with `prefix`."""
    return (
        f"org = '{ds.ORG}' AND namespace = '{mirror.mirror}' AND startsWith(source_uri, '{prefix}')"
    )


def _installed(ch: Any, namespace: str) -> tuple[str, str] | None:
    """The mirror and source an earlier run installed for `namespace`, or None."""
    rows = ch.query(
        "SELECT m.mirror, s.source_id FROM (SELECT mirror, namespace FROM "
        "loom.knowledge_mirrors FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND NOT deleted) AS m INNER JOIN (SELECT namespace, source_id FROM "
        "loom.knowledge_sources FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND active AND access = 'mirrored') AS s ON s.namespace = m.namespace LIMIT 1",
        parameters={"org": ds.ORG, "ns": namespace},
    ).result_rows
    return (str(rows[0][0]), str(rows[0][1])) if rows else None


def install_mirror(ch: Any, kind: cf.AccessKind, rows: int, spec: cf.CorpusSpec) -> Mirror:
    """An active mirrored source of `m-<kind>`, its mirror, and the mirror's documents and
    chunks of corpus rows 0 to `rows - 1` under the model's lists, each loaded unless an
    earlier run left it; a mirror of another size stops the run. Its listing is
    `Listing`'s."""
    from uuid import uuid4

    from server.core.naming import new_mirror_name
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirrors, sources

    namespace = cf.mirror_namespace(kind)
    held = _installed(ch, namespace)
    if held is None:
        held = new_mirror_name(), str(uuid4())
        source = KnowledgeSource(
            org=ds.ORG,
            namespace=namespace,
            name="bench-mirror",
            kind="gdrive",
            source_id=held[1],
            items=[{"type": "file", "id": "bench-file"}],
            access="mirrored",
            active=True,
        )

        async def register(server: Any) -> None:
            await sources.insert_source(source, ch=server)
            await mirrors.add_mirror(ds.ORG, namespace, held[0], ch=server)

        with_server_client(register)
    mirror = Mirror(kind, namespace, *held)
    where = _mirror_rows(mirror, DOC_URI)
    loaded = int(ch.query(f"SELECT count() FROM loom.chunks WHERE {where}").result_rows[0][0])
    if loaded not in (0, rows):
        raise SystemExit(
            f"mirror {namespace} holds {loaded:,} chunks, not the {rows:,} of --mirror-rows: "
            "start from an empty store"
        )
    if not loaded:
        lay, _ = cf.layout(kind)
        batch = 100_000
        for first in range(0, rows, batch):
            selected = (
                f"SELECT r AS d, 0 AS c, {ds.LIVE_VERSION} AS v, r AS n, r, text, "
                "embedding AS vec, "
                f"concat('{DOC_URI}', toString(r), '#{mirror.source}') AS uri FROM {spec.numbered} "
                f"WHERE r >= {first} AND r < {min(rows, first + batch)}"
            )
            write_documents(ch, mirror, selected, spec, cf.access_json_sql(lay.emails, lay.groups))
            print(f"  mirror {namespace}: {min(rows, first + batch):,}/{rows:,} rows", flush=True)
    return mirror


def write_documents(
    ch: Any, mirror: Mirror, selected: str, spec: cf.CorpusSpec, access_json: str
) -> None:
    """The documents and chunks of the rows `selected` names in the mirror, through the
    loader's own columns, each document under the stored list `access_json`."""
    tags = f"['source-id:{mirror.source}']"
    ds.insert_rows(
        ch,
        mirror.mirror,
        selected,
        chunk_columns={"tags": tags, **ds.corpus_chunk_columns(spec)},
        document_columns={"tags": tags, "access_json": access_json},
    )


def plant_served(ch: Any, mirror: Mirror, spec: cf.CorpusSpec, nq: int, rows: int) -> None:
    """The planted row of each query as a document of the mirror only the leak principal
    may read, unless an earlier run planted it."""
    where = _mirror_rows(mirror, LEAK_URI)
    held = int(ch.query(f"SELECT count() FROM loom.chunks WHERE {where}").result_rows[0][0])
    if held >= nq:
        return
    selected = (
        f"SELECT {rows} + i AS d, 0 AS c, {ds.LIVE_VERSION} AS v, d AS n, i, text, "
        f"embedding AS vec, concat('{LEAK_URI}', toString(i), '#{mirror.source}') AS uri FROM "
        "(SELECT row_number() OVER (ORDER BY n) - 1 AS i, text, embedding "
        f"FROM {spec.table} WHERE n % {cf.QUERY_EVERY} = 0 ORDER BY n LIMIT {nq}) "
        f"WHERE i >= {held}"
    )
    write_documents(ch, mirror, selected, spec, cf.access_json_sql(f"['{LEAK_PRINCIPAL}']", "[]"))


async def refresh_listing(server: Any, mirror: Mirror, readers: Sequence[cf.Reader]) -> None:
    """A listing of the mirror's source that starts now, and each group's members as read
    now: one row per group a reader is in, naming the readers in it. `server` is the
    server's own client (`with_server_client`)."""
    from datetime import UTC, datetime

    from server.knowledge.store import mirrors

    now = datetime.now(UTC).replace(microsecond=0)
    members: dict[str, list[str]] = defaultdict(list)
    for r in readers:
        for group in r.groups:
            members[group].append(r.email)
    if members:
        version = time.time_ns()
        await server.insert(
            "loom.knowledge_group_members",
            [
                {
                    "org": ds.ORG,
                    "namespace": mirror.mirror,
                    "source_id": mirror.source,
                    "group": g,
                    "name": "bench-mirror",
                    "members": sorted(e),
                    "read_at": now,
                    "deleted": False,
                    "version": version,
                }
                for g, e in sorted(members.items())
            ],
        )
    await mirrors.record_listing(
        ds.ORG, mirror.mirror, mirror.source, "bench-mirror", now, ch=server
    )


def write_principals(ch: Any, mirror: Mirror, readers: Sequence[cf.Reader]) -> None:
    """Each reader's directory row (its own address as a verified contact email: no
    password) and a viewer token of the mirror's namespace that reads as it."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from server.auth import keyring
    from server.auth.jwt import mint_token

    keyring.load_for_offline_mint()
    now = datetime.now(UTC).replace(microsecond=0)
    ch.insert(
        "loom.namespaces",
        [
            [ds.ORG, "reader-" + r.email.split("@")[0], r.email, r.email, "", True, now, now]
            for r in readers
        ],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "contact_email",
            "password_hash",
            "active",
            "created_at",
            "updated_at",
        ],
    )
    for r in readers:
        token = mint_token(
            r.email,
            ds.ORG,
            [mirror.namespace],
            ["viewer"],
            ttl_seconds=ds.TOKEN_TTL_S,
            is_service_account=False,
            session_id=str(uuid4()),
        )
        mirror.headers[r.name] = {"Authorization": f"Bearer {token}"}


class Listing:
    """Rewrites the mirror's listing and group members now and every `EVERY_S` after,
    while the leg runs: a listing past the server's stale bound (an hour by default)
    admits nobody."""

    EVERY_S: Final = 1200

    def __init__(self, mirror: Mirror, readers: Sequence[cf.Reader]) -> None:
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, args=(mirror, list(readers)), daemon=True)

    def _loop(self, mirror: Mirror, readers: list[cf.Reader]) -> None:
        while True:
            try:
                with_server_client(lambda server: refresh_listing(server, mirror, readers))
            except Exception as e:  # noqa: BLE001 — a failed refresh must not end the refresher
                print(f"  the listing of {mirror.namespace} was not refreshed: {e}", flush=True)
            if self.stop.wait(self.EVERY_S):
                return

    def __enter__(self) -> Listing:
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop.set()
        self.thread.join()


def _session_protection(r: httpx.Response) -> bool:
    """A refusal by the session-protection check, which is not the remedy's failure."""
    return r.status_code in (409, 503) and "session_protection" in r.text.lower().replace(" ", "_")


@dataclass
class _Served:
    """What one rate of served searches answered."""

    lat: list[float] = field(default_factory=list)
    failed: Counter[str] = field(default_factory=Counter)
    refused: int = 0
    empty: int = 0  # answers that held no hit: every probe reader reads ten rows or more
    leaked: set[int] = field(default_factory=set)


async def _drive_served(
    b: Bench, mirror: Mirror, reader: cf.Reader, total: int, rate: float
) -> _Served:
    out = _Served()
    nq = len(b.queries)
    headers = mirror.headers[reader.name]
    async with httpx.AsyncClient(base_url=b.run.base_url, timeout=120, headers=headers) as http:

        async def one(i: int) -> None:
            t = time.perf_counter()
            try:
                r = await http.post(f"/v1/{ds.SEARCH}", json=_served_body(b, mirror, i % nq))
            except httpx.HTTPError as e:
                out.failed[type(e).__name__] += 1
                return
            if r.status_code != 200:
                if _session_protection(r):
                    out.refused += 1
                else:
                    out.failed[f"{r.status_code}:{_error_code(r)}"] += 1
                return
            out.lat.append((time.perf_counter() - t) * 1000)
            uris = [h.get("source_uri", "") for h in r.json().get("results") or []]
            out.empty += not uris
            if any(u.startswith(LEAK_URI) for u in uris):
                out.leaked.add(i % nq)

        skipped, _took = await open_loop(total, rate, ds.MAX_IN_FLIGHT, one)
    if skipped:
        out.failed["not sent at the in-flight cap"] = skipped
    return out


def served_cell(b: Bench, mirror: Mirror, reader: cf.Reader) -> Cell:
    """`knowledge.search` of the mirror's namespace under the reader's token, each rate
    for `--seconds`, with the server's mirror candidate statements read from
    `system.query_log` by their text: they carry no `log_comment`."""
    run = b.run
    cell = Cell("A_served", "served", b.kind, reader.name, b.shares[reader.name], -1)
    leaked: set[int] = set()
    for rate in ds.RATES:
        total = max(1, int(rate * run.seconds))
        t0 = time.time()
        got = asyncio.run(_drive_served(b, mirror, reader, total, rate))
        t1 = time.time()
        leaked |= got.leaked
        flush_logs(run.ch, log="query_log")
        log = served_statements(run.ch, mirror.mirror, t0, t1)
        row = RateRow(
            rate,
            total,
            dict(got.failed),
            round(_pct(got.lat, 0.50), 1),
            round(_pct(got.lat, 0.95), 1),
            round(log["p95_ms"], 1),
            session_protection=got.refused,
        )
        row.judged_p95_ms = row.p95_ms
        cell.rates.append(row)
        if (why := served_gap(got, int(log["statements"]), rate)) and not cell.evidence:
            print(f"A_served {b.kind} {reader.name}: {why}", flush=True)
            cell.evidence = why
        if rate == ds.RATES[0]:
            searches = max(1, len(got.lat))  # a search's statements, summed
            cell.cpu_ms = round(log["cpu_us"] / 1000 / searches, 1)
            cell.read_bytes = round(log["bytes"] / searches)
            cell.read_rows = round(log["rows"] / searches)
            cell.graph_searches, cell.cache_misses = int(log["graph"]), int(log["misses"])
            cell.condition_cache = int(log["cache"])
    for q in sorted(leaked):
        line = f"LEAK A_served served {b.kind} {reader.name} {b.queries[q].id}"
        print(line, flush=True)
        b.leaks.append(line)
    cell.leaked = bool(leaked)
    return cell


def served_gap(got: _Served, statements: int, rate: float) -> str:
    """Why a served rate row cannot stand for the server's time over its statement, or
    '': every statement cell's judged p95 adds that time."""
    at = f"at {rate:g}/s"
    if not got.lat:
        return f"not evidence: no served search answered {at}"
    if got.empty:
        return (
            f"not evidence: {got.empty} of {len(got.lat)} served searches {at} found no hit, "
            "so the mirror admitted nobody"
        )
    if not statements:
        return f"not evidence: no mirror candidate statement {at} is in the query log"
    return ""


def _served_body(b: Bench, mirror: Mirror, q: int) -> dict[str, Any]:
    return {
        "org": ds.ORG,
        "namespace": mirror.namespace,
        "query": b.queries[q].text,
        "top_k": TOP,
        "search_mode": "semantic",
        "namespace_scope": "this",
        "rerank": "none",
    }


def served_statements(ch: Any, mirror: str, since: float, until: float) -> dict[str, float]:
    """The server's vector candidate statements of `mirror` in the window, from
    `system.query_log`: their CPU, bytes and rows summed, since a search may send several;
    `cache` is the condition cache setting they ran with (the lowest, when they differ;
    the ClickHouse default where a statement did not set it)."""
    r = ch.query(
        "SELECT count(), quantile(0.95)(query_duration_ms), "
        "sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']), "
        "sum(read_bytes), sum(read_rows), sum(ProfileEvents['USearchSearchCount']), "
        "sum(ProfileEvents['VectorSimilarityIndexCacheMisses']), "
        "min(if(mapContains(Settings, 'use_query_condition_cache'), "
        "toUInt8OrZero(Settings['use_query_condition_cache']), (SELECT toUInt8OrZero(default) "
        "FROM system.settings WHERE name = 'use_query_condition_cache'))) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND position(query, {m:String}) > 0 "
        "AND position(query, {o:String}) > 0 AND position(query, {ns:String}) > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={
            "m": SERVED_MARKER,
            "o": ds.VECTOR,
            "ns": f"'{mirror}'",
            "a": int(since * 1e6),
            "b": int(until * 1e6),
        },
    ).result_rows[0]
    keys = ("statements", "p95_ms", "cpu_us", "bytes", "rows", "graph", "misses", "cache")
    return {k: _number(v) for k, v in zip(keys, r, strict=True)}


def _number(v: Any) -> float:
    """A query log aggregate as a number: 0 for an aggregate over no statement."""
    n = float(v or 0)
    return 0.0 if math.isnan(n) else n


def warm_served(b: Bench, mirror: Mirror, reader: cf.Reader) -> None:
    """Send every query once under the reader's token: the measured searches then read
    their query vectors from the server's embedding cache, not the provider, and find
    the reader's session and directory row made."""
    with httpx.Client(
        base_url=b.run.base_url, timeout=300, headers=mirror.headers[reader.name]
    ) as http:
        for q in range(len(b.queries)):
            http.post(f"/v1/{ds.SEARCH}", json=_served_body(b, mirror, q))


def served_control(b: Bench, mirror: Mirror) -> str:
    """The served positive control: the leak principal's search finds its planted
    document first for every query; '' or why not."""
    with httpx.Client(base_url=b.run.base_url, timeout=300, headers=mirror.headers["leak"]) as http:
        for q in range(len(b.queries)):
            r = http.post(f"/v1/{ds.SEARCH}", json=_served_body(b, mirror, q))
            hits = r.json().get("results") or [] if r.status_code == 200 else []
            first = (hits[0].get("source_uri") or "").split("#")[0] if hits else ""
            if first != f"{LEAK_URI}{q}":
                got = first or "no hit"
                return f"query {b.queries[q].id} answered {r.status_code} with {got} first"
    return ""


# --- the leak probe's positive control and the truth ----------------------------------------


def exact_pass(b: Bench, keys: Sequence[str], scope: str = "") -> list[Found]:
    """The exact top ten of every query under `keys`, one statement at a time."""
    sql = statement(Variant("A", "exact", "mirror_plain", scope=scope), b.kind)
    out = []
    for q in b.queries:
        rows = b.run.ch.query(
            sql,
            parameters={"q": q.vector, "keys": list(keys)},
            settings={
                "use_query_condition_cache": 0,
                "log_comment": f"{COMMENT}{b.kind}.truth",
                "log_queries_cut_to_length": LOGGED_CHARS,
            },
        ).result_rows
        out.append({int(doc): float(d) for doc, d in rows})
    return out


def control(b: Bench, v: Variant, leak_set: int) -> str:
    """The positive control of a remedy: the leak principal's statement returns its
    planted row first for every query; '' or why not."""
    sql = statement(v, b.kind)
    settings = {
        **dict(v.settings),
        "use_query_condition_cache": 0,
        "log_comment": f"{COMMENT}{b.kind}.control",
        "log_queries_cut_to_length": LOGGED_CHARS,
    }
    for i, q in enumerate(b.queries):
        rows = b.run.ch.query(
            sql, parameters=bound(sql, q.vector, [LEAK_PRINCIPAL], [leak_set]), settings=settings
        ).result_rows
        if not rows or int(rows[0][0]) != b.planted(i):
            return f"query {q.id} returned {rows[0][0] if rows else 'nothing'} first"
    return ""


# --- judging ------------------------------------------------------------------------------


def overheads(cells: Sequence[Cell]) -> dict[tuple[str, str, float], float]:
    """The server's time over its mirror statement, per access model, reader and rate:
    the served row's request p95 less its statement p95, at least zero. A rate with no
    answered search or no statement found gives none."""
    return {
        (c.corpus, c.reader, row.rate): max(0.0, row.p95_ms - row.statement_p95_ms)
        for c in cells
        if c.remedy == "A_served"
        for row in c.rates
        if row.p95_ms and row.statement_p95_ms
    }


def judge(cells: Sequence[Cell]) -> None:
    """Each statement cell's judged p95: its statement p95 plus the served overhead at
    the same access model, reader and rate, or, for a reader with no served row, the
    largest overhead of its share. A probe cell with neither is judged on its statement
    alone, which leaves the server out, so it is not evidence."""
    over = overheads(cells)
    by_share: dict[tuple[str, float, float], float] = {}
    for c in cells:
        if c.remedy != "A_served":
            continue
        for row in c.rates:
            if (extra := over.get((c.corpus, c.reader, row.rate))) is not None:
                key = (c.corpus, bucket(c.share), row.rate)
                by_share[key] = max(by_share.get(key, 0.0), extra)
    for c in cells:
        if c.remedy == "A_served":
            continue
        for row in c.rates:
            extra = over.get((c.corpus, c.reader, row.rate))
            if extra is None:
                extra = by_share.get((c.corpus, bucket(c.share), row.rate))
            if extra is None and not c.sweep:
                c.evidence = c.evidence or NO_OVERHEAD
            row.judged_p95_ms = round(row.statement_p95_ms + (extra or 0.0), 1)


def granule_cut(points: Sequence[tuple[float, float, float]]) -> float:
    """The smallest granule share at which A′'s CPU a search reaches A's, from the sweep
    readers' (granule share, A′ CPU, A CPU), interpolated linearly between the two points
    that bracket it; 1.0 when A′ stays cheaper."""
    pts = sorted(points)
    for (g0, p0, a0), (g1, p1, a1) in zip(pts, pts[1:], strict=False):
        if p0 - a0 < 0 <= p1 - a1:
            return round(g0 + (g1 - g0) * (a0 - p0) / ((p1 - a1) - (p0 - a0)), 4)
    if pts and pts[0][1] >= pts[0][2]:
        return pts[0][0]
    return 1.0


def bucket(share: float) -> float:
    """The nearest of the four shares on a log scale."""
    if share <= 0:
        return SHARES[-1]
    return min(SHARES, key=lambda s: abs(math.log10(share) - math.log10(s)))


def pct(share: float) -> str:
    return f"{share * 100:g}%"


# --- the rule -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ReaderSets:
    """Readers of a deployment with one shape: the rows of each set they are in."""

    set_rows: tuple[int, ...]
    count: int = 1
    random_list: bool = False


@dataclass(frozen=True)
class Distribution:
    mirror_rows: int
    readers: tuple[ReaderSets, ...]
    source: Literal["deployment", "corpus"] = "deployment"


def read_distribution(path: Path) -> Distribution:
    """`{"mirror_rows": N, "readers": [{"set_rows": [...], "count": c, "random_list": b}]}`:
    counts only, no name or address."""
    try:
        data = json.loads(path.read_text())
        return Distribution(
            int(data["mirror_rows"]),
            tuple(
                ReaderSets(
                    tuple(int(n) for n in r["set_rows"]),
                    int(r.get("count", 1)),
                    bool(r.get("random_list", False)),
                )
                for r in data["readers"]
            ),
        )
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"{path} is not a reader distribution: {e}") from e


Structure = Literal["ranges", "fallback"]


@dataclass(frozen=True)
class ReaderClass:
    structure: Structure  # "ranges": the predicted granule share is at most the cut
    share: float  # bucket: 1.0, 0.1, 0.01 or 0.001
    readers: int
    random_list: bool
    large: bool  # every set holds at least the C bound's rows

    @property
    def key(self) -> tuple[str, float, bool, bool]:
        return (self.structure, -self.share, self.random_list, self.large)

    @property
    def label(self) -> str:
        extra = (" random lists" if self.random_list else "") + (
            " large sets" if self.large else ""
        )
        return f"{self.structure} {pct(self.share)}{extra}"


@dataclass(frozen=True)
class Choice:
    remedy: dict[str, str]  # reader class label -> "A'", "A", "C" or "B"
    blocked: list[str]  # reader classes no passing remedy serves: cutover blocked
    granule_cut: float
    why_not: dict[str, str]  # option -> sentence
    distribution: Literal["deployment", "corpus"]
    final: bool  # False when the distribution is the corpora's own
    evidence: str  # '' or why nothing may be chosen


def reader_classes(distribution: Distribution, cut: float, *, c_min_rows: int) -> list[ReaderClass]:
    """The distribution's readers by class. A reader's predicted granule share on the A′
    layout is the granules of its sets over the mirror's; at or below `cut` its sets are
    `ranges`, above it A′ falls back to A."""
    granules = max(1, math.ceil(distribution.mirror_rows / GRANULE))
    counts: Counter[ReaderClass] = Counter()
    for r in distribution.readers:
        share = sum(r.set_rows) / max(1, distribution.mirror_rows)
        predicted = sum(math.ceil(n / GRANULE) for n in r.set_rows) / granules
        large = bool(r.set_rows) and all(n >= c_min_rows for n in r.set_rows)
        structure: Structure = "ranges" if predicted <= cut else "fallback"
        counts[ReaderClass(structure, bucket(share), 0, r.random_list, large)] += r.count
    return [replace(k, readers=n) for k, n in sorted(counts.items(), key=lambda kn: kn[0].key)]


def miss(cell: Cell) -> str:
    """The first bar the cell misses, as a sentence fragment, or ''."""
    if cell.leaked:
        return f"a planted row reached {cell.reader} on {cell.corpus} {pct(bucket(cell.share))}"
    for row in cell.rates:
        bar = P95_BAR_MS * (TIMES_AT_TEN if row.rate > ds.RATES[0] else 1)
        where = f"at {row.rate:g}/s on {cell.corpus} {pct(bucket(cell.share))}"
        if row.failed:
            return f"{sum(row.failed.values())} statements failed {where}"
        if row.judged_p95_ms > bar:
            return f"p95 {where} was {row.judged_p95_ms:,.0f} ms, above {bar:,.0f} ms"
    floor = 1.0 if cell.variant == "exact" else RECALL_BAR
    if cell.recall_mean is not None and cell.recall_mean < floor - 1e-9:
        return (
            f"recall@10 on {cell.corpus} {pct(bucket(cell.share))} was {cell.recall_mean:.3f}, "
            f"below {floor:g}"
        )
    return ""


class _Rows:
    """The cells `choose` reads, by remedy, access model and share: the measured probe
    rows. A row the condition cache changed is never chosen."""

    def __init__(self, cells: Sequence[Cell]) -> None:
        self.cells = [
            c
            for c in cells
            if not c.sweep and c.remedy != "A_served" and not c.evidence.startswith("not measured")
        ]
        self.leaked = {c.remedy for c in self.cells if c.leaked}

    def pool(self, remedy: str, corpus: str, share: float) -> list[Cell]:
        # A at 100% reads every row whatever the lists: its grouped row stands for both.
        def of(c: Cell) -> bool:
            return c.corpus == corpus or (remedy == "A" and share == 1.0 and c.corpus == "grouped")

        return [c for c in self.cells if c.remedy == remedy and bucket(c.share) == share and of(c)]

    def passes(self, remedy: str, corpus: str, share: float) -> tuple[Cell | None, str]:
        """The cell that serves every reader of the share (each reader's cheapest passing
        variant by CPU; of those, the costliest), or None and why not."""
        if remedy in self.leaked:
            return None, f"{remedy}: a planted row reached a reader its filter must refuse"
        pool = [c for c in self.pool(remedy, corpus, share) if not c.cache_changed_results]
        if not pool:
            return None, f"{remedy}: not measured on {corpus} {pct(share)}"
        best: list[Cell] = []
        for reader in sorted({c.reader for c in pool}):
            mine = [c for c in pool if c.reader == reader]
            passing = [c for c in mine if not miss(c)]
            if not passing:
                return None, f"{remedy}: {miss(min(mine, key=lambda c: c.cpu_ms))}"
            best.append(min(passing, key=lambda c: c.cpu_ms))
        return max(best, key=lambda c: c.cpu_ms), ""

    def first_failure(self, remedy: str, corpus: str, shares: Iterable[float]) -> str:
        """Why `remedy` fails on `corpus` at the first of `shares` it fails at, or ''."""
        for share in shares:
            cell, why = self.passes(remedy, corpus, share)
            if cell is None:
                return why
        return ""

    def cpu(self, remedy: str, corpus: str, share: float) -> float:
        cell, _why = self.passes(remedy, corpus, share)
        if cell is not None:
            return cell.cpu_ms
        return min((c.cpu_ms for c in self.pool(remedy, corpus, share)), default=0.0)


def x1000_missing(cells: Sequence[Cell]) -> str:
    """Why B was not measured at x1000, or '' when a probe reader's x1000 row was."""
    x = [c for c in cells if c.remedy == "B" and c.variant == "x1000" and not c.sweep]
    if any(c.rates and not c.evidence for c in x):
        return ""
    return next((c.evidence for c in x if c.evidence), "no x1000 row")


def choose(
    cells: Sequence[Cell],
    distribution: Distribution,
    *,
    cut: float,
    c_min_rows: int = ds.Permissioned.c_min_set_rows,
) -> Choice:
    """The fixed rule. A′ with its fallback A serves every class when A′ passes on the
    grouped model at every `ranges` share and A on the random model at every `fallback`
    share and at 10%, 1% and 0.1%. Where A′ costs more than a CPU-second a search, a
    class whose every set is large takes C when C passes. A random-list `fallback` class
    at 10% or more that A fails takes B when B passes, and only once the x1000 cell was
    measured. A class nothing serves is blocked. A pass holds both rates' bars, recall
    (exact: all of it), no leak and no result the condition cache changed. A row that is
    not evidence chooses nothing. Pure: no clock, no store."""
    final = distribution.source == "deployment"
    empty = Choice({}, [], cut, {}, distribution.source, final, "")
    # random vectors, below the target size, or a remedy the leak probe cannot see
    evidence = next((c.evidence for c in cells if c.evidence.startswith("not evidence")), "")
    if evidence:
        return replace(empty, evidence=evidence)
    rows = _Rows(cells)
    classes = reader_classes(distribution, cut, c_min_rows=c_min_rows)
    why: dict[str, str] = {}
    chosen: dict[str, str] = {}

    # 1. A′ with its fallback
    ranges = sorted({k.share for k in classes if k.structure == "ranges"})
    falls = sorted({k.share for k in classes if k.structure == "fallback"} | {0.1, 0.01, 0.001})
    bad_ranges = rows.first_failure("A'", "grouped", ranges)
    bad_falls = rows.first_failure("A", "random", falls)
    if not bad_ranges and not bad_falls:
        for k in classes:
            chosen[k.label] = "A'" if k.structure == "ranges" else "A"
    else:
        why["A'"] = bad_ranges or "A': its fallback A fails on the random model"
        if bad_falls:
            why["A"] = bad_falls

    # 2. C, only where CPU binds
    top = max((rows.cpu("A'", "grouped", s) for s in ranges), default=0.0)
    if top <= CPU_BOUND_MS:
        why["C"] = (
            f"C: CPU does not bind (A' at most {top:,.0f} ms a search; the bound is "
            f"{CPU_BOUND_MS:,.0f} ms)"
        )
    else:
        large = [k for k in classes if k.large]
        for k in large:
            cell, w = rows.passes("C", "grouped", k.share)
            if cell is not None:
                chosen[k.label] = "C"
            else:
                why.setdefault("C", w)
        if not large:
            why["C"] = f"C: no reader class's sets each hold {c_min_rows:,} rows or more"

    # 3. B, only for random-list fallback classes at 10% or more that A fails
    wide = [
        k
        for k in classes
        if k.structure == "fallback"
        and k.random_list
        and k.share >= 0.1
        and rows.passes("A", "random", k.share)[0] is None
    ]
    if x1000 := x1000_missing(cells):
        why["B"] = f"B: not measured at x1000 ({x1000.removeprefix('not measured: ')})"
    elif not wide:
        why["B"] = "B: no random-list reader class at 10% or more fails A"
    else:
        for k in wide:
            cell, w = rows.passes("B", "random", k.share)
            if cell is not None:
                chosen[k.label] = "B"
            else:
                why.setdefault("B", w)

    # 4. a class with no passing remedy
    blocked = [k.label for k in classes if k.label not in chosen]
    used = set(chosen.values())
    return replace(
        empty,
        remedy=chosen,
        blocked=blocked,
        why_not={k: v for k, v in why.items() if k not in used},
    )


# --- the index row ------------------------------------------------------------------------

INDEX_WORKER: Final = "knowledge_vector_index"
POLL_S: Final = 30


def index_row(run: ds.Run, workers: set[str]) -> dict[str, Any]:
    """Whether an unfiltered search of `a` reads `a`'s graph: `a`'s method set to `hnsw`,
    its status polled until it serves, then the `semantic` case at one a second for
    `--seconds`, where no answer may name `vector_index_skipped` and every vector
    statement must search a graph. `--keep-index` leaves the method set."""
    if INDEX_WORKER not in workers:
        return {"not_built": f"the worker {INDEX_WORKER} is not registered"}
    scope = {"org": ds.ORG, "namespace": ds.NS_A}
    with httpx.Client(base_url=run.base_url, timeout=120, headers=run.tokens.ops) as http:
        status = http.post("/v1/knowledge.vector_search_status", json=scope)
        if status.status_code != 200:
            return {"not_built": f"the status answered {status.status_code}: {status.text[:200]}"}
        if not status.json().get("eligible") and status.json().get("method") != "hnsw":
            return {"not_built": status.json().get("refusal") or "a is not eligible for a graph"}
        r = http.post("/v1/knowledge.vector_search_set", json={**scope, "method": "hnsw"})
        if r.status_code != 200:
            return {"not_built": f"the set answered {r.status_code}: {r.text[:200]}"}
        try:
            return _index_window(run, http, scope)
        finally:
            if not run.permissioned.keep_index:
                http.post(
                    "/v1/knowledge.vector_search_set", json={**scope, "method": "brute_force"}
                )


def _index_window(run: ds.Run, http: httpx.Client, scope: dict[str, str]) -> dict[str, Any]:
    waited = 0.0
    while True:
        status = http.post("/v1/knowledge.vector_search_status", json=scope).json()
        if status.get("serving"):
            break
        if waited >= run.permissioned.index_wait_s:
            return {
                "status": status,
                "misses": [
                    f"a's graph did not serve within {waited:,.0f} s "
                    f"(state {status.get('state')}, reason {status.get('reason') or '-'})"
                ],
            }
        time.sleep(POLL_S)
        waited += POLL_S
    skipped: list[int] = []
    lat: list[float] = []
    failed: Counter[str] = Counter()
    total = max(1, int(run.seconds))

    async def drive() -> None:
        async with httpx.AsyncClient(
            base_url=run.base_url, timeout=120, headers=run.tokens.ops
        ) as client:

            async def one(i: int) -> None:
                t = time.perf_counter()
                try:
                    r = await client.post(
                        f"/v1/{ds.SEARCH}", json=ds.CASES["semantic"][0].body(run)
                    )
                except httpx.HTTPError as e:
                    failed[type(e).__name__] += 1
                    return
                if r.status_code != 200:
                    failed[f"{r.status_code}:{_error_code(r)}"] += 1
                    return
                lat.append((time.perf_counter() - t) * 1000)
                if r.json().get("vector_index_skipped"):
                    skipped.append(i)

            unsent, _took = await open_loop(total, ds.RATES[0], ds.MAX_IN_FLIGHT, one)
            if unsent:
                failed["not sent at the in-flight cap"] += unsent

    t0 = time.time()
    asyncio.run(drive())
    t1 = time.time()
    flush_logs(run.ch, log="query_log")
    statements, no_graph = graph_use(run.ch, t0, t1)
    misses = []
    if failed:
        causes = ", ".join(f"{n} {cause}" for cause, n in sorted(failed.items()))
        misses.append(f"{sum(failed.values())} of {total} searches failed ({causes})")
    if skipped:
        misses.append(f"{len(skipped)} of {len(lat)} answers name vector_index_skipped")
    if no_graph or not statements:
        misses.append(f"index not used: {no_graph} of {statements} statements searched no graph")
    return {
        "status": status,
        "answered": len(lat),
        "failed": dict(failed),
        "p95_ms": round(_pct(lat, 0.95), 1),
        "statements": statements,
        "no_graph": no_graph,
        "misses": misses,
    }


def graph_use(ch: Any, since: float, until: float) -> tuple[int, int]:
    """The vector statements of `knowledge.search` in the window, and those that searched
    no graph."""
    n, none = ch.query(
        "SELECT count(), countIf(ProfileEvents['USearchSearchCount'] = 0) "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {op:String}) AND position(query, {m:String}) > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={"op": ds.SEARCH, "m": ds.VECTOR, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows[0]
    return int(n), int(none)


# --- the leg --------------------------------------------------------------------------------


def evidence_of(run: ds.Run) -> str:
    """Why no row of the run is evidence, or ''."""
    opts = run.permissioned
    if opts.corpus is None:
        return RANDOM_VECTORS
    if run.shape.name != "full" or opts.mirror_rows < opts.target_rows:
        return BELOW_TARGET
    return ""


def served_store(run: ds.Run) -> str:
    """Why the served cells cannot be measured on this server, or ''. They find the
    server's mirror candidate statements by their access key filter, which only the
    ClickHouse authority sends, and the mirror's source rows are written with the
    server's client, which must reach the run's own ClickHouse."""
    from server.core.ch_target import connection_kwargs

    authority = httpx.get(f"{run.base_url}/v1/health", timeout=30).json().get("storage_authority")
    if authority != "clickhouse":
        return (
            f"the server runs the {authority} storage authority, whose mirror candidate "
            "statement sends no access key filter to find it by"
        )
    theirs, ours = connection_kwargs(), ch_kwargs(run.env)
    if (str(theirs["host"]), int(theirs["port"])) != (ours["host"], ours["port"]):
        return (
            f"this checkout's settings name ClickHouse {theirs['host']}:{theirs['port']}, "
            f"the run's --env {ours['host']}:{ours['port']}"
        )
    return ""


def x1000_cap_taken(ch: Any) -> bool:
    """Whether the server takes the raised candidate cap: past its cap the engine scans
    the part without saying so."""
    got = ch.query(
        "SELECT getSetting('max_limit_for_vector_search_queries')",
        settings={"max_limit_for_vector_search_queries": X1000_CAP},
    ).result_rows[0][0]
    return int(got) == X1000_CAP


def corpus_distribution(benches: Sequence[Bench]) -> Distribution:
    """The probe readers of the access models run, as a distribution of one reader each."""
    readers = tuple(
        ReaderSets(tuple(n for _s, n in b.sets[r.name]), 1, b.kind == "random")
        for b in benches
        for r in b.readers
        if not r.sweep
    )
    rows = max((b.rows for b in benches), default=0)
    return Distribution(rows, readers, "corpus")


def measure_model(
    run: ds.Run,
    kind: cf.AccessKind,
    spec: cf.CorpusSpec,
    cells: list[Cell],
    save: Callable[[], None],
) -> Bench:
    """Every cell of one access model, appended to `cells` as it is measured."""
    opts, ch = run.permissioned, run.ch
    rows = opts.mirror_rows
    lay, readers = cf.layout(kind)
    principals = [*readers, cf.Reader("leak", (LEAK_PRINCIPAL,), 0.0)]
    mirror = install_mirror(ch, kind, rows, spec)
    write_principals(ch, mirror, principals)
    # The listing from here on: the loads and merges before the served cells can take
    # longer than its stale bound.
    with Listing(mirror, principals):
        plant_served(ch, mirror, spec, opts.queries, rows)
        fill_scan_tables(ch, kind, lay, spec, rows, opts.queries)
        running = settle(ch)
        shares = cf.assert_shares(ch, table("mirror_plain", kind), readers, f"doc_id <= {rows}")
        b = Bench(
            run,
            kind,
            rows,
            cf.queries(ch, spec, opts.queries),
            readers,
            shares,
            reader_sets(ch, kind, readers),
            evidence_of(run) or merging(running),
        )
        leak_set = cityhash_of(ch, [LEAK_PRINCIPAL])

        def add(cell: Cell) -> None:
            if b.evidence:
                cell.evidence = cell.evidence or b.evidence
            cells.append(cell)
            save()

        for r in readers:
            if not r.sweep:
                warm_served(b, mirror, r)
                add(served_cell(b, mirror, r))
        if why := served_control(b, mirror):
            _not_evidence(cells, kind, "A_served", why)
        scan: list[Variant] = []
        graph: list[Variant] = []
        for v in variants(kind, rows):
            (scan if v.remedy in ("A", "A'") else graph).append(v)
        _measure_variants(b, scan, cells, add)
        running = fill_graph_tables(ch, kind, spec.dims, rows, opts.c_min_set_rows)
        b.evidence = b.evidence or merging(running)
        _measure_variants(b, graph, cells, add)
        measured = {(c.remedy, c.variant) for c in cells if c.corpus == kind and c.rates}
        for v in _controlled([v for v in scan + graph if (v.remedy, v.name) in measured]):
            if why := control(b, v, leak_set):
                _not_evidence(cells, kind, v.remedy, why, v.name if v.name == "x1000" else "")
    return b


def cityhash_of(ch: Any, keys: list[str]) -> int:
    return int(
        ch.query("SELECT cityHash64({k:Array(String)})", parameters={"k": keys}).result_rows[0][0]
    )


def _controlled(vs: Sequence[Variant]) -> list[Variant]:
    """One variant per remedy for the positive control, the one with the fewest
    candidates (the first that is not exact: the smallest shortlist or fetch), and the
    x1000 table's apart."""
    seen: dict[str, Variant] = {}
    for v in vs:
        key = "x1000" if v.name == "x1000" else v.remedy
        if key not in seen or seen[key].name == "exact":
            seen[key] = v
    return list(seen.values())


def _not_evidence(cells: list[Cell], kind: str, remedy: str, why: str, variant: str = "") -> None:
    reason = f"not evidence: the leak probe cannot see this remedy's rows ({why})"
    print(f"{remedy} on {kind}: {reason}", flush=True)
    for c in cells:
        if c.corpus == kind and c.remedy == remedy and (not variant or c.variant == variant):
            c.evidence = c.evidence or reason


def _measure_variants(
    b: Bench, vs: Sequence[Variant], cells: list[Cell], add: Callable[[Cell], None]
) -> None:
    """Each variant for each reader it applies to: the truth first (A exact, cache off),
    then every variant's cache-off row, then its cache-on row, compared query by query."""
    cap = any(v.name == "x1000" for v in vs) and x1000_cap_taken(b.run.ch)
    for r in b.readers:
        large = all(n >= b.run.permissioned.c_min_set_rows for _s, n in b.sets[r.name])
        for v in vs:
            if r.sweep:
                # the granule cut: A′ and A at the smallest shortlist, cache off
                if v.remedy in ("A", "A'") and "x5" in v.name:
                    add(measure_cell(b, v, r, 0)[0])
                continue
            unmeasured = _unmeasured(b, v, large, cap)
            if unmeasured:
                if unmeasured != "-":
                    add(
                        Cell(
                            v.remedy,
                            v.name,
                            b.kind,
                            r.name,
                            b.shares[r.name],
                            0,
                            evidence=unmeasured,
                        )
                    )
                continue
            truth_key = (r.name, v.scope)
            if truth_key not in b.truth and not (v.remedy == "A" and v.name == "exact"):
                b.truth[truth_key] = exact_pass(b, r.keys, v.scope)
            off, sent = measure_cell(b, v, r, 0)
            if v.remedy == "A" and v.name == "exact":
                b.truth[truth_key] = [sent.results.get(q, {}) for q in range(len(b.queries))]
            off.recall_mean, off.recall_worst = recall(sent.results, b.truth[truth_key])
            add(off)
            if v.cache:
                on, sent_on = measure_cell(b, v, r, 1)
                on.recall_mean, on.recall_worst = recall(sent_on.results, b.truth[truth_key])
                on.cache_changed_results = changed(sent.results, sent_on.results, len(b.queries))
                add(on)


def _unmeasured(b: Bench, v: Variant, large: bool, cap: bool) -> str:
    """Why a probe reader has no measured row of `v`: '' when it has one, '-' when the
    variant does not apply to the access model at all."""
    if v.remedy == "C" and b.kind != "grouped":
        return "-"  # no random-list set is large
    if v.remedy == "C" and not large:
        return NO_LARGE_SET
    if v.name == "x1000" and not cap:
        return NO_CAP
    return ""


def changed(off: dict[int, Found], on: dict[int, Found], nq: int) -> bool:
    """Whether the condition cache changed any query's result set."""
    return any(sorted(on.get(q, {})) != sorted(off.get(q, {})) for q in range(nq))


def permissioned_leg(run: ds.Run, keep: ds.Keep) -> dict[str, Any]:
    """The leg: the index row, then each access model's cells, the granule cut and the
    choice. Its row misses when the index row does or a planted row leaked."""
    if not run.tokens.on:
        return {"not_built": "mirror reads need auth on"}
    if refused := served_store(run):
        return {"not_built": refused}
    opts = run.permissioned
    spec = opts.corpus or cf.random_corpus(EMBED_MODEL, EMBED_DIM, opts.mirror_rows, opts.queries)
    if spec.random:
        cf.stage(run.ch, spec)
    cf.require_rows(run.ch, spec, opts.mirror_rows, "--mirror-rows")
    out: dict[str, Any] = {
        "index": index_row(run, ds.registered_workers(run.base_url, run.tokens.admin))
    }
    cells: list[Cell] = []

    def save() -> None:
        keep({**out, "cells": [asdict(c) for c in cells], "misses": []})

    save()
    benches = []
    try:
        for kind in opts.access:
            benches.append(measure_model(run, kind, spec, cells, save))
    finally:
        if not opts.keep_remedy_tables:
            run.ch.command(f"DROP DATABASE IF EXISTS {DB} SYNC")
    judge(cells)
    cut, cut_note = _cut(cells)
    distribution = opts.distribution or corpus_distribution(benches)
    choice = choose(cells, distribution, cut=cut, c_min_rows=opts.c_min_set_rows)
    leaks = [line for b in benches for line in b.leaks]
    out.update(
        cells=[asdict(c) for c in cells],
        granule_cut=cut,
        choice=asdict(choice),
        misses=[*out["index"].get("misses", []), *leaks],
    )
    report(cells, choice, cut_note)
    return out


def _cut(cells: Sequence[Cell]) -> tuple[float, str]:
    """The granule cut from the grouped sweep, and the sentence that reports it."""

    def cpu(remedy: str, reader: str) -> Cell | None:
        return next(
            (
                c
                for c in cells
                if c.sweep
                and c.corpus == "grouped"
                and c.remedy == remedy
                and c.reader == reader
                and c.condition_cache == 0
            ),
            None,
        )

    points = []
    for reader in sorted({c.reader for c in cells if c.sweep}):
        prime, plain = cpu("A'", reader), cpu("A", reader)
        if prime and plain and prime.granule_share is not None:
            points.append((prime.granule_share, prime.cpu_ms, plain.cpu_ms))
    if not points:
        return 1.0, "the granule cut was not measured (no grouped sweep): 1.0"
    cut = granule_cut(points)
    if cut >= 1.0:
        return 1.0, "A' stays cheaper than A at every swept granule share: the cut is 1.0"
    return cut, f"range reads stop paying at {cut:.2f} of the mirror's granules"


def report(cells: Sequence[Cell], choice: Choice, cut_note: str) -> None:
    """One line per cell and rate, then the choice."""
    print(
        f"{'remedy':8} {'variant':20} {'model':7} {'reader':6} {'share':>7} {'cache':>5} "
        f"{'rate':>4} {'judged p95':>10} {'recall':>13} {'CPU ms':>7} {'MiB':>7} "
        f"{'granules':>8} {'graph':>6}",
        flush=True,
    )
    for c in cells:
        if not c.rates:
            print(f"{c.remedy:8} {c.variant[:20]:20} {c.corpus:7} {c.reader:6}  {c.evidence}")
            continue
        rec = "-" if c.recall_mean is None else f"{c.recall_mean:.3f}/{c.recall_worst:.3f}"
        grains = "-" if c.granule_share is None else f"{c.granule_share:.3f}"
        for row in c.rates:
            print(
                f"{c.remedy:8} {c.variant[:20]:20} {c.corpus:7} {c.reader:6} {pct(c.share):>7} "
                f"{c.condition_cache:>5} {row.rate:>4g} {row.judged_p95_ms:>10,.0f} {rec:>13} "
                f"{c.cpu_ms:>7,.0f} {c.read_bytes / 2**20:>7,.1f} {grains:>8} "
                f"{c.graph_searches:>6}{'  ' + c.evidence if c.evidence else ''}",
                flush=True,
            )
    print(
        "granules: the share of the remedy table's granules a search selected; A' reads "
        "its access-set table whole as well, and those are left out",
        flush=True,
    )
    print(
        "C: one graph per large set; an IVF layout inside the large sets is not measured here",
        flush=True,
    )
    print(cut_note, flush=True)
    if choice.evidence:
        print(f"no remedy is chosen: {choice.evidence}", flush=True)
        return
    if not choice.final:
        print(
            "no deployment distribution: chosen for the corpora's own; --distribution "
            "chooses for a deployment",
            flush=True,
        )
    for label, remedy in sorted(choice.remedy.items()):
        print(f"  {label}: {remedy}", flush=True)
    for label in choice.blocked:
        print(f"  {label}: cutover blocked, no remedy passes", flush=True)
    for option, sentence in sorted(choice.why_not.items()):
        print(f"  not {option}: {sentence}", flush=True)
