"""The turn ops of a Loom server, as the sync engine calls them.

`ToolCallerLoom` reaches them through the server's generic op tool, so a worker beside
an account host needs no other route to Loom than the host's tool channel. `HttpLoom`
reaches them at `POST /v1/{op}` with a service account's token, for a worker an
operator runs as a service. Only a fixed code leaves a failed op: no server text,
argument or answer.
"""

from __future__ import annotations

import asyncio
import re
import ssl
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx

from .budget import WANT_FLOOR
from .sync_types import ReaderError, ToolResult

_OPS = "knowledge.source.worker."
# The longest wait the client sits out; an answer that asks for more ends the turn.
MAX_RATE_WAIT_S = 60
# How long `HttpLoom` waits for one answer: a put embeds its document before it answers.
REQUEST_TIMEOUT_S = 120.0
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class LoomError(Exception):
    """An op the server did not answer. `code` is the server's error code, `UNREADABLE`
    for an answer that is not the op's, or `UNAVAILABLE` for a channel that failed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ClaimLost(LoomError):
    """The turn is no longer the caller's: nothing more may be sent for it."""


class OpsUnavailable(LoomError):
    """The server does not serve the op."""


class RateLimited(LoomError):
    """The server asked the caller to wait longer than the client sits out, or asked
    again after one wait. `retry_after_s` is the wait it asked for, 0 when it named
    none."""

    def __init__(self, code: str, retry_after_s: int = 0) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(code)


_RAISED: dict[str, type[LoomError]] = {"CLAIM_LOST": ClaimLost, "UNKNOWN_OP": OpsUnavailable}
# The answers that ask the caller to wait `retry_after_s`: the op's rate class is
# spent, the server process sheds the worker protocol to keep room for interactive
# requests, or the model gateway paces the embedding call of a put.
_WAIT = frozenset({"RATE_LIMITED", "SERVER_BUSY", "MODEL_CALL_DEFERRED"})
# The code of an HTTP refusal whose body names none: a limiter or a request cap in
# front of the server, and the transport's own check of a request body.
_UNCODED = {429: "RATE_LIMITED", 413: "PAYLOAD_TOO_LARGE", 422: "VALIDATION_FAILED"}


def _wait_asked(refusal: dict[str, Any], waited: bool) -> int:
    """The seconds a refused op asks its caller to wait before one more try. Any other
    refusal raises its `LoomError`, and so does a wait asked a second time or one
    longer than MAX_RATE_WAIT_S."""
    code, wait = refusal.get("code"), refusal.get("retry_after_s")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise LoomError("UNREADABLE")
    if code in _WAIT:
        asked = wait if type(wait) is int and wait > 0 else 0
        if waited or not 0 < asked <= MAX_RATE_WAIT_S:
            raise RateLimited(code, asked)
        return asked
    raise _RAISED.get(code, LoomError)(code)


class LoomOps(Protocol):
    """The turn ops. `stored`, `put`, `commit` and `renew` take the op's arguments
    without `org`, which is the client's, and every method answers the op's output,
    which may leave out an empty string or list. A failed op raises `LoomError`."""

    @property
    def org(self) -> str: ...

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]: ...

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]: ...


class _Ops(ABC):
    """The turn ops over `_send`, which sends one request. An answer that asks the
    caller to wait is waited out with `sleep` and the op is sent again, once an op."""

    def __init__(self, org: str, sleep: Callable[[float], Awaitable[None]]) -> None:
        self._org, self._sleep = org, sleep

    @property
    def org(self) -> str:
        return self._org

    @abstractmethod
    async def _send(self, op: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Send `op` once: its answer and False, or the refusal's detail and True."""

    async def _call(self, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
        arguments = {"org": self._org, **arguments}
        waited = False
        while True:
            answer, refused = await self._send(op, arguments)
            if not refused:
                return answer
            wait = _wait_asked(answer, waited)
            waited = True
            await self._sleep(wait)

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        # The source, and with it whether its reader is paced, comes with the answer: a
        # claim asks for the least share, and a server without shares ignores the field.
        arguments = {"readers": readers, "profile_digests": digests, "budget_want_rps": WANT_FLOOR}
        return await self._call("claim", arguments)

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("stored", arguments)

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("put", arguments)

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("commit", arguments)

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("renew", arguments)


class ToolCallerLoom(_Ops):
    """`LoomOps` over a tool channel. `call_tool` sends `{"op": ..., "arguments": ...}`
    to the server's generic op tool and answers its result, whose structured content is
    the op's answer or the error's detail. The server answers a failure it names, such
    as `MODEL_CALL_DEFERRED`, as a JSON-RPC error and not as a result: `call_tool`
    answers a JSON-RPC error whose `data` has a `code` as an error result with that
    `data` as its structured content. It raises `ReaderError` for any other failure of
    the channel. `sleep` waits out an answer that asks the caller to wait, once an op."""

    def __init__(
        self,
        call_tool: Callable[[dict[str, Any]], Awaitable[ToolResult]],
        *,
        org: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(org, sleep)
        self._call_tool = call_tool

    async def _send(self, op: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        try:
            result = await self._call_tool({"op": _OPS + op, "arguments": arguments})
        except ReaderError:
            raise LoomError("UNAVAILABLE") from None
        answer = result.structured
        if not isinstance(answer, dict):
            raise LoomError("UNREADABLE")
        return answer, result.is_error


class HttpLoom(_Ops):
    """`LoomOps` over `POST /v1/{op}` at `origin`. `token` reads the service account's
    token and is called before each request: the token is sent in that request's
    `Authorization` header and nowhere else. No redirect is followed, so no answer
    moves it to another address, and the process's proxy settings are not read. `tls`
    is the context that verifies the server, for a deployment with its own CA. The
    caller checks `origin`: the service's settings admit only an https origin.

    A 404 is a server without the op, a 429 whose body names no code a rate limit, a
    413 whose body names none a request over a cap, and a 422 whose body names none the
    op's refusal of its input. `sleep` waits out an answer that asks the caller to
    wait, once an op."""

    def __init__(
        self,
        *,
        origin: str,
        org: str,
        token: Callable[[], str],
        tls: ssl.SSLContext | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(org, sleep)
        self._token = token
        self._client = httpx.AsyncClient(
            base_url=origin,
            verify=tls if tls is not None else True,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=REQUEST_TIMEOUT_S,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(self, op: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        try:
            authorization = {"Authorization": f"Bearer {self._token()}"}
            response = await self._client.post(
                f"/v1/{_OPS}{op}", json=arguments, headers=authorization
            )
        except (OSError, httpx.HTTPError):  # the token file, or the connection
            raise LoomError("UNAVAILABLE") from None
        status = response.status_code
        if status == 404:
            raise OpsUnavailable("UNKNOWN_OP")
        try:
            body = response.json()
        except ValueError:
            body = None
        if status == 200:
            if not isinstance(body, dict):
                raise LoomError("UNREADABLE")
            return body, False
        detail = body.get("detail") if isinstance(body, dict) else None
        refusal = dict(detail) if isinstance(detail, dict) else {}
        if status in _UNCODED:
            refusal.setdefault("code", _UNCODED[status])
        hint = response.headers.get("Retry-After", "")
        if "retry_after_s" not in refusal and hint.isdecimal():
            refusal["retry_after_s"] = int(hint)
        return refusal, True
