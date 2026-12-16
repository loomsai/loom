"""What the graph reads cost on a hub and on a namespace of ten million relations.

`--build` writes four namespaces of one org straight into the ClickHouse `server.settings`
names (`LOOM_CH_*`, from the environment or `.env`), `--run` sends each graph read 50
times through a server and reports what it read and how long it took, and `--erase`
erases the namespaces. Free: the rows are built in this process by the row builders the
server's write path uses, the search documents are embedded by the fake embedder, and the
run refuses a server on any other provider.

The fixtures. Every memory row names two entities (one co-occurrence pair) and states
`relations` relations from the first of them, each fact linked to the row's value. The
first tenth of the rows pair the entity `hub` with an entity of their own, which no
other row names; the rest pair an entity with one of the nine after it, so an entity
other than the hub holds the same number of facts at both sizes and none of them with
the hub. A tenth of the rows are tombstoned and keep
their facts and links. A tenth are revised once: the revision states the same facts, so
they are observed twice and linked to both values. A search document is written for
at most 5,000 live rows spread over the fixture, so `memory.search` answers and its
vector scan is the same size in every fixture.

- `hub-large`: 1,000,000 rows, 1,000,000 pairs (100,000 of them with the hub) and
  1,000,000 relations;
- `relations-large`: 1,000,000 rows, 10,000,000 relations and 1,000,000 pairs;
- `hub-small`, `relations-small`: the same at a tenth of the rows.

The reads: `facts.list` with no filter and with `subject`, `facts.related`,
`facts.traverse` over pairs and over relations, from the hub and from another entity,
`facts.path`, and `memory.search` in graph mode. For each read and fixture the report
holds `read_rows` and `read_bytes` a call (the statements `system.query_log` holds under
the request's tag) and the p50 and p95 of the request. A read that answers nothing is an
error: an empty answer measures nothing.

The bar. With `--baseline`, a read is over its bar when its p50 is more than 1.25 times
the baseline's on the same fixture or its p95 more than 1.5 times. A read filtered by a
name is also held on the rows it reads beyond the baseline's: it is over when it adds
more than twice as many on a large fixture as on the small fixture of the same shape,
where the small figure counts as at least one index granule (8,192 rows). A read that
reads what the baseline reads is inside at any size, a join that reads the namespace's
links is over, and a leg that reads by key is inside when the rows it adds do not grow
with the namespace. A read with no baseline row is over (`no baseline`), and so is one
whose rows rule lacks a baseline row on the small fixture of the pair
(`no baseline for <fixture>: rows rule not applied`). A read not run on the small fixture
of the pair is over too (`not run on <fixture>: rows rule not applied`). `--run` exits 1
on a read over its bar, and without `--baseline` holds no read to one. Compare two runs
of one machine: the committed `bench/results/graph_read_cost.json` is one machine's run,
so to hold a change to the bar, run on `main` first and pass that run as `--baseline`.

    PYTHONPATH=$PWD .venv/bin/python -m bench.graph_read_cost --base-url http://localhost:7790 \\
        --org graph-cost --build
    # with the server on main
    PYTHONPATH=$PWD .venv/bin/python -m bench.graph_read_cost --base-url http://localhost:7790 \\
        --org graph-cost --run --out bench/out/graph_read_cost_main.json
    # with the server on the change
    PYTHONPATH=$PWD .venv/bin/python -m bench.graph_read_cost --base-url http://localhost:7790 \\
        --org graph-cost --run --out bench/out/graph_read_cost.json \\
        --baseline bench/out/graph_read_cost_main.json
    PYTHONPATH=$PWD .venv/bin/python -m bench.graph_read_cost --base-url http://localhost:7790 \\
        --org graph-cost --erase

`--fixture NAME` (repeatable) keeps a command to those fixtures. Point it only at a
ClickHouse you started for it: `--build` refuses one that holds another org's memory.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import os
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from bench._http import post, post_json
from bench.bench_namespaces import erase_bench_namespaces_sync, register_bench_namespace_sync
from scripts.ops.benchmark import percentile
from server.core.hashing import sha256_value
from server.memory.app import projections
from server.memory.domain.triples_follow_rows import SortKey
from server.memory.store import rows as memory_rows

SUBJECT = "graph-read-cost-bench"
HUB = "hub"
CALLS = 50
P50_BAR = 1.25
P95_BAR = 1.5
ROWS_BAR = 2.0
# A read cannot read less than one index granule, so a smaller difference is noise.
GRANULE_ROWS = 8_192
# Memory rows built and inserted at a time: at ten relations a row, 100,000 relations.
BATCH_ROWS = 10_000
# Rows with a search document, before the tombstoned tenth of them is left out.
SEARCH_DOCUMENTS = 5_000
# The widest walk a traverse of two hops and 20 neighbours a hop can return is 420
# nodes, so any ceiling from here to the op's 5,000 returns the same walk.
_WALK_CEILING = 5_000
TOKEN_TTL_S = 6 * 3600
MEMORY, DOCUMENTS = "loom.memory", "loom.memory_embeddings"
PAIRS, PAIR_KEYS, PAIR_LINKS = (
    "loom.entity_edges",
    "loom.entity_edge_memories",
    "loom.entity_edge_rows",
)
TRIPLES, TRIPLE_KEYS, TRIPLE_LINKS = (
    "loom.entity_triples",
    "loom.entity_triple_memories",
    "loom.entity_triple_rows",
)
# The links before the facts, the facts before the rows: a fixture cut short by a failed
# insert holds no row whose facts are missing.
TABLES = (PAIR_LINKS, TRIPLE_LINKS, PAIR_KEYS, TRIPLE_KEYS, PAIRS, TRIPLES, DOCUMENTS, MEMORY)


class HarnessError(RuntimeError):
    """The harness could not measure: a read answered nothing, or a store is not its own."""


@dataclass(frozen=True)
class Fixture:
    name: str
    rows: int
    relations: int

    @property
    def entities(self) -> int:
        """The entities the reads name, and as many that only the hub's rows name: a
        tenth of the rows each."""
        return self.rows // 10

    @property
    def document_step(self) -> int:
        return max(1, self.rows // SEARCH_DOCUMENTS)


FIXTURES = {
    f.name: f
    for f in (
        Fixture("hub-large", 1_000_000, 1),
        Fixture("relations-large", 1_000_000, 10),
        Fixture("hub-small", 100_000, 1),
        Fixture("relations-small", 100_000, 10),
    )
}
# The fixture the rows a read adds on a large one are held against.
SMALL_OF = {"hub-large": "hub-small", "relations-large": "relations-small"}


def entity(index: int) -> str:
    """An entity's name, in the form a write stores it."""
    return f"e{index:07d}"


