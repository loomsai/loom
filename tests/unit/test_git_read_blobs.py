"""`gitrepo.read_blobs`: a scope bundle's sources by blob id through one
`git cat-file --batch`, cut where its caller's order and caps say."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index import gitrepo
from server.code.domain.git_blob import blob_sha
from server.settings import settings

pytestmark = pytest.mark.asyncio


def _git(cwd: Path, *args: str, input: bytes | None = None) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    out = subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=input, capture_output=True, check=True
    )
    return out.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "--quiet", "--bare")
    return tmp_path


def _blob(repo: Path, data: bytes) -> str:
    oid = _git(repo, "hash-object", "-w", "--stdin", input=data)
    assert oid == blob_sha(data)
    return oid


async def test_thousands_of_ids_in_one_call_do_not_deadlock(repo: Path) -> None:
    # 4,000 distinct blobs: 164 KB of ids to git and about 1 MB of replies back, past both
    # pipes and the stream's buffers, so a reader that wrote every id before reading
    # would wait on git while git waits on it.
    blobs = {blob_sha(d): d for d in (f"blob {i}\n".encode() * 20 for i in range(4_000))}
    stream = b"".join(b"blob\ndata %d\n%s\n" % (len(d), d) for d in blobs.values())
    _git(repo, "fast-import", "--quiet", input=stream)
    got = await asyncio.wait_for(
        gitrepo.read_blobs(str(repo), list(blobs), max_bytes_each=1 << 20, max_total=1 << 30),
        60,
    )
    assert got == blobs


async def test_a_missing_id_is_none_and_the_rest_are_read(repo: Path) -> None:
    present = _blob(repo, b"print('x')\n")
    absent = "0" * 40
    got = await gitrepo.read_blobs(
        str(repo), [absent, present], max_bytes_each=1_000, max_total=1_000
    )
    assert got == {absent: None, present: b"print('x')\n"}


async def test_an_empty_blob_reads_as_no_bytes(repo: Path) -> None:
    # An empty `__init__.py`, which a bundle sends whole.
    empty, after = _blob(repo, b""), _blob(repo, b"x = 1\n")
    got = await gitrepo.read_blobs(str(repo), [empty, after], max_bytes_each=100, max_total=100)
    assert got == {empty: b"", after: b"x = 1\n"}


async def test_a_blob_over_its_cap_ends_the_read(repo: Path) -> None:
    small, big, after = (_blob(repo, data) for data in (b"a\n", b"b" * 500, b"c\n"))
    got = await gitrepo.read_blobs(
        str(repo), [small, big, after], max_bytes_each=100, max_total=10_000
    )
    assert got == {small: b"a\n", big: None, after: None}


async def test_the_total_cap_cuts_the_read_in_the_callers_order(repo: Path) -> None:
    first, second, third = (_blob(repo, bytes([65 + i]) * 60) for i in range(3))
    got = await gitrepo.read_blobs(
        str(repo), [first, second, third], max_bytes_each=100, max_total=130
    )
    assert got == {first: b"A" * 60, second: b"B" * 60, third: None}


@pytest.mark.parametrize(
    "bad", ["abcd", "z" * 40, "--batch-all-objects", "a" * 41, "a" * 39 + "\n", ""]
)
async def test_an_invalid_id_never_reaches_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    good = _blob(repo, b"ok\n")
    sent: list[bytes] = []
    spawn = asyncio.create_subprocess_exec

    async def spy(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        proc = await spawn(*args, **kwargs)  # type: ignore[arg-type]
        assert proc.stdin is not None
        write = proc.stdin.write
        proc.stdin.write = lambda data: (sent.append(data), write(data))[1]  # type: ignore[method-assign]
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    got = await gitrepo.read_blobs(str(repo), [bad, good], max_bytes_each=100, max_total=100)
    assert got == {bad: None, good: b"ok\n"}
    assert sent == [good.encode() + b"\n"]


async def test_only_invalid_ids_start_no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("git started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    assert await gitrepo.read_blobs("/nowhere", ["xyz"], max_bytes_each=1, max_total=1) == {
        "xyz": None
    }


async def test_a_timeout_raises_and_reaps_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A `git` that never answers: the read times out, and the process is killed and
    # waited for, not left behind.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "pid"
    fake = bin_dir / "git"
    fake.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(gitrepo, "auth_env", lambda *a, **k: {"PATH": os.environ["PATH"]})
    monkeypatch.setattr(settings, "code_git_timeout_s", 0.5)
    with pytest.raises(gitrepo.GitTimedOut):
        await gitrepo.read_blobs(str(tmp_path), ["a" * 40], max_bytes_each=10, max_total=10)
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
