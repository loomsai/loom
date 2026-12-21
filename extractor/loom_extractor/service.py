"""The reference extractor's HTTP service, version 1 of the wire contract
(docs/reference/extractor-contract.md):

- `GET /v1/capabilities`: the formats this extractor parses and the options
  each takes.
- `POST /v1/extract?format=<f>&name=<file name>[&encoding=..][&sql_dialect=..]`:
  the original's bytes in the body, the artifact JSON back. A source it cannot
  extract is a 422 with `{"error": {"code", "message"}}`.
- `GET /healthz`: liveness, without the token.

Every `/v1` call needs `Authorization: Bearer <LOOM_EXTRACTOR_TOKEN>`. Each
extraction runs in a child process (`child`) under its own memory and CPU
limits (on macOS the service stops a child past its memory, `_watch_memory`),
killed at the wall-clock timeout or when its output passes the artifact bound;
at most `concurrency` (1 by default) read their source and run
at once, and the rest wait. The service and every child are non-dumpable, so
a child cannot read the token through /proc; they set no-new-privileges, so
no exec gives a child a privilege; a child can start no process, so none
outlives its extraction; and a child can make no socket (seccomp), so one a
hostile source takes over reaches no address while it runs alone (concurrency 1,
the default; see `Config.concurrency`). On macOS a Seatbelt profile stands for
those (`child.confine`). With `LOOM_EXTRACTOR_PRIVATE_DIR` (a supervisor sets it to
its data directory when the extractor runs as the user, with no container
around it) a child reads only what Python loads it from and the system's own
files and nothing in that directory: Landlock on Linux, which the service then
requires. On macOS the profile holds a child to those reads with or without it.
Windows starts each parser in a job and an AppContainer with no capabilities.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import hmac
import json
import math
import os
import re
import signal
import struct
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from loom_extractor import child
from loom_extractor.source import BINARY_PARSED, PARSED_FORMATS
from loom_extractor.stt.config import SttConfig

if TYPE_CHECKING:
    from loom_extractor.stt.profiles import Declared

CONTRACT_VERSION = 1
NAME = "loom-reference"
VERSION = "1"  # the service; each artifact names its own parser and parser_version
_FORMAT_OPTIONS = {fmt: [] if fmt in BINARY_PARSED else ["encoding"] for fmt in PARSED_FORMATS} | {
    "sql": ["encoding", "sql_dialect"]
}
_READ_CHUNK = 64 * 1024
_REAP_S = 5.0  # how long a stopped child's pipes may stay open
# The directory holding `loom_extractor`, for a child started with no environment,
# and the module the child runs.
_PACKAGE_ROOT = str(Path(child.__file__).resolve().parent.parent)
_CHILD_MODULE = "loom_extractor.child"


# Tesseract's model names (`eng`, `chi_sim`), joined by `+`.
_LANGUAGES = re.compile(r"[a-z][a-z_]{1,15}(\+[a-z][a-z_]{1,15}){0,7}")


def number[N: (int, float)](env: Mapping[str, str], name: str, default: N, kind: type[N]) -> N:
    """The setting `name` read as `kind`, or `default` when it is unset; a value
    that is not one raises SystemExit naming the setting."""
    if name not in env:
        return default
    try:
        return kind(env[name])
    except ValueError:
        whole = "a whole number" if kind is int else "a number"
        raise SystemExit(f"{name} must be {whole}, not {env[name]!r}") from None


@dataclass(frozen=True)
class Config:
    token: str
    timeout_s: float = 120.0
    memory_mb: int = 1024
    # One at a time by default: a child is readable by a process of its user until
    # it has made itself non-dumpable, so a second child running beside it could
    # read its source then. Scale out with more service replicas instead.
    concurrency: int = 1
    max_bytes: int = 64 * 1024 * 1024
    max_artifact_bytes: int = 64 * 1024 * 1024
    # OCR of a scanned page and of a picture that covers a fifth of a page or a
    # slide, when the image installs it (ocr.py).
    ocr: bool = True
    ocr_languages: str = "eng"
    ocr_max_images: int = 30
    # A directory a child may not read (`child.confine`): the user's own data.
    private_dir: str = ""
    windows_runtime: Path | None = None
    # The transcriber's settings (`LOOM_EXTRACTOR_STT=on`); None runs the document parsers.
    # In that mode `memory_mb` is the decode child's address space and `concurrency` the
    # jobs at once; `max_bytes`, `timeout_s` and the OCR settings are not read.
    stt: SttConfig | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        """The service's settings from `LOOM_EXTRACTOR_*`. A token is required:
        the service refuses to start without one of at least 16 characters, or
        with a limit that is not above 0."""
        token = env.get("LOOM_EXTRACTOR_TOKEN", "")
        if len(token) < 16:
            raise SystemExit("LOOM_EXTRACTOR_TOKEN must be set, at least 16 characters")
        d = cls(token=token)
        config = cls(
            token=token,
            timeout_s=number(env, "LOOM_EXTRACTOR_TIMEOUT_S", d.timeout_s, float),
            memory_mb=number(env, "LOOM_EXTRACTOR_MEMORY_MB", d.memory_mb, int),
            concurrency=number(env, "LOOM_EXTRACTOR_CONCURRENCY", d.concurrency, int),
            max_bytes=number(env, "LOOM_EXTRACTOR_MAX_BYTES", d.max_bytes, int),
            max_artifact_bytes=number(
                env, "LOOM_EXTRACTOR_MAX_ARTIFACT_BYTES", d.max_artifact_bytes, int
            ),
            ocr=env.get("LOOM_EXTRACTOR_OCR", "on") != "off",
            ocr_languages=env.get("LOOM_EXTRACTOR_OCR_LANGUAGES", d.ocr_languages),
            ocr_max_images=number(env, "LOOM_EXTRACTOR_OCR_MAX_IMAGES", d.ocr_max_images, int),
            private_dir=env.get("LOOM_EXTRACTOR_PRIVATE_DIR", d.private_dir),
            stt=SttConfig.from_env(env),
        )
        if config.private_dir and not os.path.isabs(config.private_dir):
            raise SystemExit("LOOM_EXTRACTOR_PRIVATE_DIR must be an absolute path")
        if env.get("LOOM_EXTRACTOR_OCR", "on") not in ("on", "off"):
            raise SystemExit("LOOM_EXTRACTOR_OCR must be on or off")
        if not _LANGUAGES.fullmatch(config.ocr_languages):
            raise SystemExit(
                "LOOM_EXTRACTOR_OCR_LANGUAGES must be model names joined by +, such as eng+deu"
            )
        if config.ocr_max_images < 0:
            raise SystemExit("LOOM_EXTRACTOR_OCR_MAX_IMAGES must be 0 or more")
        for name in ("timeout_s", "memory_mb", "concurrency", "max_bytes", "max_artifact_bytes"):
            value = getattr(config, name)
            if not math.isfinite(value) or value <= 0:  # 0 slots would leave every call waiting
                raise SystemExit(f"LOOM_EXTRACTOR_{name.upper()} must be a number above 0")
        return config


def error_response(
    status: int, code: str, message: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    body = {"error": {"code": code, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


def authorizer(token: str) -> Callable[[Request], bool]:
    """Whether a request carries `Authorization: Bearer <token>`, compared in constant time."""
    bearer = f"Bearer {token}".encode()

    def authorized(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), bearer)

    return authorized


def declares_over(request: Request, cap: int) -> bool:
    """Whether the request's Content-Length declares a body of over `cap` bytes."""
    declared = request.headers.get("content-length", "")
    return declared.isascii() and declared.isdigit() and int(declared) > cap


class Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def _read_capped(
    stream: asyncio.StreamReader, cap: int, stop: Callable[[], None]
) -> bytes | None:
    """The stream to its end, or None once it passes `cap`: the child is stopped
    then and the rest read and dropped, so the pipe closes."""
    out: bytearray | None = bytearray()
    while chunk := await stream.read(_READ_CHUNK):
        if out is None:
            continue
        out += chunk
        if len(out) > cap:
            out = None
            stop()
    return None if out is None else bytes(out)


# The native readers' own threads and allocators, held to what the child's
# address-space limit allows: Arrow's default pool reserves arenas the system
# allocator does not, and where numpy is installed beside pyarrow (a
# development environment; the image has none) pyarrow loads it, whose OpenBLAS
# reserves a buffer per thread.
_NATIVE_ENV = {
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "OMP_THREAD_LIMIT": "1",  # Tesseract's OpenMP, which would start threads a child may not
    "ARROW_DEFAULT_MEMORY_POOL": "system",
}


async def drain(stream: asyncio.StreamReader) -> None:
    # A parser can put source bytes in stderr; consume them without retaining or logging them.
    while await stream.read(_READ_CHUNK):
        pass


# How often the service reads a macOS child's memory: a parser that allocates
# faster than this can pass its limit by what it allocates in one interval.
_MEMORY_POLL_S = 0.01


