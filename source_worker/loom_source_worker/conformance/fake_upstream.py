"""The upstream the conformance harness reads: one epoch of recorded exchanges, answered
by matching the whole request, and the transient faults it injects into any upstream.

A request the epoch did not record raises `FixtureMiss`. It never gets a 404, which a
reader could read as *not found* and so as evidence of a deletion.

A fault answers as the real upstream does for its class: over HTTP a 503, a 429 with
`Retry-After: 30`, a read timeout or a 403; over the protocol's tools an error result
whose one text block names the status (`Error: 503 Service Unavailable`, ...), as a
tool relays its upstream's failure, or `ReaderError("timeout")` for a call that runs out.
A fault applies to the calls a reader makes while the harness runs one class of its
steps (`during`): a listing, a fetch or a removal lookup.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Literal, get_args

import httpx

from .._syntax import canonical
from ..sync_types import ReaderError, ToolCaller, ToolDefinition, ToolResult

FaultKind = Literal["server_error", "rate_limited", "timeout", "denied"]
FAULT_KINDS: Final[tuple[FaultKind, ...]] = get_args(FaultKind)
CallClass = Literal["listing", "fetch", "lookup"]

_HTTP_FAULTS: Final[Mapping[FaultKind, tuple[int, dict[str, str]]]] = {
    "server_error": (503, {}),
    "rate_limited": (429, {"retry-after": "30"}),
    "denied": (403, {}),
}
_TOOL_FAULTS: Final[Mapping[FaultKind, str]] = {
    "server_error": "Error: 503 Service Unavailable",
    "rate_limited": "Error: 429 Too Many Requests",
    "denied": "Error: 403 Forbidden",
}
# The class of reader step the harness runs now; None outside one, where nothing fails.
_STEP: ContextVar[CallClass | None] = ContextVar("conformance_step", default=None)


@contextmanager
def during(step: CallClass) -> Iterator[None]:
    """The calls made inside are of class `step`."""
    token = _STEP.set(step)
    try:
        yield
    finally:
        _STEP.reset(token)


@dataclass(frozen=True, slots=True)
class Fault:
    kind: FaultKind
    on: CallClass
    nth: int = 0  # the nth call of that class, from 0; -1 for every call
    target: str = ""  # or every call of that class naming this id


@dataclass(frozen=True, slots=True)
class Faults:
    items: tuple[Fault, ...] = ()


NO_FAULTS: Final = Faults()


class FixtureMiss(Exception):
    """The reader sent a request the epoch did not record."""


class _Injector:
    """Which of one reader's calls fail: each class's calls are counted from 0."""

    def __init__(self, faults: Faults) -> None:
        self._faults = faults.items
        self._calls: dict[CallClass, int] = {}

    def fault(self, names: Callable[[str], bool]) -> FaultKind | None:
        step = _STEP.get()
        if step is None:
            return None
        nth = self._calls.get(step, 0)
        self._calls[step] = nth + 1
        for fault in self._faults:
            if fault.on == step and (
                names(fault.target) if fault.target else fault.nth in (-1, nth)
            ):
                return fault.kind
        return None


def _query(url: httpx.URL) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(url.params.multi_items()))


class FaultyTransport(httpx.AsyncBaseTransport):
    """`inner` with `faults` injected. A call names an id when its path, a segment of its
    path or a query value equals it, as a resource's address does, or its body holds it,
    as a query language's variables do."""

    def __init__(self, inner: httpx.AsyncBaseTransport, faults: Faults) -> None:
        self._inner, self._injector = inner, _Injector(faults)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url, body = request.url, await request.aread()
        kind = self._injector.fault(
            lambda target: (
                target == url.path
                or target in url.path.split("/")
                or target in dict(_query(url)).values()
                or target.encode() in body
            )
        )
        if kind == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if kind is not None:
            status, headers = _HTTP_FAULTS[kind]
            return httpx.Response(status, headers=headers, request=request)
        return await self._inner.handle_async_request(request)


def _holds(value: Any, target: str) -> bool:
    if isinstance(value, dict):
        return any(_holds(item, target) for item in value.values())
    if isinstance(value, list):
        return any(_holds(item, target) for item in value)
    return isinstance(value, str) and value == target


class FaultyCaller:
    """`inner` with `faults` injected. A call names an id when one of its argument values
    equals it."""

    def __init__(self, inner: ToolCaller, faults: Faults) -> None:
        self._inner, self._injector = inner, _Injector(faults)

    async def list_tools(self) -> list[ToolDefinition]:
        return await self._inner.list_tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        kind = self._injector.fault(lambda target: _holds(arguments, target))
        if kind == "timeout":
            raise ReaderError("timeout")
        if kind is not None:
            return ToolResult(None, [_TOOL_FAULTS[kind]], True)
        return await self._inner.call_tool(name, arguments, deadline=deadline)


# Method, path, sorted query and the SHA-256 of the body.
HttpKey = tuple[str, str, tuple[tuple[str, str], ...], str]


def http_key(method: str, path: str, query: tuple[tuple[str, str], ...], body: bytes) -> HttpKey:
    return (method.upper(), path, query, hashlib.sha256(body).hexdigest())


@dataclass(frozen=True, slots=True)
class HttpAnswer:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


class Recorded:
    """One epoch's exchanges, matched on the whole request: method, path, sorted query and
    body for HTTP; tool name and canonical arguments for the protocol's tools. `scope` is the
    container item the recording listed, '' for none; `misses` counts the requests no
    exchange answered."""

    def __init__(
        self,
        *,
        scope: str = "",
        http: Mapping[HttpKey, HttpAnswer] | None = None,
        tools: tuple[ToolDefinition, ...] = (),
        calls: Mapping[tuple[str, bytes], ToolResult] | None = None,
    ) -> None:
        self.scope = scope
        self._http = dict(http or {})
        self._tools = tools
        self._calls = dict(calls or {})
        self.misses = 0

    def _miss(self) -> FixtureMiss:
        self.misses += 1
        return FixtureMiss("the epoch recorded no such request")

    def transport(self, faults: Faults = NO_FAULTS) -> httpx.AsyncBaseTransport:
        """The epoch as an HTTP transport, with `faults`."""
        return FaultyTransport(_HttpReplay(self), faults)

    def caller(self, faults: Faults = NO_FAULTS) -> ToolCaller:
        """The epoch as a tool caller, with `faults`."""
        return FaultyCaller(_ToolReplay(self), faults)

    def answer(self, request: httpx.Request, body: bytes) -> httpx.Response:
        url = request.url
        found = self._http.get(http_key(request.method, url.path, _query(url), body))
        if found is None:
            raise self._miss()
        return httpx.Response(
            found.status, headers=list(found.headers), content=found.body, request=request
        )

    def tools(self) -> list[ToolDefinition]:
        return list(self._tools)

    def result(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        found = self._calls.get((name, canonical(arguments)))
        if found is None:
            raise self._miss()
        return found


class _HttpReplay(httpx.AsyncBaseTransport):
    def __init__(self, recorded: Recorded) -> None:
        self._recorded = recorded

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self._recorded.answer(request, await request.aread())


class _ToolReplay:
    def __init__(self, recorded: Recorded) -> None:
        self._recorded = recorded

    async def list_tools(self) -> list[ToolDefinition]:
        return self._recorded.tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        return self._recorded.result(name, arguments)