def hub_neighbour(index: int) -> str:
    """An entity only the hub's rows name."""
    return f"h{index:07d}"


def relation(index: int) -> str:
    return f"link_{index}"


class RowShape(NamedTuple):
    first: str
    second: str
    # The index of `second`: the row's relations run to the entities of its kind from
    # it on.
    at: int
    tombstoned: bool
    revised: bool


def row_shape(i: int, entities: int) -> RowShape:
    """What row `i` of a fixture of `entities` entities names and how it ends. The nine
    rows that pair an entity with the ones after it take nine of the ten states, so none
    of those entities loses every row to a tombstone; a tenth of the hub's neighbours are
    named only by a tombstoned row."""
    a, k = i % entities, i // entities
    state = (a + 3 * k) % 10
    if k == 0:
        return RowShape(HUB, hub_neighbour(a), a, state == 1, state == 2)
    at = (a + k) % entities
    return RowShape(entity(a), entity(at), at, state == 1, state == 2)


def _text(i: int, shape: RowShape, revised: bool) -> str:
    return f"note {i}: {shape.first} {relation(0)} {shape.second}" + (
        ", revised" if revised else ""
    )


def _memory_rows(
    fixture: Fixture, org: str, i: int, shape: RowShape, now: datetime
) -> list[dict[str, Any]]:
    """The version rows of row `i`: its first write, then its revision or its tombstone."""
    value = _text(i, shape, False)
    first = memory_rows.build_first_version_row(
        {
            "org": org,
            "namespace": fixture.name,
            "agent": "bench",
            "memory_key": f"row/{i:07d}",
            "memory_type": "semantic",
            "value": memory_rows.serialize_value(value),
            "version": memory_rows.next_version(),
            "content_sha256": sha256_value(value),
            "actor": SUBJECT,
            "source_class": "asserted",
            "entities": sorted((shape.first, shape.second)),
        },
        now=now,
    )
    # Through the version builder, as a harness row carries every persisted column.
    head = memory_rows.MemoryRow.from_snapshot(first)
    out = [memory_rows.build_memory_version_row(head)]
    if shape.revised:
        value = _text(i, shape, True)
        out.append(
            memory_rows.build_revision_row(
                head,
                {
                    "value": memory_rows.serialize_value(value),
                    "content_sha256": sha256_value(value),
                    "version": memory_rows.version_over(head),
                    "updated_at": now,
                    "entities": list(head.entities),
                },
            )
        )
    elif shape.tombstoned:
        out.append(
            memory_rows.build_memory_version_row(
                head, version=memory_rows.version_over(head), updated_at=now, tombstoned_at=now
            )
        )
    return out


