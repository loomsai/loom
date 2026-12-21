"""A later process on the same host proves a provider participant stopped
(server/core/provider_process.py `proves_stopped`), and retires it
(server/insights/app/provider_barrier.py `retire_dead_here`)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from server.core import provider_process as pp
from server.insights.app import provider_barrier as barrier

pytestmark = pytest.mark.skipif(not pp.host_proof(), reason="this host gives no process identity")


_KEYS = ("host", "boot", "container", "pidns", "pid", "start", "namespace", "pod")


def _with(**part: str) -> str:
    fields = dict(zip(_KEYS, pp.host_proof().split("|"), strict=True)) | part
    return "|".join(fields[k] for k in _KEYS)


def _dead_pid() -> str:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return str(child.pid)


def test_a_running_process_is_never_proven_stopped() -> None:
    assert not pp.proves_stopped(pp.host_proof())
    assert not pp.proves_stopped(_with(pid=str(os.getppid()), start=pp._start_ticks(os.getppid())))


def test_a_pid_that_exited_or_was_reused_is_proven_stopped() -> None:
    assert pp.proves_stopped(_with(pid=_dead_pid()))
    assert pp.proves_stopped(_with(start="1"))  # the pid now runs a later process


@pytest.mark.parametrize("error", [PermissionError, OSError, IndexError])
def test_a_process_that_cannot_be_inspected_is_never_proven_stopped(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def _unreadable(pid: int | str) -> str:
        if str(pid) == str(os.getppid()):
            raise error("no access")
        return real(pid)

    real = pp._start_ticks
    monkeypatch.setattr(pp, "_start_ticks", _unreadable)
    assert not pp.proves_stopped(_with(pid=str(os.getppid()), start="1"))


def test_a_pid_this_process_may_not_signal_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def _eperm(pid: int, sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(pp.os, "kill", _eperm)
    monkeypatch.setattr(pp, "_start_ticks", lambda pid: (_ for _ in ()).throw(PermissionError()))
    assert not pp.proves_stopped(_with(pid=_dead_pid()))


def test_a_changed_container_pid_namespace_does_not_prove_the_old_process_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pp, "_container", lambda: "c" * 64)
    monkeypatch.setattr(pp, "_host_pidns", lambda proc="/proc": None)  # not on the host
    assert not pp.proves_stopped(_with(container="c" * 64, pidns="1"))


@pytest.mark.parametrize("theirs", ["d" * 64, ""])
def test_another_container_with_this_host_name_is_never_proven_stopped(
    monkeypatch: pytest.MonkeyPatch, theirs: str
) -> None:
    """Host networking, or two containers of one pod, share a host name and boot:
    a pid namespace of another container proves nothing about its processes."""
    monkeypatch.setattr(pp, "_host_pidns", lambda proc="/proc": None)  # not on the host
    monkeypatch.setattr(pp, "_container", lambda: "c" * 64)
    assert not pp.proves_stopped(_with(container=theirs, pidns="1"))
    monkeypatch.setattr(pp, "_container", lambda: "")
    assert not pp.proves_stopped(_with(container="", pidns="1"))


def test_the_container_id_is_read_from_the_mounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import builtins

    docker = "907 896 259:1 /var/lib/docker/containers/" + "a" * 64 + "/hostname /etc/hostname rw\n"
    kube = (
        "1 2 0:1 /var/lib/kubelet/pods/0b6f2c1e-1111-2222-3333-444455556666/containers/"
        "loom/0f1e /dev/termination-log rw\n"
    )
    real_open = builtins.open
    for mounts, want in (
        (docker, "a" * 64),
        (kube, "0b6f2c1e-1111-2222-3333-444455556666/loom"),
        ("", ""),
    ):
        f = tmp_path / "mountinfo"
        f.write_text(mounts)
        monkeypatch.setattr(
            builtins,
            "open",
            lambda p, *a, _f=f, **k: real_open(_f if p == "/proc/self/mountinfo" else p, *a, **k),
        )
        assert pp._container() == want


@pytest.mark.parametrize(
    "part",
    [
        pytest.param(
            {"host": "elsewhere"},
            marks=pytest.mark.skipif(
                sys.platform == "darwin", reason="a Mac's boot session id alone names its boot"
            ),
        ),
        {"boot": "another-boot"},
    ],
)
def test_another_host_or_boot_proves_nothing(part: dict[str, str]) -> None:
    assert not pp.proves_stopped(_with(pid=_dead_pid(), **part))


@pytest.mark.parametrize("proof", ["", "a|b", "h|b|p|1|2", "pre-heartbeat build"])
def test_a_row_without_a_proof_proves_nothing(proof: str) -> None:
    assert not pp.proves_stopped(proof)


def _row(participant: UUID, proof: str, **over: Any) -> dict[str, Any]:
    return {
        "participant_id": participant,
        "transition_id": UUID(int=0),
        "state": "running",
        "version": 5,
        "expired": False,
        "host_proof": proof,
        **over,
    }


@pytest.mark.asyncio
async def test_this_host_retires_its_dead_participants_once_their_queries_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.core import pg_profile
    from server.settings import settings

    async def authority(sql, params=None):
        assert sql == pg_profile._CH_RECORD
        return {"authority": "clickhouse", "deployment_id": str(UUID(int=1)), "epoch": 1}

    client = SimpleNamespace(query_one=authority)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(barrier, "_default_client", lambda: client)
    me, dead, busy, paused, remote = (uuid4() for _ in range(5))
    monkeypatch.setattr(barrier, "process_identity", lambda: me)
    gone = _with(pid=_dead_pid())
    last_beat = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        _row(me, pp.host_proof()),
        _row(dead, gone, heartbeat_at=last_beat),
        _row(busy, gone),
        _row(paused, _with(pid=str(os.getppid()), start=pp._start_ticks(os.getppid()))),
        _row(remote, _with(host="elsewhere", boot="another-boot", pid=_dead_pid())),
    ]
    monkeypatch.setattr(barrier, "participants", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        barrier,
        "running_queries",
        AsyncMock(side_effect=lambda p, **_scope: int(str(p) == str(busy))),
    )
    record = AsyncMock()
    monkeypatch.setattr(barrier, "record_retirement", record)
    monkeypatch.setattr(barrier, "_last_here", -float("inf"))
    assert await barrier.retire_dead_here(end=monotonic() + 1, now=100.0) == 1
    record.assert_awaited_once()
    # The retired row keeps the dead participant's last beat, not the time of its retirement.
    assert record.await_args.kwargs == {"ch": client, "last_beat": last_beat}
    proof = record.await_args.args[0]
    assert proof.participant == dead and proof.after == 5
    assert proof.host_proof == pp.certified(gone)
    assert (
        await barrier.retire_dead_here(end=monotonic() + 1, now=100.0 + barrier.HERE_S / 2) == 0
    )  # throttled


def _fresh_process_stat(
    monkeypatch: pytest.MonkeyPatch, text: str, error: type[Exception] | None = None
) -> str:
    """Hold the first birth check steady and supply the subsequent kernel record."""
    from io import StringIO

    monkeypatch.setattr(pp.socket, "gethostname", lambda: "host")
    monkeypatch.setattr(pp, "_boot_and_pidns", lambda: ("boot", "77"))
    monkeypatch.setattr(pp.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(pp, "_start_ticks", lambda pid: "900")

    def fresh_open(path: str, *args: Any, **kwargs: Any) -> StringIO:
        assert path == "/proc/424242/stat"
        if error is not None:
            raise error("uninspectable fresh process record")
        return StringIO(text)

    monkeypatch.setattr(pp, "open", fresh_open, raising=False)
    return "host|boot|container|77|424242|900||"


def _process_stat_record(state: str = "Z", threads: str = "1", start: str = "900") -> str:
    fields = ["0"] * 20
    fields[0], fields[17], fields[19] = state, threads, start
    return "424242 (owned child) " + " ".join(fields)


def test_an_exact_single_thread_zombie_record_proves_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    proof = _fresh_process_stat(monkeypatch, _process_stat_record())
    assert pp.proves_stopped(proof)


@pytest.mark.parametrize(
    "record",
    [
        _process_stat_record(threads="0"),
        _process_stat_record(threads="2"),
        _process_stat_record(threads="-1"),
        _process_stat_record(threads="unknown"),
        _process_stat_record(threads="1.0"),
        *[_process_stat_record(state=state) for state in ("S", "D", "R", "T", "t", "X")],
        _process_stat_record(start="901"),
        _process_stat_record(start="unknown"),
        "424242 (owned child) Z",
        "unparseable kernel record",
    ],
)
def test_fresh_kernel_record_must_prove_the_same_single_thread_exit(
    monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    proof = _fresh_process_stat(monkeypatch, record)
    assert not pp.proves_stopped(proof)


@pytest.mark.parametrize("error", [PermissionError, OSError, IndexError])
def test_unreadable_fresh_kernel_record_never_proves_exit(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    proof = _fresh_process_stat(monkeypatch, _process_stat_record(), error)
    assert not pp.proves_stopped(proof)