@functools.cache
def _libsystem() -> ctypes.CDLL:
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib")


def footprint(pid: int) -> int:
    """A macOS process's physical footprint in bytes (`proc_pid_rusage`, the
    figure the kernel kills on under memory pressure: resident and compressed
    memory), or 0 once it has exited."""
    info = ctypes.create_string_buffer(96)  # struct rusage_info_v0
    if _libsystem().proc_pid_rusage(pid, 0, info) != 0:  # RUSAGE_INFO_V0
        return 0
    return int(struct.unpack_from("=Q", info, 72)[0])  # ri_phys_footprint


async def _watch_memory(pid: int, limit: int, stop: Callable[[], None]) -> None:
    """macOS, where a child cannot limit its own address space: returns once the
    child's footprint passes `limit`, when it is stopped; else runs until cancelled."""
    while True:
        if footprint(pid) > limit:
            stop()
            return
        await asyncio.sleep(_MEMORY_POLL_S)


def child_env() -> dict[str, str]:
    """A Linux or macOS child's whole environment: what Python needs to find this
    package, and the native libraries' settings (`_NATIVE_ENV`)."""
    return {"PYTHONPATH": _PACKAGE_ROOT, "PATH": os.defpath, "LC_ALL": "C.UTF-8", **_NATIVE_ENV}


def child_command(module: str, limits: Mapping[str, object]) -> tuple[list[str], dict[str, str]]:
    """The argv and environment of a Linux or macOS child that runs `module`: no
    directory of its own on `sys.path` (`-P`), only its limits on its command line,
    and no environment beyond `child_env`."""
    return [sys.executable, "-B", "-s", "-P", "-m", module, json.dumps(limits)], child_env()


def stop_child(proc: asyncio.subprocess.Process) -> None:
    """Kill a child started in its own session, with its process group (on Windows the
    helper, whose job closes with it)."""
    with contextlib.suppress(ProcessLookupError):
        if sys.platform == "win32":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)


async def reap_child(proc: asyncio.subprocess.Process) -> None:
    """A child still running when its call ends (a timeout, a cancel) is stopped, and
    what it left in its pipes read so they close and `wait` returns, within a bound."""
    if proc.returncode is not None:
        return
    stop_child(proc)
    assert proc.stdout is not None and proc.stderr is not None
    try:
        async with asyncio.timeout(_REAP_S):
            await asyncio.gather(proc.stdout.read(), proc.stderr.read())
            await proc.wait()
    except TimeoutError:
        # The child is killed. Logging this request would reveal its existence.
        pass


async def run_child(config: Config, data: bytes, request: dict[str, object]) -> bytes:
    """The artifact JSON of one extraction, or Refused. The child runs in `/`
    with no environment beyond what Python needs to find this package and the
    native libraries' settings (`_NATIVE_ENV`), no directory of its own on
    `sys.path` (`-P`), and only its limits on its command line; the request
    and the bytes go on stdin."""
    limits = {
        "memory_bytes": config.memory_mb * 1024 * 1024,
        "cpu_s": max(1, int(config.timeout_s)),
        "ocr": {
            "enabled": config.ocr,
            "languages": config.ocr_languages,
            "max_images": config.ocr_max_images,
        },
        "private_dir": config.private_dir,
    }
    if sys.platform == "win32":
        if config.windows_runtime is None:
            raise RuntimeError("the Windows parser isolation check has not run")
        from loom_extractor.windows_runtime import command, environment

        argv = command(config.windows_runtime, json.dumps(limits))
        env = {**environment(config.windows_runtime), **_NATIVE_ENV}
        cwd = str(config.windows_runtime)
    else:
        argv, env = child_command(_CHILD_MODULE, limits)
        cwd = "/"
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    stop = functools.partial(stop_child, proc)

    async def feed() -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stdin.write(json.dumps(request).encode() + b"\n")
            stdin.write(data)
            await stdin.drain()
            stdin.close()

    async def run() -> tuple[bytes | None, int]:
        _, out, _ = await asyncio.gather(
            feed(), _read_capped(stdout, config.max_artifact_bytes, stop), drain(stderr)
        )
        return out, await proc.wait()

    memory = (
        asyncio.ensure_future(_watch_memory(proc.pid, config.memory_mb * 1024 * 1024, stop))
        if sys.platform == "darwin"
        else None
    )
    try:
        out, code = await asyncio.wait_for(run(), config.timeout_s)
    except TimeoutError as e:
        raise Refused("timeout", f"the extraction took over {config.timeout_s:g} s") from e
    finally:
        if memory is not None and not memory.done():
            memory.cancel()
        await reap_child(proc)  # on a timeout or a cancel the child is still running
    if memory is not None and memory.done() and not memory.cancelled():
        raise Refused("resource_limit", "the extraction ran out of its memory limit")
    if out is None:
        raise Refused("resource_limit", f"the artifact is over {config.max_artifact_bytes} bytes")
    if code == 0:
        return out
    if code == child.EXIT_RESOURCE_LIMIT:
        raise Refused("resource_limit", "the parser crashed or reached its CPU or memory limit")
    if code == child.EXIT_REFUSED:
        refused = json.loads(out)["error"]
        raise Refused(refused["code"], refused["message"])
    if code < 0:  # a signal: the CPU limit's SIGXCPU, or the kernel's at the memory limit
        raise Refused("resource_limit", f"the extraction was stopped by signal {-code}")
    # Not the parser (a parser's exception is the child's own `corrupt`): a fault
    # before it ran, such as a refused prctl or a missing import, worth a retry.
    raise RuntimeError("the extraction failed")