def _fact_rows(
    fixture: Fixture,
    org: str,
    shape: RowShape,
    version: dict[str, Any],
    now: datetime,
    out: dict[str, list[dict[str, Any]]],
) -> None:
    """One value's observation of its row's pair and relations, with the links to it."""
    namespace, memory_id = fixture.name, str(version["memory_id"])
    sha, key = str(version["content_sha256"]), str(version["memory_key"])
    # The sort key of the version row the links are built for.
    row = SortKey.of(version)
    a, b = sorted((shape.first, shape.second))
    out[PAIRS].append(projections.entity_edge_row(org, namespace, a, b, last_seen=now))
    out[PAIR_LINKS].append(
        projections.edge_row_link(org, namespace, memory_id, sha, (a, b), key=row)
    )
    # The key rows are written inline by the projections; these are their columns.
    out[PAIR_KEYS].append(
        {
            "org": org,
            "namespace": namespace,
            "entity_a": a,
            "entity_b": b,
            "memory_key": key,
            "seen_at": now,
        }
    )
    named = hub_neighbour if shape.first == HUB else entity
    for j in range(fixture.relations):
        triple = (shape.first, relation(j), named((shape.at + j) % fixture.entities))
        out[TRIPLES].append(
            projections.entity_triple_row(
                org,
                namespace,
                *triple,
                provenance="extracted",
                confidence=1.0,
                adapter_name=SUBJECT,
                last_seen=now,
                seen_at=now,
            )
        )
        out[TRIPLE_LINKS].append(
            projections.triple_row_link(org, namespace, memory_id, sha, triple, key=row)
        )
        out[TRIPLE_KEYS].append(
            {
                "org": org,
                "namespace": namespace,
                "subject": triple[0],
                "relation": triple[1],
                "object": triple[2],
                "memory_key": key,
                "seen_at": now,
                "confidence": 1.0,
                "adapter_name": SUBJECT,
            }
        )


async def _vectors(texts: list[str]) -> tuple[str, list[list[float]]]:
    """The fake embedder's model label and its vector of each text."""
    from server.embedding import embedder as embedding
    from server.llm import customer

    if not embedding.embedder_is_fake():
        raise HarnessError("the configured embedder is not the fake one: set LOOM_EMBEDDING_MODEL")
    embedder = embedding.get_embedder()
    with customer.system():
        return embedder.model_name, await embedder.embed_many(texts)


