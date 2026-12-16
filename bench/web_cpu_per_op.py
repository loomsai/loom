"""Web main-thread CPU a call per op, and CPU a request over 1, 2 and 4 web processes.

Starts this checkout's web tier (`scripts/serve.sh`) and one background-workers process
against the stores the environment and the env file name, writes into fresh
`cpu-<run>-<n>` namespaces of `--org` and leaves the rows: point it only at stores of your
own, with the fake embedder and LLM. Exits 0 inside every budget, 1 when a budget is
missed and 2 when the run gives no verdict. The method, the budgets and the report:
docs/benchmarks/running.md#web-cpu-a-call.

    PYTHONPATH=$PWD .venv/bin/python bench/web_cpu_per_op.py --out /tmp/web_cpu.json
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import os
import random
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from bench._http import apost
from bench.scale_load import WORDS as SCALE_WORDS
from bench.scale_load import _error_code, open_loop
from scripts.ops.benchmark import percentile

ROOT = Path(__file__).resolve().parents[1]
BUDGETS_MS = {"get": 12.0, "set_new": 60.0, "set_rev": 60.0, "search": 50.0}
MIN_EXPONENT = 0.95
PROCESSES = (1, 2, 4)
# The mix in exact shares: get 0.4, search 0.4, set 0.2 with 0.6 of the sets on a new key.
MIX_DECK = ("get",) * 10 + ("search",) * 10 + ("set_new",) * 3 + ("set_rev",) * 2
WARM_CALLS = 20
SETTLE_S = 3.0
IDLE_S = 8.0
# Work the last call leaves on the loop after its answer lands before the closing reading.
TAIL_S = 1.0
READY_TIMEOUT_S = 180.0
STOP_TIMEOUT_S = 30.0
# Requests open at once in the mix, and the client's connections.
MAX_IN_FLIGHT = 400
# A small vocabulary, so stored values and searches share words.
WORDS = SCALE_WORDS[:47]

Request = tuple[str, dict[str, Any]]


# ---- /proc readers --------------------------------------------------------------------


def _stat_fields(pid: int, proc: Path) -> list[str]:
    """The fields of /proc/<pid>/stat after the command name, which may hold spaces."""
    return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def proc_cpu_s(pids: list[int], proc: Path = Path("/proc")) -> float:
    """utime + stime of `pids` in seconds. A pid that has exited counts nothing."""
    ticks = 0
    for pid in pids:
        try:
            fields = _stat_fields(pid, proc)
        except (FileNotFoundError, ProcessLookupError):
            continue
        ticks += int(fields[11]) + int(fields[12])
    return ticks / os.sysconf("SC_CLK_TCK")


def thread_cpu_s(pid: int, proc: Path = Path("/proc")) -> float:
    """Seconds the main thread of `pid` has run on a CPU: schedstat's first field, in ns."""
    return int((proc / str(pid) / "task" / str(pid) / "schedstat").read_text().split()[0]) / 1e9


def busy_s(before: float, after: float, idle_rate: float, wall_s: float) -> float:
    """CPU seconds between two readings, less what the processes use idle over `wall_s`."""
    return after - before - idle_rate * wall_s


