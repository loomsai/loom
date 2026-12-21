"""The `analyst-isolation` leg of `bench/documents_scale.py`: with `insights.query`
saturating the analyst compute (`LOOM_CH_ANALYST_HOST`), the knowledge leg holds its
latency bars, and no analyst statement runs on the serving compute.

The leg loads `scale_load`'s memory versions once (four `scale-z…` orgs, 20,000,000
keys, no vectors), measures the semantic search case at one and ten a second, then
measures it again while one thread for each statement an org may run at once loops
`insights.query` over each org's largest namespace. It reads `system.query_log` of every
replica of the serving compute (`--serving-ch-url`) and of the analyst compute
(`--analyst-ch-url`): one URL reaches every replica of its cluster `default`, as each
compute of a ClickHouse Cloud service names its own, and a server with no such cluster
takes one URL per node.

Bars, at both rates: the search's p95 at most 1,500 ms and its p99 at most 3,000 ms, no
failed search, and no statement of the analyst user on a serving replica. A run with no
such statement whose analyst statements kept the analyst compute below 90% of
`ch_analysis_max_concurrent` busy is "not built": it measured no saturating load. A
statement cut at a cap held the compute until then, so it counts toward that share, and
the row counts the analyst statements' ClickHouse error codes.
"""

from __future__ import annotations

import argparse
import threading
import time
from collections import Counter
from typing import Any

import httpx

from bench import documents_scale as ds
from bench.scale_load import flush_logs, load_ch

ORGS = 4
SEED_ROWS = 20_000_000
ANALYST = "loom_analyst"
# The cluster a compute's replicas form: its endpoint hands each statement to one of them,
# so the query log of the replica that answers a read misses the others' statements.
CLUSTER = "default"
CLUSTER_DOESNT_EXIST = 701
# A GROUP BY over a namespace's memory rows (one per identity and key, its current
# version): on the largest namespace's 8.6 million keys, a few seconds and well under a
# gigabyte at the default caps. A per-key aggregate state, such as uniqExact, makes it
# run past the default 10 s cap.
ANALYST_SQL = (
    "SELECT memory_key, count() AS copies, max(updated_at) AS last_update "
    "FROM memory GROUP BY memory_key ORDER BY copies DESC"
)
P95_MS = 1500
P99_MS = 3000
SATURATED_SHARE = 0.9


def _setting(run: ds.Run, name: str) -> str:
    """The value the server under test holds for `name`, '' for a setting it lacks."""
    r = httpx.post(
        f"{run.base_url}/v1/admin/settings.list",
        json={"prefix": name},
        timeout=30,
        headers=run.tokens.admin,
    )
    r.raise_for_status()
    return next((str(s["value"]) for s in r.json()["settings"] if s["name"] == name), "")


def not_built(run: ds.Run) -> str:
    """Why the deployment cannot run the leg, or ''; it writes nothing."""
    if not run.serving_ch or not run.analyst_ch:
        return "needs --serving-ch-url and --analyst-ch-url"
    if not _setting(run, "ch_analyst_host"):
        return "the server runs insights.query on its serving compute (ch_analyst_host is empty)"
    r = httpx.post(
        f"{run.base_url}/v1/insights.query",
        json={"org": ds.ORG, "namespace": ds.NS_A, "sql": "SELECT 1"},
        timeout=120,
        headers=run.tokens.ops,
    )
    if r.status_code != 200:
        return f"insights.query answered {r.status_code}: {r.text[:200]}"
    return ""


def seed(run: ds.Run) -> list[tuple[str, str]]:
    """Each zipf org's largest namespace, loading the versions first when none is there."""
    loaded = run.ch.query(
        "SELECT count() FROM loom.memory WHERE startsWith(org, 'scale-z')"
    ).result_rows[0][0]
    if not loaded:
        args = argparse.Namespace(shape="zipf", rows=SEED_ROWS, offset=0, tenants=ORGS)
        args.orgs, args.months, args.agents, args.users, args.versions = ORGS, 12, 1, 0, 0
        args.batch, args.min_free_gb = 250_000, 15.0
        load_ch(args, run.ch, vectors=False)
    rows = run.ch.query(
        "SELECT org, namespace FROM loom.memory WHERE startsWith(org, 'scale-z') "
        "GROUP BY org, namespace ORDER BY count() DESC LIMIT 1 BY org LIMIT {n:UInt32}",
        parameters={"n": ORGS},
    ).result_rows
    return [(str(org), str(ns)) for org, ns in rows]


def _loop(run: ds.Run, org: str, ns: str, stop: threading.Event, answers: Counter[str]) -> None:
    """insights.query over one namespace, again and again until `stop`."""
    body = {"org": org, "namespace": ns, "sql": ANALYST_SQL, "limit": 50}
    # A viewer of the org, whose namespaces insights.query reads.
    headers = ds.bearer(org, "viewer") if run.tokens.on else {}
    with httpx.Client(base_url=run.base_url, timeout=120, headers=headers) as http:
        while not stop.is_set():
            try:
                r = http.post("/v1/insights.query", json=body)
            except httpx.HTTPError as e:
                answers[type(e).__name__] += 1
                stop.wait(1)  # a refused connection fails at once: no spin
                continue
            answers[str(r.status_code)] += 1
            if r.status_code == 429:
                stop.wait(float(r.headers.get("Retry-After") or 1))


