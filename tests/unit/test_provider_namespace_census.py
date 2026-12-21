"""A root process in the host's initial PID namespace proves a removed container's
run and its descendants exited: no process left in the recorded PID namespace or one
nested under it, or a live namespace with the recorded number, which the kernel reuses,
whose init started after the run (server/core/provider_process.py `namespace_census`)."""

from __future__ import annotations

import errno
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from server.core import provider_process as pp
from server.core import retirement
from server.insights.store import provider_participants as store


def _stat(pid: int, start: int, threads: int = 1) -> str:
    """A `stat` line: the state (field 3), the thread count (20) and the start (22)."""
    return f"{pid} (py thon) S {'0 ' * 16}{threads} 0 {start} 0 0\n"


class FakeProc:
    """A procfs in `tmp_path`: each namespace is a file, each `<pid>/ns/pid` and
    `<pid>/ns/time` a hard link to its namespace's file (so `fstat` names the
    namespace), and NS_GET_PARENT opens the parent's file. A process's `stat` carries
    its start, its `status` its `NSpid` and its `timens_offsets` its time namespace's."""

    # Time namespaces and their boottime offsets: a container runtime may give each
    # container its own, at the host's clock.
    OFFSETS = {"host-time": "0 0", "zero-time": "0 0", "shifted-time": "-500 0"}

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.proc = root / "proc"
        self.nsfs = root / "nsfs"
        self.proc.mkdir()
        self.nsfs.mkdir()
        self.parents: dict[int, int | None] = {}
        self.host = self.namespace("host", None)
        for time in self.OFFSETS:
            (self.nsfs / time).touch()
        monkeypatch.setattr(pp, "_INITIAL_PIDNS", self.host)
        me = self.process(os.getpid(), "host")
        (self.proc / "self").symlink_to(me.name)
        (me / "mountinfo").write_text(
            f"22 1 0:21 / {self.proc} rw,nosuid shared:12 - proc proc rw\n"
        )
        real_ioctl = pp.fcntl.ioctl

        def ioctl(fd: int, request: int, *args: Any) -> int:
            if request != pp._NS_GET_PARENT:
                return real_ioctl(fd, request, *args)
            parent = self.parents.get(os.fstat(fd).st_ino)
            if parent is None:
                raise OSError(errno.EPERM, "outside the caller's namespace")
            return os.open(self.nsfs / str(parent), os.O_RDONLY)

        monkeypatch.setattr(pp.fcntl, "ioctl", ioctl)
        self.names = {"host": self.host}

    def namespace(self, name: str, parent: str | None) -> int:
        f = self.nsfs / name
        f.touch()
        ino = f.stat().st_ino
        os.link(f, self.nsfs / str(ino))
        self.parents[ino] = None if parent is None else self.names[parent]
        if hasattr(self, "names"):
            self.names[name] = ino
        return ino

    def process(
        self,
        pid: int,
        namespace: str,
        *,
        inner: int | None = None,
        start: int = 100,
        time: str | None = "host-time",
        threads: int = 1,
    ) -> Path:
        """`inner`: its pid in its own namespace; `time`: its time namespace, None on a
        kernel without time namespaces."""
        d = self.proc / str(pid)
        (d / "ns").mkdir(parents=True)
        os.link(self.nsfs / namespace, d / "ns" / "pid")
        if time is not None:
            os.link(self.nsfs / time, d / "ns" / "time")
            os.link(self.nsfs / time, d / "ns" / "time_for_children")
            offset = self.OFFSETS[time]
            (d / "timens_offsets").write_text(f"monotonic 0 0\nboottime {offset}\n")
        (d / "stat").write_text(_stat(pid, start, threads))
        nspid = str(pid) if inner is None else f"{pid}\t{inner}"
        (d / "status").write_text(f"Name:\tpython\nNSpid:\t{nspid}\n")
        return d

    def vanished(self, pid: int) -> None:
        (self.proc / str(pid) / "ns").mkdir(parents=True)
        (self.proc / str(pid) / "ns" / "pid").symlink_to("gone")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeProc:
    if not hasattr(os, "link") or pp.sys.platform != "linux":
        pytest.skip("the census reads a Linux procfs")
    return FakeProc(tmp_path, monkeypatch)


