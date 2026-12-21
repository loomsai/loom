"""The transcriber's children under their real entries (`stt.decode.main`,
`stt.model.main`), each with a probe in place of its work: neither makes a socket or
an io_uring, nor reaches another process; the decode child starts no thread and no
process and reads the media only through its inherited descriptor; the model process
starts threads and no process, reads its models and no job file, and writes nothing.
The openai_compatible backend's calls come from the service's own process, so a job's
children stay held to this whichever backend runs."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import os
import platform
import sys
import textwrap
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from loom_extractor import child, service
from loom_extractor.stt import pipeline
from loom_extractor.stt.model import ModelRequest
from tests.unit.test_extractor_service import _PROBES

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or child.landlock_abi() < 1,
    reason="the transcriber's children need Linux with Landlock",
)

# Run inside the child once it is confined: each probe's outcome, as an errno name,
# "ran", or "refused" for a thread the interpreter could not start.
HOOK = """
import ctypes, errno, json, os, platform, socket, sys, threading

def outcome(call):
    try:
        call()
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
    except RuntimeError:
        return "refused"
    return "ran"

def syscall(nr):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    if libc.syscall(nr, ctypes.c_long(-1), *[ctypes.c_long(0)] * 5) == -1:
        return errno.errorcode.get(ctypes.get_errno(), "?")
    return "ran"

def fork():
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)

def thread():
    t = threading.Thread(target=lambda: None)
    t.start()
    t.join()

def probes(fd, media, models):
    seen = {}
    for family in ("AF_INET", "AF_INET6", "AF_UNIX", "AF_NETLINK"):
        kind = socket.SOCK_RAW if family == "AF_NETLINK" else socket.SOCK_STREAM
        seen[family] = outcome(lambda: socket.socket(getattr(socket, family), kind).close())
    seen["socketpair"] = outcome(lambda: [s.close() for s in socket.socketpair()])
    for name, nr in PROBES[platform.machine()].items():
        seen[name] = syscall(nr)
    seen["fork"] = outcome(fork)
    seen["posix_spawn"] = outcome(lambda: os.posix_spawn("/bin/true", ["true"], {}))
    seen["clone3"] = syscall(435)
    seen["thread"] = outcome(thread)
    seen["media_path"] = outcome(lambda: open(media, "rb").close())
    seen["fd"] = os.pread(fd, 4, 0).hex()
    seen["models"] = outcome(lambda: os.listdir(models))
    seen["create"] = outcome(lambda: open(os.path.join(models, "new"), "wb").close())
    seen["create_job"] = outcome(lambda: open(media + ".new", "wb").close())
    sys.stdout.write(json.dumps(seen))
    sys.stdout.flush()
    os._exit(0)
"""

STUBS = {
    "stub_decode": (
        "from loom_extractor.stt import decode\n"
        "decode.probe = lambda fd: probes(fd, MEDIA, MODELS)\n"
        "sys.exit(decode.main(sys.argv))\n"
    ),
    "stub_model": (
        "from loom_extractor.stt import model\n"
        "model.run = lambda request, fd: probes(fd, MEDIA, request.models_dir)\n"
        "sys.exit(model.main(sys.argv))\n"
    ),
}


def _host_refuses() -> set[str]:
    """The probes this host refuses unconfined (a container's own seccomp profile),
    which would pass without the child's filter and so are not counted."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    args = ctypes.c_long(-1), *[ctypes.c_long(0)] * 5
    return {
        name
        for name, nr in _PROBES[platform.machine()].items()
        if libc.syscall(nr, *args) == -1 and ctypes.get_errno() == errno.EPERM
    }


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, limits: dict[str, Any]
) -> dict[str, str]:
    """`module`'s entry under `limits`, the media inherited; what its probe saw."""
    job, models, stubs = tmp_path / "job", tmp_path / "models", tmp_path / "stubs"
    for path in (job, models, stubs):
        path.mkdir(exist_ok=True)
    media = job / "media"
    media.write_bytes(b"RIFF" + bytes(64))
    (models / "model.onnx").write_bytes(b"weights")
    (stubs / f"{module}.py").write_text(
        textwrap.dedent(HOOK).replace("PROBES", repr(_PROBES))
        + f"MEDIA, MODELS = {str(media)!r}, {str(models)!r}\n"
        + STUBS[module]
    )
    monkeypatch.setattr(service, "_PACKAGE_ROOT", f"{stubs}{os.pathsep}{service._PACKAGE_ROOT}")
    request = ModelRequest("regions", "cpu", str(models), 1, True, 10.0)

    async def run() -> pipeline._Ended:
        fd = os.open(media, os.O_RDONLY)
        try:
            body = json.dumps(asdict(request)).encode()
            return await pipeline._run(module, limits, fd, stdin=body, stdout_cap=1 << 20)
        finally:
            os.close(fd)

    ended = asyncio.run(run())
    assert ended.code == 0, ended.stderr
    return json.loads(ended.stdout)


def _no_socket_and_no_other_process(seen: dict[str, str]) -> None:
    for name in ("AF_INET", "AF_INET6", "AF_UNIX", "AF_NETLINK", "socketpair", "io_uring"):
        assert seen[name] == "EPERM", (name, seen[name])
    refused = {name for name in _PROBES[platform.machine()] if seen[name] == "EPERM"}
    assert set(_PROBES[platform.machine()]) - _host_refuses() <= refused, seen


def test_the_decode_child_makes_no_socket_thread_or_process_and_reads_only_its_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = {"mode": "probe", "memory_bytes": 768 << 20, "cpu_s": 30, "private_dir": ""}
    seen = _run(tmp_path, monkeypatch, "stub_decode", limits)
    _no_socket_and_no_other_process(seen)
    assert seen["thread"] == "refused"
    assert seen["fork"] != "ran" and seen["posix_spawn"] != "ran"
    assert seen["media_path"] == "EACCES"
    assert seen["fd"] == b"RIFF".hex()
    assert seen["models"] == "EACCES"  # the models are the model process's alone
    assert seen["create_job"] == "EACCES"


def test_the_model_process_starts_threads_and_no_process_and_reads_only_its_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = {
        "models_dir": str(tmp_path / "models"),
        "memory_bytes": 6144 << 20,
        "cpu_s": 60,
        "private_dir": "",
    }
    seen = _run(tmp_path, monkeypatch, "stub_model", limits)
    _no_socket_and_no_other_process(seen)
    assert (seen["fork"], seen["posix_spawn"], seen["clone3"]) == ("EPERM", "EPERM", "ENOSYS")
    assert seen["thread"] == "ran"
    assert seen["models"] == "ran"
    assert seen["media_path"] == "EACCES"
    assert seen["fd"] == b"RIFF".hex()
    assert (seen["create"], seen["create_job"]) == ("EACCES", "EACCES")
