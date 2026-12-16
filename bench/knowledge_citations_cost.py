"""What `knowledge.citations.check` costs at its bounds.

Against a private server and the ClickHouse it writes to, for each scenario: the
client's wall time, the server's `latency_ms` from `loom.agent_events`, and what the
request's statements read (`system.query_log`, joined on the request id that prefixes
each `query_id`). Then, in this process, the longest wait of an event loop while the
compared form of documents at the per-document bound runs in a thread, as the handler
runs it.

ClickHouse reads a cited document together with the granule that holds its key in each
data part that covers it (up to 64 documents a part), so `read MiB` can be many times
the text the check compares. The scenarios show both ends: documents that share a
granule, and one cited document a granule.

It seeds four namespaces of an org of its own in `loom.documents`: 50 documents of
40 KiB, 50 at the 512 KiB bound, 50 that are 1 KiB over it, and 3,200 of 40 KiB, of
which every 64th is cited. The check reads that table alone, so the rows are inserted
directly: `knowledge.add` would chunk and embed 180 MiB that no scenario reads. It
deletes those rows when it ends. Run it only against a ClickHouse you started. Under the
ClickHouse authority it needs no provider.

Under the Postgres authority (the server's `/v1/health` says so) a document's head is a
row in Postgres, which only a write through the server makes, and a check reads the
heads of what it cites. The 200 documents the scenarios cite are then written with
`knowledge.add`, which also chunks them and embeds them with the server's embedder, and
the rest directly. Run it against a server on the fake or a local embedder. Their heads
and chunks stay when the run ends: use stores you will discard.

    PYTHONPATH=$PWD .venv/bin/python bench/knowledge_citations_cost.py \\
        --base-url http://localhost:7777 --calls 100

Calls are paced at the sustained rate of the op's rate-limit class, so a run of 100
calls a scenario takes about 20 minutes.

The ClickHouse target and the signing secret are the ones `server.settings` reads
(`LOOM_CH_*` and `LOOM_JWT_SECRET`, from the environment or `.env`).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import statistics
import time
import uuid
from typing import Any

import clickhouse_connect
import httpx

from bench._http import raise_for_status, retry_after_s
from server.auth import keyring
from server.auth.jwt import mint_token
from server.core.ratelimit import DEFAULT_LIMITS, op_class_for
from server.knowledge.api.models_citations import MAX_DOCUMENT_BYTES
from server.knowledge.domain.citations import compared_text, text_sha256
from server.settings import settings

OP = "knowledge.citations.check"
# Each namespace's document count and size in UTF-8 bytes.
NAMESPACES = {
    "mid": (50, 40 * 1024),
    "big": (50, MAX_DOCUMENT_BYTES),
    "over": (50, MAX_DOCUMENT_BYTES + 1024),
    "wide": (3200, 40 * 1024),
}
# `loom.documents` has 64 rows a granule: every 64th document is in another granule.
GRANULE_ROWS = 64
INSERT_BYTES = 8 * 1024 * 1024
WARM_UP = 3
# Just under the refill of the op's rate-limit class, so no call waits out a 429.
PAUSE_S = 1.05 / DEFAULT_LIMITS[op_class_for(OP)].rate
# A run of a few hundred calls a scenario takes over an hour.
TOKEN_TTL_S = 6 * 3600

Scenario = tuple[str, str, list[dict[str, Any]], dict[str, int]]


def _uri(d: int) -> str:
    return f"doc/{d:05d}"


def _line(namespace: str, d: int, i: int) -> str:
    """One line of a document. It holds characters the canonical form changes (a
    ligature, a no-break space, full-width digits), so NFKC takes its slow path as it
    does on extracted text, and a digest, so the text compresses as prose does."""
    digest = hashlib.sha256(f"{namespace}/{d}/{i}".encode()).hexdigest()
    return (
        f"Line {i} of {namespace}/{d}: the sweep keeps every pinned row \N{EM DASH} see the"
        f" \N{LATIN SMALL LIGATURE FI}eld notes,\N{NO-BREAK SPACE}part"
        f" \N{FULLWIDTH DIGIT ONE}\N{FULLWIDTH DIGIT TWO}, {digest}.\n"
    )


def _quote(namespace: str, d: int, i: int) -> str:
    return f"Line {i} of {namespace}/{d}: the sweep keeps every pinned row"


def _text(namespace: str, d: int, size: int) -> str:
    """A document of exactly `size` UTF-8 bytes: whole lines, then padding."""
    lines: list[str] = []
    used = 0
    while used + (cost := len(_line(namespace, d, len(lines)).encode())) <= size:
        lines.append(_line(namespace, d, len(lines)))
        used += cost
    return "".join(lines) + "x" * (size - used)


def _cited(namespace: str) -> set[int]:
    """The documents of `namespace` that some scenario cites."""
    return {
        int(citation["ref"]["key"].rsplit("/", 1)[1])
        for _, _, citations, _ in _scenarios()
        for citation in citations
        if citation["ref"]["namespace"] == namespace
    }


def _add(writer: httpx.Client, org: str, namespace: str, uri: str, text: str) -> None:
    body = {"org": org, "namespace": namespace, "source_uri": uri, "content": text}
    while True:
        r = writer.post("/v1/knowledge.add", json=body)
        if r.status_code != 429:
            return raise_for_status(r)
        time.sleep(retry_after_s(r))


def _seed(ch: Any, org: str, writer: httpx.Client | None) -> None:
    """Write each namespace's documents. `writer` is set under the Postgres authority,
    where a document's head is a row in Postgres that only a write through the server
    makes: the documents a scenario cites are then written with `knowledge.add`, and
    the rest as rows, since no call reads their heads."""
    names = ["org", "namespace", "source_uri", "content", "content_sha256", "version", "revision"]
    for namespace, (count, size) in NAMESPACES.items():
        through_server = _cited(namespace) if writer else set()
        rows: list[list[Any]] = []
        for d in range(count):
            text = _text(namespace, d, size)
            if writer and d in through_server:
                _add(writer, org, namespace, _uri(d), text)
            else:
                sha = hashlib.sha256(text.encode()).hexdigest()
                rows.append([org, namespace, _uri(d), text, sha, time.time_ns(), 1])
            if rows and (len(rows) * size >= INSERT_BYTES or d == count - 1):
                ch.insert("loom.documents", rows, column_names=names)
                rows = []


def _unseed(ch: Any, org: str) -> None:
    """Delete the documents this run wrote, which are all of its org's."""
    ch.command("DELETE FROM loom.documents WHERE org = {org:String}", parameters={"org": org})