def fixture_rows(
    fixture: Fixture, org: str, indexes: Iterable[int], *, now: datetime
) -> dict[str, list[dict[str, Any]]]:
    """The rows of the fixture's memory rows `indexes`, by table."""
    out: dict[str, list[dict[str, Any]]] = {table: [] for table in TABLES}
    documented: list[dict[str, Any]] = []
    for i in indexes:
        shape = row_shape(i, fixture.entities)
        versions = _memory_rows(fixture, org, i, shape, now)
        out[MEMORY].extend(versions)
        # A tombstone restates nothing: only the values are observed and linked.
        for version in versions[: 2 if shape.revised else 1]:
            _fact_rows(fixture, org, shape, version, now, out)
        if not shape.tombstoned and i % fixture.document_step == 0:
            documented.append(versions[-1])
    if documented:
        texts = [str(json.loads(row["value"])) for row in documented]
        model, vectors = asyncio.run(_vectors(texts))
        out[DOCUMENTS] = [
            memory_rows.search_document_row(
                row,
                embedding_model=model,
                embedding=vector,
                key_embedding=[],
                key_text="",
                excerpt=text,
            )
            for row, text, vector in zip(documented, texts, vectors, strict=True)
        ]
    return out


# --- the reads -------------------------------------------------------------------------


def _other(fixture: Fixture, call: int) -> int:
    """The entity call `call` reads: another one each call, spread over the fixture."""
    return (7919 * (call + 1)) % fixture.entities


@dataclass(frozen=True)
class Read:
    name: str
    op: str
    body: Callable[[Fixture, int], dict[str, Any]]
    # The field of the answer that holds what the read found.
    found: str
    # Filtered by the name of an entity other than the hub: it reads that entity's
    # facts, whatever the size of the namespace.
    by_name: bool = False


def _walk(labeled: bool, hub: bool) -> Callable[[Fixture, int], dict[str, Any]]:
    def body(fixture: Fixture, call: int) -> dict[str, Any]:
        # A walk is remembered for a minute under its seed and arguments, so each call
        # of the hub's walk asks under another ceiling that cuts nothing.
        seed = {"seed_entity": HUB, "max_nodes": _WALK_CEILING - call} if hub else {}
        return {"seed_entity": entity(_other(fixture, call)), "labeled": labeled} | seed

    return body


READS = (
    Read("facts.list", "facts.list", lambda f, c: {"limit": 50}, "rows"),
    Read(
        "facts.list by subject",
        "facts.list",
        lambda f, c: {"subject": entity(_other(f, c))},
        "rows",
        by_name=True,
    ),
    Read(
        "facts.related",
        "facts.related",
        lambda f, c: {"entity": entity(_other(f, c))},
        "related",
        by_name=True,
    ),
    Read("facts.traverse from the hub", "facts.traverse", _walk(False, True), "nodes"),
    Read("facts.traverse", "facts.traverse", _walk(False, False), "nodes", by_name=True),
    Read("facts.traverse labeled from the hub", "facts.traverse", _walk(True, True), "nodes"),
    Read("facts.traverse labeled", "facts.traverse", _walk(True, False), "nodes", by_name=True),
    Read(
        "facts.path",
        "facts.path",
        # Twelve entities on: no pair joins the two, and seven pairs of pairs do.
        lambda f, c: {
            "entity_a": entity(_other(f, c)),
            "entity_b": entity((_other(f, c) + 12) % f.entities),
        },
        "path",
        by_name=True,
    ),
    Read(
        "memory.search in graph mode",
        "memory.search",
        lambda f, c: {
            "query": f"what does {entity(_other(f, c))} link to",
            "search_mode": "graph",
            "entity_filter": [entity(_other(f, c))],
            "top_k": 10,
        },
        "results",
    ),
)


def answered(read: Read, fixture: Fixture, out: dict[str, Any]) -> None:
    """Refuse an answer that found nothing: it measures no read."""
    if not out.get(read.found):
        raise HarnessError(f"{read.name} answered nothing on {fixture.name}")


# --- the report and the bar ------------------------------------------------------------


def _measure(result: dict[str, Any], fixture: str, read: str) -> dict[str, Any] | None:
    found = result.get("reads", {}).get(fixture, {}).get(read)
    return found if isinstance(found, dict) else None


