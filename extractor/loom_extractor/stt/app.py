"""The transcriber's HTTP service, version 1 of the extractor contract
(docs/reference/extractor-contract.md, "The transcriber"):

- `GET /v1/capabilities`: the formats the qualification record qualifies
  (`qualify.declared`), `audio`, `video`, both or none, each with its options and its
  `media` capabilities.
- `POST /v1/extract?format=audio|video&name=<file name>[&language=..][&diarize=..]
  [&max_media_seconds=..][&deadline_factor=..]`: the media in the body, the
  transcript artifact back.
- `GET /healthz`: liveness, without the token; served once the startup check passed.

One job runs at a time per slot (`Config.concurrency`); a call while every slot is
taken is answered 429 `busy` with `Retry-After`, because a job can hold its slot for
hours and a queued call would hold the caller's connection as long. The job's working
directory is removed whatever ends the call. On the openai_compatible backend a job
whose endpoint gave no usable answer is 503 `remote_unavailable`, which a caller tries
again.
"""

from __future__ import annotations

import asyncio
import logging
import time

from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from loom_extractor.service import (
    CONTRACT_VERSION,
    Config,
    Refused,
    authorizer,
    declares_over,
    error_response,
    unless_disconnected,
)
from loom_extractor.stt import options, pipeline
from loom_extractor.stt.profiles import Declared

NAME = "loom-transcriber"
VERSION = "1"
RETRY_AFTER_S = 30
_log = logging.getLogger("loom_extractor.stt")


def _log_job(
    job: pipeline.Job, fmt: str, done: pipeline.Transcribed | None, code: str, wall_s: float
) -> None:
    """One line a job, of ids and counts: never a name, a word or the vocabulary."""
    seconds, speech, speakers, words = (
        (done.seconds, done.speech_seconds, done.speakers, done.words) if done else (0, 0, 0, 0)
    )
    _log.info(
        "transcription job=%s format=%s media_s=%.0f speech_s=%.0f speakers=%d words=%d "
        "outcome=%s wall_s=%.1f",
        job.id, fmt, seconds, speech, speakers, words, code, wall_s,
    )  # fmt: skip


def create(config: Config, declared: Declared) -> Starlette:
    stt = config.stt
    assert stt is not None
    slots = asyncio.Semaphore(config.concurrency)
    authorized = authorizer(config.token)

    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def capabilities(request: Request) -> Response:
        if not authorized(request):
            return error_response(401, "unauthorized", "a valid bearer token is required")
        formats = []
        for fmt, caps in declared.formats.items():
            media = caps.to_json()
            formats.append({"format": fmt, "options": media.pop("options"), "media": media})
        return JSONResponse(
            {
                "contract_version": CONTRACT_VERSION,
                "extractor": {"name": NAME, "version": VERSION},
                "max_bytes": stt.max_bytes,
                "formats": formats,
            }
        )

    async def _transcribe_request(request: Request) -> Response:
        if not authorized(request):
            return error_response(401, "unauthorized", "a valid bearer token is required")
        params = dict(request.query_params)
        fmt = params.pop("format", "")
        params.pop("name", "")  # the file's name: never read, never logged
        if fmt not in declared.formats:
            return error_response(
                422, "format_unavailable", f"this transcriber does not take {fmt!r}"
            )
        try:
            opts = options.parse_options(params, declared.formats[fmt], stt)
        except Refused as e:
            return error_response(422, e.code, str(e))
        if declares_over(request, stt.max_bytes):
            return error_response(422, "too_large", f"the media is over {stt.max_bytes} bytes")
        if slots.locked():
            headers = {"Retry-After": str(RETRY_AFTER_S)}
            return error_response(429, "busy", "the transcriber is running a job", headers)
        async with slots:
            job = pipeline.Job.create(stt.work_dir)
            started, code = time.monotonic(), "extractor_error"
            done: pipeline.Transcribed | None = None
            try:
                await pipeline.spool(request, job.media, cap=stt.max_bytes)
                # Once the body is in, a disconnect cancels the job and kills its
                # children before the slot is given back.
                work = pipeline.run_job(config, job, fmt, opts, declared.formats[fmt])
                done = await unless_disconnected(request, work)
                code = "ok"
                return Response(done.artifact, media_type="application/json")
            except ClientDisconnect:  # during the upload or the job
                code = "client_gone"
                return error_response(499, "client_gone", "the caller disconnected")
            except Refused as e:
                code = e.code
                return error_response(422, e.code, str(e))
            except pipeline.DeadlineExceeded:
                code = "timeout"
                return error_response(503, "timeout", "the job ran past its deadline")
            except pipeline.RemoteUnavailable as e:
                code = "remote_unavailable"
                return error_response(503, code, str(e))
            finally:
                job.remove()
                _log_job(job, fmt, done, code, time.monotonic() - started)

    async def extract(request: Request) -> Response:
        try:
            return await _transcribe_request(request)
        except Exception:  # noqa: BLE001 — request faults must not reach server traceback logs
            return error_response(500, "extractor_error", "the transcription failed")

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/v1/capabilities", capabilities),
            Route("/v1/extract", extract, methods=["POST"]),
        ]
    )
