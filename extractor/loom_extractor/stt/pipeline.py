"""One transcription job: the spooled body in a per-job working directory, the
decode child's probe and PCM, the model process's words, and the artifact.

Every child starts in its own session from `service.child_command`, inherits one
read-only descriptor (the media, or the PCM) and nothing else, dies with the service
(`child.die_with_parent`), and its process group is killed in a `finally` whatever
ended the job: an answer, a refusal, the deadline, the caller's disconnect or a cancel.

On the openai_compatible backend the model process finds the speech regions and the
speakers alone, and this process posts each region to the configured endpoint
(`remote`, imported only then, so the local backend loads no HTTP client).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import secrets
import shutil
import signal
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from starlette.requests import Request

from loom_extractor import child
from loom_extractor.service import (
    Config,
    Refused,
    child_command,
    drain,
    reap_child,
    stop_child,
)
from loom_extractor.stt import diarize, transcript
from loom_extractor.stt.decode import SAMPLE_RATE, Probe
from loom_extractor.stt.model import MAX_OUTPUT_BYTES, MIN_SPEECH_S, ModelOutput, ModelRequest
from loom_extractor.stt.options import JobOptions
from loom_extractor.stt.profiles import FormatCaps

_DECODE_MODULE = "loom_extractor.stt.decode"  # tests point these at stub modules
_MODEL_MODULE = "loom_extractor.stt.model"
DEADLINE_SLACK_S = 240.0  # a job's deadline past its media's length times deadline_factor
PROBE_CPU_S = 30
PROBE_WALL_S = 60.0
MODEL_CPU_FACTOR = 3.0  # the model process's CPU seconds per media second, plus slack
MODEL_CPU_SLACK_S = 300
_STDERR_TAIL = 64 * 1024
_CHUNK = 1024 * 1024


class DeadlineExceeded(Exception):
    pass


class RemoteUnavailable(Exception):
    """The transcription endpoint gave no usable answer: the message names what it
    answered, never its path, its token or its body."""


@dataclass(frozen=True)
class Job:
    dir: Path  # <work_dir>/job-<16 hex>, 0700
    media: Path  # the spooled body, 0600
    pcm: Path  # the decoded audio
    id: str  # the hex: the only name of the job in a log

    @staticmethod
    def create(work_dir: Path) -> Job:
        job_id = secrets.token_hex(8)
        path = work_dir / f"job-{job_id}"
        path.mkdir(mode=0o700)
        return Job(path, path / "media", path / "audio.pcm", job_id)

    def remove(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _create(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _write_all(fd: int, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        view = view[os.write(fd, view) :]


async def spool(request: Request, path: Path, *, cap: int) -> int:
    """The request body into `path`, its size returned; `too_large` once past `cap`.
    A disconnect propagates; the caller removes the job."""
    fd = _create(path)
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > cap:
                raise Refused("too_large", f"the media is over {cap} bytes")
            _write_all(fd, chunk)
    finally:
        os.close(fd)
    return size


@dataclass(frozen=True)
class Transcribed:
    artifact: bytes
    seconds: float  # decoded
    speech_seconds: float
    speakers: int
    words: int


@dataclass(frozen=True)
class _Ended:
    code: int
    stderr: bytes  # its tail
    stdout: bytes  # kept, when not written to a file
    over: bool  # stdout passed its cap and the child was stopped


async def _run(
    module: str,
    limits: Mapping[str, Any],
    fd: int,
    *,
    stdin: bytes = b"",
    stdout: Path | None = None,
    stdout_cap: int,
    env: Mapping[str, str] | None = None,
) -> _Ended:
    """A child of `module` with `fd` inherited, `stdin` fed and `env` over the child
    environment, its stdout kept or written to the file `stdout`; past `stdout_cap`
    bytes the child is stopped. The child learns this process's id to die with it."""
    argv, base = child_command(module, {**limits, "fd": fd, "parent": os.getpid()})
    env = {**base, **(env or {})}
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd="/",
        env=env,
        pass_fds=(fd,),
        start_new_session=True,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    pipe_in, pipe_out, pipe_err = proc.stdin, proc.stdout, proc.stderr

    async def feed() -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            pipe_in.write(stdin)
            await pipe_in.drain()
            pipe_in.close()

    async def tail() -> bytes:
        kept = b""
        while chunk := await pipe_err.read(_CHUNK):
            kept = (kept + chunk)[-_STDERR_TAIL:]
        return kept

    async def read() -> tuple[bytes, bool]:
        out = bytearray()
        sink = _create(stdout) if stdout is not None else None
        size = 0
        try:
            while chunk := await pipe_out.read(_CHUNK):
                size += len(chunk)
                if size > stdout_cap:
                    stop_child(proc)
                    await drain(pipe_out)
                    return b"", True
                if sink is None:
                    out += chunk
                else:
                    _write_all(sink, chunk)
        finally:
            if sink is not None:
                os.close(sink)
        return bytes(out), False

    try:
        _, (out, over), err = await asyncio.gather(feed(), read(), tail())
        return _Ended(await proc.wait(), err, out, over)
    finally:
        await reap_child(proc)


