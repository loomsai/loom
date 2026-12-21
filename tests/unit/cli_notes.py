"""The two keys any answer served over HTTP can carry, as the tests of the SDK's commands
add them to a scripted answer, and the lines a text command prints for them on standard
error; the answer of an older server to a command that sent a field it does not know; and
a fake server for each package's commands (`sdk_answers`, `server_answers`)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

import pytest

# Names no command sends: a command prints them only as its answer's notes.
NOTED: dict[str, Any] = {"ignored_args": ["zz_field"], "degraded": ["zz_part"]}
NOTES = "not applied by the server: zz_field\ndegraded: zz_part\n"
IGNORED_NOTE, DEGRADED_NOTE = NOTES.splitlines()
# The answer of a server a release behind to a command that sent `retention`: it names the
# one field it did not apply.
UNAPPLIED: dict[str, Any] = {"ignored_args": ["retention"]}


def in_calls(note: str, calls: int) -> str:
    """The line a command that sends many calls ends with for a note that `calls` of the
    answers it received carried."""
    return f"{note} (in {calls} call{'' if calls == 1 else 's'})\n"


def carrying(answers: Iterable[object], key: str, entry: str) -> int:
    """How many of the answers a stand-in gave hold `entry` in their `key` list."""
    return sum(1 for a in answers if isinstance(a, dict) and entry in (a.get(key) or []))


def run_notes_of(answers: Iterable[object]) -> str:
    """What a command that sends many calls prints last on standard error when the
    stand-in gave `answers`, some of them with `NOTED`'s keys: the two lines with the
    number of answers that carried each, the higher count first, then by text."""
    given = list(answers)
    counts = {
        DEGRADED_NOTE: carrying(given, "degraded", "zz_part"),
        IGNORED_NOTE: carrying(given, "ignored_args", "zz_field"),
    }
    assert all(counts.values()), "the stand-in gave no answer with the keys"
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return "".join(in_calls(note, calls) for note, calls in ordered)


class _Answer:
    """A handler's answer with more keys, as the wire carries it."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def model_dump_json(self) -> str:
        return json.dumps(self.body)


def noted(
    monkeypatch: pytest.MonkeyPatch,
    handlers: dict[str, Any],
    op: str,
    keys: dict[str, Any] = NOTED,
) -> None:
    """Make the answer of `op` carry `keys` beside its fields. `handlers` is the table a
    test file of the skill commands serves its ops from: the op's model and handler."""
    model, handler = handlers[op]

    async def answered(input: Any) -> _Answer:
        answer = await handler(input)
        return _Answer({**json.loads(answer.model_dump_json()), **keys})

    monkeypatch.setitem(handlers, op, (model, answered))


def okf_client_over(
    monkeypatch: pytest.MonkeyPatch,
    stand_in: Any,
    keys: dict[str, Any],
    *,
    refuse_from: int = 0,
) -> list[dict[str, Any]]:
    """Make the client of `loom export` and `loom import` the real one over a transport that
    answers each op from `stand_in.post`, with `keys` beside the answer's fields, and
    answers a 500 from request number `refuse_from` on. Returns the list each answer
    given is added to."""
    import httpx

    from server.cli import okf

    real, answered, asked = okf._Client, [], 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        if refuse_from and asked >= refuse_from:
            return httpx.Response(500, json={"detail": {"code": "INTERNAL", "message": "no"}})
        op = request.url.path.removeprefix("/v1/")
        body = {**await stand_in.post(op, json.loads(request.content)), **keys}
        answered.append(body)
        return httpx.Response(200, json=body)

    def client(args: Any, token: str) -> Any:
        made = real(args, token)
        made._c = httpx.AsyncClient(base_url=args.server_url, transport=httpx.MockTransport(answer))
        return made

    monkeypatch.setattr(okf, "_Client", client)
    return answered


def recall_answers(monkeypatch: pytest.MonkeyPatch, keys: dict[str, Any]) -> list[dict[str, Any]]:
    """Make the HTTP client of `import-recall --base-url` and `import-brain --base-url`
    answer every op with what `keys` holds when the call arrives. Returns the list each
    answer given is added to."""
    import httpx

    answered: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        answered.append(dict(keys))
        return httpx.Response(200, json=answered[-1])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw)
    )
    return answered


# How a fake server answers one call: (op name, or the route of a call that is not an op;
# the JSON body sent) → (status, answer).
Answer = Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]


def _called(method: str, path: str) -> str:
    """The op a `POST /v1/<op>` calls, or the route of any other request."""
    op = path.removeprefix("/v1/")
    return op if method == "POST" and path.startswith("/v1/") and "/" not in op else path


def sdk_answers(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> list[tuple[str, dict]]:
    """Make every HTTP client of the SDK's commands answer each request with `answer`: a
    `POST /v1/<op>` by its op, any other request (`GET /v1/whoami`) by its route. An answer
    function that raises `httpx.ConnectError` is a server out of reach. Returns the calls
    seen, in order."""
    import httpx

    seen: list[tuple[str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        called = _called(request.method, request.url.path)
        sent = json.loads(request.content) if request.content else {}
        seen.append((called, sent))
        status, body = answer(called, sent)
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(respond)
        return real(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return seen


def server_answers(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> list[tuple[str, dict]]:
    """The same for the server package's commands, over the one function that sends their
    requests (`server.cli._client._send_once`). Status 0 is a server out of reach, as
    `_send_once` answers one."""
    import urllib.parse
    import urllib.request

    from server.cli import _client

    seen: list[tuple[str, dict]] = []

    def send(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, Any]]:
        called = _called(req.get_method(), urllib.parse.urlsplit(req.full_url).path)
        sent = json.loads(req.data) if isinstance(req.data, bytes) and req.data else {}
        seen.append((called, sent))
        return answer(called, sent)

    monkeypatch.setattr(_client, "_send_once", send)
    return seen
