"""Request-body cap — one bounded input at the front door.

Loom's most untrusted input is the request body, and nothing else bounds
it: uvicorn has no default body limit, the JSON parser reads whatever
arrives, and a Pydantic `max_length` only runs after the whole body is in
memory.

This is a pure ASGI middleware:

* a declared `Content-Length` above the cap is refused at once with
  `413 PAYLOAD_TOO_LARGE` in the same `{"detail": {code, message}}` shape
  every other loom error uses — the body is never read;
* a chunked / undeclared body is counted as it streams and cut off at the
  cap with the same 413; an overflow aborts the downstream body read
  before a complete JSON prefix can reach a handler.

The cap is `LOOM_MAX_REQUEST_BYTES` (32 MiB by default — a 400-message
`memory.set_from_messages` is a few hundred KB, the largest `memory.import`
about 10 MB of printable ASCII text, more when its text is non-ASCII or control
characters). Websocket and lifespan scopes pass through untouched. The paths in
`own_limit` stream the body against a cap of their own (`POST /v1/knowledge.upload`,
`LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES`). Fixed cell administration caps still apply when the
global cap is disabled; a positive global cap can only make those limits stricter.

The same middleware admits every request to the process pools (`server.core.admission`):
a request or held slot on arrival, a request slot as its op's criticality takes one, and
the body's bytes as the route reads them, an upload's at its peak factor. A refusal
answers 429 SERVER_BUSY, or 413 for a body larger than its whole pool, in place of the
app's response, and everything the request held is given back however it ends.
"""

from __future__ import annotations

import json
from typing import Any

from server.core import admission
from server.core.admission import Criticality, PayloadTooLargeError, ServerBusyError
from server.core.errors import LoomServerError, classified
from server.insights.api.models_cell_admin import MAX_BODY_BYTES
from server.operations import registry
from server.settings import settings

CODE = "PAYLOAD_TOO_LARGE"


def _cell_limit(path: Any) -> int | None:
    # Every cell administration route takes a small body; the prefix covers new ones.
    if path == "/v1/admin/cell.capabilities":
        return 1024
    if isinstance(path, str) and path.startswith("/v1/admin/cell."):
        return MAX_BODY_BYTES
    return None


