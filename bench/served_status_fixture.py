"""Seed, check and replay the served-status fixture: a committed memory corpus whose rows
hold every status a search must hide or serve.

`bench/fixtures/served_status/` holds the corpus and two query files. The corpus is an
ordered list of write steps: active rows, run restatements (`duplicate` of a row in the
pool), moved keys (`duplicate` of a destination outside the pool), orphans (moved keys
whose destination was deleted), conflicted pairs, keys superseded from a second session
and proposals. Some duplicates of each kind get a stale mirror: their
`loom.memory_embeddings` row says `active` while `loom.memory` says `duplicate`, the
shape older writes left and the read path still has to hide. No op writes that shape,
so `seed` makes it with one ClickHouse insert.

`queries.json` holds labelled queries (`gold_keys`) for retrieval_recall.py;
`replay_only.json` holds the queries aimed at a row a default read hides with nothing
in its place, all with empty `gold_keys`. A query aimed at a hidden row names it in
`target`, which retrieval_recall ignores.

Subcommands, each one process, sharing state through the `--state` JSON file:

  seed      mint and register a namespace, run the steps, check every status, restamp the
            stale mirrors, check them, and search for each stale-mirror target. Any
            failure erases the namespace and exits 1.
  verify    check the statuses and the dedup counts again (after a replay).
  erase     erase the namespace.
  compare   two retrieval_recall --out files: exit 1 on any query whose `returned`
            lists differ (--write-stable: write the queries that agree, exit 0).
  recall    exit 1 when HEAD's recall, MRR or rank@1 is below BASE's.

Run (needs LOOM_CH_* for the restamp; docs/benchmarks/running.md has the procedure):
    PYTHONPATH=$PWD .venv/bin/python bench/served_status_fixture.py seed \
        --org bench --state /tmp/ssf-m1.json
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from bench._http import apost_json
from bench.bench_namespaces import (
    AsyncPost,
    erase_bench_namespaces,
    register_bench_namespace,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "served_status"
CORPUS = FIXTURE / "corpus.json"
QUERY_FILES = (FIXTURE / "queries.json", FIXTURE / "replay_only.json")

AGENT = "ssf"
ANON = "-"
# Pinned so a deployment's defaults cannot move a verdict.
REGISTER_EXTRA = {"default_conflict_policy": "newest_wins", "conflict_threshold": 0.85}
# The replay's parameters (docs/benchmarks/running.md), used by seed's own searches.
SEARCH_PARAMS = {"reinforcement_weight": 0, "auto_touch": False}
TOP_K = 10
# The Postgres authority projects its rows into ClickHouse after the commit.
WAIT_S = 30.0

_MIRROR_SQL = """
SELECT agent, user_id, session_id, memory_key, toString(status) AS status
FROM loom.memory_embeddings FINAL
WHERE org = {org:String} AND namespace = {ns:String}
  AND memory_key IN {keys:Array(String)}
  AND tombstoned_at IS NULL