def _form(text: str) -> str:
    """What the handler runs in a thread for one document, less the search for a quote:
    the compared form and its hash."""
    return text_sha256(compared_text(text))


def _scenarios() -> list[Scenario]:
    """Each scenario's name, namespace, citations and the verdict and reason counts it
    must get."""

    def cite(namespace: str, d: int, i: int) -> dict[str, Any]:
        ref = {"namespace": namespace, "key": _uri(d), "version": 1}
        return {"ref": ref, "quote": _quote(namespace, d, i)}

    def one_each(namespace: str, n: int) -> list[dict[str, Any]]:
        return [cite(namespace, d, 7) for d in range(n)]

    # Lines 0, 60, 120 and so on: a 512 KiB document holds over 3,000 lines.
    one_big = [cite("big", 0, 60 * k) for k in range(50)]
    spread = [cite("wide", GRANULE_ROWS // 2 + GRANULE_ROWS * k, 7) for k in range(50)]
    # Two documents at the bound, then 24 of 40 KiB: 1.94 MiB of the request's 2 MiB.
    four = one_each("big", 2) + one_each("mid", 12) + spread[:12] + one_each("over", 24)
    return [
        ("1 citation, one 512 KiB document", "big", one_big[:1], {"found": 1}),
        ("10 citations, one 512 KiB document", "big", one_big[:10], {"found": 10}),
        ("50 citations, one 512 KiB document", "big", one_big, {"found": 50}),
        ("1 citation, one 40 KiB document", "mid", one_each("mid", 1), {"found": 1}),
        (
            "10 citations, 10 adjacent documents of 40 KiB",
            "mid",
            one_each("mid", 10),
            {"found": 10},
        ),
        (
            "50 citations, 50 adjacent documents of 40 KiB",
            "mid",
            one_each("mid", 50),
            {"found": 50},
        ),
        ("50 citations, 50 documents of 40 KiB, one a granule", "wide", spread, {"found": 50}),
        (
            "50 citations, 50 documents of 512 KiB",
            "big",
            one_each("big", 50),
            {"found": 4, "unchecked": 46, "over_budget": 46},
        ),
        (
            "50 citations, 50 documents of 513 KiB",
            "over",
            one_each("over", 50),
            {"unchecked": 50, "too_large": 50},
        ),
        (
            "50 citations, four namespaces, 26 documents read",
            "big",
            four,
            {"found": 26, "unchecked": 24, "too_large": 24},
        ),
    ]


def _call(
    http: httpx.Client, org: str, namespace: str, citations: list[dict[str, Any]]
) -> tuple[float, str, dict[str, int]]:
    """One call: its wall time in ms, its request id, and its non-zero counts."""
    body = {"org": org, "namespace": namespace, "citations": citations}
    while True:
        began = time.perf_counter()
        r = http.post(f"/v1/{OP}", json=body)
        took = (time.perf_counter() - began) * 1000
        if r.status_code == 429:
            time.sleep(retry_after_s(r))
            continue
        raise_for_status(r)
        out = r.json()
        counts = {k: v for k, v in {**out["verdict_counts"], **out["reason_counts"]}.items() if v}
        return took, r.headers["X-Request-Id"], counts


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values) or [float("nan")]
    return ordered[min(len(ordered) - 1, max(0, round(p / 100 * len(ordered)) - 1))]


def _report(ch: Any, org: str, name: str, wall: list[float], ids: list[str]) -> None:
    served = [
        float(r[0])
        for r in ch.query(
            "SELECT latency_ms FROM loom.agent_events"
            " WHERE org = {o:String} AND request_id IN {ids:Array(String)}",
            parameters={"o": org, "ids": ids},
        ).result_rows
    ]
    read = ch.query(
        "SELECT count(), sum(read_rows), sum(read_bytes), max(memory_usage),"
        " sum(query_duration_ms) FROM system.query_log"
        " WHERE type = 'QueryFinish' AND event_date >= yesterday() AND query_kind = 'Select'"
        " AND splitByChar(':', query_id)[1] IN {ids:Array(String)}"
        " GROUP BY splitByChar(':', query_id)[1]",
        parameters={"ids": ids},
    ).result_rows

    def median(at: int) -> float:
        return float(statistics.median(r[at] for r in read)) if read else float("nan")

    print(
        f"| {name} | {_pct(wall, 50):.0f} / {_pct(wall, 99):.0f}"
        f" | {_pct(served, 50):.0f} / {_pct(served, 99):.0f}"
        f" | {median(0):.0f} | {median(1):.0f} | {median(2) / 1024 / 1024:.2f}"
        f" | {max((r[3] for r in read), default=0) / 1024 / 1024:.1f} | {median(4):.0f} |"
    )


async def _loop_wait(texts: list[str], rounds: int) -> tuple[float, float, float]:
    """For each round: the longest gap a 1 ms ticker saw while the compared forms of
    `texts` ran in a thread, one after another; the longest it saw over the same time
    with nothing running; and the time the round took. The median of each over the
    rounds, in ms: a median, so that another process's burst does not set the figure."""
    gap = 0.0
    running = True

    async def ticker() -> None:
        nonlocal gap
        while running:
            began = time.perf_counter()
            await asyncio.sleep(0.001)
            gap = max(gap, (time.perf_counter() - began - 0.001) * 1000)

    task = asyncio.create_task(ticker())
    busy: list[float] = []
    idle: list[float] = []
    took: list[float] = []
    for _ in range(rounds):
        gap = 0.0
        began = time.perf_counter()
        for text in texts:
            await asyncio.to_thread(_form, text)
        spent = time.perf_counter() - began
        busy.append(gap)
        took.append(spent * 1000)
        gap = 0.0
        await asyncio.sleep(spent)
        idle.append(gap)
    running = False
    await task
    return statistics.median(busy), statistics.median(idle), statistics.median(took)


def _run(http: httpx.Client, org: str, calls: int) -> list[tuple[str, list[float], list[str]]]:
    runs = []
    for name, namespace, citations, expected in _scenarios():
        for _ in range(WARM_UP):
            _call(http, org, namespace, citations)
        wall: list[float] = []
        ids: list[str] = []
        for _ in range(calls):
            took, request_id, counts = _call(http, org, namespace, citations)
            if counts != expected:
                raise SystemExit(f"{name}: got {counts}, expected {expected}")
            wall.append(took)
            ids.append(request_id)
            time.sleep(PAUSE_S)
        runs.append((name, wall, ids))
    return runs


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base-url", default="http://localhost:7777")
    parser.add_argument("--calls", type=int, default=100, help="timed calls per scenario")
    args = parser.parse_args()

    keyring.load_for_offline_mint()
    org = f"bench-citations-{uuid.uuid4().hex[:8]}"

    def bearer(role: str) -> dict[str, str]:
        token = mint_token(
            subject="citations-cost-bench",
            org=org,
            namespaces=list(NAMESPACES),
            roles=[role],
            ttl_seconds=TOKEN_TTL_S,
            is_service_account=True,
        )
        return {"Authorization": f"Bearer {token}"}

    authority = httpx.get(f"{args.base_url}/v1/health", timeout=30).json().get("storage_authority")
    writer = (
        httpx.Client(base_url=args.base_url, timeout=600, headers=bearer("writer"))
        if authority == "postgres"
        else None
    )
    ch = clickhouse_connect.get_client(
        host=settings.ch_host,
        port=settings.ch_port,
        username=settings.ch_user,
        password=settings.ch_password,
        database=settings.ch_database,
        secure=settings.ch_port == 8443 if settings.ch_secure is None else settings.ch_secure,
    )
    http = httpx.Client(base_url=args.base_url, timeout=120, headers=bearer("viewer"))
    try:
        _seed(ch, org, writer)
        print(
            f"org {org}, {authority or 'clickhouse'} authority, {args.calls} calls per"
            f" scenario, load average {os.getloadavg()}"
        )
        runs = _run(http, org, args.calls)

        # The ledger and the query log are written behind the answers.
        ch.command("SYSTEM FLUSH LOGS query_log")
        total = len(runs) * (args.calls + WARM_UP)
        for _ in range(60):
            landed = ch.query(
                "SELECT count() FROM loom.agent_events"
                " WHERE org = {o:String} AND operation = {op:String}",
                parameters={"o": org, "op": OP},
            ).result_rows[0][0]
            if landed >= total:
                break
            time.sleep(1)

        print(
            "| scenario | client p50 / p99 ms | server p50 / p99 ms | statements | read_rows"
            " | read MiB | memory MiB, max | statement ms, sum |"
        )
        print("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for name, wall, ids in runs:
            _report(ch, org, name, wall, ids)
    finally:
        _unseed(ch, org)

    texts = [_text("big", d, MAX_DOCUMENT_BYTES) for d in range(4)]
    print("\ncompared form in a thread, medians of 30 rounds in ms:")
    print("  longest loop wait in a round, the same with nothing running, the round")
    for label, batch in (("one 512 KiB document", texts[:1]), ("four, in turn", texts)):
        busy, idle, took = asyncio.run(_loop_wait(batch, 30))
        print(f"  {label}: {busy:.1f}, {idle:.1f}, {took:.1f}")
    print(f"load average {os.getloadavg()}")


if __name__ == "__main__":
    main()
