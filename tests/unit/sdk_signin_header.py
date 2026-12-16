"""What the cases of a sign-in's token on the `Authorization` header share: the
refusal's text and what a refusal must not hold, a blocking request, and an op's
handler that keeps the header of every request. The made-up token of these cases is
`sk-made`, one character, `up-key`."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Callable

import httpx
import pytest
from loom.errors import AuthInvalid, LoomError

NOT_HEADER_TEXT = (
    "must be printable ASCII: it holds a line break or another character outside printable ASCII"
)
FAILED_LINE = r"/v1/memory\.set failed after \d+ ms: AuthInvalid AUTH_INVALID \(rid=[0-9a-f-]+\)"
Handler = Callable[[httpx.Request], httpx.Response]


def no_part(text: str) -> bool:
    """Whether `text` holds no part of the made-up token these cases store or issue."""
    return "sk-made" not in text and "up-key" not in text


def assert_refusal(err: LoomError, source: str, caplog: pytest.LogCaptureFixture) -> None:
    """Asserts that `err` is the SDK's auth refusal naming `source`, with no cause, and
    that neither its printed traceback nor a log record holds a part of the token or
    warns of a retry."""
    assert type(err) is AuthInvalid
    assert (err.category, err.retryable) == ("auth", False)
    assert str(err) == f"{source} {NOT_HEADER_TEXT}"
    assert err.__cause__ is None and err.__context__ is None
    assert no_part("".join(traceback.format_exception(err)))
    for record in caplog.records:
        assert no_part(record.getMessage()) and no_part(repr(record.args))
        assert (record.name, record.levelno) != ("loom", logging.WARNING)


def blocking_get(base_url: str, auth: httpx.Auth, op: Handler) -> None:
    """One request of httpx's blocking client to `base_url`, authorized by `auth`."""
    with httpx.Client(base_url=base_url, transport=httpx.MockTransport(op)) as client:
        client.get("/v1/ping", auth=auth)


class Op:
    """An op's handler: answers each status of `statuses` in turn, then 200, and keeps
    the `Authorization` header of every request."""

    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.bearers: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bearers.append(request.headers.get("authorization", ""))
        return httpx.Response(self.statuses.pop(0) if self.statuses else 200, json={})
