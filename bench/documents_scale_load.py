"""The load test of the documents-at-scale harness: the target-rate mix of reads against
the loaded corpus, open loop, with bursts, while another namespace runs at its peak and a
back-fill writes beside it. Each consumer class sends under its own token, and the
deployment's rate limits stay in force: the harness never raises them.

The mix (`MIX`) is 60% search (half of it filtered by source or date, a fifth literal),
15% fetch, 10% catalogue, 5% insights, 5% assistant answers and 5% live reads. Arrivals
take entries in shuffled blocks of 100, each block holding every entry's exact share,
from a generator seeded by `--seed`. The main schedule runs `--sustain-s` seconds at
`--search-rate / 0.6` arrivals a second, with a `--burst-s` burst at `--burst-rate / 0.6`
from each `--bursts` offset. The peak namespace's searches (`--peak-rate`, the `peak`
token) and the back-fill's `knowledge.bulk_add` batches of 50 documents
(`--backfill-docs-per-hour`, the `sync` token) are open loops of their own beside it.
Nothing retries.

Before the schedule each entry's request is sent once. An entry whose op the build does
not serve, whose request field it refuses or ignores, or whose answer lacks what the
entry reads is not built: its slots stay empty and the run is withheld. A probe refused
for its token refuses the setup instead. A run is withheld too when its sends start
more than 5% below the schedule in any segment, when it reaches `--spend-cap-usd` or
cannot read its spend, and against a server with auth off. Searches rerank as the
deployment does, so the bars include its reranker.

Every row ends with a verdict (`bench._gate.VERDICTS`). An entry's bars are judged on its
answered calls in the sustained segments, each quantile by its confidence interval, and
more than 1% of its calls failing other than by a 429 fails it. Sustained segments too
short to give every bar the answered calls that can pass it refuse the setup, naming the
`--sustain-s` that is long enough; at the default rates the default 2,400 s is. The run
rows are `rate`, `refusals` (any 429, at any tier, fails), `answers` (tokens per answer;
a replayed answer refused for its token budget or context bound fails), `links` and
`facets` (the worst of the entries that read links or facets) and `core` (the worst of
the other entries with a bar), and the run's verdict is the worst of every row and
entry. Exit 0 when every row passes, 1 on a failed or unresolved row, 2 when the server,
a token, an input file or the schedule refuses the setup, 3 for a withheld run.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_load.py --size full \\
        --tokens tokens.json --limits limits.json --spend-cap-usd 150
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Literal, get_args

import httpx

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench._gate import Verdict, worst
from bench.scale_load import (
    EMBED_DIM,
    EMBED_MODEL,
    LoopResult,
    _env,
    _pct,
    _save,
    bar_verdict,
    bounded_samples,
    call_outcome,
    ch_client,
    flush_logs,
    op_reads,
    open_loop_at,
    rate_shortfall,
    refused_429,
    schedule,
)

ConsumerClass = Literal["bot", "answer_app", "mcp_user", "sync", "peak"]
CONSUMERS: Final[tuple[ConsumerClass, ...]] = get_args(ConsumerClass)
TOKEN_KEYS: Final = (*CONSUMERS, "admin")
Group = Literal["search", "fetch", "catalogue", "insights", "assistant", "live"]
# The run row an entry's verdict counts toward; '' for an entry reported on its own.
RunRow = Literal["core", "links", "facets", ""]
GROUP_ROWS: Final[tuple[RunRow, ...]] = tuple(r for r in get_args(RunRow) if r)
# Every run row a report holds, judged (`judge`) or withheld (`withhold_all`).
RUN_ROWS: Final = ("rate", "refusals", "answers", *GROUP_ROWS)

SEARCH_SHARE: Final = 0.6  # the mix's share of searches: arrivals are the search rate over it
BLOCK: Final = 100  # arrivals of one shuffled block, which holds every share exactly
NS_PEAK: Final = ds.NS_B  # another namespace of the bench org, searched at its peak
NS_FACETS: Final = "facets"
MIRROR_KIND: Final[cf.AccessKind] = "grouped"
MIRROR_NS: Final = cf.mirror_namespace(MIRROR_KIND)
MIRROR_READER: Final = "R10"  # the grouped model's reader of a tenth of the mirror
LINK_SEEDS: Final = 200  # the documents of `a` a link walk starts from
LIVE_SOURCE: Final = "bench-live"
FACET_TEAMS: Final = 50  # values of the facet a count filters on
BACKFILL_BATCH: Final = 50
ERROR_SHARE: Final = 0.01  # a row whose non-429 errors pass this share of its calls fails
SPEND_POLL_S: Final = 30.0
REQUEST_TIMEOUT_S: Final = 130.0
BOUND_REFUSALS: Final = ("token_budget", "context_bound")
# Codes that refuse the token a probe was sent with, not the build: the setup is wrong.
TOKEN_REFUSALS: Final = ("AUTH_INSUFFICIENT", "NAMESPACE_NOT_ACCESSIBLE")
SUSTAINED: Final = "sustained"
# `--limits` roles, and the bench namespace each names.
LIMIT_ROLES: Final = {
    "corpus": ds.NS_A,
    "mirror": MIRROR_NS,
    "peak": NS_PEAK,
    "facets": NS_FACETS,
    "backfill": ds.NS_BACKFILL,
}
# The namespaces each consumer class reads, which its token must list. MCP's
# `loom_search` searches the token's home, which for the `mcp_user` viewer is the first
# namespace it lists: the mirror, ahead of `a`, where its link reads go.
CLASS_NAMESPACES: Final[dict[ConsumerClass, tuple[str, ...]]] = {
    "bot": (ds.NS_A, NS_FACETS),
    "answer_app": (ds.NS_A,),
    "mcp_user": (MIRROR_NS, ds.NS_A),
    "sync": (ds.NS_BACKFILL,),
    "peak": (NS_PEAK,),
}
# The op behind each MCP tool the mix calls, and behind each side stream, whose
# statements their calls are charged.
MCP_OPS: Final = {"loom_search": "search.query", "loom_fetch": "knowledge.get"}
STREAM_OPS: Final = {"peak": "search.query", "backfill": ds.BULK_ADD}
AUTH_OFF: Final = "auth is off: consumer-class tiers are not exercised"


class SetupRefused(Exception):
    """The server, a token or an input file refuses the run's setup (exit 2)."""


# --- the mix ------------------------------------------------------------------------------


@dataclass
class LoadRun:
    """What a load run's requests read: the documents run (its server, store, shape and
    generator), each consumer class's bearer header, and the replayed questions."""

    docs: ds.Run
    headers: dict[str, dict[str, str]]
    questions: list[dict[str, Any]]


Body = Callable[[LoadRun, random.Random], dict[str, Any]]