"""

# A copy of each duplicate's mirror row saying `active`, one version up, so FINAL keeps
# it whatever order the parts merge in. The filter sits in a subquery: beside the REPLACE,
# `status` in the WHERE would name the replaced value.
_RESTAMP_SQL = """
INSERT INTO loom.memory_embeddings
SELECT * REPLACE ('active' AS status, version + 1 AS version)
FROM (
    SELECT * FROM loom.memory_embeddings FINAL
    WHERE org = {org:String} AND namespace = {ns:String}
      AND (agent, user_id, session_id, memory_key)
          IN {ids:Array(Tuple(String, String, String, String))}
      AND tombstoned_at IS NULL
      AND status = 'duplicate'
)
"""


class SeedFailed(Exception):
    """A check of the seeded copy failed; the message names what."""


def load_steps(path: Path = CORPUS) -> list[dict[str, Any]]:
    return list(json.loads(path.read_text())["steps"])


def load_questions(paths: tuple[Path, ...] = QUERY_FILES) -> list[dict[str, Any]]:
    return [q for p in paths for q in json.loads(p.read_text())["questions"]]


def mint_namespace() -> str:
    return f"ssf-{int(time.time())}-{secrets.token_hex(2)}"


def _session(step: dict[str, Any]) -> str:
    return str(step.get("session_id") or ANON)


def is_orphan(step: dict[str, Any]) -> bool:
    """A moved key whose destination the corpus then deletes."""
    return step["op"] == "move" and step.get("expect_to_status") == "deleted"


def stale_targets(steps: list[dict[str, Any]]) -> tuple[list[list[str]], list[list[str]]]:
    """The stale-mirror rows as [key, session_id]: (those with a live canonical, orphans)."""
    live: list[list[str]] = []
    orphans: list[list[str]] = []
    for s in steps:
        if not s.get("stale_mirror"):
            continue
        row = [s["key"], _session(s)]
        if is_orphan(s):
            orphans.append(row)
        else:
            live.append(row)
    return live, orphans


def orphan_count(steps: list[dict[str, Any]]) -> int:
    return sum(map(is_orphan, steps))


# ---------------------------------------------------------------- writes


async def write_steps(
    post: AsyncPost, org: str, namespace: str, steps: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Run the steps in file order; each written row with its expected final status."""
    rows: dict[tuple[str, str], dict[str, str]] = {}
    for s in steps:
        key, session = s["key"], _session(s)
        ident = {"org": org, "namespace": namespace, "agent": AGENT, "session_id": session}
        if s["op"] == "set":
            body = {**ident, "memory_key": key, "value": s["value"]}
            body["run_id"] = s.get("run_id", ANON)
            if s.get("proposed"):
                body["proposed"] = True
            out = await post("/v1/memory.set", body)
            rows[(key, session)] = _row(key, session, out["memory_id"], s["expect_status"])
        elif s["op"] == "move":
            body = {**ident, "from_key": key, "to_key": s["to_key"], "value": s["value"]}
            out = await post("/v1/memory.move", body)
            rows[(key, session)]["expect_status"] = s["expect_status"]
            to_status = s.get("expect_to_status", "active")
            rows[(s["to_key"], session)] = _row(s["to_key"], session, out["memory_id"], to_status)
        elif s["op"] == "delete":
            await post("/v1/memory.delete", {**ident, "memory_key": key})
        else:
            raise SeedFailed(f"unknown step op {s['op']!r} for {key}")
    return list(rows.values())


def _row(key: str, session: str, memory_id: str, expect: str) -> dict[str, str]:
    return {"key": key, "session_id": session, "memory_id": memory_id, "expect_status": expect}