def _last_line(stderr: bytes) -> dict[str, Any]:
    lines = stderr.strip().splitlines()
    try:
        doc = json.loads(lines[-1]) if lines else None
    except ValueError:
        doc = None
    return doc if isinstance(doc, dict) else {}


def _resource_ended(code: int) -> bool:
    """An exit at a CPU or memory limit: the child's own, or the kernel's signal."""
    return code in (child.EXIT_RESOURCE_LIMIT, -signal.SIGXCPU, -signal.SIGKILL)


def _decode_answer(ended: _Ended) -> dict[str, Any]:
    """The decode child's result line, or its refusal raised as `Refused`. A crash
    on the input repeats, so any other ending is the media's `corrupt`."""
    doc = _last_line(ended.stderr)
    if ended.code == child.EXIT_REFUSED and isinstance(doc.get("error"), dict):
        error = doc["error"]
        raise Refused(str(error.get("code", "corrupt"))[:40], str(error.get("message", ""))[:500])
    if _resource_ended(ended.code):
        raise Refused("resource_limit", "decoding reached its CPU or memory limit")
    if ended.code != 0:
        raise Refused("corrupt", "the media could not be decoded")
    return doc


def _decode_limits(config: Config, mode: str, cpu_s: int) -> dict[str, Any]:
    return {
        "mode": mode,
        "memory_bytes": config.memory_mb << 20,
        "cpu_s": cpu_s,
        "private_dir": config.private_dir,
    }


