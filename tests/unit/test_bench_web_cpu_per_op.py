"""The web CPU release check's verdict, measures and /proc readers, on scripted readings,
a mock transport and a fake /proc: no server."""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import socket
import subprocess
import time
import types
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import web_cpu_per_op as cpu

TICK = os.sysconf("SC_CLK_TCK")
INSIDE = {op: budget - 0.5 for op, budget in cpu.BUDGETS_MS.items()}


def _stat(proc: Path, pid: int, ppid: int, utime: int, stime: int, name: str = "python") -> None:
    # Fields 3 to 17 of proc(5)'s stat: state, ppid, ..., utime, stime, cutime, cstime;
    # the name may hold spaces and parentheses.
    after = ["S", str(ppid), *["0"] * 9, str(utime), str(stime), "7", "9"]
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "stat").write_text(f"{pid} ({name}) " + " ".join(after) + "\n")


def _run(*argv: str) -> cpu.Run:
    return cpu.Run(cpu.parse_args(list(argv)))


class _Readings:
    """CPU readings that grow by what the mock server's calls cost, plus an idle rate in
    real time, so the harness's idle subtraction has to take exactly that rate out."""

    def __init__(self, idle_proc: float, idle_main: float):
        self.idle_proc, self.idle_main = idle_proc, idle_main
        self.proc_s = self.main_s = 0.0

    def proc_cpu_s(self, _pids: list[int]) -> float:
        return self.proc_s + self.idle_proc * time.perf_counter()

    def thread_cpu_s(self, _pid: int) -> float:
        return self.main_s + self.idle_main * time.perf_counter()

    def cost(self, main_ms: float, other_ms: float) -> None:
        self.main_s += main_ms / 1000
        self.proc_s += (main_ms + other_ms) / 1000


# ---- the verdict ----------------------------------------------------------------------


def test_a_run_inside_every_budget_passes() -> None:
    assert cpu.failures(INSIDE, 0.96) == []


@pytest.mark.parametrize("op", sorted(cpu.BUDGETS_MS))
def test_a_p99_past_its_budget_fails_that_op(op: str) -> None:
    found = cpu.failures({**INSIDE, op: cpu.BUDGETS_MS[op] + 0.5}, 1.0)
    assert len(found) == 1 and found[0].startswith(f"{op}: main-thread CPU p99")


def test_cpu_a_request_that_grows_with_the_processes_fails_the_exponent() -> None:
    # Capacity is processes / CPU a request: CPU growing as processes^0.1 gives 0.9.
    growing = cpu.scaling_exponent({p: 34.0 * p**0.1 for p in cpu.PROCESSES})
    assert growing == pytest.approx(0.9)
    assert cpu.failures(INSIDE, growing) == ["CPU exponent 0.9000 is below 0.95"]
    flat = cpu.scaling_exponent({p: 34.0 for p in cpu.PROCESSES})
    assert flat == pytest.approx(1.0) and cpu.failures(INSIDE, flat) == []


def test_the_verdict_reads_raw_figures_and_the_report_rounds_them_as_the_failures_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def measured(_self: cpu.Run) -> dict[str, Any]:
        # A get 0.00004 ms over its budget fails, though four places show it at the budget.
        p99 = {**INSIDE, "get": 12.00004}
        cpu_ms = {1: 34.0, 2: 34.0 * 2**0.05042, 4: 34.0 * 4**0.05042}
        return {
            "per_op": {op: {"main_cpu_ms_p99": ms, "codes": {"200": 3}} for op, ms in p99.items()},
            "mix": {p: {"cpu_ms_per_request": ms, "codes": {"200": 9}} for p, ms in cpu_ms.items()},
        }

    monkeypatch.setattr(cpu.Run, "main", measured)
    monkeypatch.setattr(cpu.signal, "signal", lambda *_: None)
    out = tmp_path / "report.json"
    assert cpu.main(["--out", str(out)]) == 1
    report = json.loads(out.read_text())
    assert report["per_op"]["get"]["main_cpu_ms_p99"] == 12.0
    assert report["exponent"] == 0.9496
    assert report["failures"] == [
        "get: main-thread CPU p99 12.0000 ms is over its 12 ms",
        "CPU exponent 0.9496 is below 0.95",
    ]


def test_a_measured_call_not_answered_200_is_named() -> None:
    report = {
        "per_op": {"get": {"codes": {"200": 300}}, "search": {"codes": {"200": 298, "429": 2}}},
        "mix": {1: {"codes": {"200": 40}}, 4: {"codes": {"200": 90, "ReadTimeout": 1}}},
    }
    assert cpu.unanswered(report) == ["search: 429 x2", "mix at 4: ReadTimeout x1"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--calls", "0"],
        ["--namespaces", "0"],
        ["--seed-keys", "0"],
        ["--rate", "0"],
        ["--seconds", "-1"],
        ["--rate", "nan"],
        ["--rate", "0.4", "--seconds", "30"],
    ],
)
def test_arguments_that_measure_nothing_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cpu.parse_args(argv)
    assert stopped.value.code == 2