def _too_large_response(limit: int, declared: int | None) -> tuple[dict[str, Any], bytes]:
    msg = f"request body exceeds limit ({limit} bytes)" + (
        f"; declared {declared}" if declared is not None else ""
    )
    detail = classified({"code": CODE, "message": msg, "limit_bytes": limit}, 413)
    body = json.dumps({"detail": detail}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    return {"type": "http.response.start", "status": 413, "headers": headers}, body


class _Refused(Exception):
    """Stop body parsing without exposing a valid truncated prefix; carries the answer."""

    def __init__(self, start: dict[str, Any], body: bytes) -> None:
        super().__init__()
        self.start = start
        self.body = body


def _refusal(error: LoomServerError) -> tuple[dict[str, Any], bytes]:
    """A ServerBusyError or PayloadTooLargeError as the response the app's would be."""
    detail = classified(error.to_detail(), error.status_code)
    body = json.dumps({"detail": detail}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    for name, value in (error.headers() or {}).items():
        headers.append((name.lower().encode(), value.encode()))
    return {"type": "http.response.start", "status": error.status_code, "headers": headers}, body


def _arrival_slot(method: Any, path: Any) -> tuple[str, Criticality]:
    """The slot a request takes on arrival, and the class it is shed by: no slot for a
    health check, an upload (its own pools) or `POST /mcp` (a slot per entry), held for a
    stream route, else a request. A `/v1/<op>` request takes its op's class, read from
    the path since the body is not read yet; any other path is interactive."""
    if not isinstance(path, str) or path == "/v1/health" or path.startswith("/v1/health/"):
        return "", "interactive"
    if path == admission.UPLOAD_PATH or (path == "/mcp" and method == "POST"):
        return "", "interactive"
    if path in admission.STREAM_PATHS:
        return admission.HELD, "interactive"
    return admission.REQUESTS, registry.criticality(path.removeprefix("/v1/"))


class BodyLimitMiddleware:
    """Refuse bodies above the global and fixed administration caps, and admit each
    request to the process pools (`server.core.admission`)."""

    def __init__(self, app: Any, max_bytes: int, own_limit: tuple[str, ...] = ()) -> None:
        self.app = app
        self.max_bytes = int(max_bytes)
        self.own_limit = frozenset(own_limit)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path")
        if admission.current() is not None:
            # Made inside an admitted request (an assistant's tool call): it shares that
            # request's admission and reserves no bytes, being built in memory.
            with admission.admitted(admission.Admission(nested=True)) as nested:
                await self._limited(scope, receive, send, nested)
            return
        with admission.admitted(admission.Admission(upload=path == admission.UPLOAD_PATH)) as adm:
            slot, criticality = _arrival_slot(scope.get("method"), path)
            if slot:
                try:
                    adm.take(slot, criticality)
                except ServerBusyError as e:
                    await _answer(send, *_refusal(e))
                    return
            await self._limited(scope, receive, send, adm)

    async def _limited(self, scope: Any, receive: Any, send: Any, adm: admission.Admission) -> None:
        path = scope.get("path")
        limit = self.max_bytes
        fixed_limit = _cell_limit(path)
        if fixed_limit is not None:
            limit = min(limit, fixed_limit) if limit > 0 else fixed_limit
        if fixed_limit is None and path in self.own_limit:
            limit = 0  # the route bounds its own body
        declared = _declared_length(scope)
        if limit > 0 and declared is not None and declared > limit:
            await _answer(send, *_too_large_response(limit, declared))
            return
        guard = _BodyGuard(receive, send, adm, limit, declared)
        try:
            await self.app(scope, guard.receive, guard.send)
        except _Refused:
            if not guard.sent_start and guard.refused is not None:
                await _answer(send, guard.refused.start, guard.refused.body)


def _declared_length(scope: Any) -> int | None:
    for name, value in scope.get("headers") or ():
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _answer(send: Any, start: dict[str, Any], body: bytes) -> None:
    await send(start)
    await send({"type": "http.response.body", "body": body})


class _BodyGuard:
    """One request's body as the route reads it, counted against the route's cap and
    reserved from the process pools, and its answer replaced by the refusal once either
    refused it."""

    def __init__(
        self, receive: Any, send: Any, adm: admission.Admission, limit: int, declared: int | None
    ) -> None:
        self._receive = receive
        self._send = send
        self.adm = adm
        self.limit = limit
        self.declared = declared
        self.factor = admission.UPLOAD_PEAK_FACTOR if adm.upload else 1
        self.seen = 0
        self.refused: _Refused | None = None
        self.sent_start = False

    def _cap(self) -> int:
        """The most this body may carry: the route's cap, or an upload's own."""
        if self.adm.upload and self.limit <= 0:
            return settings.knowledge_upload_max_bytes
        return self.limit

    def _trip(self, start: dict[str, Any], body: bytes) -> _Refused:
        self.refused = _Refused(start, body)
        return self.refused

    async def receive(self) -> Any:
        try:
            # Reserved when the route first reads the body, which an op route and an
            # upload do once the bearer is verified; a declared length at once.
            if self.declared is not None:
                self.adm.reserve(self.factor * self.declared)
            message = await self._receive()
            if message.get("type") == "http.request":
                self.seen += len(message.get("body") or b"")
                if self.limit > 0 and self.seen > self.limit:
                    raise self._trip(*_too_large_response(self.limit, None))
                if not message.get("more_body", False):
                    # The whole body has arrived: exactly its size.
                    self.adm.settle(self.factor * max(self.seen, self.declared or 0))
                elif self.declared is None or self.seen > self.declared:
                    # Only what arrived, in whole steps, never past the cap.
                    arrived = -(-self.seen // admission.STEP_BYTES) * admission.STEP_BYTES
                    if (cap := self._cap()) > 0:
                        arrived = max(self.seen, min(arrived, cap))
                    self.adm.reserve(self.factor * arrived)
        except (ServerBusyError, PayloadTooLargeError) as e:
            raise self._trip(*_refusal(e)) from e
        return message

    async def send(self, message: Any) -> None:
        starts = message.get("type") == "http.response.start"
        if self.refused is not None:
            if starts and not self.sent_start:
                self.sent_start = True
                await _answer(self._send, self.refused.start, self.refused.body)
            return  # the refusal went out instead of the app's response
        if starts:
            self.sent_start = True
        await self._send(message)


__all__ = ["CODE", "BodyLimitMiddleware"]
