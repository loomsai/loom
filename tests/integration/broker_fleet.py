"""Processes that share one upstream budget store, as a deployment's replicas do.

    env = mode_env("postgres", dsn)
    with UpstreamFake() as upstream:
        result = run_fleet(FleetPlan("postgres", key, Declared(10.0), seconds=60), upstream, env)
    assert result.most_in(1.0) <= 10 + 10

Each process is a `multiprocessing` spawn that sets the mode's environment before it
imports the server's settings, so this module imports no server module at its top. A
replica runs bot loops as principals `live:bot<i>` (draw, then `GET /call` on a grant
and report the answer, sleeping the wait on a refusal) and, with `native_sync`, a loop
as principal `sync`. With `via="draw"` each loop takes the clients' own path instead: a
scope, `upstream_draw.draw` before each call (a refusal waited out inside it) and the
answer through `upstream_draw.observed`. With `store_up` false the processes never
connect, as to a store that is down. `workers` more processes each run a source worker's
turn as principal `sync`: the worker package's `Pacer` paces its `GET /call`s to a
reservation renewed on the store directly through the server's `TurnBudget`, as holder
`turn-<j>`, and ends its turn at a 429, which the budget learns before the share is
released. Every process writes its grants, with `Grant.at` on the store's clock (a
draw's and a worker's call on the process's), to a JSON file the parent reads.
`in_process` runs one of this module's operations in a process of its own, for a test
that needs a process to end before the next reads.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from tests.integration.upstream_fake import Arrival, UpstreamFake

if TYPE_CHECKING:
    from server.core.upstream_budget import Declared

Mode = Literal["postgres", "clickhouse"]
Key = tuple[str, str, str, str]


def mode_env(mode: Mode, dsn: str = "") -> dict[str, str]:
    """The environment a child of `mode` runs under; ClickHouse's own comes from the
    parent's environment."""
    if mode == "postgres":
        return {"LOOM_STORAGE_AUTHORITY": "postgres", "LOOM_PG_DSN": dsn}
    return {"LOOM_STORAGE_AUTHORITY": "clickhouse"}


@dataclass(frozen=True)
class FleetPlan:
    mode: Mode
    key: Key  # a fresh org per run
    declared: Declared | None
    replicas: int = 4
    bots: int = 5
    bot_rps: float = 100.0
    native_sync: bool = True  # each replica also runs a loop as principal sync
    seconds: float = 600.0
    via: Literal["acquire", "draw"] = "acquire"
    store_up: bool = True  # False: the processes never connect, as to a store that is down
    workers: int = 0  # processes that each pace a worker turn to a renewed reservation


