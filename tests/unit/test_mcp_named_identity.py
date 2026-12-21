"""An MCP call is published under the agent, user and session it names.

The transport publishes a request's identity for its spans, its model calls and its read
receipt. The validated input's fields come first; a field the input lacks
(`knowledge.get`'s has none of the three) is the one the call's op ledger row names: what
the arguments name, and for a token pinned to a user that user, whatever they name. HTTP
publishes the agent, user and session of the same ledger row, so one read is filed under
one reader on both transports.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_work
from server.memory.app import read_receipts
from server.observability import genai, otel
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call
from server.transport.mcp_outcome import _span_identity
from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, _Out, serve_probe

READER = ("agent", "user_id", "session_id")
NAMED = {"agent": "planner", "user_id": "dana", "session_id": "conv-1"}
AS_NAMED = ("planner", "dana", "conv-1")
TOKEN = SimpleNamespace(subject="svc-reader")


def _document_read() -> tuple[Any, Any]:
    """`knowledge.get` and an input of it: no agent, user or session field."""
    op = OPERATIONS_BY_NAME["knowledge.get"]
    return op, op.input_model(org="acme", namespace="n", source_uri="doc://a")


def _reader(identity: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(identity[k] for k in READER)


def _published(*call: Any) -> dict[str, Any]:
    """`_span_identity` of `call` as the transport reads it: once the gate admitted the
    document read in its input's org and namespace."""

    def admitted() -> dict[str, Any]:
        request_work.begin().admitted = ("acme", "n")
        return _span_identity(*call)

    return contextvars.copy_context().run(admitted)


def test_a_field_the_input_lacks_is_the_one_the_call_names() -> None:
    op, input = _document_read()
    assert _reader(_published(op, input, TOKEN, "r", "conn-9", NAMED)) == AS_NAMED
    # A field the input lacks is taken only as a string: a JSON number names no user, so
    # the user published is the token's subject, as over HTTP.
    numbered = _published(op, input, TOKEN, "r", "conn-9", {"user_id": 7})
    assert numbered["user_id"] == TOKEN.subject


@pytest.mark.parametrize(
    ("unnamed", "user_without_a_token"),
    [
        pytest.param({}, "-", id="absent"),
        pytest.param(dict.fromkeys(READER), "-", id="null"),
        pytest.param(dict.fromkeys(READER, "-"), "-", id="sentinel"),
        pytest.param(dict.fromkeys(READER, ""), None, id="empty"),
    ],
)
def test_a_call_that_names_nothing_keeps_the_subject_and_the_connection(
    unnamed: dict[str, Any], user_without_a_token: str | None
) -> None:
    op, input = _document_read()
    with_a_token = _published(op, input, TOKEN, "r", "conn-9", unnamed)
    assert _reader(with_a_token) == ("-", "svc-reader", "conn-9")
    # No token and no connection id leave no fallback: the user is the sentinel a
    # request that names none carries, as over HTTP.
    without = _published(op, input, None, "r", "", unnamed)
    assert _reader(without) == ("-", user_without_a_token, None)


def test_an_input_field_wins_over_the_calls_arguments() -> None:
    op = OPERATIONS_BY_NAME["memory.get"]
    # The user is the one a scoped read bound on the input.
    input = op.input_model(
        org="acme", namespace="n", agent="codex", memory_key="k", user_id="erin", session_id="s1"
    )
    identity = _span_identity(op, input, TOKEN, "r", "conn-9", NAMED)
    assert _reader(identity) == ("codex", "erin", "s1")


def test_the_tenant_is_never_read_from_the_calls_arguments() -> None:
    op, input = _document_read()
    elsewhere = {"org": "other", "namespace": "theirs", **NAMED}
    gated = _span_identity(op, input, TOKEN, "r", "conn-9", elsewhere, org="acme", namespace="n")
    assert (gated["org"], gated["namespace"]) == ("acme", "n")
    bare = _span_identity(op, SimpleNamespace(), TOKEN, "r", "conn-9", elsewhere)
    assert (bare["org"], bare["namespace"]) == ("-", "-")


def _stamps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The agent, user and session of every span stamp, in order."""
    stamps: list[tuple[Any, ...]] = []
    stamp = otel.set_loom_attributes

    def spy(**kw: Any) -> None:
        stamps.append(tuple(kw.get(k) for k in READER))
        stamp(**kw)

    monkeypatch.setattr(otel, "set_loom_attributes", spy)
    return stamps


def _seen_by(handler_input: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What a handler sees published, and the reader its receipt names."""
    published = genai.admitted_identity()
    reader = read_receipts._request_reader(handler_input)
    return (
        tuple(published.get(k, "") for k in READER),
        (reader.agent, reader.user_id, reader.session_id),
    )


@pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
def test_a_read_is_filed_under_the_same_reader_over_both_transports(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """One request through each transport, on an op whose input has no user or session
    field: the handler sees one published identity and one receipt reader, and both
    stamps of the MCP call name it, before the handler and after it."""
    seen: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    async def handler(input: Any) -> Any:
        seen.append(_seen_by(input))
        if raises:
            raise RuntimeError("the handler failed")
        return _Out()

    probe = serve_probe(monkeypatch, handler=handler)
    stamps = _stamps(monkeypatch)
    body = {"org": "acme", "namespace": "n", **NAMED}
    answered = probe["http"].post(FLAT_PATH, json=body, headers={"Authorization": "Bearer alice"})
    assert answered.status_code == (500 if raises else 200), answered.text
    over_http = len(stamps)
    asyncio.run(
        mcp_call._call_tool(
            1,
            {"name": FLAT_TOOL, "arguments": dict(body)},
            auth=probe["tokens"]["alice"],
            mcp_session_id="conn-9",
        )
    )
    assert seen == [(AS_NAMED, AS_NAMED), (AS_NAMED, AS_NAMED)]  # HTTP, then MCP
    assert stamps[over_http:] == [AS_NAMED, AS_NAMED]


def test_a_pinned_tokens_call_is_published_as_its_user_whatever_the_call_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token pinned to a user reads as that user. On an op whose input has no user
    field the read scope gate sees no named user to refuse, so the transport publishes
    the pin: a trace is erased with the user it is filed under."""
    base = OPERATIONS_BY_NAME["knowledge.get"]
    seen: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    async def handler(input: Any) -> Any:
        seen.append(_seen_by(input))
        return base.output_model.model_construct()

    probe = serve_probe(monkeypatch)
    op = dataclasses.replace(base, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
    stamps = _stamps(monkeypatch)
    pinned = dataclasses.replace(
        probe["tokens"]["alice"], subject="svc-pinned", read_scope="own_user", read_user_id="erin"
    )
    arguments = {"org": "acme", "namespace": "n", "source_uri": "doc://a", **NAMED}
    out = asyncio.run(
        mcp_call._call_tool(
            1, {"name": op.mcp_tool_name, "arguments": arguments}, auth=pinned, mcp_session_id="c"
        )
    )
    assert out["result"]["isError"] is False, out
    as_erin = ("planner", "erin", "conv-1")
    assert seen == [(as_erin, as_erin)]
    assert stamps == [as_erin, as_erin]