async def check_statuses(
    post: AsyncPost,
    org: str,
    namespace: str,
    rows: list[dict[str, str]],
    *,
    wait_s: float = WAIT_S,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Wait until memory.statuses gives each row its expected status. memory.statuses
    reads ClickHouse, which holds a Postgres-authority write once it is projected."""
    deadline = time.monotonic() + wait_s
    while True:
        out = await post(
            "/v1/memory.statuses",
            {"org": org, "namespace": namespace, "memory_ids": [r["memory_id"] for r in rows]},
        )
        got = {r["memory_id"]: r["status"] for r in out.get("rows") or []}
        wrong = [
            f"{r['key']} ({r['session_id']}): {got.get(r['memory_id'], 'missing')}, "
            f"expected {r['expect_status']}"
            for r in rows
            if got.get(r["memory_id"]) != r["expect_status"]
        ]
        if not wrong:
            return
        if time.monotonic() >= deadline:
            raise SeedFailed("statuses differ:\n  " + "\n  ".join(wrong))
        await sleep(1.0)


async def check_dedup(
    post: AsyncPost, org: str, namespace: str, *, stale: int, orphans: int
) -> None:
    out = await post(
        "/v1/memory.dedup_collapse", {"org": org, "namespace": namespace, "dry_run": True}
    )
    got = (int(out.get("mirror_stale", -1)), int(out.get("orphans", -1)))
    if got != (stale, orphans):
        raise SeedFailed(
            f"memory.dedup_collapse counts mirror_stale={got[0]} orphans={got[1]}, "
            f"expected {stale} and {orphans}"
        )


# ---------------------------------------------------------------- mirror


def _identity(key: str, session: str) -> tuple[str, str, str, str]:
    return (AGENT, ANON, session, key)


def mirror_statuses(
    ch: Any, org: str, namespace: str, targets: list[list[str]]
) -> dict[tuple[str, str, str, str], str]:
    """The live mirror status of each target identity that has a mirror row."""
    res = ch.query(
        _MIRROR_SQL,
        parameters={"org": org, "ns": namespace, "keys": sorted({k for k, _ in targets})},
    )
    wanted = {_identity(k, s) for k, s in targets}
    out: dict[tuple[str, str, str, str], str] = {}
    for r in res.result_rows:
        rec = dict(zip(res.column_names, r, strict=True))
        ident = (str(rec["agent"]), str(rec["user_id"]), str(rec["session_id"]), rec["memory_key"])
        if ident in wanted:
            out[ident] = str(rec["status"])
    return out


async def restamp_mirrors(
    ch: Any,
    org: str,
    namespace: str,
    targets: list[list[str]],
    *,
    wait_s: float = WAIT_S,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Wait until each target's mirror says `duplicate`, insert its `active` copy, and
    check the copy is the row FINAL reads."""
    if not targets:
        return
    idents = [_identity(k, s) for k, s in targets]
    deadline = time.monotonic() + wait_s
    while True:
        seen = mirror_statuses(ch, org, namespace, targets)
        waiting = [i for i in idents if seen.get(i) != "duplicate"]
        if not waiting:
            break
        if time.monotonic() >= deadline:
            raise SeedFailed(
                "mirror rows never said duplicate: "
                + ", ".join(f"{i[3]} ({seen.get(i, 'missing')})" for i in waiting)
            )
        await sleep(1.0)
    ch.command(
        _RESTAMP_SQL,
        parameters={"org": org, "ns": namespace, "ids": idents},
    )
    seen = mirror_statuses(ch, org, namespace, targets)
    still = [i for i in idents if seen.get(i) != "active"]
    if still:
        raise SeedFailed(
            "restamped mirror rows do not read active: "
            + ", ".join(f"{i[3]} ({seen.get(i, 'missing')})" for i in still)
        )


# ---------------------------------------------------------------- searches


async def search(
    post: AsyncPost, org: str, namespace: str, query: str, **extra: Any
) -> list[dict[str, Any]]:
    body = {
        "org": org,
        "namespace": namespace,
        "namespace_scope": "this",
        "query": query,
        "top_k": TOP_K,
        **SEARCH_PARAMS,
        **extra,
    }
    out = await post("/v1/memory.search", body)
    return list(out.get("results") or [])


async def check_searches(
    post: AsyncPost,
    org: str,
    namespace: str,
    questions: list[dict[str, Any]],
    live: list[list[str]],
    orphans: list[list[str]],
    moved: set[str],
) -> None:
    """A moved key's query is answered by a seated canonical naming it in
    `resolved_from`; an orphan's query never names it by default and returns it under
    `include_duplicates`."""
    live_keys, orphan_keys = {k for k, _ in live}, {k for k, _ in orphans}
    failures: list[str] = []
    for q in questions:
        target = q.get("target", "")
        if target in live_keys and target in moved:
            hits = await search(post, org, namespace, q["query"])
            if not any(h.get("resolved_from") == target for h in hits):
                failures.append(f"{q['query']!r}: no hit seated for {target}")
        elif target in orphan_keys:
            hits = await search(post, org, namespace, q["query"])
            if any(target in (h.get("memory_key"), h.get("resolved_from")) for h in hits):
                failures.append(f"{q['query']!r}: the orphan {target} was served")
            hits = await search(post, org, namespace, q["query"], include_duplicates=True)
            if not any(h.get("memory_key") == target for h in hits):
                failures.append(f"{q['query']!r}: {target} missing under include_duplicates")
    if failures:
        raise SeedFailed("searches differ:\n  " + "\n  ".join(failures))


# ---------------------------------------------------------------- subcommands


async def seed_copy(
    post: AsyncPost,
    ch: Any,
    *,
    org: str,
    namespace: str,
    steps: list[dict[str, Any]],
    questions: list[dict[str, Any]],
    wait_s: float = WAIT_S,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Write and check one copy in a registered namespace; its state, or SeedFailed."""
    rows = await write_steps(post, org, namespace, steps)
    await check_statuses(post, org, namespace, rows, wait_s=wait_s, sleep=sleep)
    live, orphans = stale_targets(steps)
    await restamp_mirrors(ch, org, namespace, live + orphans, wait_s=wait_s, sleep=sleep)
    n_orphans = orphan_count(steps)
    await check_dedup(post, org, namespace, stale=len(live), orphans=n_orphans)
    moved = {s["key"] for s in steps if s["op"] == "move"}
    await check_searches(post, org, namespace, questions, live, orphans, moved)
    return {
        "org": org,
        "namespace": namespace,
        "rows": rows,
        "stale_live": live,
        "stale_orphans": orphans,
        "orphans": n_orphans,
    }


async def seed(
    post: AsyncPost,
    ch: Any,
    state_path: Path,
    *,
    org: str,
    base_url: str,
    steps: list[dict[str, Any]] | None = None,
    questions: list[dict[str, Any]] | None = None,
    wait_s: float = WAIT_S,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    namespace = mint_namespace()
    registered = await register_bench_namespace(
        post,
        org=org,
        namespace=namespace,
        description="served-status fixture",
        extra=REGISTER_EXTRA,
    )
    if not registered:
        print(f"FAIL namespace.register for {org}/{namespace}; nothing written")
        return 1
    done = False
    try:
        state = await seed_copy(
            post,
            ch,
            org=org,
            namespace=namespace,
            steps=load_steps() if steps is None else steps,
            questions=load_questions() if questions is None else questions,
            wait_s=wait_s,
            sleep=sleep,
        )
        state["base_url"] = base_url
        state_path.write_text(json.dumps(state, indent=2) + "\n")
        done = True
    except SeedFailed as e:
        print(f"FAIL {org}/{namespace}: {e}")
        return 1
    finally:
        if not done:
            await erase_bench_namespaces(post, org=org, namespaces=[namespace])
    print(f"seeded {org}/{namespace} ({len(state['rows'])} rows); state in {state_path}")
    return 0


async def verify(post: AsyncPost, state: dict[str, Any]) -> int:
    org, namespace = state["org"], state["namespace"]
    try:
        await check_statuses(post, org, namespace, state["rows"], wait_s=0)
        await check_dedup(
            post, org, namespace, stale=len(state["stale_live"]), orphans=state["orphans"]
        )
    except SeedFailed as e:
        print(f"FAIL {org}/{namespace}: {e}")
        return 1
    print(f"{org}/{namespace} unchanged")
    return 0


async def erase(post: AsyncPost, state: dict[str, Any]) -> int:
    n = await erase_bench_namespaces(post, org=state["org"], namespaces=[state["namespace"]])
    return 0 if n == 1 else 1


def read_returned(path: Path) -> dict[str, list[str]]:
    with path.open(newline="") as fh:
        return {r["query"]: [k for k in r["returned"].split("|") if k] for r in csv.DictReader(fh)}


def compare(
    a: Path, b: Path, *, write_stable: Path | None = None, only_stable: Path | None = None
) -> int:
    ra, rb = read_returned(a), read_returned(b)
    if only_stable is not None:
        queries = list(json.loads(only_stable.read_text()))
    else:
        queries = list(dict.fromkeys([*ra, *rb]))
    differ = [q for q in queries if q not in ra or q not in rb or ra[q] != rb[q]]
    for q in differ:
        print(f"DIFF {q!r}\n  {a.name}: {ra.get(q)}\n  {b.name}: {rb.get(q)}")
    if write_stable is not None:
        stable = [q for q in queries if q not in differ]
        write_stable.write_text(json.dumps(stable, indent=2) + "\n")
        print(f"wrote {len(stable)} of {len(queries)} queries to {write_stable}")
        # The differences are ties; the list it wrote leaves them out.
        return 0
    print(f"{len(queries) - len(differ)} of {len(queries)} queries agree")
    return 1 if differ else 0


def metrics(path: Path) -> tuple[dict[str, float], list[str]]:
    """recall@k, MRR and rank@1 of one retrieval_recall --out file, and its errored queries."""
    with path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    errored = [r["query"] for r in rows if r["error"]]
    n = len(rows) or 1
    return {
        "recall": sum(1 for r in rows if r["hit_rank"]) / n,
        "MRR": sum(float(r["reciprocal_rank"] or 0) for r in rows) / n,
        "rank@1": sum(1 for r in rows if r["hit_rank"] == "1") / n,
    }, errored


def recall(base: Path, head: Path) -> int:
    (mb, eb), (mh, eh) = metrics(base), metrics(head)
    failed = False
    for name, errored in ((base.name, eb), (head.name, eh)):
        for q in errored:
            print(f"FAIL {name} errored on {q!r}")
            failed = True
    for metric in mb:
        print(f"{metric:<8} base {mb[metric]:.4f}  head {mh[metric]:.4f}")
        if mh[metric] < mb[metric] - 1e-9:
            print(f"FAIL {metric} fell")
            failed = True
    return 1 if failed else 0


# ---------------------------------------------------------------- CLI


def clickhouse_from_env() -> Any:
    import clickhouse_connect

    port = int(os.environ.get("LOOM_CH_PORT", "8123"))
    return clickhouse_connect.get_client(
        host=os.environ.get("LOOM_CH_HOST", "localhost"),
        port=port,
        username=os.environ.get("LOOM_CH_USER", "default"),
        password=os.environ.get("LOOM_CH_PASSWORD", ""),
        database=os.environ.get("LOOM_CH_DATABASE", "loom"),
        secure=os.environ.get("LOOM_CH_SECURE", "").lower() == "true" or port == 8443,
    )


def poster(client: httpx.AsyncClient, base_url: str, token: str) -> AsyncPost:
    async def post(path: str, body: dict[str, Any]) -> Any:
        url = base_url.rstrip("/") + path
        return await apost_json(client, url, body, token=token, timeout_s=120.0, attempts=6)

    return post


async def _dispatch(args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None) -> int:
    if args.cmd == "compare":
        return compare(args.a, args.b, write_stable=args.write_stable, only_stable=args.only_stable)
    if args.cmd == "recall":
        return recall(args.base, args.head)
    state: dict[str, Any] = {}
    if args.cmd != "seed":
        state = json.loads(args.state.read_text())
    base_url = args.base_url or state.get("base_url") or "http://localhost:7777"
    async with httpx.AsyncClient(transport=transport) as client:
        post = poster(client, base_url, args.token)
        if args.cmd == "seed":
            return await seed(
                post, clickhouse_from_env(), args.state, org=args.org, base_url=base_url
            )
        if args.cmd == "verify":
            return await verify(post, state)
        return await erase(post, state)


def main(argv: list[str] | None = None, transport: httpx.AsyncBaseTransport | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "verify", "erase"):
        s = sub.add_parser(name)
        s.add_argument("--state", type=Path, required=True)
        s.add_argument("--base-url", default="", help="default: the state's, else :7777")
        s.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
        if name == "seed":
            s.add_argument("--org", default="bench")
    c = sub.add_parser("compare")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    c.add_argument("--write-stable", type=Path, default=None)
    c.add_argument("--only-stable", type=Path, default=None)
    r = sub.add_parser("recall")
    r.add_argument("base", type=Path)
    r.add_argument("head", type=Path)
    return asyncio.run(_dispatch(p.parse_args(argv), transport))


if __name__ == "__main__":
    sys.exit(main())
