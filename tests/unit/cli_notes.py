"""The two keys any answer served over HTTP can carry, as the tests of the SDK's commands
add them to a scripted answer, and the lines a text command prints for them on standard
error."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import pytest

# Names no command sends: a command prints them only as its answer's notes.
NOTED: dict[str, Any] = {"ignored_args": ["zz_field"], "degraded": ["zz_part"]}
NOTES = "not applied by the server: zz_field\ndegraded: zz_part\n"
IGNORED_NOTE, DEGRADED_NOTE = NOTES.splitlines()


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
    """Make the client of `export-okf` and `import-okf` the real one over a transport that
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

    def client(base_url: str, token: str) -> Any:
        made = real(base_url, token)
        made._c = httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(answer))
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