# ---- the measures ---------------------------------------------------------------------


def test_each_calls_main_thread_cpu_runs_to_the_next_send_less_the_idle_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readings = _Readings(idle_proc=0.3, idle_main=0.2)
    monkeypatch.setattr(cpu, "proc_cpu_s", readings.proc_cpu_s)
    monkeypatch.setattr(cpu, "thread_cpu_s", readings.thread_cpu_s)
    monkeypatch.setattr(cpu, "TAIL_S", 0.05)
    costs = iter([4.0, 30.0, 9.0])
    sent = 0

    async def answer(_request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        if sent < 3:
            readings.cost(next(costs), other_ms=2.0)
        else:
            # The last call's work lands after its answer, inside the closing wait.
            asyncio.get_running_loop().call_later(0.01, readings.cost, next(costs), 2.0)
        return httpx.Response(200, json={})

    async def measure() -> dict[str, Any]:
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(base_url="http://loom", transport=transport) as c:
            return await _run("--calls", "3").per_op(c, "get", [1], 1, (0.3, 0.2))

    result = asyncio.run(measure())
    # Nearest rank over [4, 30, 9]: the median is 9, the p99 the largest.
    assert result["main_cpu_ms_p50"] == pytest.approx(9.0, abs=0.5)
    assert result["main_cpu_ms_p99"] == pytest.approx(30.0, abs=0.5)
    assert result["cpu_ms_per_call"] == pytest.approx((4 + 30 + 9 + 3 * 2) / 3, abs=0.5)
    assert result["codes"] == {"200": 3} and result["calls"] == 3


def _op_of(request: httpx.Request) -> str:
    name = {"/v1/memory.get": "get", "/v1/memory.search": "search"}.get(request.url.path)
    new = json.loads(request.content).get("memory_key", "").startswith("new/")
    return name or ("set_new" if new else "set_rev")


def test_the_mix_reports_cpu_a_request_over_whole_decks(monkeypatch: pytest.MonkeyPatch) -> None:
    readings = _Readings(idle_proc=0.5, idle_main=0.0)
    monkeypatch.setattr(cpu, "proc_cpu_s", readings.proc_cpu_s)
    sent: Counter[str] = Counter()

    def answer(request: httpx.Request) -> httpx.Response:
        sent[_op_of(request)] += 1
        readings.cost(25.0, other_ms=5.0)
        return httpx.Response(200, json={})

    # 30 requests a process round to one deck; cards an earlier count left are not dealt.
    run = _run("--rate", "100", "--seconds", "0.3")
    run.calls.deck = ["search"] * 5
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(
        run,
        "client",
        lambda url, keep_alive=True: httpx.AsyncClient(base_url=url, transport=transport),
    )
    server = cpu.Server(0, 2, "off")
    monkeypatch.setattr(server, "pids", lambda: [1, 2])
    started = time.perf_counter()
    try:
        result = asyncio.run(run.mix(server, (0.5, 0.0)))
    finally:
        server.stop()
    took = time.perf_counter() - started
    # 200 a second at two processes: two decks, the last request sent at 0.245 s.
    assert sent == {"get": 20, "search": 20, "set_new": 6, "set_rev": 4}
    assert result["codes"] == {"200": 50}
    assert result["cpu_ms_per_request"] == pytest.approx(30.0, abs=0.5)
    assert result["capacity_per_s"] == pytest.approx(2000 / 30.0, rel=0.01)
    assert 50 / took <= result["answered_per_s"] <= 50 / 0.245
    assert 0 < result["latency_ms_p50"] <= result["latency_ms_p99"] < 1000 * took


# ---- the servers ----------------------------------------------------------------------


def test_a_server_does_not_start_on_a_port_that_already_accepts() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        server = cpu.Server(taken.getsockname()[1], 1, "off")
        with pytest.raises(RuntimeError, match="already listens"):
            server.start()
        server.stop()
    assert server.proc is None


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def test_each_server_starts_with_a_label_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # A server from source refuses to start without LOOM_INSTANCE_LABEL, and a shell that
    # runs the documented commands sets none.
    monkeypatch.delenv("LOOM_INSTANCE_LABEL", raising=False)
    monkeypatch.setattr(cpu, "_accepts", lambda _port: False)
    envs: list[dict[str, str]] = []

    def popen(_argv: list[str], **kwargs: Any) -> types.SimpleNamespace:
        envs.append(kwargs["env"])
        return types.SimpleNamespace(pid=0)

    monkeypatch.setattr(subprocess, "Popen", popen)
    for port in (7791, 7792):
        server = cpu.Server(port, 1, "off")
        server.start()
        # The fake started no process, and pid 0 would signal this test's own group.
        server.proc = None
        server.stop()
    labels = [env["LOOM_INSTANCE_LABEL"] for env in envs]
    assert labels == ["bench:web-cpu:7791", "bench:web-cpu:7792"]


def _leaderless_group(script: str) -> tuple[cpu.Server, int]:
    """A server whose leader ran `script` and exited, and its process group, which still
    holds what the script left running."""
    server = cpu.Server(0, 1, "off")
    server.proc = subprocess.Popen(["sh", "-c", script], start_new_session=True)
    server.proc.wait()
    os.killpg(server.proc.pid, 0)
    return server, server.proc.pid


def test_stop_terms_the_group_after_its_leader_has_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The process left honours SIGTERM, so the stop ends well before the SIGKILL that
    # STOP_TIMEOUT_S would bring, but only if it signals the group without its leader.
    sent: list[int] = []
    signal_group = cpu._signal_group

    def recording(pgid: int, sig: int) -> bool:
        sent.append(sig)
        return signal_group(pgid, sig)

    monkeypatch.setattr(cpu, "_signal_group", recording)
    server, pgid = _leaderless_group("sleep 60 & exit 0")
    started = time.monotonic()
    server.stop()
    assert time.monotonic() - started < 5
    assert not _group_alive(pgid)
    # A SIGKILL first would skip the server's shutdown.
    assert sent[0] == signal.SIGTERM and signal.SIGKILL not in sent


def test_stop_kills_what_sigterm_leaves_of_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    # The process left ignores SIGTERM, so only the SIGKILL ends it.
    monkeypatch.setattr(cpu, "STOP_TIMEOUT_S", 0.5)
    server, pgid = _leaderless_group("trap '' TERM; sleep 60 & exit 0")
    server.stop()
    # The killed process is gone once its new parent has reaped it.
    deadline = time.monotonic() + 5
    while _group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_sigterm_and_sighup_run_the_blocks_that_stop_the_servers(
    monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
) -> None:
    stopped: list[int] = []

    async def interrupted(_self: cpu.Run) -> dict[str, Any]:
        try:
            signal.raise_signal(sig)
            await asyncio.sleep(5)
        finally:
            stopped.append(sig)
        return {}

    monkeypatch.setattr(cpu.Run, "main", interrupted)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with pytest.raises(SystemExit) as exited:
            cpu.main([])
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)
    assert exited.value.code == 128 + sig and stopped == [sig]