@dataclass(frozen=True)
class MixEntry:
    """One kind of request of the mix: its share of arrivals, the wire op (or
    `mcp:<tool>`, a `tools/call` through `POST /mcp`), the class that sends it, and its
    bars on the op's own latency in milliseconds (None: no bar)."""

    name: str
    share: float
    op: str
    consumer: ConsumerClass
    group: Group
    body: Body
    p95_ms: float | None
    p50_ms: float | None = None
    p99_ms: float | None = None
    # Request fields the build must take, or the entry is not built.
    needs: tuple[str, ...] = ()
    # Answer fields (a dotted path for a nested one) that must hold something, or the
    # entry is not built: an answer without them measures a read of nothing.
    reads: tuple[str, ...] = ()
    # The namespace an MCP search, which names none, must be addressed to: its answer's
    # `namespace_defaulted`, or the token refuses the setup.
    home: str = ""
    row: RunRow = "core"

    @property
    def tool(self) -> str:
        return self.op.removeprefix("mcp:") if self.op.startswith("mcp:") else ""

    @property
    def wire_op(self) -> str:
        """The op whose statements the entry's calls run."""
        return MCP_OPS.get(self.tool, self.tool) if self.tool else self.op

    @property
    def bars(self) -> tuple[tuple[float, float], ...]:
        """(quantile, bar) of each bar the entry is held to."""
        pairs = ((0.95, self.p95_ms), (0.50, self.p50_ms), (0.99, self.p99_ms))
        return tuple((q, bar) for q, bar in pairs if bar is not None)


def _doc_uri(shape: ds.Shape, d: int) -> str:
    """The address of document `d` of `a`, as the loader writes it (`ds._rows_sql`)."""
    big = shape.a_largest_docs
    return f"src{0 if d < big else 1 + (d - big) % (ds.SOURCES - 1):02}/doc{d}"


def _any_doc(run: LoadRun, rng: random.Random) -> str:
    return _doc_uri(run.docs.shape, rng.randrange(run.docs.shape.a_docs))


def _seed(run: LoadRun, rng: random.Random) -> str:
    return _doc_uri(run.docs.shape, rng.randrange(LINK_SEEDS))


def _search(namespace: str | None, query: str, **extra: Any) -> dict[str, Any]:
    """A `search.query` of `namespace` alone, reranked as the deployment reranks, so the
    bars include its reranker. None names no namespace, as an MCP `loom_search` does: it
    searches the token's home whatever it names."""
    where = {"namespace": namespace} if namespace else {}
    return {
        "org": ds.ORG,
        **where,
        "query": query,
        "top_k": ds.TOP_K,
        "namespace_scope": "this",
        **extra,
    }


def _in_a(**extra: Any) -> dict[str, Any]:
    return {"org": ds.ORG, "namespace": ds.NS_A, **extra}


