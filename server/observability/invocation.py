"""One root span per Loom call, with the caller metadata and outcome of that call.

Each HTTP op and each MCP `tools/call` starts its own trace, because Langfuse
erasure deletes whole traces and an MCP batch can mix namespaces. The span the
call runs under (the request span, or the batch entry span in a batch) gets the
same identity, so ClickStack's per-span erasure finds it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Iterator, Mapping
from typing import Any, Literal, NamedTuple, cast

from server.core.diagnostics import codes_only
from server.core.errors import TIMEOUT_CODES, LoomServerError, error_class
from server.core.naming import declared_id, org_or_sentinel

Transport = Literal["", "http", "mcp"]
_declared: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "loom_invocation", default=None
)


class _Active(NamedTuple):
    call: Any  # the call's own span
    enclosing: Any  # the span it runs under, or None


_NO_CALL = _Active(None, None)
_active: contextvars.ContextVar[_Active] = contextvars.ContextVar(
    "loom_invocation_active", default=_NO_CALL
)
_ATTRIBUTES = {
    "origin": "loom.call.origin",
    "transport": "loom.call.transport",
    "caller_type": "loom.call.caller_type",
    "hook_event": "loom.call.hook_event",
    "hook_name": "loom.call.hook_name",
    "conversation_id": "loom.prompt.conversation_id",
    "prompt_id": "loom.prompt.prompt_id",
    "tool_call_id": "loom.prompt.tool_call_id",
    "client": "loom.call.client",
    "benchmark_run_id": "loom.benchmark.run_id",
    "benchmark_case_id": "loom.benchmark.case_id",
    "benchmark_variant": "loom.benchmark.variant",
}
_DECLARED = tuple(key for key in _ATTRIBUTES if key not in ("origin", "transport", "caller_type"))
# What a nested bind keeps from the call it runs in.
_INHERITED = ("transport", "prompt_id", "tool_call_id")
# A caller cannot claim to be a worker: the server binds that origin itself.
_ORIGINS = {"tool", "hook", "unknown"}
_CALLERS = {"plugin", "sdk", "cli", "agent"}
# Requests Loom declined; a deployment that cannot serve (`configuration`) is an error.
_REFUSALS = {"input", "auth", "capacity"}
_TOOL_OBSERVATION = {"langfuse.observation.type": "tool"}


def parse(value: Any) -> dict[str, str]:
    """The caller metadata a request may declare, dropping anything malformed."""
    source = value if isinstance(value, dict) else {}
    parsed = {key: declared_id(source.get(key)) for key in _DECLARED}
    caller = source.get("caller_type")
    if isinstance(caller, str) and caller in _CALLERS:
        parsed["caller_type"] = caller
    origin = source.get("origin")
    parsed["origin"] = origin if isinstance(origin, str) and origin in _ORIGINS else "unknown"
    return {key: item for key, item in parsed.items() if item}


def _header_values(headers: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {
        key: headers.get("x-loom-" + key.replace("_", "-")) for key in _DECLARED
    }
    values["caller_type"] = headers.get("x-loom-caller-type")
    values["origin"] = headers.get("x-loom-call-origin")
    return values


def from_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return parse(_header_values(headers))


@contextlib.contextmanager
def bind(values: Mapping[str, str]) -> Iterator[None]:
    """Declare `values` for the block. A nested bind keeps each `_INHERITED` value of the
    enclosing call that it does not name: a worker pass run inside a request still runs
    under its transport and books to its turn."""
    outer = _declared.get() or {}
    kept = {key: outer[key] for key in _INHERITED if outer.get(key)}
    token = _declared.set({**kept, **values})
    try:
        yield
    finally:
        _declared.reset(token)


def declared(key: str) -> str:
    """The value this request declared for `key` (any `_ATTRIBUTES` key, `origin` and
    `transport` included); '' when absent."""
    return (_declared.get() or {}).get(key, "")


def call_transport() -> Transport:
    """The transport `mcp_call` or `http_call` bound for the call in flight: '' outside
    one (a worker, an internal call, a test)."""
    value = declared("transport")
    return cast(Transport, value) if value in ("http", "mcp") else ""


def stamp(span: Any) -> None:
    values = _declared.get() or {}
    for key, value in values.items():
        span.set_attribute(_ATTRIBUTES[key], value)
        span.set_attribute("langfuse.trace.metadata.loom_" + key, value)
    if conversation := values.get("conversation_id"):
        span.set_attribute("gen_ai.conversation.id", conversation)


def enclosing_span() -> Any:
    """The span the current call runs under (the request span, or the batch
    entry span in a batch), or None."""
    return _active.get().enclosing


def mark_batch_request(auth: Any) -> None:
    """Mark the current span as an MCP batch's request span: Langfuse drops it,
    and it carries the token's org and subject. Its calls may name different
    namespaces, so it names none."""
    from opentelemetry import trace

    span = trace.get_current_span()
    if not span.is_recording():
        return
    span.set_attribute("loom.call.enclosing", True)
    if auth is not None:
        span.set_attribute("loom.org", org_or_sentinel(auth.org))
        span.set_attribute("loom.user_id", auth.subject)
        span.set_attribute("enduser.id", auth.subject)


def classify(code: Any, status: Any, category: Any = None) -> str:
    """The outcome of a failed call, the same on every transport. A failure
    that names no code, category or status counts as an error."""
    status = status if isinstance(status, int) and status else 500
    if code in TIMEOUT_CODES or status in (408, 504):
        return "timeout"
    if category is None:
        category, _ = error_class(code if isinstance(code, str) else "", status)
    return "refusal" if category in _REFUSALS else "error"


def record_outcome(span: Any, value: str) -> None:
    if span is None:
        return
    from opentelemetry.trace import StatusCode

    span.set_attribute("loom.call.outcome", value)
    span.set_attribute("langfuse.observation.metadata.loom_outcome", value)
    # A refusal is a request Loom declined, not a failure to serve it.
    if value in ("error", "timeout"):
        span.set_status(StatusCode.ERROR)


@contextlib.contextmanager
def mcp_call(
    params: Mapping[str, Any], headers: Mapping[str, str], operation: str
) -> Iterator[Any]:
    meta = params.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    values = _header_values(headers)
    supplied = meta.get("loom")
    if isinstance(supplied, dict):
        values.update(supplied)
    with bind({**parse(values), "transport": "mcp"}):
        carrier = _trace_context(headers, meta)
        with _call_span("mcp.tool", carrier, operation, _TOOL_OBSERVATION) as span:
            yield span


@contextlib.contextmanager
def http_call(headers: Mapping[str, str], operation: str) -> Iterator[Any]:
    with bind({**from_headers(headers), "transport": "http"}):
        with _call_span("loom.http", _trace_context(headers), operation) as span:
            yield span


def _error_outcome(error: BaseException) -> str:
    if isinstance(error, TimeoutError):
        return "timeout"
    detail = (
        error.to_detail() if isinstance(error, LoomServerError) else getattr(error, "detail", None)
    )
    detail = detail if isinstance(detail, dict) else {}
    return classify(detail.get("code"), getattr(error, "status_code", None), detail.get("category"))


@contextlib.contextmanager
def _call_span(
    name: str,
    carrier: Mapping[str, str],
    operation: str,
    attributes: Mapping[str, str] | None = None,
) -> Iterator[Any]:
    from server.observability import genai  # genai imports this module

    with genai.cleared_identity():
        if codes_only():
            yield None
            return
        span, outer = _start(name, carrier, attributes or {})
        active = _active.set(_Active(span, outer))
        try:
            with _as_current(span):
                if span is not None:
                    stamp(span)
                name_call(operation)
                try:
                    yield span
                except BaseException as error:
                    # A client that hung up has no outcome to count.
                    if not isinstance(error, asyncio.CancelledError):
                        record_outcome(span, _error_outcome(error))
                    raise
        finally:
            _active.reset(active)


def name_call(operation: str) -> None:
    """Name the current call's span after the operation it resolved to."""
    span = _active.get().call
    if span is not None:
        span.set_attribute("loom.operation", operation)
        span.set_attribute("langfuse.trace.name", operation)