def _added_rows(result: dict[str, Any], baseline: dict[str, Any], fixture: str, read: str) -> int:
    """The rows `read` reads on `fixture` beyond the baseline's, where both hold it."""
    got, base = result["reads"][fixture][read], baseline["reads"][fixture][read]
    return max(int(got["read_rows"]) - int(base["read_rows"]), 0)


def _rows_rule(
    result: dict[str, Any], baseline: dict[str, Any], fixture: str, read: Read
) -> str | None:
    """What the rows rule says of `read` on `fixture`: nothing when the read is inside
    it or the rule is not for it. On a large fixture a read filtered by a name may add to
    the baseline's rows up to `ROWS_BAR` times what it adds on the small one, counted as
    at least `GRANULE_ROWS`."""
    small = SMALL_OF.get(fixture)
    if not read.by_name or small is None:
        return None
    if _measure(result, small, read.name) is None:
        return f"not run on {small}: rows rule not applied"
    if _measure(baseline, small, read.name) is None:
        return f"no baseline for {small}: rows rule not applied"
    added, small_added = (
        _added_rows(result, baseline, name, read.name) for name in (fixture, small)
    )
    if added <= ROWS_BAR * max(small_added, GRANULE_ROWS):
        return None
    floored = f", counted as one granule of {GRANULE_ROWS:,}" if small_added < GRANULE_ROWS else ""
    return (
        f"reads {added:,} rows over the baseline, more than {ROWS_BAR:g} times the"
        f" {small_added:,} on {small}{floored}"
    )


