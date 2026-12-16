"""`include_hidden` is served only to a person over HTTP (`document_rules.require_person`):
an agent's call, a person's call over MCP and an internal call that bound no transport are
refused with 403 AUTH_INSUFFICIENT `include_hidden_person_only` before any read.

A defect these fail on: a read op that serves hidden passages to an agent token, to a
person over MCP (where an agent relays the text) or to a call with no transport; a
refusal raised after the op read ClickHouse; a refusal text other than the registry's;
and a refusal not counted. CH-free: the ClickHouse client fails the test if asked.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext
from typing import Any

import pytest

from server.core.errors import AuthInsufficientError
from server.knowledge.api.models_grep import KnowledgeGrepInput
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeOutlineInput,
    KnowledgeSearchInput,
    KnowledgeSynthesizeInput,
)
from server.knowledge.app import document_reads, document_rules, grep, knowledge_search
from server.knowledge.app import synthesize as synthesize_app
from server.knowledge.domain import mark_notes
from server.observability import invocation

ORG, NS, URI = "acme", "docs", "doc://handbook"

_OPS: dict[str, Callable[[], Awaitable[Any]]] = {
    "knowledge.get": lambda: document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, include_hidden=True)
    ),
    "knowledge.outline": lambda: document_reads.handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=URI, include_hidden=True)
    ),
    "knowledge.search": lambda: knowledge_search.handle_knowledge_search(
        KnowledgeSearchInput(org=ORG, namespace=NS, query="refunds", include_hidden=True)
    ),
    "knowledge.synthesize": lambda: synthesize_app.handle_knowledge_synthesize(
        KnowledgeSynthesizeInput(
            org=ORG, namespace=NS, source_uris=[URI], task="summarize", include_hidden=True
        )
    ),
    "knowledge.grep": lambda: grep.handle_knowledge_grep(
        KnowledgeGrepInput(org=ORG, namespace=NS, pattern="refund", include_hidden=True)
    ),
}


class _NoReads:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"ClickHouse was asked ({name}) before the refusal")


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str]]]:
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr("server.core.ch.get_client", lambda: _NoReads())
    monkeypatch.setattr(
        document_rules.metrics,
        "record_person_only_refusal",
        lambda *, act, why: counted.append((act, why)),
    )
    yield counted


def _as(monkeypatch: pytest.MonkeyPatch, actor: str) -> None:
    monkeypatch.setattr(document_rules, "review_actor", lambda: actor)


def _transport(name: str) -> Any:
    if name == "http":
        return invocation.http_call({}, "knowledge.get")
    if name == "mcp":
        return invocation.mcp_call({}, {}, "knowledge.get")
    return nullcontext()


@pytest.mark.parametrize("op", sorted(_OPS))
@pytest.mark.parametrize(
    ("actor", "transport", "why"),
    [
        ("process:ci-bot", "http", "agent"),
        ("human:ana", "mcp", "mcp"),
        ("human:ana", "", "mcp"),
    ],
    ids=["agent over HTTP", "person over MCP", "person with no transport"],
)
async def test_include_hidden_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[tuple[str, str]],
    op: str,
    actor: str,
    transport: str,
    why: str,
) -> None:
    _as(monkeypatch, actor)

    with _transport(transport), pytest.raises(AuthInsufficientError) as refused:
        await _OPS[op]()

    assert refused.value.extra == {"reason": "include_hidden_person_only"}
    assert refused.value.message == mark_notes.refusal_text("include_hidden_person_only")
    assert refusals == [("include_hidden", why)]


def test_a_person_over_http_may_read_hidden_passages(
    monkeypatch: pytest.MonkeyPatch, refusals: list[tuple[str, str]]
) -> None:
    _as(monkeypatch, "human:ana")

    with invocation.http_call({}, "knowledge.get"):
        document_rules.require_person("include_hidden")

    assert refusals == []


@pytest.mark.parametrize(
    ("actor", "transport", "why"),
    [("process:ci-bot", "http", "agent"), ("human:ana", "mcp", "mcp")],
    ids=["agent over HTTP", "person over MCP"],
)
async def test_hidden_visible_is_refused_person_only_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[tuple[str, str]],
    actor: str,
    transport: str,
    why: str,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app import writes

    _as(monkeypatch, actor)
    body = KnowledgeUpdateMetadataInput(
        org=ORG, namespace=NS, source_uri=URI, hidden_visible="all_current"
    )

    with _transport(transport), pytest.raises(AuthInsufficientError) as refused:
        await writes.handle_knowledge_update_metadata(body)

    assert refused.value.extra == {"reason": "person_only", "refused_action": "hidden_visible"}
    assert refused.value.message == mark_notes.refusal_text("hidden_visible_person_only")
    assert refusals == [("hidden_visible", why)]
