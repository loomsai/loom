"""A root process in the host's initial PID namespace proves a removed container's
run and its descendants exited: no process left in the recorded PID namespace or one
nested under it (server/core/provider_process.py `namespace_census`)."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from server.core import provider_process as pp
from server.core import retirement
from server.insights.store import provider_participants as store


class FakeProc:
    """A procfs in `tmp_path`: each namespace is a file, each `<pid>/ns/pid` a hard
    link to its namespace's file (so `fstat` names the namespace), and NS_GET_PARENT
    opens the parent's file."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.proc = root / "proc"
        self.nsfs = root / "nsfs"
        self.proc.mkdir()
        self.nsfs.mkdir()
        self.parents: dict[int, int | None] = {}
        self.host = self.namespace("host", None)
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

    def process(self, pid: int, namespace: str) -> Path:
        d = self.proc / str(pid)
        (d / "ns").mkdir(parents=True)
        os.link(self.nsfs / namespace, d / "ns" / "pid")
        return d

    def vanished(self, pid: int) -> None:
        (self.proc / str(pid) / "ns").mkdir(parents=True)
        (self.proc / str(pid) / "ns" / "pid").symlink_to("gone")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeProc:
    if not hasattr(os, "link") or pp.sys.platform != "linux":
        pytest.skip("the census reads a Linux procfs")
    return FakeProc(tmp_path, monkeypatch)


def _census(fake: FakeProc, namespace: str) -> int | None:
    return pp.namespace_census(str(fake.names[namespace]), str(fake.proc))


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
    assert pp.namespace_census("not-a-number", str(fake.proc)) is None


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
def on_host(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The checker: the host's initial namespace on boot `boot-1`, host name `host`."""
    asked: list[str] = []
    monkeypatch.setattr(pp, "_boot_and_pidns", lambda: ("boot-1", str(pp._INITIAL_PIDNS)))
    monkeypatch.setattr(pp.socket, "gethostname", lambda: "host")

    def census(pidns: str, proc: str = "/proc") -> int:
        asked.append(pidns)
        return 41

    monkeypatch.setattr(pp, "namespace_census", census)
    return asked


def test_a_removed_containers_run_is_proven_stopped_from_the_host(on_host: list[str]) -> None:
    proof = _proof()
    assert pp.stopped_evidence(proof) == "pidns-census-v1|boot-1|4026532266|41"
    # The container's host name never matches the host's; the boot binds the proof.
    assert pp.proves_stopped(pp.certified(proof))
    assert on_host == ["4026532266", "4026532266"]


@pytest.mark.parametrize(
    "proof",
    [
        _proof(boot="boot-0"),  # another boot: the census says nothing about it
        _proof(container=""),  # a process outside any container
        _proof(container="", host="host"),
    ],
)
def test_only_a_container_run_of_this_boot_takes_the_census(on_host: list[str], proof: str) -> None:
    assert pp.stopped_evidence(proof) is None
    assert on_host == []


def test_the_census_refusal_refuses(monkeypatch: pytest.MonkeyPatch, on_host: list[str]) -> None:
    monkeypatch.setattr(pp, "namespace_census", lambda pidns, proc="/proc": None)
    assert pp.stopped_evidence(_proof()) is None


def test_the_retirement_keeps_the_census_beside_the_unchanged_certificate(
    on_host: list[str],
) -> None:
    participant = uuid4()
    proof = retirement.death_proof(participant, _proof(), after=5)
    assert proof is not None
    assert proof.host_proof == pp.certified(_proof())
    assert proof.evidence == "pidns-census-v1|boot-1|4026532266|41"


@pytest.mark.asyncio
async def test_the_retired_row_carries_the_census(on_host: list[str]) -> None:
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
