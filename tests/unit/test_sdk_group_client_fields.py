"""The Python SDK's group clients send a definition decision with its hashes, a
namespace's review settings, the audit rows' field list and document filters, and the
health route's opt-in blocks: each when it is given, and no key or query for one that is
not, so a call that does not use a field sends the request a server that predates the
field knows."""

from __future__ import annotations

import asyncio
import functools
import json
import typing
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx
import loom.conflicts
import pytest
from loom import Agent, SyncAgent

from server.memory.api import models_conflicts

HASH_A, HASH_B = "a" * 64, "b" * 64
REVIEW_SETTINGS: dict[str, Any] = {
    "review_policy": "independent",
    "curator_mode": "findings",
    "reminder_inbox": "",
    "proposal_policy": {"mode": "auto", "min_passes": 2, "max_fails": 0, "reject_after_fails": 3},
    "user_corrections": False,
    "link_suggestions": False,
    "coverage_sweep": True,
}


def _requests(call: Callable[[Agent], Any]) -> list[httpx.Request]:
    """Every request `call` sends over the Agent's own transport, each answered 200."""
    sent: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"status": "ok", "rows": [], "resolved": True})

    async def run() -> None:
        agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://loom.test")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://loom.test"
        )
        try:
            await call(agent)
        finally:
            await agent.close()

    asyncio.run(run())
    return sent


def _body(call: Callable[[Agent], Any]) -> dict[str, Any]:
    (request,) = _requests(call)
    return dict(json.loads(request.content))


def test_resolve_sends_confirm_with_both_hashes() -> None:
    """Fails when `resolve` drops a hash or swaps the two, or sends a hash key on a
    resolve that was given none, which a server that predates the hashes does not know."""
    body = _body(
        lambda a: a.conflicts.resolve(
            "m1",
            "confirm",
            peer_id="m2",
            reason="r",
            approved_sha256=HASH_A,
            peer_approved_sha256=HASH_B,
        )
    )
    sent = ("memory_id", "decision", "peer_id", "reason", "approved_sha256", "peer_approved_sha256")
    assert [body[name] for name in sent] == ["m1", "confirm", "m2", "r", HASH_A, HASH_B]
    plain = _body(lambda a: a.conflicts.resolve("m1", "revise"))
    assert not {"approved_sha256", "peer_approved_sha256"} & set(plain)


def test_the_decision_type_is_the_servers() -> None:
    """Fails when the server takes a decision the client's type refuses, or the
    client's type offers one the server answers 422."""
    assert typing.get_args(loom.conflicts.ResolveDecision) == typing.get_args(
        models_conflicts.ResolveDecision
    )


def test_register_sends_each_review_setting_only_when_given() -> None:
    """An empty inbox turns the reminder off and False stops the corrections, so both
    are values: fails when `register` drops a falsy setting, or sends one of the six
    on a call that names none, which would overwrite the stored value."""
    body = _body(lambda a: a.namespaces.register(owner_email="ops@example.com", **REVIEW_SETTINGS))
    assert {name: body[name] for name in REVIEW_SETTINGS} == REVIEW_SETTINGS
    plain = _body(lambda a: a.namespaces.register(owner_email="ops@example.com"))
    assert not set(REVIEW_SETTINGS) & set(plain)


def test_register_sends_tags_only_when_given() -> None:
    """Omitted tags keep the stored ones on the server, the `auto-registered` marker among
    them; an empty list clears them."""
    assert "tags" not in _body(lambda a: a.namespaces.register(owner_email="ops@example.com"))
    tagged = _body(lambda a: a.namespaces.register(owner_email="ops@example.com", tags=["t"]))
    assert tagged["tags"] == ["t"]
    cleared = _body(lambda a: a.namespaces.register(owner_email="ops@example.com", tags=[]))
    assert cleared["tags"] == []


def test_audit_list_sends_fields_only_when_given() -> None:
    body = _body(lambda a: a.audit.list(fields=["event_type", "actor"]))
    assert body["fields"] == ["event_type", "actor"]
    assert "fields" not in _body(lambda a: a.audit.list())
    assert "fields" not in _body(lambda a: a.audit.list(fields=[]))


def test_audit_list_sends_the_document_filters_only_when_given() -> None:
    link = "https://drive.google.com/file/d/1AbC/view?usp=sharing"
    assert _body(lambda a: a.audit.list(document=link))["document"] == link
    body = _body(
        lambda a: a.audit.list(document_source="board-calls", document_day=date(2026, 11, 4))
    )
    assert (body["document_source"], body["document_day"]) == ("board-calls", "2026-11-04")
    plain = _body(lambda a: a.audit.list())
    assert not {"document", "document_source", "document_day"} & set(plain)


def test_health_sends_include_as_one_query_value() -> None:
    """Fails when a list reaches the route as repeated parameters, which it reads as
    the last one alone, when a bare string is split into letters, or when a call that
    asks for no block sends a query."""
    for nothing in ({}, {"include": []}, {"include": ""}, {"include": None}):
        (request,) = _requests(lambda a, kw=nothing: a.deployment.health(**kw))
        assert (request.method, request.url.path) == ("GET", "/v1/health")
        assert request.url.query == b""
    (request,) = _requests(lambda a: a.deployment.health(include=["workers", "events"]))
    assert request.url.params.get_list("include") == ["workers,events"]
    (request,) = _requests(lambda a: a.deployment.health(include="postgres"))
    assert request.url.params.get_list("include") == ["postgres"]


def test_the_sync_agent_takes_them_too(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(dict(json.loads(request.content)))
        return httpx.Response(200, json={"resolved": True})

    for client in (httpx.AsyncClient, httpx.Client):
        monkeypatch.setattr(
            httpx,
            client.__name__,
            functools.partial(client, transport=httpx.MockTransport(handle)),
        )
    with SyncAgent(
        "o", "n", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as agent:
        out = agent.conflicts.resolve(
            "m1",
            "confirm",
            peer_id="m2",
            reason="r",
            approved_sha256=HASH_A,
            peer_approved_sha256=HASH_B,
        )
    assert out == {"resolved": True}
    [body] = sent
    assert (body["decision"], body["approved_sha256"], body["peer_approved_sha256"]) == (
        "confirm",
        HASH_A,
        HASH_B,
    )