async def _probe(config: Config, job: Job) -> Probe:
    limits = _decode_limits(config, "probe", PROBE_CPU_S)
    fd = os.open(job.media, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        async with asyncio.timeout(PROBE_WALL_S):
            ended = await _run(_DECODE_MODULE, limits, fd, stdout_cap=_STDERR_TAIL)
    except TimeoutError as e:
        raise DeadlineExceeded from e
    finally:
        os.close(fd)
    try:
        return Probe.of(_decode_answer(ended))
    except ValueError as e:
        raise Refused("corrupt", "the media could not be probed") from e


async def _decode(config: Config, job: Job, *, bound: int) -> float:
    """The first audio stream into `job.pcm`; its length in seconds."""
    max_samples = bound * SAMPLE_RATE
    limits = _decode_limits(config, "decode", 60 + math.ceil(bound / 20))
    limits["max_samples"] = max_samples
    fd = os.open(job.media, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        ended = await _run(
            _DECODE_MODULE, limits, fd, stdout=job.pcm, stdout_cap=max_samples * 2 + 4096
        )
    finally:
        os.close(fd)
    if ended.over:
        raise Refused("too_long", "the audio is longer than its bound")
    _decode_answer(ended)
    return job.pcm.stat().st_size / (2 * SAMPLE_RATE)


# Each thread's malloc arena reserves address space that counts against the model's
# RLIMIT_AS; two arenas keep that reserve small at any thread count.
_MODEL_ENV = {"MALLOC_ARENA_MAX": "2"}


async def _model(config: Config, job: Job, request: ModelRequest) -> ModelOutput:
    stt = config.stt
    assert stt is not None
    limits = {
        "models_dir": str(stt.models_dir),
        "memory_bytes": stt.model_memory_mb << 20,
        "cpu_s": math.ceil(request.seconds * MODEL_CPU_FACTOR) + MODEL_CPU_SLACK_S,
        "private_dir": config.private_dir,
    }
    fd = os.open(job.pcm, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        body = json.dumps(asdict(request)).encode()
        ended = await _run(
            _MODEL_MODULE, limits, fd, stdin=body, stdout_cap=MAX_OUTPUT_BYTES, env=_MODEL_ENV
        )
    finally:
        os.close(fd)
    # An answer past its bound is checked first: the child stopped for it was killed.
    if ended.over:
        raise RuntimeError("the model process answered past its bound")
    if _resource_ended(ended.code):
        raise Refused("resource_limit", "the model reached its CPU or memory limit")
    if ended.code != 0:
        raise RuntimeError("the model process failed")
    return await asyncio.to_thread(ModelOutput.of, ended.stdout, seconds=request.seconds)


async def run_job(
    config: Config, job: Job, fmt: str, opts: JobOptions, caps: FormatCaps
) -> Transcribed:
    """The artifact of the media in `job.media`, or `Refused` with the code the
    caller answers; DeadlineExceeded once the job runs past its deadline."""
    stt = config.stt
    assert stt is not None
    bound = min(opts.max_media_seconds, stt.max_media_seconds)
    probe = await _probe(config, job)
    if probe.duration_s is not None and probe.duration_s > bound:
        raise Refused("too_long", f"the media is {probe.duration_s:.0f} s, over {bound} s")
    length = min(probe.duration_s or bound, bound)
    start = asyncio.get_running_loop().time()

    def deadline(media_s: float) -> float:
        return start + media_s * opts.deadline_factor + DEADLINE_SLACK_S

    try:
        async with asyncio.timeout_at(deadline(length)) as timeout:
            seconds = await _decode(config, job, bound=bound)
            # The container's declared length (its header, or an estimate from its first
            # frames) can understate its audio: the deadline follows the decoded length.
            timeout.reschedule(deadline(max(length, seconds)))
            if seconds < MIN_SPEECH_S:
                raise Refused("no_speech", "the media holds under a second of audio")
            remote = stt.backend == "openai_compatible"
            mode: Literal["transcribe", "regions"] = "regions" if remote else "transcribe"
            request = ModelRequest(
                mode, stt.profile, str(stt.models_dir), stt.threads, opts.diarize, seconds
            )
            out = await _model(config, job, request)
            if remote and out.speech_seconds >= MIN_SPEECH_S:
                from loom_extractor.stt import remote as endpoint

                words = await endpoint.transcribe_regions(
                    stt, job.pcm, out.regions, language=opts.language, vocabulary=opts.vocabulary
                )
                out = replace(out, words=tuple(words))
    except TimeoutError as e:
        raise DeadlineExceeded from e
    return await asyncio.to_thread(_assemble, fmt, probe, caps, opts, seconds, out)


def _assemble(
    fmt: str, probe: Probe, caps: FormatCaps, opts: JobOptions, seconds: float, out: ModelOutput
) -> Transcribed:
    """The artifact of a model process's answer. Run off the event loop: an answer
    within `ModelOutput.of`'s bounds can still take a while to assemble."""
    if out.speech_seconds < MIN_SPEECH_S:
        raise Refused("no_speech", "no speech was found")
    words, dropped = transcript.guard(out.words, out.regions)
    if not words:
        raise Refused("no_speech", "no speech was recognized")
    found = diarize.relabel(out.speakers) if opts.diarize else []
    speakers = transcript.assign_speakers(words, found)
    turns = transcript.turns(words, speakers, diarize=opts.diarize)
    if len(turns) > transcript.MAX_TURNS:
        raise Refused("resource_limit", f"the transcript is over {transcript.MAX_TURNS} turns")
    labels = len({t["speaker"] for t in turns if t["speaker"]})
    lost = transcript.lost_of(fmt, probe, caps, diarize=opts.diarize, speakers=labels, words=words)
    artifact = transcript.artifact(
        fmt,
        turns,
        seconds=seconds,
        speech_seconds=out.speech_seconds,
        lost=lost,
        caps=caps,
        opts=opts,
        dropped=dropped,
        speakers=labels,
    )
    return Transcribed(artifact.to_json(), seconds, out.speech_seconds, labels, len(words))