def _trace_context(*sources: Mapping[str, Any]) -> dict[str, str]:
    """The W3C trace context a call links to, both keys from the last source
    that has a `traceparent`."""
    for source in reversed(sources):
        parent = source.get("traceparent")
        if isinstance(parent, str) and len(parent) <= 512:
            state = source.get("tracestate")
            if isinstance(state, str) and len(state) <= 512:
                return {"traceparent": parent, "tracestate": state}
            return {"traceparent": parent}
    return {}


def _start(name: str, carrier: Mapping[str, str], attributes: Mapping[str, str]) -> tuple[Any, Any]:
    """Start a new root span linked to the caller's span and the span the call
    runs under. Returns the span and the span it runs under; both None when
    tracing is unavailable."""
    try:
        from opentelemetry import context, trace
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        remote = TraceContextTextMapPropagator().extract(carrier)
        upstream = trace.get_current_span(remote).get_span_context()
        outer = trace.get_current_span()
        span_attributes: dict[str, str | bool] = {"loom.call.root": True, **attributes}
        if upstream.is_valid:
            span_attributes["langfuse.trace.metadata.loom_parent_trace_id"] = (
                f"{upstream.trace_id:032x}"
            )
        span = trace.get_tracer("loom.handlers").start_span(
            name,
            context=context.Context(),
            links=[trace.Link(c) for c in (upstream, outer.get_span_context()) if c.is_valid],
            attributes=span_attributes,
        )
    except Exception:  # noqa: BLE001 — optional tracing must not fail a call
        return None, None
    # No request span to mark: none is recording, or the current span is the
    # outer call's own (a nested call on an uninstrumented or excluded path).
    if not outer.is_recording() or outer is _active.get().call:
        return span, None
    # Langfuse drops the span the call runs under: the call's trace replaces it.
    outer.set_attribute("loom.call.enclosing", True)
    return span, outer


@contextlib.contextmanager
def _as_current(span: Any) -> Iterator[None]:
    """Make `span` the current span for the block, then end it; a failure to
    end it never reaches the call."""
    if span is None:
        yield
        return
    from opentelemetry import context, trace

    token = context.attach(trace.set_span_in_context(span))
    try:
        yield
    finally:
        try:
            context.detach(token)
            span.end()
        except Exception:  # noqa: BLE001 — closing telemetry must not fail a call
            pass