# The recorded participant's start, in clock ticks after boot.
RUN_START = 900


def _census(fake: FakeProc, namespace: str) -> int | None:
    return pp.namespace_census(str(fake.names[namespace]), str(RUN_START), str(fake.proc))


def test_no_process_left_in_the_namespace_proves_the_run_exited(fake: FakeProc) -> None:
    fake.namespace("removed", "host")
    fake.namespace("replacement", "host")
    fake.process(2, "host")
    fake.process(3, "replacement")  # the container that replaced it
    assert _census(fake, "removed") == 3


def test_a_process_left_in_the_namespace_refuses(fake: FakeProc) -> None:
    fake.namespace("paused", "host")
    fake.process(2, "paused")  # a frozen process stays in its namespace
    assert _census(fake, "paused") is None


def test_a_process_in_a_nested_namespace_refuses(fake: FakeProc) -> None:
    fake.namespace("run", "host")
    fake.namespace("nested", "run")
    fake.namespace("deeper", "nested")
    fake.process(2, "deeper")
    assert _census(fake, "run") is None


def test_a_process_that_vanishes_mid_census_is_fine(fake: FakeProc) -> None:
    fake.namespace("removed", "host")
    fake.vanished(2)
    fake.process(3, "host")
    assert _census(fake, "removed") == 2


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_an_unreadable_process_refuses(
    fake: FakeProc, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    fake.namespace("removed", "host")
    fake.process(2, "host")
    real_open = os.open

    def deny(path: Any, *args: Any, **kwargs: Any) -> int:
        if str(path) == f"{fake.proc}/2/ns/pid":
            raise error(errno.EACCES, "hidepid or an AppArmor denial")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(pp.os, "open", deny)
    assert _census(fake, "removed") is None


def test_a_namespace_whose_parent_cannot_be_read_refuses(
    fake: FakeProc, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.namespace("removed", "host")
    fake.namespace("other", "host")
    fake.process(2, "other")

    def no_ioctl(fd: int, request: int, *args: Any) -> int:
        raise OSError(errno.ENOTTY, "a kernel without NS_GET_PARENT")

    monkeypatch.setattr(pp.fcntl, "ioctl", no_ioctl)
    assert _census(fake, "removed") is None


def test_a_checker_outside_the_initial_namespace_refuses(
    fake: FakeProc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NS_GET_PARENT fails with EPERM on the caller's own namespace in every namespace,
    so only the kernel's fixed initial inode tells the host's namespace."""
    fake.namespace("removed", "host")
    monkeypatch.setattr(pp, "_INITIAL_PIDNS", fake.host + 1000)
    assert _census(fake, "removed") is None


def test_a_procfs_of_another_namespace_refuses(fake: FakeProc) -> None:
    fake.namespace("removed", "host")
    (fake.proc / "self").unlink()
    fake.process(7, "host")
    (fake.proc / "self").symlink_to("7")  # this process is not pid 7 there
    assert _census(fake, "removed") is None


def test_a_procfs_that_hides_processes_refuses(fake: FakeProc) -> None:
    fake.namespace("removed", "host")
    mountinfo = fake.proc / str(os.getpid()) / "mountinfo"
    mountinfo.write_text(mountinfo.read_text().replace("proc rw\n", "proc rw,hidepid=2\n"))
    assert _census(fake, "removed") is None


def test_the_hosts_own_namespace_is_never_empty(fake: FakeProc) -> None:
    assert _census(fake, "host") is None
    assert pp.namespace_census("not-a-number", "900", str(fake.proc)) is None
    fake.namespace("removed", "host")
    assert pp.namespace_census(str(fake.names["removed"]), "", str(fake.proc)) is None


def _replacement(fake: FakeProc, init_start: int, time: str | None = "zero-time") -> None:
    """A container that took the removed run's namespace number: its init, a worker,
    and a process in a namespace nested under it."""
    fake.namespace("reused", "host")
    fake.namespace("nested", "reused")
    fake.process(2, "host", time=time)
    fake.process(3, "reused", inner=1, start=init_start, time=time)
    fake.process(4, "reused", inner=7, start=init_start + 5, time=time)
    fake.process(5, "nested", inner=1, start=init_start + 9, time=time)


# zero-time: the container's own time namespace, on the host's clock; None: a kernel
# without time namespaces.
@pytest.mark.parametrize("time", ["host-time", "zero-time", None])
def test_a_reused_namespace_number_whose_init_started_after_the_run_retires(
    fake: FakeProc, time: str | None
) -> None:
    """The kernel hands a new namespace the lowest free number, so a recreated
    container gets its predecessor's: an init born after the recorded participant
    is another namespace's, and the recorded one is gone."""
    if time is None:
        me = fake.proc / str(os.getpid())
        for name in ("ns/time", "ns/time_for_children", "timens_offsets"):
            (me / name).unlink()
    _replacement(fake, RUN_START + 1, time)
    assert _census(fake, "reused") == 5  # this process and the four above, all read


@pytest.mark.parametrize("init_start", [RUN_START - 100, RUN_START])
def test_a_namespace_whose_init_started_no_later_than_the_run_refuses(
    fake: FakeProc, init_start: int
) -> None:
    """The run's own namespace, paused or running: its init started before the
    participant, or in the same clock tick (the participant may be the init)."""
    fake.namespace("paused", "host")
    fake.process(3, "paused", inner=1, start=init_start)
    fake.process(4, "paused", inner=7, start=RUN_START)  # the frozen participant
    assert _census(fake, "paused") is None


def _no_init(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.proc / "3" / "status").write_text("Name:\tpython\nNSpid:\t3\t2\n")


def _unreadable_init(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.proc / "3" / "stat").unlink()


def _no_nspid(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.proc / "3" / "status").write_text("Name:\tpython\n")


def _shifted_clock(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.proc / "3" / "timens_offsets").write_text("monotonic 0 0\nboottime -500 0\n")


def _children_on_another_clock(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    """`timens_offsets` shows the children's time namespace, not the init's own."""
    (fake.proc / "3" / "ns" / "time_for_children").unlink()
    os.link(fake.nsfs / "shifted-time", fake.proc / "3" / "ns" / "time_for_children")


def _exiting_init(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exiting init has no time namespace left to read, so no clock to compare."""
    for name in ("ns/time", "ns/time_for_children", "timens_offsets"):
        (fake.proc / "3" / name).unlink()


def _pid_taken_by_another_namespace(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    """After the pass, the process read in the namespace exits and the init of another
    namespace, started later on the same clock, takes its pid."""
    fake.namespace("other", "host")
    link = fake.proc / "3" / "ns" / "pid"
    real = pp._start_ticks

    def start_ticks(pid: int | str, proc: str = "/proc") -> str:
        if pid == "3" and link.stat().st_ino != fake.names["other"]:
            link.unlink()
            os.link(fake.nsfs / "other", link)
        return real(pid, proc)

    monkeypatch.setattr(pp, "_start_ticks", start_ticks)


def _init_pid_reused(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    births = iter([str(RUN_START + 1), str(RUN_START + 2)])
    real = pp._start_ticks
    monkeypatch.setattr(
        pp,
        "_start_ticks",
        lambda pid, proc="/proc": next(births) if pid == "3" else real(pid, proc),
    )


@pytest.mark.parametrize(
    "spoil",
    [
        _no_init,
        _unreadable_init,
        _no_nspid,
        _shifted_clock,
        _children_on_another_clock,
        _exiting_init,
        _pid_taken_by_another_namespace,
        _init_pid_reused,
    ],
)
def test_an_init_that_does_not_prove_a_later_namespace_refuses(
    fake: FakeProc, monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    """No init found, an init whose start or pid cannot be read, an init on another
    clock (a time namespace with another boottime offset, which the recorded start
    may have been read on) or with no clock left, and a pid that another process
    took while being read all keep the refusal."""
    _replacement(fake, RUN_START + 1)
    spoil(fake, monkeypatch)
    assert _census(fake, "reused") is None


# run: the participant itself; nested: a descendant it started in a nested namespace.
@pytest.mark.parametrize("where", ["run", "nested"])
def test_a_process_in_or_under_the_namespace_on_another_clock_refuses(
    fake: FakeProc, where: str
) -> None:
    """A user namespace can own a time namespace whose clock runs behind, where seccomp
    lets a container create one: a participant started in it records a start that
    reads before its own init's on this process's clock. Every process left in or
    under the namespace, a live participant among them, must be on this clock."""
    fake.namespace("run", "host")
    fake.namespace("nested", "run")
    fake.process(3, "run", inner=1, start=RUN_START + 1)  # the init, on the host's clock
    # 500 s behind: the participant read RUN_START.
    fake.process(4, where, inner=7, start=RUN_START + 500 * 100, time="shifted-time")
    assert _census(fake, "run") is None


@pytest.mark.parametrize(("threads", "census"), [(1, 5), (2, None)])
def test_a_process_with_no_time_namespace_counts_as_exited_only_alone(
    fake: FakeProc, threads: int, census: int | None
) -> None:
    """A process loses its time namespace as it exits; a leader that exits before its
    threads loses it while they run on, so it refuses."""
    _replacement(fake, RUN_START + 1)
    for name in ("ns/time", "ns/time_for_children", "timens_offsets"):
        (fake.proc / "4" / name).unlink()
    (fake.proc / "4" / "stat").write_text(_stat(4, RUN_START + 6, threads))
    assert _census(fake, "reused") == census


def _offsets_read_empty(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.proc / "4" / "timens_offsets").write_text("")


def _offsets_esrch(fake: FakeProc, monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = open

    def esrch(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path) == f"{fake.proc}/4/timens_offsets":
            raise ProcessLookupError(errno.ESRCH, "exited")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(pp, "open", esrch, raising=False)


@pytest.mark.parametrize("exiting", [_offsets_read_empty, _offsets_esrch])
def test_a_process_exiting_while_its_clock_is_read_is_skipped(
    fake: FakeProc, monkeypatch: pytest.MonkeyPatch, exiting: Any
) -> None:
    """A replacement's short-lived processes (a health check) exit mid-census."""
    _replacement(fake, RUN_START + 1)
    exiting(fake, monkeypatch)
    assert _census(fake, "reused") == 5


def test_an_init_whose_name_is_any_bytes_is_read(fake: FakeProc) -> None:
    """A command name is any bytes, a `)` or invalid UTF-8 included."""
    _replacement(fake, RUN_START + 1)
    fields = b"0 " * 18 + b"%d 0 0\n" % (RUN_START + 1)
    (fake.proc / "3" / "stat").write_bytes(b"3 (\xff) x) S " + fields)
    (fake.proc / "3" / "status").write_bytes(b"Name:\t\xff) x\nNSpid:\t3\t1\n")
    assert _census(fake, "reused") == 5


def test_processes_only_nested_under_the_namespace_refuse(fake: FakeProc) -> None:
    fake.namespace("run", "host")
    fake.namespace("nested", "run")
    fake.process(5, "nested", inner=1, start=RUN_START + 9)
    assert _census(fake, "run") is None


_KEYS = ("host", "boot", "container", "pidns", "pid", "start", "namespace", "pod")


def _proof(**part: str) -> str:
    fields = dict.fromkeys(_KEYS, "") | {
        "host": "c0ffee",
        "boot": "boot-1",
        "container": "a" * 64,
        "pidns": "4026532266",
        "pid": "7",
        "start": "900",
    }
    return "|".join((fields | part)[k] for k in _KEYS)


@pytest.fixture
def on_host(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The checker: the host's initial namespace on boot `boot-1`, host name `host`."""
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(pp, "_boot_and_pidns", lambda: ("boot-1", str(pp._INITIAL_PIDNS)))
    monkeypatch.setattr(pp.socket, "gethostname", lambda: "host")

    def census(pidns: str, start: str, proc: str = "/proc") -> int:
        asked.append((pidns, start))
        return 41

    monkeypatch.setattr(pp, "namespace_census", census)
    return asked


def test_a_removed_containers_run_is_proven_stopped_from_the_host(
    on_host: list[tuple[str, str]],
) -> None:
    proof = _proof()
    assert pp.stopped_evidence(proof) == "pidns-census-v1|boot-1|4026532266|41"
    # The container's host name never matches the host's; the boot binds the proof.
    assert pp.proves_stopped(pp.certified(proof))
    # The census gets the participant's start, which dates its namespace's init.
    assert on_host == [("4026532266", "900"), ("4026532266", "900")]


@pytest.mark.parametrize(
    "proof",
    [
        _proof(boot="boot-0"),  # another boot: the census says nothing about it
        _proof(container=""),  # a process outside any container
        _proof(container="", host="host"),
    ],
)
def test_only_a_container_run_of_this_boot_takes_the_census(
    on_host: list[tuple[str, str]], proof: str
) -> None:
    assert pp.stopped_evidence(proof) is None
    assert on_host == []


def test_the_census_refusal_refuses(
    monkeypatch: pytest.MonkeyPatch, on_host: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(pp, "namespace_census", lambda pidns, start, proc="/proc": None)
    assert pp.stopped_evidence(_proof()) is None


def test_the_retirement_keeps_the_census_beside_the_unchanged_certificate(
    on_host: list[tuple[str, str]],
) -> None:
    participant = uuid4()
    proof = retirement.death_proof(participant, _proof(), after=5)
    assert proof is not None
    assert proof.host_proof == pp.certified(_proof())
    assert proof.evidence == "pidns-census-v1|boot-1|4026532266|41"


@pytest.mark.asyncio
async def test_the_retired_row_carries_the_census(on_host: list[tuple[str, str]]) -> None:
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    proof = retirement.death_proof(uuid4(), _proof(), after=5)
    assert proof is not None
    await store.record_retirement(proof, ch=ch)
    (row,) = ch.insert.await_args.args[1]
    assert row["state"] == "retired" and pp.has_certificate(row["host_proof"])
    assert row["exit_evidence"] == "pidns-census-v1|boot-1|4026532266|41"
    assert ch.insert.await_args.kwargs == {"required_columns": {"exit_evidence"}}


@pytest.mark.asyncio
async def test_a_death_retirement_keeps_the_participants_last_beat() -> None:
    """Stamped at insert, the row of a participant dead for hours would read as one that
    ran until its retirement (attach's watch counts the participants retired after its
    rescan started)."""
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    beat = datetime(2026, 1, 1, tzinfo=UTC)
    proof = retirement.RetirementProof(uuid4(), pp.certified(_proof()), 5)
    await store.record_retirement(proof, ch=ch, last_beat=beat)
    (row,) = ch.insert.await_args.args[1]
    assert (row["state"], row["heartbeat_at"]) == ("retired", beat)


@pytest.mark.asyncio
async def test_every_other_retirement_writes_the_row_it_always_wrote() -> None:
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    proof = retirement.RetirementProof(uuid4(), pp.certified(_proof()), 5)
    await store.record_retirement(proof, ch=ch)
    (row,) = ch.insert.await_args.args[1]
    assert "exit_evidence" not in row and ch.insert.await_args.kwargs == {}


def test_a_same_namespace_death_records_no_census(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pp, "_boot_and_pidns", lambda: ("boot-1", "4026532266"))
    monkeypatch.setattr(pp.socket, "gethostname", lambda: "c0ffee")
    monkeypatch.setattr(pp.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    proof = retirement.death_proof(uuid4(), _proof(), after=5)
    assert proof is not None and proof.evidence == ""