def _waiting_server(
    monkeypatch: pytest.MonkeyPatch, processes: int, answers: list[dict[str, Any]]
) -> tuple[cpu.Server, list[dict[str, Any]]]:
    """A server whose processes 100-103 are up, whose /v1/health polls get `answers` in
    turn, and the list of the answers polled."""
    server = cpu.Server(0, processes, "off")
    server.proc = types.SimpleNamespace(poll=lambda: None, pid=100)
    monkeypatch.setattr(server, "pids", lambda: [100, 101, 102, 103])
    replies, polled = iter(answers), []

    async def health(_client: httpx.AsyncClient) -> dict[str, Any]:
        polled.append(next(replies))
        return polled[-1]

    async def no_wait(_s: float) -> None:
        return None

    monkeypatch.setattr(cpu, "_health", health)
    monkeypatch.setattr(cpu.asyncio, "sleep", no_wait)
    return server, polled


def _ready(pid: int) -> dict[str, Any]:
    return {"instance": f"host:{pid}", "readiness": {"ready": True}, "storage_authority": "ch"}


def test_ready_waits_for_every_web_process(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first round of polls hears from one of the two processes, the second from both.
    first = [_ready(101), {}, {}, {"readiness": {"ready": False}}]
    second = [_ready(101), _ready(102), {}, {}]
    server, polled = _waiting_server(monkeypatch, 2, first + second)
    try:
        assert asyncio.run(server.ready()) == _ready(102)
    finally:
        server.proc = None
        server.stop()
    assert polled == first + second


def test_ready_stops_at_an_answer_from_a_process_it_did_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _ = _waiting_server(monkeypatch, 1, [_ready(4242), _ready(4242)])
    try:
        with pytest.raises(RuntimeError, match="pid 4242, not this run's"):
            asyncio.run(server.ready())
    finally:
        server.proc = None
        server.stop()


# ---- /proc readers --------------------------------------------------------------------


def test_the_proc_reader_sums_utime_and_stime_of_the_given_pids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stat(tmp_path, 10, 1, utime=300, stime=100, name="python -m x (web)")
    _stat(tmp_path, 11, 10, utime=50, stime=25)
    _stat(tmp_path, 12, 1, utime=9000, stime=9000)
    assert cpu.proc_cpu_s([10, 11], tmp_path) == pytest.approx(475 / TICK)
    # A process that exited before the read, or during it, counts nothing.
    assert cpu.proc_cpu_s([10, 11, 99], tmp_path) == pytest.approx(475 / TICK)
    read = cpu._stat_fields

    def exits_during_the_read(pid: int, proc: Path) -> list[str]:
        if pid == 11:
            raise ProcessLookupError
        return read(pid, proc)

    monkeypatch.setattr(cpu, "_stat_fields", exits_during_the_read)
    assert cpu.proc_cpu_s([10, 11], tmp_path) == pytest.approx(400 / TICK)


def test_busy_time_subtracts_the_idle_baseline() -> None:
    # 2.5 CPU seconds over 10 wall seconds, of which 0.02 cores is idle work.
    assert cpu.busy_s(4.0, 6.5, idle_rate=0.02, wall_s=10.0) == pytest.approx(2.3)
    assert cpu.busy_s(4.0, 4.0, idle_rate=0.0, wall_s=10.0) == 0.0


def test_the_main_thread_reader_reads_schedstat_nanoseconds(tmp_path: Path) -> None:
    task = tmp_path / "10" / "task" / "10"
    task.mkdir(parents=True)
    (task / "schedstat").write_text("12500000 400000 77\n")
    assert cpu.thread_cpu_s(10, tmp_path) == pytest.approx(0.0125)


def test_descendants_walk_the_whole_tree(tmp_path: Path) -> None:
    _stat(tmp_path, 10, 1, 0, 0)
    _stat(tmp_path, 11, 10, 0, 0)
    _stat(tmp_path, 12, 10, 0, 0)
    _stat(tmp_path, 13, 12, 0, 0)
    _stat(tmp_path, 14, 1, 0, 0)
    (tmp_path / "self").mkdir()
    assert cpu.descendants(10, tmp_path) == [10, 11, 12, 13]
    assert cpu.descendants(14, tmp_path) == [14]


# ---- the requests ---------------------------------------------------------------------


def test_every_call_names_the_whole_scope() -> None:
    calls = cpu.Calls("org1", ["ns-a", "ns-b"], seed_keys=5, rng=random.Random(1))
    scope = {"org", "namespace", "agent", "user_id"}
    for name in cpu.BUDGETS_MS:
        path, body = calls.op(name)
        assert scope <= body.keys() and body["org"] == "org1"
        assert body["namespace"] in ("ns-a", "ns-b")
    assert calls.op("get")[1]["memory_key"] in calls.keys
    assert calls.op("set_rev")[1]["memory_key"] in calls.keys
    assert calls.op("set_new")[1]["memory_key"].startswith("new/")
    assert calls.op("search")[0] == "/v1/memory.search"
    path, body = calls.seed("ns-a", 0, 5)
    assert path == "/v1/memory.bulk_set" and body["namespace"] == "ns-a"
    assert [e["memory_key"] for e in body["entries"]] == calls.keys


def test_every_25_calls_of_the_mix_hold_its_exact_shares() -> None:
    calls = cpu.Calls("org1", ["ns-a"], seed_keys=5, rng=random.Random(3))
    for _ in range(3):
        dealt: Counter[str] = Counter()
        for _ in range(25):
            path, body = calls.mixed()
            dealt[_op_of(httpx.Request("POST", f"http://loom{path}", json=body))] += 1
        assert dealt == {"get": 10, "search": 10, "set_new": 3, "set_rev": 2}


def test_a_refusal_is_counted_with_its_error_code() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/memory.get":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/memory.set":
            return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED"}})
        if request.url.path == "/v1/memory.pin":
            return httpx.Response(404, json={"detail": "Not Found"})
        raise httpx.ConnectError("refused", request=request)

    async def send_four() -> Counter[str]:
        codes: Counter[str] = Counter()
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(base_url="http://loom", transport=transport) as c:
            for path in ("/v1/memory.get", "/v1/memory.set", "/v1/memory.pin", "/v1/memory.search"):
                await cpu._send(c, (path, {}), codes)
        return codes

    assert asyncio.run(send_four()) == {
        "200": 1,
        "429:RATE_LIMITED": 1,
        "404": 1,
        "ConnectError": 1,
    }
