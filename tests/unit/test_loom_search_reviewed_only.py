"""`search.query` with `reviewed_only`: the memory section alone answers, filtered by the
memory search before its cut. Every other section is not run and says so, so no
unreviewed text is served under the field."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.memory.app.loom_search.fanout as fanout
import server.memory.app.loom_search.repo_decisions as repo_decisions
from server.auth.fanout import Fanout
from server.core.errors import ValidationError
from server.core.read_envelope import Coverage
from server.knowledge.app import gaps as gaps_app
from server.knowledge.app import repo_docs
from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app.loom_search import handler
from server.memory.app.loom_search.sections import SearchPlan
from server.memory.app.search_tag_filter import stamp_row_tags
from server.settings import settings
from tests.unit._search_plan import NO_DEADLINE, answered, plan_of, search_plan

SKIPPED = {"results": [], "skipped": "reviewed_only"}


def _hit(key: str) -> _MemorySearchHit:
    return stamp_row_tags(
        _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"text of {key}",
            distance=0.1,
            similarity=0.9,
            rank_score=0.9,
        ),
        (),
    )


def _memory_output(inp: MemorySearchInput) -> MemorySearchOutput:
    out = MemorySearchOutput(
        results=[_hit("reviewed/a")], embedding_model="fake", reader_instructions="rules"
    )
    out._settled_input = inp
    return out


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The fan-out with every leg recorded: `memory` holds the inputs the memory leg
    ran, and each other name holds the calls a leg that must not run received."""
    seen: dict[str, list[Any]] = {
        name: []
        for name in (
            "memory",
            "knowledge_scope",
            "knowledge",
            "profile",
            "conversations",
            "tracker",
        )
    }

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        seen["memory"].append(inp)
        return _memory_output(inp)

    def recorded(name: str) -> Any:
        async def leg(*a: Any, **k: Any) -> Any:
            seen[name].append((a, k))
            raise AssertionError(f"the {name} leg ran")

        return leg

    async def namespaces(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    async def all_hits(hits: Any, *a: Any) -> Any:
        return hits

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    monkeypatch.setattr(repo_docs, "resolve_repo_search", recorded("knowledge_scope"))
    monkeypatch.setattr(repo_docs, "run_repo_search", recorded("knowledge"))
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare", recorded("knowledge_scope"))
    monkeypatch.setattr(fanout, "search_profile", recorded("profile"))
    monkeypatch.setattr(fanout, "_conversation_leg", recorded("conversations"))
    monkeypatch.setattr(fanout, "tracker_leg", recorded("tracker"))
    monkeypatch.setattr(fanout, "served_hits", all_hits)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    return seen


async def _sections(**kw: Any) -> dict[str, Any]:
    fields = {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "query": "when do we deploy",
        "top_k": 5,
        "namespace_scope": "this",
        **kw,
    }
    payload, _ = await fanout.search_sections(await search_plan(**fields), NO_DEADLINE)
    return payload


def test_only_the_memory_section_answers_and_the_rest_say_skipped(
    legs: dict[str, list[Any]],
) -> None:
    """Fails when a knowledge, profile or conversations leg is called, when a section
    lacks `skipped`, or when the memory search runs without the field."""
    payload = asyncio.run(_sections(reviewed_only=True))

    assert [h["memory_key"] for h in payload["memory"]["results"]] == ["reviewed/a"]
    assert [inp.reviewed_only for inp in legs["memory"]] == [True]
    for name in ("knowledge", "profile", "conversations"):
        assert payload[name] == SKIPPED, name
        assert legs[name] == [], name
    # No knowledge scope is resolved and no source access prepared for a leg not run.
    assert legs["knowledge_scope"] == []
    assert "tracker" not in payload and legs["tracker"] == []
    # Each section holds its own dict: a caller that edits one edits no other.
    assert payload["knowledge"] is not payload["profile"]


def test_a_refusal_of_the_memory_leg_is_raised_not_reported_as_a_section_error(
    legs: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal is caught into `{"error": ...}`: an empty memory section
    would read as "nothing here was reviewed"."""
    refusal = ValidationError(
        "reviewed_only cannot be combined with page: this page was searched without it"
    )

    async def refusing(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        raise refusal

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", refusing)
    with pytest.raises(ValidationError) as raised:
        asyncio.run(_sections(reviewed_only=True, page="p1"))
    assert raised.value is refusal


def _http(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, list[Any]]]:
    """`POST /v1/search.query` over a stand-in fan-out; the tracker plan, the live
    sources and the fan-out record their calls."""
    from server.transport.http import build_router

    seen: dict[str, list[Any]] = {"sections": [], "tracker_plan": [], "live": [], "fanout": []}

    async def sections(plan: SearchPlan, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        seen["sections"].append(plan)
        return answered(
            {
                "memory": {"results": [{"memory_key": "reviewed/a"}]},
                **{name: dict(SKIPPED) for name in ("knowledge", "profile", "conversations")},
            }
        )

    async def tracker_plan(*a: Any, **k: Any) -> Any:
        seen["tracker_plan"].append((a, k))
        raise AssertionError("a tracker plan was made")

    async def live(*a: Any, **k: Any) -> Any:
        seen["live"].append((a, k))
        raise AssertionError("the live sources were asked")

    async def resolve_fanout(org: str, *_: object) -> Fanout:
        seen["fanout"].append(org)
        return Fanout(org=org, namespaces=("n",), cap=32)

    monkeypatch.setattr(handler, "search_sections", sections)
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare_tracker_search", tracker_plan)
    monkeypatch.setattr(fanout.live_search, "search", live)
    monkeypatch.setattr("server.auth.fanout.resolve_fanout", resolve_fanout)
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(build_router())
    return TestClient(app), seen


def test_the_tracker_and_live_legs_are_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a tracker plan is made or the live task starts under the field,
    whatever `live` says."""
    client, seen = _http(monkeypatch)
    r = client.post(
        "/v1/search.query",
        json={"org": "o", "namespace": "n", "query": "coffee", "reviewed_only": True, "live": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "tracker" not in body and "live" not in body
    assert seen["tracker_plan"] == [] and seen["live"] == []
    (plan,) = seen["sections"]
    assert plan.input.reviewed_only is True and plan.tracker is None
    assert "live" not in plan.sections
    for name in ("knowledge", "profile", "conversations"):
        assert body[name] == SKIPPED, name


def test_bodies_unit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the refusal comes after a read, or not at all: a unit body is document
    text, which no review covers."""
    client, seen = _http(monkeypatch)
    r = client.post(
        "/v1/search.query",
        json={
            "org": "o",
            "namespace": "n",
            "query": "coffee",
            "reviewed_only": True,
            "bodies": "unit",
        },
    )
    assert r.status_code == 422, r.text
    assert "reviewed_only cannot be combined with bodies" in r.text
    assert seen == {"sections": [], "tracker_plan": [], "live": [], "fanout": []}


def test_the_repository_decisions_leg_carries_the_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the scoped repository's decisions are searched without the field,
    which would merge unreviewed decisions into a filtered memory section."""
    inputs: list[MemorySearchInput] = []

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        inputs.append(inp)
        return MemorySearchOutput(results=[], embedding_model="fake", abstain=True)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    for reviewed_only in (True, False):
        home = MemorySearchInput(
            org="acme", namespace="me", agent="*", query="why", reviewed_only=reviewed_only
        )
        assert asyncio.run(repo_decisions.search_repo_decisions(home, "code-kj")) is None
    assert [(i.namespace, i.reviewed_only) for i in inputs] == [
        ("code-kj", True),
        ("code-kj", False),
    ]


def test_a_filtered_search_that_finds_nothing_records_no_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an empty filtered answer is recorded as an unanswered question: rows
    nobody reviewed may answer it."""
    misses: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps_app, "reads_whole_namespace", lambda: True)
    monkeypatch.setattr(gaps_app, "record_miss", lambda **kw: misses.append(kw))
    empty: dict[str, Any] = {
        "memory": {
            "results": [],
            "abstain": True,
            "retrieval_risk": "abstain",
            "term_leg": "empty",
        },
        **{name: dict(SKIPPED) for name in ("knowledge", "profile", "conversations")},
    }

    def record(**extra: Any) -> None:
        q = SearchInput(org="o", namespace="ns", query="what is arr", **extra)
        handler._record_gap_miss(plan_of(q), empty, Coverage(complete=True, summary=""))

    record(reviewed_only=True)
    assert misses == []
    # The same empty answer without the field is a gap: the guard is the field alone.
    record()
    assert [m["op"] for m in misses] == ["search.query"]
