"""A Loom server for the parity replay's tests: answers `/v1/whoami`, `knowledge.get` and
`knowledge.search` from an answers file and records every request it was sent.

The answers file holds `whoami` by bearer token; `get` by token and namespace, as the
addresses found and those missing; `search` by token, namespace and query, each a search
answer without its coverage block, which the server adds. Any other request answers 500, so
a test that sends one fails loudly.

The SDK wheel smoke (`scripts/gates/sdk_wheel_smoke.py`) serves the replay from this file in
a virtualenv holding only the wheel and its dependencies, so it imports nothing else when it
runs.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "parity"
# The variables a test sets and the tokens they hold, as the answers file names them.
TOKENS = {
    "BOT_TOKEN": "bot-viewer-token",
    "PERSON_TOKEN": "person-viewer-token",
    "REF_TOKEN": "reference-viewer-token",
    "DEFAULT_TOKEN": "default-viewer-token",
}
# The coverage block a time-asked answer carries.
COVERAGE = {"complete": True, "clock": "record"}

# (path, body, token) -> a response that replaces the scripted answer, or None.
Override = Callable[[str, dict[str, Any], str], httpx.Response | None]


class ParityServer:
    """The fake server. `requests` holds (path, body, headers) of every request in arrival
    order; `peak` the most requests it held at once."""

    def __init__(self, answers: Path | dict[str, Any] = FIXTURES / "answers.json") -> None:
        self.answers = answers if isinstance(answers, dict) else json.loads(answers.read_text())
        self.requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.override: Override | None = None
        self.in_flight = 0
        self.peak = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> ParityServer:
        """Point the SDK transport's HTTP client at this server."""
        real_client = httpx.AsyncClient

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(self.handler)
            kwargs.pop("http2", None)
            return real_client(*args, **kwargs)

        monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
        return self

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.requests]

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [body for p, body, _ in self.requests if p == path]

    def tokens_checked(self) -> list[str]:
        return [token_of(h) for p, _, h in self.requests if p == "/v1/whoami"]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.requests.append((path, body, dict(request.headers)))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0)  # the other workers send theirs meanwhile
            token = token_of(request.headers)
            replaced = self.override(path, body, token) if self.override else None
            return replaced or self.answer(path, body, token)
        finally:
            self.in_flight -= 1

    def answer(self, path: str, body: dict[str, Any], token: str) -> httpx.Response:
        if path == "/v1/whoami" and token in self.answers["whoami"]:
            return httpx.Response(200, json=self.answers["whoami"][token])
        if path == "/v1/knowledge.get":
            held = self.answers["get"].get(token, {}).get(body["namespace"], {})
            uri = body["source_uri"]
            if uri in held.get("found", ()) or uri in held.get("missing", ()):
                found = uri in held["found"]
                answer = {"found": found, "source_uri": uri, "history_coverage": COVERAGE}
                return httpx.Response(200, json=answer)
        if path == "/v1/knowledge.search":
            by_query = self.answers["search"].get(token, {}).get(body["namespace"], {})
            if body["query"] in by_query:
                answer = {"reranked_by": "", "coverage": COVERAGE, **by_query[body["query"]]}
                return httpx.Response(200, json=answer)
        return httpx.Response(500, json={"detail": {"code": "UNSCRIPTED", "message": path}})


def token_of(headers: httpx.Headers | dict[str, str]) -> str:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    return auth.removeprefix("Bearer ")