def _literal(run: LoadRun, rng: random.Random) -> dict[str, Any]:
    planted = ds.PLANT_EVERY * rng.randrange(run.docs.shape.a_chunks // ds.PLANT_EVERY)
    return _search(ds.NS_A, rng.choice(ds.literals(planted)), literal="auto")


def _question(run: LoadRun, rng: random.Random) -> dict[str, Any]:
    asked = rng.choice(run.questions)
    return _in_a(**asked)


# The source filter reads `uri_prefix`, the corpus's sources, and the date filter
# `since`, on the dated time (`ds.DATED_SINCE`): every document of the load is created at
# one time, so a creation-date filter would keep all of them or none. The permissioned
# search keeps every hit (`min_similarity: 0`), so its answer shows what the reader read.
MIX: Final[tuple[MixEntry, ...]] = (
    MixEntry(
        "search.plain",
        0.09,
        "search.query",
        "bot",
        "search",
        lambda run, rng: _search(ds.NS_A, ds.query_text(rng)),
        1500,
        p99_ms=3000,
    ),
    MixEntry(
        "search.permissioned",
        0.09,
        "mcp:loom_search",
        "mcp_user",
        "search",
        lambda run, rng: _search(None, ds.query_text(rng), min_similarity=0.0),
        2000,
        needs=("min_similarity",),
        reads=("knowledge.results",),
        home=MIRROR_NS,
    ),
    MixEntry(
        "search.source",
        0.15,
        "search.query",
        "bot",
        "search",
        lambda run, rng: _search(
            ds.NS_A, ds.query_text(rng), uri_prefix=[f"src{rng.randrange(ds.SOURCES):02}/"]
        ),
        1500,
        needs=("uri_prefix",),
    ),
    MixEntry(
        "search.date",
        0.15,
        "search.query",
        "answer_app",
        "search",
        lambda run, rng: _search(ds.NS_A, ds.query_text(rng), since=ds.DATED_SINCE),
        1500,
        needs=("since",),
    ),
    MixEntry(
        "search.literal", 0.12, "search.query", "bot", "search", _literal, 1500, needs=("literal",)
    ),
    MixEntry(
        "fetch.one",
        0.08,
        "knowledge.get",
        "bot",
        "fetch",
        lambda run, rng: _in_a(source_uri=_any_doc(run, rng)),
        300,
    ),
    MixEntry(
        "fetch.twenty",
        0.03,
        "knowledge.get",
        "answer_app",
        "fetch",
        lambda run, rng: _in_a(items=[{"source_uri": _any_doc(run, rng)} for _ in range(20)]),
        800,
        needs=("items",),
    ),
    MixEntry(
        "links.depth1",
        0.03,
        "mcp:loom_fetch",
        "mcp_user",
        "fetch",
        lambda run, rng: _in_a(source_uri=_seed(run, rng), links={"depth": 1}),
        300,
        needs=("links",),
        reads=("graph",),
        row="links",
    ),
    MixEntry(
        "links.walk3",
        0.01,
        "knowledge.get",
        "bot",
        "fetch",
        lambda run, rng: _in_a(source_uri=_seed(run, rng), links={"depth": 3}),
        1000,
        needs=("links",),
        reads=("graph",),
        row="links",
    ),
    MixEntry(
        "catalog", 0.05, "knowledge.catalog", "answer_app", "catalogue", lambda r, g: _in_a(), 500
    ),
    MixEntry("list", 0.03, "knowledge.list", "bot", "catalogue", lambda r, g: _in_a(limit=50), 500),
    MixEntry(
        "facet.counts",
        0.02,
        "search.query",
        "bot",
        "catalogue",
        lambda run, rng: _search(
            NS_FACETS,
            ds.query_text(rng),
            facets={"team": [f"team-{rng.randrange(FACET_TEAMS)}"]},
            facet_counts=["kind", "severity"],
        ),
        1000,
        needs=("facets", "facet_counts"),
        reads=("facet_counts",),
        row="facets",
    ),
    MixEntry(
        "insights.query",
        0.04,
        "insights.query",
        "answer_app",
        "insights",
        lambda run, rng: _in_a(
            sql="SELECT count() FROM docs_source",
            doc_sets={"source": {"uri_prefix": [f"src{rng.randrange(ds.SOURCES):02}/"]}},
            limit=100,
        ),
        4000,
        needs=("doc_sets",),
    ),
    MixEntry(
        "facet.aggregate",
        0.01,
        "knowledge.query",
        "bot",
        "insights",
        lambda run, rng: {
            "org": ds.ORG,
            "namespace": NS_FACETS,
            "datasets": [{"name": "items", "kind": "facets"}],
            "group_by": [{"field": "kind"}, {"field": "severity"}],
            "aggregates": [{"fn": "count"}],
            "limit": 100,
        },
        3000,
        needs=("kind",),
        reads=("rows",),
        row="facets",
    ),
    MixEntry(
        "assistant.ask",
        0.05,
        "assistant.ask",
        "answer_app",
        "assistant",
        _question,
        60_000,
        p50_ms=30_000,
        p99_ms=100_000,
    ),
    MixEntry(
        "live.query",
        0.05,
        "live.query",
        "bot",
        "live",
        lambda run, rng: _in_a(source=LIVE_SOURCE, query=ds.query_text(rng)),
        None,
        row="",
    ),
)
MIX_BY_NAME: Final = {e.name: e for e in MIX}


def slots(entries: Sequence[MixEntry], arrivals: int, rng: random.Random) -> list[int]:
    """The entry index each of `arrivals` takes: shuffled blocks of `BLOCK`, each holding
    exactly `round(share * BLOCK)` slots of every entry."""
    block = [i for i, e in enumerate(entries) for _ in range(round(e.share * BLOCK))]
    if len(block) != BLOCK:
        raise ValueError(f"the shares fill {len(block)} slots of a block of {BLOCK}")
    out: list[int] = []
    while len(out) < arrivals:
        rng.shuffle(block)
        out += block
    return out[:arrivals]


@dataclass(frozen=True)
class Segment:
    """One piece of the main schedule: `sustained` or `burst <n>`, from `start` for
    `seconds`, at `rate` arrivals a second."""

    name: str
    start: float
    seconds: float
    rate: float

    @property
    def end(self) -> float:
        return self.start + self.seconds


def segments(
    sustain_s: float, bursts: Sequence[float], burst_s: float, search_rate: float, burst_rate: float
) -> list[Segment]:
    """The main schedule: the sustained rate with a burst from each offset of `bursts`.
    Bursts that overlap, or one that ends past `sustain_s`, refuse the setup."""
    out: list[Segment] = []
    at = 0.0
    for n, b in enumerate(sorted(bursts), 1):
        if b < at or b + burst_s > sustain_s:
            raise SetupRefused(
                f"the burst at {b:g} s overlaps another or ends past --sustain-s {sustain_s:g}"
            )
        if b > at:
            out.append(Segment(SUSTAINED, at, b - at, search_rate / SEARCH_SHARE))
        out.append(Segment(f"burst {n}", b, burst_s, burst_rate / SEARCH_SHARE))
        at = b + burst_s
    if sustain_s > at:
        out.append(Segment(SUSTAINED, at, sustain_s - at, search_rate / SEARCH_SHARE))
    return out


def short_schedule(parts: Sequence[Segment], search_rate: float) -> str:
    """Why the sustained segments are too short for every bar of the mix to pass, or '':
    an entry's share of their arrivals below the fewest answered calls that bound its
    quantile (`bounded_samples`) leaves the bar unresolved whatever the server does.
    Names the `--sustain-s`, to the minute, that is long enough at `search_rate`."""
    rate = search_rate / SEARCH_SHARE
    arrivals = rate * sum(s.seconds for s in parts if s.name == SUSTAINED)
    need = {
        f"{e.name} p{q * 100:g}": bounded_samples(q) * BLOCK / round(e.share * BLOCK)
        for e in MIX
        for q, _bar in e.bars
    }
    short = [bar for bar, n in need.items() if n > arrivals]
    if not short:
        return ""
    bursts = sum(s.seconds for s in parts if s.name != SUSTAINED)
    enough = math.ceil((max(need.values()) / rate + bursts) / 60) * 60
    return (
        f"the sustained segments' {arrivals:,.0f} arrivals give too few answered calls to "
        f"pass {', '.join(short)}: run --sustain-s {enough} or longer"
    )


def segment_at(parts: Sequence[Segment], due: float) -> str:
    return next((s.name for s in parts if s.start <= due < s.end), parts[-1].name)


# --- transport ----------------------------------------------------------------------------


def mcp_outcome(r: httpx.Response) -> tuple[str, dict[str, Any]]:
    """The outcome of a `tools/call` answer and what it holds: `ok` with the tool's
    structured result; else a 429 or a rate-limit refusal as `refused_429` names it, or
    `<status>:<code>` from the JSON-RPC error's `data` or the tool result's structured
    error (`tool` where it names no status), with that error."""
    if not r.is_success:
        return call_outcome(r), {}
    try:
        body = r.json()
    except ValueError:
        return f"{r.status_code}:not_json", {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        data = error.get("data")
        data = data if isinstance(data, dict) else {}
        return _refusal(data.get("status") or "rpc", data.get("code") or error.get("code"), data)
    result = body.get("result") if isinstance(body, dict) else None
    result = result if isinstance(result, dict) else {}
    held = result.get("structuredContent")
    held = held if isinstance(held, dict) else {}
    if result.get("isError"):
        return _refusal(held.get("status") or "tool", held.get("code", ""), held)
    return "ok", held


def _refusal(status: Any, code: Any, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if code == "RATE_LIMITED" or str(status) == "429":
        return refused_429(data.get("tier"), code), data
    return f"{status}:{code}", data


class Consumers:
    """One client per consumer class, each carrying its class's bearer token, with at
    most `max_in_flight` connections (the `sync` class's carries the back-fill), and the
    MCP session of each class that calls a tool. `transport` replaces the network in
    tests."""

    def __init__(
        self,
        run: LoadRun,
        max_in_flight: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        limits = httpx.Limits(max_connections=max_in_flight)
        timeout = httpx.Timeout(REQUEST_TIMEOUT_S)
        self.clients = {
            c: httpx.AsyncClient(
                base_url=run.docs.base_url,
                headers=run.headers[c],
                limits=limits,
                timeout=timeout,
                transport=transport,
            )
            for c in CONSUMERS
        }
        self.sessions: dict[str, str] = {}

    async def __aenter__(self) -> Consumers:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.gather(*(c.aclose() for c in self.clients.values()))

    async def open_sessions(self, entries: Iterable[MixEntry]) -> None:
        """`initialize` once for each class that calls a tool; its session id is sent on
        every call after it. A refused handshake refuses the setup."""
        for consumer in sorted({e.consumer for e in entries if e.tool}):
            hello = {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "bench-load-mix", "version": "1"},
                },
            }
            r = await self.clients[consumer].post("/mcp", json=hello)
            session = r.headers.get("mcp-session-id")
            if r.status_code != 200 or not session:
                raise SetupRefused(f"MCP initialize as {consumer} answered {r.status_code}")
            self.sessions[consumer] = session

    async def send(
        self, consumer: ConsumerClass, op: str, body: dict[str, Any], n: int
    ) -> tuple[str, Any]:
        """One request to `op` (a wire op, or `mcp:<tool>`) as `consumer`: its outcome and
        what its answer holds. An HTTP answer's body is parsed only by a caller that
        needs it: a probe, or a replayed answer's run id."""
        client = self.clients[consumer]
        if op.startswith("mcp:"):
            call = {"name": op.removeprefix("mcp:"), "arguments": body}
            rpc = {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": call}
            r = await client.post(
                "/mcp", json=rpc, headers={"Mcp-Session-Id": self.sessions[consumer]}
            )
            return mcp_outcome(r)
        r = await client.post(f"/v1/{op}", json=body)
        return call_outcome(r), r


def _answer(held: Any) -> dict[str, Any]:
    """The JSON object an answer holds, or {}."""
    if isinstance(held, dict):
        return held
    try:
        body = held.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _at(answer: dict[str, Any], path: str) -> Any:
    """What an answer holds at the dotted `path`, or None."""
    held: Any = answer
    for key in path.split("."):
        held = held.get(key) if isinstance(held, dict) else None
    return held


def token_refused(outcome: str) -> bool:
    """Whether a probe's outcome refuses its token (a 401, a 403, or a tool result's
    refusal of the namespace or the role), which no build would serve."""
    status, _, code = outcome.partition(":")
    return status in ("401", "403") or code in TOKEN_REFUSALS


def not_built(entry: MixEntry, outcome: str, answer: dict[str, Any]) -> str:
    """Why the build that gave `outcome` and `answer` to the entry's probe has not built
    the entry, or ''."""
    if outcome.endswith(":UNKNOWN_OP"):
        return f"the build has no {entry.op}"
    detail = answer.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    refused = {
        str(part)
        for e in detail.get("errors") or []
        if isinstance(e, dict)
        for part in e.get("loc") or []
    } & set(entry.needs)
    if outcome.startswith("422:") and refused:
        return f"the build refuses {', '.join(sorted(refused))}"
    ignored = sorted(set(answer.get("ignored_args") or []) & set(entry.needs))
    if ignored:
        return f"the build ignores {', '.join(ignored)}"
    if outcome != "ok":
        return f"the probe answered {outcome}"
    empty = [f for f in entry.reads if not _at(answer, f)]
    return f"the answer holds no {', '.join(empty)}" if empty else ""


async def probe(run: LoadRun, consumers: Consumers, entries: Sequence[MixEntry]) -> dict[str, str]:
    """Each entry's request sent once, at `limit: 1` where it names a limit: the
    entries that are not built, with why. A probe refused for its token, or an MCP
    search addressed to another namespace than the entry's `home`, refuses the setup
    naming the class: a token that cannot read what the entry reads is no missing
    feature."""
    reasons: dict[str, str] = {}
    for n, entry in enumerate(entries):
        body = entry.body(run, run.docs.rng)
        if "limit" in body:
            body["limit"] = 1
        try:
            outcome, held = await consumers.send(entry.consumer, entry.op, body, n)
        except httpx.HTTPError as e:
            reasons[entry.name] = f"the probe failed: {type(e).__name__}"
            continue
        if token_refused(outcome):
            raise SetupRefused(f"the {entry.consumer} token is refused {entry.name}: {outcome}")
        answer = _answer(held)
        if entry.home and outcome == "ok":
            landed = answer.get("namespace_defaulted") or "its own namespace"
            if landed != entry.home:
                raise SetupRefused(
                    f"the {entry.consumer} token's {entry.tool} searches {landed}, not "
                    f"{entry.home}: list {entry.home} first among its namespaces"
                )
        if why := not_built(entry, outcome, answer):
            reasons[entry.name] = why
    return reasons


# --- the run ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """One request sent: its entry (or side stream), class, schedule segment, outcome
    and time; an answer's run id, and whether it was refused for a token bound."""

    entry: str
    consumer: str
    segment: str
    outcome: str
    ms: float
    run_id: str = ""
    bound: bool = False


def bound_refusal(held: Any) -> bool:
    """Whether a refused answer names a token budget or a context bound as its reason or
    code."""
    detail = _answer(held).get("detail")
    if not isinstance(detail, dict):
        return False
    said = {str(detail.get(k, "")).lower() for k in ("reason", "code")}
    return bool(said & set(BOUND_REFUSALS))


@dataclass
class Driven:
    """What the schedule did: every call, each stream's loop, and the spend poller's
    last reading (`spend_cap_at` set once the cap stopped the run, `spend_unread` once
    a failed reading did)."""

    calls: list[Call] = field(default_factory=list)
    loops: dict[str, LoopResult] = field(default_factory=dict)
    spent_usd: float = 0.0
    spend_cap_at: float | None = None
    spend_unread: str = ""
    started: float = 0.0
    ended: float = 0.0


@dataclass(frozen=True)
class Plan:
    """The run's schedules: the main one's segments and the built entries, the side
    streams' rates, the spend cap and the in-flight cap."""

    parts: tuple[Segment, ...]
    entries: tuple[MixEntry, ...]
    peak_rate: float
    backfill_docs_per_s: float
    spend_cap_usd: float
    max_in_flight: int


def spent_since(ch: Any, start: float) -> float:
    """The provider cost the bench org's calls recorded since `start`."""
    return float(
        ch.query(
            "SELECT sum(upstream_cost_usd) FROM loom.agent_events "
            "WHERE org = {org:String} AND ts >= fromUnixTimestamp64Milli({start:Int64})",
            parameters={"org": ds.ORG, "start": int(start * 1000)},
        ).result_rows[0][0]
        or 0
    )


async def poll_spend(
    run: LoadRun, plan: Plan, driven: Driven, stop: asyncio.Event, done: asyncio.Event
) -> None:
    """Read the spend every `SPEND_POLL_S` until `done`, and once more after it; at the
    cap, or at a reading that fails, set `stop`: no send starts after it, and the ones
    in flight finish. A run whose spend cannot be read is not run past its cap."""
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), SPEND_POLL_S)
        except TimeoutError:
            pass
        try:
            driven.spent_usd = await asyncio.to_thread(spent_since, run.docs.ch, driven.started)
        except Exception as e:  # noqa: BLE001 — an unread spend stops the run, not the poller
            driven.spend_unread = f"spend unreadable: {type(e).__name__}: {str(e)[:200]}"
            stop.set()
            return
        if driven.spent_usd >= plan.spend_cap_usd and driven.spend_cap_at is None:
            driven.spend_cap_at = driven.spent_usd
            stop.set()


async def drive(run: LoadRun, plan: Plan, consumers: Consumers, rng: random.Random) -> Driven:
    """The main schedule, the peak namespace's searches and the back-fill (on the `sync`
    client), started together, each with at most `plan.max_in_flight` sends in flight,
    and the spend poller beside them. The schedule's and the peak's bodies are drawn
    before the start and the back-fill's in threads, so drawing one delays no send."""
    parts = plan.parts
    span = parts[-1].end
    every = schedule([(s.seconds, s.rate) for s in parts])
    built = {e.name for e in plan.entries}
    main = [
        (t, MIX[k])
        for t, k in zip(every, slots(MIX, len(every), rng), strict=True)
        if MIX[k].name in built
    ]
    bodies = [entry.body(run, rng) for _t, entry in main]
    peak_times = schedule([(span, plan.peak_rate)])
    peak_bodies = [_search(NS_PEAK, ds.query_text(rng)) for _ in peak_times]
    driven = Driven(started=time.time())
    stop, done = asyncio.Event(), asyncio.Event()

    async def send_main(i: int) -> None:
        due, entry = main[i]
        segment = segment_at(parts, due)
        t = time.perf_counter()
        try:
            outcome, held = await consumers.send(entry.consumer, entry.op, bodies[i], i)
        except httpx.HTTPError as e:
            outcome, held = type(e).__name__, None
        ms = (time.perf_counter() - t) * 1000
        run_id, bound = "", False
        if entry.op == "assistant.ask" and held is not None:
            run_id = str(_answer(held).get("run_id") or "") if outcome == "ok" else ""
            bound = outcome != "ok" and bound_refusal(held)
        driven.calls.append(Call(entry.name, entry.consumer, segment, outcome, ms, run_id, bound))

    async def send_peak(i: int) -> None:
        t = time.perf_counter()
        try:
            outcome, _held = await consumers.send("peak", "search.query", peak_bodies[i], i)
        except httpx.HTTPError as e:
            outcome = type(e).__name__
        driven.calls.append(Call("peak", "peak", "peak", outcome, (time.perf_counter() - t) * 1000))

    def wrote(outcome: str, ms: float) -> None:
        driven.calls.append(Call("backfill", "sync", "backfill", outcome, ms))

    cap = plan.max_in_flight
    poller = asyncio.create_task(poll_spend(run, plan, driven, stop, done))
    try:
        loops = await asyncio.gather(
            open_loop_at([t for t, _e in main], cap, send_main, span_s=span, stop=stop),
            open_loop_at(peak_times, cap, send_peak, span_s=span, stop=stop),
            ds.backfill_writer(
                consumers.clients["sync"],
                rng,
                plan.backfill_docs_per_s,
                span,
                batch=BACKFILL_BATCH,
                answered=wrote,
                stop=stop,
                max_in_flight=cap,
            ),
        )
    finally:
        done.set()
        await poller
    driven.ended = time.time()
    driven.loops = dict(zip(("main", "peak", "backfill"), loops, strict=True))
    return driven


# --- verdicts -----------------------------------------------------------------------------


def _ms(values: Sequence[float], q: float) -> float:
    return round(_pct(list(values), q), 1)


@dataclass(frozen=True)
class EntryReport:
    """An entry's row: its calls and answers, its latency over the sustained segments'
    answered calls, every outcome, and its verdict."""

    name: str
    op: str
    consumer: str
    calls: int
    ok: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    outcomes: dict[str, int]
    verdict: str
    reason: str


def _is_error(outcome: str) -> bool:
    return outcome != "ok" and not outcome.startswith("429:")


def judge_entry(entry: MixEntry, calls: Sequence[Call], withheld: str = "") -> EntryReport:
    """The entry's row. Each bar is judged by `bar_verdict` on the answered calls of the
    sustained segments, and the worst is the row's; more than `ERROR_SHARE` of its calls
    failing other than by a 429 fails it. `withheld` (the entry is not built) withholds
    it."""
    ok = [c.ms for c in calls if c.outcome == "ok" and c.segment == SUSTAINED]
    errors = sum(_is_error(c.outcome) for c in calls)
    judged = [bar_verdict(ok, q, bar) for q, bar in entry.bars]
    if calls and errors > ERROR_SHARE * len(calls):
        judged.append(("fail", f"errors {errors / len(calls):.1%}"))
    if not calls:
        judged.append(("withheld", "no call was sent"))
    if withheld:
        judged = [("withheld", withheld)]
    verdict = worst(v for v, _r in judged)
    return EntryReport(
        entry.name,
        entry.op,
        entry.consumer,
        len(calls),
        sum(c.outcome == "ok" for c in calls),
        _ms(ok, 0.50),
        _ms(ok, 0.95),
        _ms(ok, 0.99),
        dict(Counter(c.outcome for c in calls)),
        verdict,
        "; ".join(r for v, r in judged if v == verdict) or "every bar holds",
    )


def _row(verdict: Verdict, reason: str, **figures: Any) -> dict[str, Any]:
    return {"verdict": verdict, "reason": reason, **figures}


def rate_row(parts: Sequence[Segment], loops: dict[str, LoopResult]) -> dict[str, Any]:
    """Each segment's and side stream's start, seconds, scheduled and achieved rates,
    dispatch lag and skipped sends; a segment more than 5% below its schedule withholds
    the run."""
    measured = [(s.name, s.start, loops["main"].window(s.start, s.end)) for s in parts]
    measured += [(name, 0.0, loops[name]) for name in ("peak", "backfill") if name in loops]
    shown, short = [], []
    for name, start, r in measured:
        why = rate_shortfall(r)
        shown.append(
            {
                "segment": name,
                "start": start,
                "seconds": r.span_s,
                "scheduled_rate": round(r.scheduled_rate, 3),
                "achieved_rate": round(r.achieved_rate, 3),
                "lag_p99_ms": round(r.lag_p99_ms, 1),
                "skipped": r.skipped,
                "shortfall": why,
            }
        )
        if why:
            short.append(f"{name} {start:g}-{start + r.span_s:g} s: {why}")
    if short:
        return _row("withheld", "; ".join(short), segments=shown)
    return _row("pass", "every segment started its sends on schedule", segments=shown)


def refusals_row(calls: Sequence[Call]) -> dict[str, Any]:
    """429s by tier and consumer class over every stream: any one fails the row."""
    by: dict[str, Counter[str]] = defaultdict(Counter)
    for c in calls:
        if c.outcome.startswith("429:"):
            by[c.outcome.removeprefix("429:")][c.consumer] += 1
    total = sum(sum(n.values()) for n in by.values())
    tiers = {tier: dict(n) for tier, n in sorted(by.items())}
    if total:
        return _row("fail", f"{total} requests were refused with a 429", by_tier=tiers)
    return _row("pass", "no request was refused with a 429", by_tier=tiers)


def answers_row(
    calls: Sequence[Call], tokens: dict[str, int], logged_refusals: int, built: bool
) -> dict[str, Any]:
    """Tokens per answer at p50, p95 and p99 over the replayed answers' runs, and the
    answers refused for a token budget or context bound, counted from the answers and
    from the event ledger: any one fails the row."""
    asked = [c for c in calls if c.entry == "assistant.ask"]
    answered: list[float] = sorted(tokens.values())
    refused = sum(c.bound for c in asked)
    figures = {
        "replayed": len(asked),
        "answered": len(answered),
        "tokens_p50": _pct(answered, 0.50),
        "tokens_p95": _pct(answered, 0.95),
        "tokens_p99": _pct(answered, 0.99),
        "bound_refusals": {"answers": refused, "events": logged_refusals},
    }
    if not built:
        return _row("withheld", "assistant.ask is not built", **figures)
    if refused or logged_refusals:
        n = max(refused, logged_refusals)
        return _row("fail", f"{n} answers were refused for a token bound", **figures)
    if not answered:
        return _row("withheld", "no replayed answer recorded its tokens", **figures)
    return _row("pass", "no replayed answer was refused for a token bound", **figures)


def group_row(name: RunRow, reports: Sequence[EntryReport]) -> dict[str, Any]:
    """The worst verdict of the entries that count toward `name`, naming them."""
    rows = [r for r in reports if MIX_BY_NAME[r.name].row == name]
    verdict = worst(r.verdict for r in rows)
    named = [f"{r.name}: {r.reason}" for r in rows if r.verdict == verdict]
    return _row(verdict, "; ".join(named), entries=[r.name for r in rows])


def answer_tokens(ch: Any, run_ids: Sequence[str]) -> tuple[dict[str, int], int]:
    """Each replayed answer's run's tokens, and the event ledger's refusals for a token
    bound among those runs."""
    if not run_ids:
        return {}, 0
    rows = ch.query(
        "SELECT run_id, sum(input_tokens) + sum(output_tokens) AS tokens, "
        "countIf(lower(error_code) IN {bounds:Array(String)}) AS bound_refusals "
        "FROM loom.agent_events WHERE org = {org:String} AND run_id IN {runs:Array(String)} "
        "GROUP BY run_id",
        parameters={"org": ds.ORG, "runs": list(run_ids), "bounds": list(BOUND_REFUSALS)},
    ).result_rows
    return {str(r[0]): int(r[1]) for r in rows}, sum(int(r[2]) for r in rows)


def stream_report(calls: Sequence[Call]) -> dict[str, Any]:
    """A side stream's or a burst's calls, answers, latency and outcomes, with no bar."""
    ok = [c.ms for c in calls if c.outcome == "ok"]
    return {
        "calls": len(calls),
        "ok": len(ok),
        "p50_ms": _ms(ok, 0.50),
        "p95_ms": _ms(ok, 0.95),
        "p99_ms": _ms(ok, 0.99),
        "outcomes": dict(Counter(c.outcome for c in calls)),
    }


def judge(
    plan: Plan,
    driven: Driven,
    unbuilt: dict[str, str],
    tokens: dict[str, int],
    logged_refusals: int,
    keep: Callable[[str, Any], None],
) -> Verdict:
    """Every row, each passed to `keep` once judged, then the run's verdict, the worst
    row's. A rate shortfall, the spend cap or an unread spend makes no row evidence: every
    row is withheld with it."""
    calls = driven.calls
    by_entry: dict[str, list[Call]] = defaultdict(list)
    for c in calls:
        by_entry[c.entry].append(c)
    reports = [judge_entry(e, by_entry[e.name], unbuilt.get(e.name, "")) for e in MIX]
    rows: dict[str, dict[str, Any]] = {
        "rate": rate_row(plan.parts, driven.loops),
        "refusals": refusals_row(calls),
        "answers": answers_row(calls, tokens, logged_refusals, "assistant.ask" not in unbuilt),
        **{name: group_row(name, reports) for name in GROUP_ROWS},
    }
    withheld_by = []
    if driven.spend_cap_at is not None:
        withheld_by.append(f"spend cap reached at ${driven.spend_cap_at:.2f}")
    if driven.spend_unread:
        withheld_by.append(driven.spend_unread)
    if rows["rate"]["verdict"] == "withheld":
        withheld_by.append(rows["rate"]["reason"])
    judged = {f"entries.{r.name}": asdict(r) for r in reports}
    judged.update({f"rows.{name}": row for name, row in rows.items()})
    for path, row in judged.items():
        if withheld_by:
            row.update(verdict="withheld", reason="; ".join(withheld_by))
        keep(path, row)
    for burst in sorted({s.name for s in plan.parts if s.name != SUSTAINED}):
        keep(f"bursts.{burst}", stream_report([c for c in calls if c.segment == burst]))
    for side in STREAM_OPS:
        keep(f"streams.{side}", stream_report(by_entry[side]))
    if unbuilt:
        withheld_by.append(f"not built: {', '.join(sorted(unbuilt))}")
    run = worst(row["verdict"] for row in judged.values())
    keep("verdict", {"verdict": run, "reasons": withheld_by})
    return run


def withhold_all(reason: str, keep: Callable[[str, Any], None]) -> Verdict:
    """Every entry and run row withheld with `reason`, nothing measured."""
    for e in MIX:
        keep(f"entries.{e.name}", _row("withheld", reason, op=e.op, consumer=e.consumer))
    for name in RUN_ROWS:
        keep(f"rows.{name}", _row("withheld", reason))
    keep("verdict", {"verdict": "withheld", "reasons": [reason]})
    return "withheld"


# --- setup --------------------------------------------------------------------------------


def read_tokens(path: Path) -> dict[str, str]:
    """`--tokens`: one bearer token per consumer class and the admin's."""
    try:
        tokens = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a tokens file: {e}") from e
    if not isinstance(tokens, dict):
        raise SetupRefused(f"{path} is not a JSON object of tokens")
    missing = [k for k in TOKEN_KEYS if not isinstance(tokens.get(k), str) or not tokens[k]]
    if missing:
        raise SetupRefused(f"{path} names no token for {', '.join(missing)}")
    return {k: tokens[k] for k in TOKEN_KEYS}


@dataclass(frozen=True)
class LimitRow:
    """One `--limits` row: an override of the org's or a bench namespace's bucket."""

    scope: str  # "org", or the name of the bench namespace a role names
    op_class: str
    capacity: float
    rate: float

    def key(self) -> dict[str, str]:
        return {"org": ds.ORG} if self.scope == "org" else {"namespace": self.scope}


def read_limits(path: Path) -> list[LimitRow]:
    """`--limits`: a JSON list of `{scope, op_class, capacity, rate}`, `scope` either
    `org` or `namespace:<role>` with a role of `LIMIT_ROLES`."""
    try:
        rows = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a limits file: {e}") from e
    out: list[LimitRow] = []
    for row in rows if isinstance(rows, list) else [rows]:
        try:
            scope = str(row["scope"])
            role = scope.removeprefix("namespace:")
            if scope != "org" and (role == scope or role not in LIMIT_ROLES):
                raise ValueError(
                    f"scope {scope!r} is not org or namespace:<{'|'.join(LIMIT_ROLES)}>"
                )
            out.append(
                LimitRow(
                    "org" if scope == "org" else LIMIT_ROLES[role],
                    str(row["op_class"]),
                    float(row["capacity"]),
                    float(row["rate"]),
                )
            )
        except (KeyError, TypeError, ValueError) as e:
            raise SetupRefused(f"{path}: {row!r} is not a limits row: {e}") from e
    return out


def read_questions(path: Path | None, rng: random.Random, n: int = 200) -> list[dict[str, Any]]:
    """`--questions` (JSONL of `{question, history?}`), or `n` built from the corpus's
    query words."""
    if path is None:
        return [
            {"question": f"What do the documents say about {ds.query_text(rng, 3)}?"}
            for _ in range(n)
        ]
    try:
        lines = path.read_text().splitlines()
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a questions file: {e}") from e
    out = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            q = json.loads(line)
        except ValueError as e:
            raise SetupRefused(f"{path}:{lineno} is not JSON: {e}") from e
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            raise SetupRefused(f"{path}:{lineno}: {line[:80]!r} is not {{question, history?}}")
        out.append({k: q[k] for k in ("question", "history") if k in q})
    if not out:
        raise SetupRefused(f"{path} holds no question")
    return out


def check_tokens(base_url: str, headers: dict[str, dict[str, str]]) -> None:
    """Each consumer class's token answers `knowledge.list` on each namespace it reads."""
    with httpx.Client(base_url=base_url, timeout=60) as http:
        for consumer in CONSUMERS:
            for ns in CLASS_NAMESPACES[consumer]:
                r = http.post(
                    "/v1/knowledge.list",
                    json={"org": ds.ORG, "namespace": ns, "limit": 1},
                    headers=headers[consumer],
                )
                if r.status_code != 200:
                    raise SetupRefused(
                        f"the {consumer} token answered {r.status_code} on knowledge.list in "
                        f"{ns}: {r.text[:200]}"
                    )


def apply_limits(
    base_url: str, admin: dict[str, str], rows: Sequence[LimitRow], applied: list[LimitRow]
) -> None:
    """Install each row through `admin/ratelimit.set`, appending it to `applied` once set,
    so that the caller clears exactly those."""
    with httpx.Client(base_url=base_url, timeout=60, headers=admin) as http:
        for row in rows:
            body = {**row.key(), "op_class": row.op_class, "capacity": row.capacity}
            r = http.post("/v1/admin/ratelimit.set", json={**body, "rate": row.rate})
            if r.status_code != 200:
                raise SetupRefused(f"ratelimit.set {body} answered {r.status_code}: {r.text[:200]}")
            applied.append(row)


def clear_limits(base_url: str, admin: dict[str, str], applied: Sequence[LimitRow]) -> None:
    """Clear exactly the overrides the run set; a key left set is printed."""
    with httpx.Client(base_url=base_url, timeout=60, headers=admin) as http:
        for row in applied:
            body = {**row.key(), "op_class": row.op_class, "clear": True}
            try:
                r = http.post("/v1/admin/ratelimit.set", json=body)
                left = "" if r.status_code == 200 else f"{r.status_code}: {r.text[:200]}"
            except httpx.HTTPError as e:
                left = type(e).__name__
            if left:
                print(f"the override {body} is still set ({left}): clear it by hand", flush=True)


def limits_record(applied: Sequence[LimitRow]) -> Any:
    """What the report says of the limits: `defaults`, or the overrides beside the
    defaults of the op classes they name."""
    from server.core.ratelimit import DEFAULT_LIMITS, DEFAULT_ORG_LIMITS

    if not applied:
        return "defaults"

    def limit(table: dict[str, Any], op_class: str) -> dict[str, float]:
        d = table.get(op_class, table["default"])
        return {"capacity": d.capacity, "rate": d.rate}

    classes = sorted({r.op_class for r in applied})
    return {
        "overrides": [asdict(r) for r in applied],
        "namespace_defaults": {c: limit(DEFAULT_LIMITS, c) for c in classes},
        "org_defaults": {c: limit(DEFAULT_ORG_LIMITS, c) for c in classes},
    }


def mirror_reader(run: LoadRun, mirror_rows: int) -> tuple[Any, cf.Reader] | str:
    """The grouped mirror the permissioned search reads, installed unless an earlier run
    left it, and its reader of a tenth, whose directory row and the mirror's listing are
    written: or why the mirror cannot be served. The listing is written here, before the
    probe, since `Listing` refreshes it in a thread of its own that the probe would race:
    a mirror with no listing, or one older than the server's stale bound, admits no
    reader."""
    from bench.documents_scale_remedy import (
        install_mirror,
        refresh_listing,
        served_store,
        with_server_client,
        write_principals,
    )

    if refused := served_store(run.docs):
        return refused
    # The permissioned leg's own generated corpus, so a mirror it left is read as it is.
    spec = cf.random_corpus(EMBED_MODEL, EMBED_DIM, mirror_rows, ds.Permissioned().queries)
    cf.stage(run.docs.ch, spec)
    mirror = install_mirror(run.docs.ch, MIRROR_KIND, mirror_rows, spec)
    reader = next(r for r in cf.layout(MIRROR_KIND)[1] if r.name == MIRROR_READER)
    write_principals(run.docs.ch, mirror, [reader])
    with_server_client(lambda server: refresh_listing(server, mirror, [reader]))
    return mirror, reader


def _print_row(name: str, row: dict[str, Any]) -> None:
    figures = ""
    if "p95_ms" in row:
        figures = f" ({row['ok']}/{row['calls']} answered, p95 {row['p95_ms']} ms)"
    print(f"{name}: {row['verdict']}{figures} — {row['reason']}", flush=True)


def run_load(args: argparse.Namespace) -> int:
    """The `load-mix` leg, from its parsed arguments: the exit status."""
    env = _env(args.env)
    base_url = args.base_url or env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SetupRefused("no server: pass --base-url or set LOOM_BASE_URL")
    tokens = read_tokens(args.tokens)
    limits = read_limits(args.limits) if args.limits else []
    rng = random.Random(args.seed)
    questions = read_questions(args.questions, rng)
    parts = tuple(
        segments(args.sustain_s, args.bursts, args.burst_s, args.search_rate, args.burst_rate)
    )
    if short := short_schedule(parts, args.search_rate):
        raise SetupRefused(short)
    shape = ds.SIZES[args.size]
    out = args.out or f"bench/out/documents_scale/load-mix-{shape.name}.json"
    result: dict[str, Any] = {"size": shape.name, "server": ds.free_server(base_url)}
    result["host"] = {"cores": os.cpu_count(), "load_1m": round(os.getloadavg()[0], 1)}

    def keep(path: str, value: Any) -> None:
        section, _, name = path.partition(".")
        if name:
            result.setdefault(section, {})[name] = value
        else:
            result[section] = value
        _save(out, result)
        if isinstance(value, dict) and "verdict" in value and "reason" in value:
            _print_row(path, value)

    if not ds.auth_on(base_url):
        withhold_all(AUTH_OFF, keep)
        return 3
    ch = ch_client(env)
    ds.own_document_stores(ch)
    result["load"] = ds.ensure_loaded(ch, shape) or {}
    headers = {k: {"Authorization": f"Bearer {t}"} for k, t in tokens.items()}
    docs = ds.Run(
        base_url,
        env,
        ch,
        shape,
        args.sustain_s,
        rng,
        result["load"],
        ds.Tokens(ops=headers["bot"], admin=headers["admin"]),
    )
    run = LoadRun(docs, headers, questions)
    plan = Plan(
        parts,
        MIX,
        args.peak_rate,
        args.backfill_docs_per_hour / 3600,
        args.spend_cap_usd,
        args.max_in_flight,
    )
    check_tokens(base_url, headers)
    ds.serves_loaded_store(base_url, headers["bot"])
    mirrored = mirror_reader(run, args.mirror_rows)
    applied: list[LimitRow] = []
    try:
        apply_limits(base_url, headers["admin"], limits, applied)
        result["limits"] = limits_record(applied)
        verdict = asyncio.run(_measure(run, plan, mirrored, keep))
    finally:
        clear_limits(base_url, headers["admin"], applied)
    print(f"load-mix --size {shape.name}: {verdict}; wrote {out}")
    return {"pass": 0, "withheld": 3}.get(verdict, 1)


async def _measure(
    run: LoadRun,
    plan: Plan,
    mirrored: tuple[Any, cf.Reader] | str,
    keep: Callable[[str, Any], None],
) -> Verdict:
    """Probe, drive and judge, with the mirror's listing kept fresh throughout."""
    from bench.documents_scale_remedy import Listing

    listing = nullcontext() if isinstance(mirrored, str) else Listing(mirrored[0], [mirrored[1]])
    with listing:
        async with Consumers(run, plan.max_in_flight) as consumers:
            await consumers.open_sessions(MIX)
            unbuilt = await probe(run, consumers, MIX)
            if isinstance(mirrored, str):
                unbuilt["search.permissioned"] = mirrored
            keep("not_built", unbuilt)
            built = tuple(e for e in MIX if e.name not in unbuilt)
            driven = await drive(run, replace(plan, entries=built), consumers, run.docs.rng)
    ch = run.docs.ch
    flush_logs(ch, log="query_log")
    calls_by_op = Counter(
        STREAM_OPS[c.entry] if c.entry in STREAM_OPS else MIX_BY_NAME[c.entry].wire_op
        for c in driven.calls
    )
    keep(
        "statements",
        {
            op: op_reads(ch, op, driven.started, driven.ended, n)
            for op, n in sorted(calls_by_op.items())
        },
    )
    keep("spend", {"usd": round(driven.spent_usd, 2), "cap_usd": plan.spend_cap_usd})
    tokens, logged = answer_tokens(ch, [c.run_id for c in driven.calls if c.run_id])
    return judge(plan, driven, unbuilt, tokens, logged, keep)


def _offsets(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--size", choices=tuple(ds.SIZES), required=True)
    p.add_argument(
        "--tokens",
        type=Path,
        required=True,
        help=f"a JSON object of one bearer token each: {', '.join(TOKEN_KEYS)}",
    )
    p.add_argument(
        "--limits",
        type=Path,
        help="a JSON list of {scope: org | namespace:<role>, op_class, capacity, rate} "
        f"overrides set for the run and cleared after it; roles: {', '.join(LIMIT_ROLES)}",
    )
    p.add_argument(
        "--spend-cap-usd",
        type=float,
        required=True,
        help="the provider spend at which no further request starts",
    )
    p.add_argument("--search-rate", type=float, default=3.0, help="searches a second, sustained")
    p.add_argument("--burst-rate", type=float, default=10.0, help="searches a second in a burst")
    p.add_argument(
        "--sustain-s",
        type=float,
        default=2400,
        help="the main schedule's seconds: by default the shortest, to the minute, whose "
        "sustained segments give every bar enough answered calls to pass at the default rates",
    )
    p.add_argument("--burst-s", type=float, default=60, help="the seconds of each burst")
    p.add_argument(
        "--bursts", type=_offsets, default=[600.0, 1200.0], help="each burst's start offset (s)"
    )
    p.add_argument(
        "--peak-rate", type=float, default=3.0, help="searches a second on the peak namespace"
    )
    p.add_argument(
        "--backfill-docs-per-hour", type=float, default=100_000, help="the back-fill's rate"
    )
    p.add_argument("--questions", type=Path, help="JSONL of {question, history?} to replay")
    p.add_argument(
        "--mirror-rows",
        type=int,
        default=ds.TARGET_ROWS,
        help="rows of the mirror the permissioned search reads",
    )
    p.add_argument(
        "--max-in-flight",
        type=int,
        default=512,
        help="requests in flight in each stream: the main schedule, the peak searches and "
        "the back-fill; a send due while that many run is skipped and counted",
    )
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--env", default=".env")
    p.add_argument("--base-url", help="the server under test; default: LOOM_BASE_URL")
    p.add_argument("--out", help="default: bench/out/documents_scale/load-mix-<size>.json")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run_load(args)
    except SetupRefused as e:
        print(f"setup refused: {e}", file=sys.stderr)
        return 2
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        # A documents-scale helper that refuses the server or the store says why.
        print(f"setup refused: {e.code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