def replica_rows(
    clients: tuple[Any, ...], sql: str, parameters: dict[str, Any]
) -> list[tuple[Any, ...]]:
    """The rows of `sql` over the query log of every replica `clients` reach, flushed
    first, each replica's once however many of them reach it. `sql` names the log
    `{log}` and selects the replica's `hostName()` first, which the rows leave out. A
    server with no cluster `default` reaches itself alone."""
    from clickhouse_connect.driver.exceptions import DatabaseError

    seen: set[str] = set()
    out: list[tuple[Any, ...]] = []
    for ch in clients:
        log = f"clusterAllReplicas('{CLUSTER}', system.query_log)"
        try:
            flush_logs(ch, log="query_log", cluster=CLUSTER)
        except DatabaseError as e:
            if f"Code: {CLUSTER_DOESNT_EXIST}." not in str(e):
                raise
            flush_logs(ch, log="query_log")
            log = "system.query_log"
        rows = ch.query(sql.replace("{log}", log), parameters=parameters).result_rows
        out += [row[1:] for row in rows if row[0] not in seen]
        seen.update(row[0] for row in rows)
    return out


def analyst_load(
    clients: tuple[Any, ...], since: float, until: float
) -> tuple[float, dict[str, int]]:
    """The analyst's statements running at once on average over the window, and the
    ClickHouse error codes of those that failed, counted, over every replica. A statement
    that failed while it ran (a cap cut it) held the compute as one that finished does;
    one refused before it started held nothing."""
    rows = replica_rows(
        clients,
        "SELECT hostName() AS host, exception_code, "
        "sumIf(query_duration_ms, type != 'ExceptionBeforeStart'), count() FROM {log} "
        "WHERE type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart') "
        "AND user = {u:String} "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64}) GROUP BY host, exception_code",
        {"u": ANALYST, "a": int(since * 1e6), "b": int(until * 1e6)},
    )
    busy_ms = 0.0
    failed: Counter[str] = Counter()
    for code, ms, statements in rows:
        busy_ms += float(ms or 0)
        if code:
            failed[str(code)] += int(statements)
    return busy_ms / ((until - since) * 1000), dict(failed)


def serving_statements(clients: tuple[Any, ...], since: float) -> int:
    """The analyst's statements on the serving replicas since `since`, each counted once
    (a finished statement logs a start row and an end row)."""
    rows = replica_rows(
        clients,
        "SELECT hostName() AS host, uniqExact(query_id) FROM {log} WHERE user = {u:String} "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY host",
        {"u": ANALYST, "a": int(since * 1e6)},
    )
    return sum(int(statements) for (statements,) in rows)


def misses(rate: float, measured: dict[str, Any]) -> list[str]:
    """What one loaded rate misses of the knowledge leg's bars."""
    out = [
        f"at {rate:g} a second: {name} {measured[key]} ms is over {bar:,} ms"
        for name, key, bar in (("p95", "p95_ms", P95_MS), ("p99", "p99_ms", P99_MS))
        if measured[key] > bar
    ]
    if measured["failed"]:
        out.append(f"at {rate:g} a second: searches failed: {measured['failed']}")
    return out


def analyst_isolation(run: ds.Run, keep: ds.Keep) -> dict[str, Any]:
    """The knowledge leg at one and ten a second with insights.query saturating the
    analyst compute, against its bars, and no analyst statement on the serving compute."""
    if reason := not_built(run):
        return {"not_built": reason}
    namespaces = seed(run)
    case = ds.CASES["semantic"][0]
    out: dict[str, Any] = {"baseline": [], "rates": [], "misses": []}
    for rate in ds.RATES:
        out["baseline"].append(ds.measure_case(run, case, rate))
        keep(out)
    per_org = int(_setting(run, "ch_analysis_max_concurrent_per_org") or 1)
    stop = threading.Event()
    answers = [Counter[str]() for _ in range(per_org * len(namespaces))]
    threads = [
        threading.Thread(
            target=_loop, args=(run, org, ns, stop, answers[i * per_org + j]), daemon=True
        )
        for i, (org, ns) in enumerate(namespaces)
        for j in range(per_org)
    ]
    t0 = time.time()
    for t in threads:
        t.start()
    try:
        for rate in ds.RATES:
            measured = ds.measure_case(run, case, rate)
            out["rates"].append(measured)
            out["misses"] += misses(rate, measured)
            keep(out)
    finally:
        stop.set()
        for t in threads:
            t.join()
    t1 = time.time()
    concurrent = int(_setting(run, "ch_analysis_max_concurrent") or 1)
    busy, failed = analyst_load(run.analyst_ch, t0, t1)
    out["analyst"] = {
        "namespaces": [f"{org}/{ns}" for org, ns in namespaces],
        "threads": len(threads),
        "answers": dict(sum(answers, Counter[str]())),
        "failed": failed,
        "busy": round(busy, 2),
        "max_concurrent": concurrent,
    }
    # A leak is a miss whatever the load: statements sent to the serving compute leave the
    # analyst compute idle, so the run would read as not saturating.
    if leaked := serving_statements(run.serving_ch, t0):
        out["misses"].append(f"{leaked} analyst statements ran on the serving compute")
    elif busy < SATURATED_SHARE * concurrent:
        return {**out, "not_built": f"analyst load did not saturate ({busy:.1f} of {concurrent})"}
    return out