def descendants(pid: int, proc: Path = Path("/proc")) -> list[int]:
    """`pid` and every process under it."""
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = int(_stat_fields(int(entry.name), proc)[1])
        except (FileNotFoundError, ProcessLookupError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        found.append(p)
        todo.extend(children.get(p, []))
    return sorted(found)


# ---- the verdict ----------------------------------------------------------------------


def scaling_exponent(cpu_ms_per_request: dict[int, float]) -> float:
    """Least-squares slope of ln(capacity) over ln(processes), a count's capacity being
    processes / CPU a request: 1 when the processes add nothing to each other's CPU a
    request, below 1 when they do. A wait that uses no CPU, such as one on a lock the
    processes share, does not move it."""
    xs = [math.log(p) for p in cpu_ms_per_request]
    ys = [math.log(p / ms) for p, ms in cpu_ms_per_request.items()]
    return statistics.linear_regression(xs, ys).slope


def decks(rate: float, seconds: float) -> int:
    """Whole decks of the mix a process sends at `rate` over about `seconds`, the nearest
    number."""
    return round(rate * seconds / len(MIX_DECK))


def failures(p99_ms: dict[str, float], exponent: float) -> list[str]:
    """The budgets a run missed, one line each; empty when it is inside all of them."""
    out = [
        f"{op}: main-thread CPU p99 {ms:.4f} ms is over its {BUDGETS_MS[op]:g} ms"
        for op, ms in p99_ms.items()
        if ms > BUDGETS_MS[op]
    ]
    if exponent < MIN_EXPONENT:
        out.append(f"CPU exponent {exponent:.4f} is below {MIN_EXPONENT}")
    return out


# ---- the requests ---------------------------------------------------------------------


class Calls:
    """The bodies of the four calls, over the run's namespaces and seeded keys."""

    def __init__(self, org: str, namespaces: list[str], seed_keys: int, rng: random.Random):
        self.org = org
        self.namespaces = namespaces
        self.keys = [f"fact/{i}" for i in range(seed_keys)]
        self.rng = rng
        self.deck: list[str] = []

    def _scope(self, namespace: str | None = None) -> dict[str, Any]:
        ns = namespace or self.rng.choice(self.namespaces)
        return {"org": self.org, "namespace": ns, "agent": "cpu-bench", "user_id": "u1"}

    def _words(self, n: int) -> str:
        return " ".join(self.rng.choice(WORDS) for _ in range(n))

    def seed(self, namespace: str, start: int, end: int) -> Request:
        entries = [
            {"memory_key": f"fact/{i}", "memory_type": "semantic", "value": self._words(14)}
            for i in range(start, end)
        ]
        return "/v1/memory.bulk_set", {**self._scope(namespace), "entries": entries}

    def op(self, name: str) -> Request:
        scope = self._scope()
        if name == "get":
            return "/v1/memory.get", {**scope, "memory_key": self.rng.choice(self.keys)}
        if name in ("set_new", "set_rev"):
            key = (
                f"new/{uuid.uuid4().hex[:12]}" if name == "set_new" else self.rng.choice(self.keys)
            )
            body = {"memory_key": key, "memory_type": "semantic", "value": self._words(14)}
            return "/v1/memory.set", {**scope, **body}
        return "/v1/memory.search", {**scope, "query": self._words(6), "top_k": 10}

    def mixed(self) -> Request:
        """The mix's next call, dealt from shuffled decks of MIX_DECK. Ops cost 8 to 60 ms,
        so drawing each at random would move CPU a request between process counts by which
        ops came up."""
        if not self.deck:
            self.deck = self.rng.sample(MIX_DECK, len(MIX_DECK))
        return self.op(self.deck.pop())


async def _send(
    client: httpx.AsyncClient,
    request: Request,
    codes: Counter[str],
    latency_ms: list[float] | None = None,
) -> None:
    """Count the answer by status, a refusal with its Loom error code when it has one, and
    add its latency to `latency_ms` when given one."""
    path, body = request
    sent = time.perf_counter()
    try:
        r = await client.post(path, json=body)
    except httpx.HTTPError as e:
        codes[type(e).__name__] += 1
        return
    if latency_ms is not None:
        latency_ms.append(1000 * (time.perf_counter() - sent))
    error = _error_code(r) if r.status_code != 200 else ""
    codes[f"{r.status_code}:{error}" if error else str(r.status_code)] += 1


async def _health(client: httpx.AsyncClient) -> dict[str, Any]:
    """The answer to GET /v1/health, or {} while there is none."""
    try:
        answer = (await client.get("/v1/health")).json()
    except (httpx.HTTPError, ValueError):
        return {}
    return answer if isinstance(answer, dict) else {}


# ---- the servers ----------------------------------------------------------------------


def _accepts(port: int) -> bool:
    """Whether something already accepts connections on the loopback port."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def _signal_group(pgid: int, sig: int) -> bool:
    """Send `sig` to a process group; False when no process is left in it."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    return True


class Server:
    """This checkout's web tier on a loopback port, started by `scripts/serve.sh`."""

    def __init__(self, port: int, processes: int, background_workers: str):
        self.port = port
        self.processes = processes
        self.background_workers = background_workers
        # Closed in stop(), which removes it.
        self.log = tempfile.NamedTemporaryFile(prefix=f"web-cpu-{port}-", suffix=".log")
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        # A server left on the port would answer in this one's place.
        if _accepts(self.port):
            raise RuntimeError(f"something already listens on :{self.port}")
        env = {
            **os.environ,
            "PORT": str(self.port),
            "LOOM_LISTEN_HOST": "127.0.0.1",
            "LOOM_WEB_WORKERS": str(self.processes),
            "LOOM_BACKGROUND_WORKERS": self.background_workers,
            # A server from source refuses to start without a label; the port tells the web
            # tier's rows from the workers'.
            "LOOM_INSTANCE_LABEL": f"bench:web-cpu:{self.port}",
            # serve.sh runs `python`: this interpreter, on this checkout.
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])),
        }
        self.proc = subprocess.Popen(
            ["sh", "scripts/serve.sh"],
            cwd=ROOT,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    async def ready(self) -> dict[str, Any]:
        """Wait until each web process has answered /v1/health as ready, and return one of
        the answers. An answer from a process this server did not start stops the run."""
        assert self.proc is not None
        answered: set[int] = set()
        deadline = time.monotonic() + READY_TIMEOUT_S
        # A connection a request, so any process waiting to accept can take it.
        limits = httpx.Limits(max_keepalive_connections=0)
        async with httpx.AsyncClient(base_url=self.url, timeout=5, limits=limits) as c:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"server on :{self.port} exited: {self._log_tail()}")
                polls = [_health(c) for _ in range(2 * self.processes)]
                ready = [
                    h for h in await asyncio.gather(*polls) if h.get("readiness", {}).get("ready")
                ]
                ours = self.pids()
                for health in ready:
                    pid = int(str(health["instance"]).rsplit(":", 1)[1])
                    if pid not in ours:
                        raise RuntimeError(f"pid {pid}, not this run's, answers on :{self.port}")
                    answered.add(pid)
                if len(answered) == self.processes:
                    return ready[-1]
                await asyncio.sleep(1)
        raise RuntimeError(f"server on :{self.port} not ready: {self._log_tail()}")

    @property
    def main_pid(self) -> int:
        """The launched process: the one web process, or the parent of several."""
        assert self.proc is not None
        return self.proc.pid

    def pids(self) -> list[int]:
        return descendants(self.main_pid)

    def stop(self) -> None:
        """SIGTERM to the server's process group, then SIGKILL to whatever is left of it
        after STOP_TIMEOUT_S. The group is signalled even when its first process has
        exited, so the processes it started do not outlive it."""
        if self.proc is not None:
            _signal_group(self.proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + STOP_TIMEOUT_S
            while self._running() and time.monotonic() < deadline:
                time.sleep(0.2)
            if self._running():
                _signal_group(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.log.close()

    def _running(self) -> bool:
        assert self.proc is not None
        return self.proc.poll() is None or _signal_group(self.proc.pid, 0)

    def _log_tail(self) -> str:
        return Path(self.log.name).read_text(errors="replace")[-4000:]


# ---- the run --------------------------------------------------------------------------


class Run:
    """One run: the servers at each process count, the calls and the report."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        run_id = uuid.uuid4().hex[:8]
        namespaces = [f"cpu-{run_id}-{i}" for i in range(args.namespaces)]
        self.calls = Calls(args.org, namespaces, args.seed_keys, random.Random(args.seed))
        self.headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}

    def client(self, url: str, keep_alive: bool = True) -> httpx.AsyncClient:
        # Without keep-alive each request opens its own connection, which the kernel
        # hands to a process waiting to accept, not to one a connection is pinned to.
        limits = httpx.Limits(
            max_connections=MAX_IN_FLIGHT, max_keepalive_connections=None if keep_alive else 0
        )
        return httpx.AsyncClient(base_url=url, headers=self.headers, timeout=60, limits=limits)

    async def seed(self, client: httpx.AsyncClient) -> None:
        for ns in self.calls.namespaces:
            for start in range(0, self.args.seed_keys, 50):
                path, body = self.calls.seed(ns, start, min(start + 50, self.args.seed_keys))
                await apost(client, path, body)

    async def warm(self, server: Server) -> None:
        """Calls on every process, so first-call work stays out of the measures."""
        codes: Counter[str] = Counter()
        async with self.client(server.url, keep_alive=False) as c:
            for name in BUDGETS_MS:
                for _ in range(WARM_CALLS):
                    reqs = [self.calls.op(name) for _ in range(server.processes)]
                    await asyncio.gather(*(_send(c, r, codes) for r in reqs))

    async def idle(self, pids: list[int], main_pid: int) -> tuple[float, float]:
        """CPU seconds a wall second of `pids` and of the main thread, with no calls."""
        await asyncio.sleep(SETTLE_S)
        cpu0, main0, t0 = proc_cpu_s(pids), thread_cpu_s(main_pid), time.perf_counter()
        await asyncio.sleep(IDLE_S)
        wall = time.perf_counter() - t0
        return (proc_cpu_s(pids) - cpu0) / wall, (thread_cpu_s(main_pid) - main0) / wall

    async def per_op(
        self,
        client: httpx.AsyncClient,
        name: str,
        pids: list[int],
        main_pid: int,
        idle: tuple[float, float],
    ) -> dict[str, Any]:
        """`--calls` calls of one op, one at a time, on the one web process."""
        codes: Counter[str] = Counter()
        latency_ms: list[float] = []
        marks = []
        cpu0, t0 = proc_cpu_s(pids), time.perf_counter()
        for _ in range(self.args.calls):
            marks.append((thread_cpu_s(main_pid), time.perf_counter()))
            await _send(client, self.calls.op(name), codes, latency_ms)
        await asyncio.sleep(TAIL_S)
        marks.append((thread_cpu_s(main_pid), time.perf_counter()))
        used = busy_s(cpu0, proc_cpu_s(pids), idle[0], marks[-1][1] - t0)
        main_ms = [
            1000 * busy_s(c0, c1, idle[1], w1 - w0)
            for (c0, w0), (c1, w1) in itertools.pairwise(marks)
        ]
        return {
            "calls": self.args.calls,
            "main_cpu_ms_p50": percentile(main_ms, 0.5),
            "main_cpu_ms_p99": percentile(main_ms, 0.99),
            "cpu_ms_per_call": 1000 * used / self.args.calls,
            "latency_ms_p50": percentile(latency_ms, 0.5),
            "latency_ms_p99": percentile(latency_ms, 0.99),
            "codes": dict(codes),
            "host_load_1m": os.getloadavg()[0],
        }

    async def mix(self, server: Server, idle: tuple[float, float]) -> dict[str, Any]:
        """The mix at `--rate` requests a second a process for about `--seconds`, open loop,
        in whole decks, and the web processes' CPU a request under it."""
        codes: Counter[str] = Counter()
        latency_ms: list[float] = []
        pids = server.pids()
        rate = self.args.rate * server.processes
        total = decks(self.args.rate, self.args.seconds) * len(MIX_DECK) * server.processes
        # Cards left from an earlier count would move this one's shares.
        self.calls.deck = []
        async with self.client(server.url, keep_alive=False) as c:
            cpu0, t0 = proc_cpu_s(pids), time.perf_counter()
            not_sent, _ = await open_loop(
                total,
                rate,
                MAX_IN_FLIGHT,
                lambda _i: _send(c, self.calls.mixed(), codes, latency_ms),
            )
            wall = time.perf_counter() - t0
        used = busy_s(cpu0, proc_cpu_s(pids), idle[0], wall)
        if not_sent:
            codes["not sent"] += not_sent
        answered = codes["200"]
        if answered and used <= 0:
            raise RuntimeError(f"no CPU over the idle rate at {server.processes} process(es)")
        cpu_ms = 1000 * used / max(1, answered)
        return {
            "answered_per_s": answered / wall,
            "cpu_ms_per_request": cpu_ms,
            "capacity_per_s": 1000 * server.processes / cpu_ms if cpu_ms > 0 else 0.0,
            "latency_ms_p50": percentile(latency_ms, 0.5),
            "latency_ms_p99": percentile(latency_ms, 0.99),
            "codes": dict(codes),
            "host_load_1m": os.getloadavg()[0],
        }

    async def at(self, processes: int, report: dict[str, Any]) -> None:
        server = Server(self.args.port, processes, "off")
        try:
            _progress(f"starting {processes} web process(es)")
            server.start()
            await server.ready()
            if processes == 1:
                async with self.client(server.url) as c:
                    await self.seed(c)
            await self.warm(server)
            pids = server.pids()
            idle = await self.idle(pids, server.main_pid)
            report["idle_cores"][processes] = idle[0]
            if processes == 1:
                async with self.client(server.url) as c:
                    for name in BUDGETS_MS:
                        _progress(f"{self.args.calls} calls of {name}")
                        report["per_op"][name] = await self.per_op(
                            c, name, pids, server.main_pid, idle
                        )
            _progress(f"the mix at {processes} web process(es)")
            report["mix"][processes] = await self.mix(server, idle)
        finally:
            server.stop()

    async def main(self) -> dict[str, Any]:
        workers = Server(self.args.port + 1, 1, "on")
        try:
            workers.start()
            health = await workers.ready()
            report: dict[str, Any] = {
                "build_commit": _git_head(),
                # From a server: the env file can set them as well as the environment.
                **{
                    k: health.get(k)
                    for k in ("storage_authority", "embedding_model", "llm_provider")
                },
                "org": self.args.org,
                "namespaces": self.calls.namespaces,
                "budgets_ms": BUDGETS_MS,
                "min_exponent": MIN_EXPONENT,
                "cores": os.cpu_count(),
                "idle_cores": {},
                "per_op": {},
                "mix": {},
            }
            for processes in PROCESSES:
                await self.at(processes, report)
        finally:
            workers.stop()
        return report


def unanswered(report: dict[str, Any]) -> list[str]:
    """The measured calls not answered 200, by op or process count."""
    measured = {**report["per_op"], **{f"mix at {p}": r for p, r in report["mix"].items()}}
    return [
        f"{name}: {code} x{n}"
        for name, r in measured.items()
        for code, n in r["codes"].items()
        if code != "200"
    ]


def _rounded(value: Any) -> Any:
    """`value` with every float in it rounded to 4 places, as the failure lines print them,
    for the report."""
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    return value


def _progress(line: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {line}", file=sys.stderr, flush=True)


def _git_head() -> str:
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return out.stdout.strip()


def _stop_on_signal(signum: int, _frame: object) -> None:
    # Python's default for these signals exits without the finally blocks that stop the
    # servers, which run in sessions of their own.
    raise SystemExit(128 + signum)


def _count(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"{text} is below 1")
    return n


def _positive(text: str) -> float:
    x = float(text)
    if not (math.isfinite(x) and x > 0):
        raise argparse.ArgumentTypeError(f"{text} is not a number above 0")
    return x


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--port", type=int, default=7791, help="web tier's port; the workers' is the next"
    )
    p.add_argument("--org", default="cpu-bench")
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""), help="a writer on --org")
    p.add_argument(
        "--namespaces", type=_count, default=8, help="spread over these, under rate limits"
    )
    p.add_argument("--seed-keys", type=_count, default=50, help="keys written in each namespace")
    p.add_argument("--calls", type=_count, default=300, help="calls of each op at one process")
    p.add_argument(
        "--rate", type=_positive, default=9.0, help="the mix's requests a second a process"
    )
    p.add_argument(
        "--seconds", type=_positive, default=30.0, help="length of the mix at each process count"
    )
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--out", default="", help="also write the report here")
    args = p.parse_args(argv)
    if decks(args.rate, args.seconds) < 1:
        p.error(f"--rate times --seconds rounds to no whole deck ({len(MIX_DECK)} requests)")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _stop_on_signal)
    try:
        report = asyncio.run(Run(args).main())
    except (RuntimeError, httpx.HTTPError) as e:
        print(f"no verdict: {e}", file=sys.stderr)
        return 2
    report["unanswered"] = unanswered(report)
    if not report["unanswered"]:
        cpu_ms = {p: r["cpu_ms_per_request"] for p, r in report["mix"].items()}
        report["exponent"] = scaling_exponent(cpu_ms)
        p99 = {op: r["main_cpu_ms_p99"] for op, r in report["per_op"].items()}
        report["failures"] = failures(p99, report["exponent"])
    text = json.dumps(_rounded(report), indent=1)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")
    if report["unanswered"]:
        print("no verdict: " + "; ".join(report["unanswered"]), file=sys.stderr)
        return 2
    for line in report["failures"]:
        print(f"FAIL {line}", file=sys.stderr)
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