def over_bar(result: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Each read of `result` that is not inside its bar against `baseline`, in words."""
    over: list[str] = []
    for fixture in result.get("reads", {}):
        for read in READS:
            got = _measure(result, fixture, read.name)
            if got is None:
                continue
            what = f"{read.name} on {fixture}"
            base = _measure(baseline, fixture, read.name)
            if base is None:
                over.append(f"{what}: no baseline")
            else:
                for field, bar in (("p50", P50_BAR), ("p95", P95_BAR)):
                    ms, base_ms = float(got[f"{field}_ms"]), float(base[f"{field}_ms"])
                    if ms > bar * base_ms:
                        over.append(
                            f"{what}: {field} {ms:.1f} ms is over {bar:g} times the baseline"
                            f" {base_ms:.1f} ms"
                        )
                rows = _rows_rule(result, baseline, fixture, read)
                if rows:
                    over.append(f"{what}: {rows}")
    return over


def report(result: dict[str, Any], baseline: dict[str, Any] | None = None) -> str:
    """The Markdown table of a run: a line for each read and fixture, and with a
    baseline whether the read is inside its bar."""
    judged = baseline is not None
    over = {line.split(":", 1)[0] for line in over_bar(result, baseline)} if baseline else set()
    head = ["Read", "Fixture", "`read_rows`", "`read_bytes`", "p50", "p95"]
    lines = ["| " + " | ".join(head + (["Bar"] if judged else [])) + " |"]
    lines.append("| --- | --- | ---: | ---: | ---: | ---: |" + (" --- |" if judged else ""))
    for read in READS:
        for fixture in FIXTURES:
            got = _measure(result, fixture, read.name)
            if got is None:
                lines.append(f"| `{read.name}` | `{fixture}` | not run |")
                continue
            cells = [
                f"`{read.name}`",
                f"`{fixture}`",
                f"{int(got['read_rows']):,}",
                f"{int(got['read_bytes']):,}",
                f"{float(got['p50_ms']):.1f} ms",
                f"{float(got['p95_ms']):.1f} ms",
            ]
            if judged:
                cells.append("over" if f"{read.name} on {fixture}" in over else "inside")
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# --- the stores and the server ---------------------------------------------------------


@contextlib.asynccontextmanager
async def _clickhouse() -> AsyncIterator[Any]:
    """The server's ClickHouse client, which sends a builder's row as the server does."""
    from server.core import ch as core_ch
    from server.wiring import wire

    # What a serving process registers before its first insert (the retention stamps).
    wire()
    core_ch.set_query_tag("bench.graph_read_cost")
    ch = core_ch.get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()


async def _own_store(ch: Any, org: str) -> None:
    """Refuse a ClickHouse that holds another org's memory: the harness loads millions
    of rows and is for a store started for it."""
    rows = await ch.query_all(
        "SELECT count() AS n FROM loom.memory WHERE org != {org:String}", params={"org": org}
    )
    if int(rows[0]["n"]):
        raise HarnessError(
            f"this ClickHouse holds {rows[0]['n']} memory rows of other orgs: point the"
            " harness only at a store started for it"
        )


async def _held(ch: Any, org: str, namespace: str) -> int:
    """The rows the fixture holds in the table a load writes first: a load cut short
    left some there, and a second load over them would observe each fact twice."""
    rows = await ch.query_all(
        "SELECT count() AS n FROM loom.entity_edge_rows"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
    )
    return int(rows[0]["n"])


async def _insert(ch: Any, built: dict[str, list[dict[str, Any]]]) -> None:
    for table in TABLES:
        if built[table]:
            # One block a batch, sent when the call returns: nothing is left in a buffer.
            await ch.insert(table, built[table], settings={"async_insert": 0})


async def _load(org: str, fixtures: list[Fixture], post: Callable[[str, Any], Any]) -> None:
    from server.core.datetimes import naive_utc_now_seconds

    async with _clickhouse() as ch:
        await _own_store(ch, org)
        for fixture in fixtures:
            await _load_one(ch, org, fixture, post, naive_utc_now_seconds())


async def _load_one(
    ch: Any, org: str, fixture: Fixture, post: Callable[[str, Any], Any], now: datetime
) -> None:
    if await _held(ch, org, fixture.name):
        raise HarnessError(f"{fixture.name} holds rows already: run --erase first")
    if not register_bench_namespace_sync(
        post, org=org, namespace=fixture.name, description="graph read cost fixture"
    ):
        raise HarnessError(f"{fixture.name} was not registered: nothing is written to it")
    began = time.monotonic()
    for start in range(0, fixture.rows, BATCH_ROWS):
        indexes = range(start, min(fixture.rows, start + BATCH_ROWS))
        # The rows are built off the loop the inserts run on.
        await _insert(ch, await asyncio.to_thread(fixture_rows, fixture, org, indexes, now=now))
    print(f"{fixture.name}: {fixture.rows:,} rows in {time.monotonic() - began:.0f} s", flush=True)


def _call(http: httpx.Client, op: str, body: dict[str, Any]) -> tuple[float, str, dict[str, Any]]:
    """One call: its time in ms, its request id and its answer. A refused call is sent
    again after the wait the refusal names, a bounded number of times; the time is the
    answered request's alone."""
    r = post(http, f"/v1/{op}", body, timeout_s=3600)
    return r.elapsed.total_seconds() * 1000, r.headers["X-Request-Id"], r.json()


async def _reads_of(ch: Any, op: str, request_ids: list[str]) -> tuple[int, int]:
    """What the statements of these requests read, from `system.query_log`: rows and
    bytes a request."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    rows = await ch.query_all(
        "SELECT sum(read_rows) AS read_rows, sum(read_bytes) AS read_bytes"
        " FROM system.query_log WHERE type = 'QueryFinish' AND event_date >= yesterday()"
        " AND startsWith(log_comment, {op:String})"
        " AND splitByChar(' ', log_comment)[2] IN {ids:Array(String)}",
        params={"op": op + " ", "ids": request_ids},
    )
    n = max(1, len(request_ids))
    return round(int(rows[0]["read_rows"] or 0) / n), round(int(rows[0]["read_bytes"] or 0) / n)


async def _measure_all(http: httpx.Client, org: str, fixtures: list[Fixture]) -> dict[str, Any]:
    reads: dict[str, dict[str, Any]] = {}
    async with _clickhouse() as ch:
        for fixture in fixtures:
            reads[fixture.name] = {}
            for read in READS:
                reads[fixture.name][read.name] = await _measure_one(http, ch, org, fixture, read)
                print(f"{fixture.name}: {read.name}: {reads[fixture.name][read.name]}", flush=True)
    return reads


async def _measure_one(
    http: httpx.Client, ch: Any, org: str, fixture: Fixture, read: Read
) -> dict[str, Any]:
    times: list[float] = []
    ids: list[str] = []
    for call in range(CALLS):
        body = {"org": org, "namespace": fixture.name} | read.body(fixture, call)
        took, request_id, out = await asyncio.to_thread(_call, http, read.op, body)
        answered(read, fixture, out)
        times.append(took)
        ids.append(request_id)
    read_rows, read_bytes = await _reads_of(ch, read.op, ids)
    if not read_rows:
        raise HarnessError(f"{read.name} on {fixture.name}: no statement in the query log")
    return {
        "calls": CALLS,
        "p50_ms": round(percentile(times, 0.50), 1),
        "p95_ms": round(percentile(times, 0.95), 1),
        "read_rows": read_rows,
        "read_bytes": read_bytes,
    }


def _machine() -> dict[str, Any]:
    """The machine class a run is compared within: cores and memory."""
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return {"cores": os.cpu_count(), "memory_gb": round(memory / 2**30)}


def _client(base_url: str, org: str) -> httpx.Client:
    """A client whose token is an admin of the org: an erasure of a list of namespaces
    takes no less."""
    from server.auth import keyring
    from server.auth.jwt import mint_token

    keyring.load_for_offline_mint()
    token = mint_token(
        subject=SUBJECT,
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        ttl_seconds=TOKEN_TTL_S,
        is_service_account=True,
    )
    return httpx.Client(
        base_url=base_url, timeout=3600, headers={"Authorization": f"Bearer {token}"}
    )


def _fake_providers(http: httpx.Client) -> None:
    health = http.get("/v1/health").json()
    if not (health.get("fake_embedding") and health.get("fake_llm")):
        raise HarnessError("the server is not on the fake embedder and the fake LLM")


def _run(args: argparse.Namespace, http: httpx.Client, fixtures: list[Fixture]) -> int:
    out = Path(args.out)
    # A run replaces its own fixtures in the file, so the small and the large fixtures
    # can be run apart and judged together.
    kept = json.loads(out.read_text()).get("reads", {}) if out.exists() else {}
    result = {
        "machine": _machine(),
        "calls": CALLS,
        "reads": kept | asyncio.run(_measure_all(http, args.org, fixtures)),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    baseline = json.loads(Path(args.baseline).read_text()) if args.baseline else None
    print(report(result, baseline))
    over = over_bar(result, baseline) if baseline else []
    for line in over:
        print(f"over the bar: {line}")
    return 1 if over else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--base-url", required=True)
    p.add_argument("--org", required=True, help="the org the fixtures are written in")
    step = p.add_mutually_exclusive_group(required=True)
    step.add_argument("--build", action="store_true", help="write the fixtures")
    step.add_argument("--run", action="store_true", help="send the reads and report")
    step.add_argument("--erase", action="store_true", help="erase the fixtures")
    p.add_argument("--fixture", action="append", choices=sorted(FIXTURES), help="default: all")
    p.add_argument("--out", default="bench/out/graph_read_cost.json")
    p.add_argument("--baseline", default="", help="a run of the same machine to hold to the bar")
    args = p.parse_args(argv)
    fixtures = [FIXTURES[name] for name in args.fixture or FIXTURES]
    with _client(args.base_url, args.org) as http:
        post = functools.partial(post_json, http, timeout_s=3600)
        try:
            _fake_providers(http)
            if args.build:
                asyncio.run(_load(args.org, fixtures, post))
            elif args.run:
                return _run(args, http, fixtures)
            else:
                names = [f.name for f in fixtures]
                erased = erase_bench_namespaces_sync(post, org=args.org, namespaces=names)
                if erased != len(names):
                    raise HarnessError("the erasure was refused: see the command logged above")
        except HarnessError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
