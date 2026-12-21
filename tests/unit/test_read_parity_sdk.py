"""The Python SDK sends each read parity vector's request as it is and gives back the
vector's answer unchanged, or raises the refusal's code and status
(`tests/read_parity.py`)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.errors import LoomError

from tests.read_parity import IDENTITY, normalized, refusal_body, unstamped, vectors

VECTORS = vectors()


@pytest.fixture(params=list(VECTORS.values()), ids=list(VECTORS))
def vector(request: pytest.FixtureRequest) -> dict[str, Any]:
    return request.param


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, vector: dict[str, Any]) -> list[tuple[str, Any]]:
    """The path and body of each call the SDK posts; each gets the vector's answer or
    refusal."""
    status, body = (
        (vector["refusal"]["status"], refusal_body(vector["refusal"]))
        if "refusal" in vector
        else (200, vector["answer"])
    )
    bodies: list[tuple[str, Any]] = []

    def answer(req: httpx.Request) -> httpx.Response:
        bodies.append((req.url.path, json.loads(req.content)))
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(answer)
        kw.pop("http2", None)
        return real(*args, **kw)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return bodies


async def test_the_sdk_sends_the_request_and_returns_the_answer(
    vector: dict[str, Any], sent: list[tuple[str, Any]]
) -> None:
    op, request = vector["op"], vector["request"]
    async with Agent(**IDENTITY, api_key="t", base_url="http://parity.invalid") as agent:
        if "refusal" in vector:
            with pytest.raises(LoomError) as refused:
                await agent.call(op, request)
            refusal = vector["refusal"]
            assert (refused.value.code, refused.value.status) == (
                refusal["code"],
                refusal["status"],
            )
        else:
            returned = await agent.call(op, request)
            volatile = vector["volatile"]
            assert normalized(returned, volatile) == normalized(vector["answer"], volatile)
    [(path, body)] = sent
    assert path == f"/v1/{op}"
    assert normalized(unstamped(body, request)) == normalized(request)
