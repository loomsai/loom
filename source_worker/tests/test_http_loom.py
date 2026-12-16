"""`HttpLoom`, against a scripted HTTP server: what each answer of `POST /v1/{op}`
becomes for the engine, and where the service account's token goes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import (
    ClaimLost,
    HttpLoom,
    LoomError,
    OpsUnavailable,
    RateLimited,
)
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, run_turn
from turn_fakes import Loom, Pages, over_http, refusal

ORIGIN = "https://loom.example"
_CLAIM = "/v1/knowledge.source.worker.claim"
_NONE = {"status": "none", "retry_after_s": 15}


def _secret(path: Path, text: str) -> Path:
    """`text` as a secret file: replaced, not rewritten, as a mounted secret rotates."""
    fresh = path.with_suffix(".next")
    fresh.write_text(text)
    fresh.chmod(0o400)
    fresh.replace(path)
    return path


class _Server:
    """Answers each request with the next of `answers`, and keeps what it was sent."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answers.pop(0)


def _loom(server: _Server, token: Callable[[], str], waits: list[float] | None = None) -> HttpLoom:
    async def sleep(seconds: float) -> None:
        if waits is not None:
            waits.append(seconds)

    return HttpLoom(
        origin=ORIGIN, org="acme", token=token, transport=httpx.MockTransport(server), sleep=sleep
    )


async def test_the_token_is_read_per_call_and_sent_only_to_the_loom_origin(tmp_path: Path) -> None:
    """Fails when a rotated token file is not picked up, when a redirect is followed, so
    the token or a request's body reaches another address, or when the process's proxy
    settings are read."""
    moved = httpx.Response(307, headers={"Location": "https://elsewhere.example" + _CLAIM})
    server = _Server(httpx.Response(200, json=_NONE), moved)
    file = _secret(tmp_path / "token", "first-token\n")
    loom = _loom(server, partial(read_token, file))

    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    _secret(file, "second-token\n")
    with pytest.raises(LoomError, match="^UNREADABLE$"):
        await loom.claim(["pages"], ["d" * 64])

    sent = [(str(request.url), request.headers["Authorization"]) for request in server.requests]
    assert sent == [
        (ORIGIN + _CLAIM, "Bearer first-token"),
        (ORIGIN + _CLAIM, "Bearer second-token"),
    ]
    assert loom._client.trust_env is False
    await loom.aclose()


async def test_an_unreadable_token_file_sends_no_request(tmp_path: Path) -> None:
    """Fails when a call goes out without the token, or the failure names the path."""
    server = _Server()
    loom = _loom(server, partial(read_token, tmp_path / "absent-token"))

    with pytest.raises(LoomError) as failed:
        await loom.claim(["pages"], ["d" * 64])

    assert failed.value.code == "UNAVAILABLE" and "absent-token" not in str(failed.value)
    assert server.requests == []


async def test_each_refusal_is_the_engines_error_for_it() -> None:
    """Fails when a server without the op, a lost claim, a refused input or an answer
    that is not the op's reaches the engine as another error, or carries server text."""
    cases: list[tuple[httpx.Response, type[LoomError], str]] = [
        (httpx.Response(404, json={"detail": "Not Found"}), OpsUnavailable, "UNKNOWN_OP"),
        (refusal(409, "CLAIM_LOST"), ClaimLost, "CLAIM_LOST"),
        (refusal(409, "SOURCE_ADDRESS_TAKEN"), LoomError, "SOURCE_ADDRESS_TAKEN"),
        # The transport's own check of a body names no code.
        (
            httpx.Response(422, json={"detail": [{"msg": "too long"}]}),
            LoomError,
            "VALIDATION_FAILED",
        ),
        (httpx.Response(502, text="<html>secret page</html>"), LoomError, "UNREADABLE"),
        (httpx.Response(200, json=["not", "an", "object"]), LoomError, "UNREADABLE"),
    ]
    for answer, kind, code in cases:
        loom = _loom(_Server(answer), lambda: "token")
        with pytest.raises(LoomError) as failed:
            await loom.put({"namespace": "team", "name": "wiki", "claim": "w1.1.x"})
        assert type(failed.value) is kind and str(failed.value) == code


async def test_a_429_is_waited_out_by_its_hint_once() -> None:
    """Fails when a rate limit is not waited out by the answer's hint or its
    `Retry-After`, is waited out twice, or a wait over the bound is sat out."""
    limited = refusal(429, "RATE_LIMITED", retry_after_s=7)
    header = httpx.Response(429, headers={"Retry-After": "3"}, text="slow down")
    waits: list[float] = []
    server = _Server(
        limited, httpx.Response(200, json=_NONE), header, httpx.Response(200, json=_NONE)
    )
    loom = _loom(server, lambda: "token", waits)

    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    assert waits == [7, 3]

    twice = _loom(_Server(limited, limited), lambda: "token", waits)
    with pytest.raises(RateLimited):
        await twice.claim(["pages"], ["d" * 64])
    long = _loom(_Server(refusal(429, "RATE_LIMITED", retry_after_s=600)), lambda: "token", waits)
    with pytest.raises(RateLimited):
        await long.claim(["pages"], ["d" * 64])
    assert waits == [7, 3, 7]


async def test_a_connection_that_fails_is_unavailable() -> None:
    """Fails when a transport error escapes as itself, with the address in its text."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused to loom.example", request=request)

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=httpx.MockTransport(refuse)
    )
    with pytest.raises(LoomError) as failed:
        await loom.commit({"namespace": "team", "name": "wiki", "claim": "w1.1.x", "seq": 1})
    assert str(failed.value) == "UNAVAILABLE"


@pytest.mark.parametrize(
    "too_large",
    [
        refusal(413, "PAYLOAD_TOO_LARGE", limit_bytes=4_000),
        # A limiter in front of the server answers in its own words.
        httpx.Response(413, text="<html>Request Entity Too Large</html>"),
    ],
)
async def test_a_document_over_the_servers_request_cap_is_counted_and_the_turn_goes_on(
    too_large: httpx.Response,
) -> None:
    """Fails when a put refused for its size ends the turn with an error, is not
    counted `too_large` for its one document, or stops the documents after it."""
    long = "".join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(100))
    documents = {"a": "text a", "b": long, "c": "text c"}
    profile = parse_profile(json.dumps({"reader": "pages", "documents": documents}).encode())
    backend = ServiceBackend([profile], {"pages": Pages})
    served = Loom(digest=profile.digest)

    def cap(op: str, request: httpx.Request) -> httpx.Response | None:
        return too_large if len(request.content) > 4_000 else None

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=over_http(served, cap)
    )
    report = await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    await loom.aclose()

    assert [put["document_id"] for put in served.sent("put")] == ["a", "c"]
    assert (report.counts["listed"], report.counts["uploaded"]) == (3, 2)
    assert (report.counts["too_large"], report.counts["failed"]) == (1, 0)
    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")
    assert served.sent("commit")[-1]["counts"]["too_large"] == 1