async def _disconnected(request: Request) -> None:
    """Returns when the caller disconnects. Called once the body is read, so
    every message left is the disconnect."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def unless_disconnected[T](request: Request, work: Awaitable[T]) -> T:
    """`work`'s result, run beside a watch on the connection once the body is read; on
    a disconnect first, `work` is cancelled, which stops what it started, before
    ClientDisconnect is raised, so nothing of it runs on once the slot is given back."""
    job = asyncio.ensure_future(work)
    gone = asyncio.ensure_future(_disconnected(request))
    try:
        await asyncio.wait({job, gone}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # The caller left, or this handler was cancelled.
        gone.cancel()
        if not job.done():
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError  # the handler's own cancel goes on
    if job.cancelled():
        raise ClientDisconnect
    return job.result()


def create_app(config: Config, declared: Declared | None = None) -> Starlette:
    """The service's routes: the document parsers', or with `config.stt` the
    transcriber's (`stt.app`), serving what its start `declared`."""
    if config.stt is not None:
        from loom_extractor.stt import app

        assert declared is not None, "the transcriber serves what its start declared"
        return app.create(config, declared)
    slots = asyncio.Semaphore(config.concurrency)
    authorized = authorizer(config.token)

    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def capabilities(request: Request) -> Response:
        if not authorized(request):
            return error_response(401, "unauthorized", "a valid bearer token is required")
        return JSONResponse(
            {
                "contract_version": CONTRACT_VERSION,
                "extractor": {"name": NAME, "version": VERSION},
                "max_bytes": config.max_bytes,
                # every DOCX, HTML and PDF artifact says whether it checked for hidden text
                "hidden_text": True,
                "formats": [
                    {"format": fmt, "options": opts} for fmt, opts in _FORMAT_OPTIONS.items()
                ],
            }
        )

    async def _extract_request(request: Request) -> Response:
        if not authorized(request):
            return error_response(401, "unauthorized", "a valid bearer token is required")
        params = dict(request.query_params)
        fmt, name = params.pop("format", ""), params.pop("name", "")
        if fmt not in _FORMAT_OPTIONS:
            return error_response(
                422, "format_unavailable", f"this extractor does not parse {fmt!r}"
            )
        unknown = sorted(set(params) - set(_FORMAT_OPTIONS[fmt]))
        if unknown:
            return error_response(422, "invalid_option", f"{fmt} takes no option {unknown[0]!r}")
        if declares_over(request, config.max_bytes):
            return error_response(422, "too_large", f"the source is over {config.max_bytes} bytes")
        # The body is read under the slot, so `concurrency` bounds the originals held
        # in memory as well as the children.
        async with slots:
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > config.max_bytes:
                    return error_response(
                        422, "too_large", f"the source is over {config.max_bytes} bytes"
                    )
            extraction = run_child(
                config, bytes(body), {"format": fmt, "name": name, "options": params}
            )
            try:
                out = await unless_disconnected(request, extraction)
            except ClientDisconnect:
                return error_response(499, "client_gone", "the caller disconnected")
            except Refused as e:
                return error_response(422, e.code, str(e))
        return Response(out, media_type="application/json")

    async def extract(request: Request) -> Response:
        try:
            return await _extract_request(request)
        except Exception:  # noqa: BLE001 — request faults must not reach server traceback logs
            return error_response(500, "extractor_error", "the extraction failed")

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/v1/capabilities", capabilities),
            Route("/v1/extract", extract, methods=["POST"]),
        ]
    )