@dataclass
class FleetResult:
    arrivals: list[Arrival]
    grants: list[tuple[str, float]]  # (principal, Grant.at in epoch seconds) of every process
    unavailable: int  # draws the store did not answer

    def windows(self, window_s: float = 60.0) -> list[int]:
        """The grants in each window of `window_s` from the first."""
        if not self.grants:
            return []
        start = min(t for _, t in self.grants)
        counts: dict[int, int] = {}
        for _, t in self.grants:
            i = int((t - start) // window_s)
            counts[i] = counts.get(i, 0) + 1
        return [counts.get(i, 0) for i in range(max(counts) + 1)]

    def most_in(self, window_s: float) -> int:
        """The most grants in any window of `window_s`, wherever it starts."""
        times = sorted(t for _, t in self.grants)
        most, lo = 0, 0
        for hi, t in enumerate(times):
            while times[lo] <= t - window_s:
                lo += 1
            most = max(most, hi - lo + 1)
        return most

    def by_principal(self, start: float, end: float) -> dict[str, int]:
        """Each principal's grants at `start` or after and before `end`."""
        counts: dict[str, int] = {}
        for principal, t in self.grants:
            if start <= t < end:
                counts[principal] = counts.get(principal, 0) + 1
        return counts


async def _connected[T](work: Callable[[], Awaitable[T]]) -> T:
    """`work` on the mode's store, closed after."""
    from server.core import ch, pg

    if pg.enabled():
        try:
            return await work()
        finally:
            await pg.close_pool()
    client = ch.get_client()
    await client.connect()
    try:
        return await work()
    finally:
        await client.disconnect()


def _declared(declared: tuple[float, float | None] | None) -> Declared | None:
    from server.core.upstream_budget import Declared

    return None if declared is None else Declared(*declared)


async def _loop(
    key: Key,
    principal: str,
    cls: Literal["live", "sync"],
    declared: tuple[float, float | None] | None,
    rps: float,
    url: str,
    end: float,
    out: dict[str, Any],
) -> None:
    import time

    import httpx

    from server.core import gcra, upstream_budget
    from server.core.upstream_budget import BudgetKey, Grant, Unavailable

    budget, limit, interval = BudgetKey(*key), _declared(declared), 1.0 / rps
    headers = {"X-Test-Principal": principal, "X-Test-Class": key[3]}
    async with httpx.AsyncClient(timeout=10) as http:
        while time.time() < end:
            try:
                got = await upstream_budget.acquire(
                    budget, 1, cls, principal=principal, declared=limit
                )
            except Unavailable:
                out["unavailable"] += 1
                await asyncio.sleep(interval)
                continue
            if isinstance(got, Grant):
                out["grants"].append((principal, got.at.timestamp()))
                answer = await http.get(f"{url}/call", headers=headers)
                obs = gcra.parse_headers(answer.status_code, dict(answer.headers), now=time.time())
                await upstream_budget.report(budget, obs, declared=limit)
                await asyncio.sleep(interval)
            else:
                await asyncio.sleep(min(max(got.retry_after_s, interval), end - time.time()))


async def _draw_loop(
    key: Key,
    principal: str,
    cls: Literal["live", "sync"],
    declared: tuple[float, float | None] | None,
    rps: float,
    url: str,
    end: float,
    out: dict[str, Any],
) -> None:
    import time

    import httpx

    from server.clients import upstream_draw
    from server.core.upstream_budget import Unavailable

    org, credential, upstream, method_class = key
    limit, interval = _declared(declared), 1.0 / rps
    headers = {"X-Test-Principal": principal, "X-Test-Class": method_class}
    async with httpx.AsyncClient(timeout=10) as http:
        while time.time() < end:
            with upstream_draw.scope(
                org,
                cls,
                credential_id=credential,
                upstream=upstream,
                principal=principal,
                declared={method_class: limit} if limit else None,
                deadline=time.monotonic() + (end - time.time()),
            ):
                try:
                    await upstream_draw.draw(method_class)
                except Unavailable:
                    out["unavailable"] += 1
                except upstream_draw.BudgetDenied:
                    pass  # the next grant comes after the run's end
                else:
                    out["grants"].append((principal, time.time()))
                    answer = await http.get(f"{url}/call", headers=headers)
                    await upstream_draw.observed(
                        answer.status_code, dict(answer.headers), method_class
                    )
            await asyncio.sleep(interval)


async def _worker_turn(
    key: Key,
    holder: str,
    declared: tuple[float, float | None] | None,
    url: str,
    end: float,
    out: dict[str, Any],
) -> None:
    """One worker turn: the pacer's steps call the upstream, and each renewal is the
    server's own (`TurnBudget`): it reserves on the store, as the turn's exchanges do. A
    429 ends the turn, as the upstream's rate limit ends a real one, and the work of its
    last commit follows: the budget learns the answer, then the share is released."""
    import time

    import httpx
    from loom_source_worker.budget import FEATURE, Pacer, Step, observation

    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerRateLimitAnswer
    from server.knowledge.app.source_worker_budget import TurnBudget

    budget = TurnBudget(BudgetKey(*key), holder, _declared(declared))
    pacer = Pacer(now=time.monotonic, sleep=asyncio.sleep)
    deadline = time.monotonic() + (end - time.time())

    async def renew(want: float) -> dict[str, Any]:
        return {"budget": (await budget.lease(want)).model_dump()}

    pacer.take(await renew(pacer.want()), features=frozenset({FEATURE}))
    headers = {"X-Test-Principal": f"sync:{holder}", "X-Test-Class": key[3]}
    async with httpx.AsyncClient(timeout=10) as http:
        while (step := await pacer.step(deadline)) is not Step.SPENT:
            if step is Step.RENEW:
                pacer.take(await renew(pacer.fields(renewal=True)["budget_want_rps"]))
                continue
            out["grants"].append((f"sync:{holder}", time.time()))
            answer = await http.get(f"{url}/call", headers=headers)
            if answer.status_code == 429:
                pacer.report(observation(answer.status_code, answer.headers))
                break
    answers = pacer.fields(renewal=False).get("rate_limit_answers", [])
    await budget.observe([KnowledgeSourceWorkerRateLimitAnswer(**one) for one in answers])
    await budget.end()


def _worker(
    env: Mapping[str, str], plan: dict[str, Any], j: int, url: str, start: Any, path: str
) -> None:
    os.environ.update(env)

    async def run() -> dict[str, Any]:
        import time

        out: dict[str, Any] = {"grants": [], "unavailable": 0}
        await asyncio.to_thread(start.wait, 120)
        end = time.time() + plan["seconds"]
        await _worker_turn(plan["key"], f"turn-{j}", plan["declared"], url, end, out)
        return out

    Path(path).write_text(json.dumps(asyncio.run(_connected(run))))


def _replica(
    env: Mapping[str, str],
    plan: dict[str, Any],
    bots: list[int],
    url: str,
    start: Any,
    path: str,
) -> None:
    os.environ.update(env)

    async def run() -> dict[str, Any]:
        import time

        out: dict[str, Any] = {"grants": [], "unavailable": 0}
        await asyncio.to_thread(start.wait, 120)
        end = time.time() + plan["seconds"]
        loop = _draw_loop if plan["via"] == "draw" else _loop
        loops = [
            loop(
                plan["key"],
                f"live:bot{i}",
                "live",
                plan["declared"],
                plan["bot_rps"],
                url,
                end,
                out,
            )
            for i in bots
        ]
        if plan["native_sync"]:
            loops.append(
                loop(plan["key"], "sync", "sync", plan["declared"], plan["bot_rps"], url, end, out)
            )
        await asyncio.gather(*loops)
        return out

    Path(path).write_text(json.dumps(asyncio.run(_connected(run) if plan["store_up"] else run())))


def run_fleet(plan: FleetPlan, upstream: UpstreamFake, env: Mapping[str, str]) -> FleetResult:
    """Run `plan` in `plan.replicas` processes started together, bot i in replica
    i % replicas, all calling `upstream`."""
    ctx = mp.get_context("spawn")
    start = ctx.Barrier(plan.replicas + plan.workers)
    sent = asdict(plan) | {
        "key": list(plan.key),
        "declared": None if plan.declared is None else (plan.declared.rps, plan.declared.burst),
    }
    with tempfile.TemporaryDirectory(prefix="broker-fleet-") as tmp:
        paths = [str(Path(tmp) / f"replica-{r}.json") for r in range(plan.replicas)]
        paths += [str(Path(tmp) / f"worker-{j}.json") for j in range(plan.workers)]
        processes = [
            ctx.Process(
                target=_replica,
                args=(
                    dict(env),
                    sent,
                    [i for i in range(plan.bots) if i % plan.replicas == r],
                    upstream.url,
                    start,
                    paths[r],
                ),
            )
            for r in range(plan.replicas)
        ]
        processes += [
            ctx.Process(
                target=_worker,
                args=(dict(env), sent, j, upstream.url, start, paths[plan.replicas + j]),
            )
            for j in range(plan.workers)
        ]
        for p in processes:
            p.start()
        for p in processes:
            p.join(plan.seconds + 180)
        stuck = [p for p in processes if p.is_alive()]
        for p in stuck:
            p.kill()
        if stuck or any(p.exitcode != 0 for p in processes):
            codes = [p.exitcode for p in processes]
            raise RuntimeError(f"a fleet replica failed or did not end: exit codes {codes}")
        outs = [json.loads(Path(path).read_text()) for path in paths]
    return FleetResult(
        arrivals=upstream.arrivals(),
        grants=[(p, t) for out in outs for p, t in out["grants"]],
        unavailable=sum(out["unavailable"] for out in outs),
    )


def _run_op(env: Mapping[str, str], op: str, args: tuple[Any, ...], out: Any) -> None:
    os.environ.update(env)
    try:
        out.put(("ok", asyncio.run(_connected(lambda: _OPS[op](*args)))))
    except BaseException as e:  # noqa: BLE001 — the parent raises what the child met
        out.put(("error", f"{type(e).__name__}: {e}"))


def in_process(env: Mapping[str, str], op: str, *args: Any, timeout: float = 120.0) -> Any:
    """Run `_OPS[op](*args)` in a process of its own under `env`, and answer its result."""
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    p = ctx.Process(target=_run_op, args=(dict(env), op, args, out))
    p.start()
    try:
        status, value = out.get(timeout=timeout)
    finally:
        p.join(30)
        if p.is_alive():
            p.kill()
    if status != "ok":
        raise RuntimeError(f"{op} failed in its process: {value}")
    return value


async def _state(key: Key) -> dict[str, Any]:
    """The budget of `key` as `states_for` shows it, its times in epoch seconds."""
    from server.core import upstream_budget

    org, credential, upstream, method_class = key
    found = await upstream_budget.states_for(org, [(credential, upstream, method_class)])
    [state] = found[(credential, upstream)]
    return {
        "rate_rps": state.rate_rps,
        "declared_rps": state.declared_rps,
        "learned_rps": state.learned_rps,
        "paused_until": None if state.paused_until is None else state.paused_until.timestamp(),
        "throttled_24h": state.throttled_24h,
    }


async def _call_and_report(
    key: Key, url: str, declared: tuple[float, float | None] | None
) -> dict[str, Any]:
    """One upstream call, its answer reported, then the budget as `_state` shows it."""
    import time

    import httpx

    from server.core import gcra, upstream_budget
    from server.core.upstream_budget import BudgetKey

    async with httpx.AsyncClient(timeout=10) as http:
        answer = await http.get(f"{url}/call", headers={"X-Test-Class": key[3]})
    obs = gcra.parse_headers(answer.status_code, dict(answer.headers), now=time.time())
    await upstream_budget.report(BudgetKey(*key), obs, declared=_declared(declared))
    return await _state(key)


async def _holds(key: Key) -> list[str]:
    """The holders `key`'s state names: each live reservation, and each ended one that no
    write has dropped yet. A release drops its holder at once."""
    from server.core import upstream_budget
    from server.core.upstream_budget import BudgetKey

    state, _ = await upstream_budget._store().read(BudgetKey(*key))
    return sorted(state.holds)


async def _sync_draw(key: Key) -> dict[str, Any]:
    """One draw of the principal `sync` on `key`, as a native sync turn's: whether it was
    granted, and else why and for how long."""
    from server.core import upstream_budget
    from server.core.upstream_budget import BudgetKey, Deny

    got = await upstream_budget.acquire(BudgetKey(*key), 1, "sync", principal="sync")
    if isinstance(got, Deny):
        return {"granted": False, "reason": got.reason, "retry_after_s": got.retry_after_s}
    return {"granted": True, "reason": "", "retry_after_s": 0.0}


_OPS: dict[str, Callable[..., Awaitable[Any]]] = {
    "state": _state,
    "call_and_report": _call_and_report,
    "holds": _holds,
    "sync_draw": _sync_draw,
}
