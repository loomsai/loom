"""`decision.precedents` over named namespaces: each one the caller can read is searched
beside the call's own, the rows are merged by similarity and cut to `top_k` in all, and
each row names its namespace and the record version it reads."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.core.errors import AuthInsufficientError
from server.memory.api.models_decision import DecisionPrecedentsInput
from server.memory.app import decision as h
from server.memory.app import kind_records
from server.observability import budget_shape
from tests.unit.ch_fake import RecordingCH

# Each namespace's decisions as its search ranks them: (key, similarity).
HITS = {
    "n": [("decision:a", 0.91), ("decision:b", 0.62)],
    "team": [("decision:c", 0.88), ("decision:d", 0.40)],
    "ops": [("decision:e", 0.75)],
}


@pytest.fixture
def searched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces searched, in order; every key has an active record whose version id
    names the namespace and the key."""
    import server.memory.app.search as msearch

    asked: list[str] = []

    async def search(inp: Any) -> Any:
        asked.append(inp.namespace)
        assert inp.namespace_scope == "this" and inp.memory_type == "decision"
        hits = [SimpleNamespace(memory_key=k, similarity=s) for k, s in HITS[inp.namespace]]
        return SimpleNamespace(results=hits, embedding_model=f"fake-{inp.namespace}")

    def records(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "rid": f"rid-{params['ns']}-{key}",
                "record_json": json.dumps({"category": "deploy", "scenario": key, "outcome": "o"}),
                "valid_at": None,
                "created_at": datetime(2026, 1, 1),
                "identity_agent": "a",
                "user_id": "-",
                "session_id": "-",
                "proposed": False,
            }
            for key in params["keys"]
        ]

    async def heads(idents: Any) -> dict[Any, Any]:
        # The writer's live row of each record, a recorded decision.
        return {
            ident: SimpleNamespace(
                memory_id=f"id-{ident[1]}-{ident[5]}",
                version=1,
                memory_type="decision",
                namespace=ident[1],
                agent=ident[2],
                user_id=ident[3],
                session_id=ident[4],
                memory_key=ident[5],
                value="o",
                source_resource_id="",
            )
            for ident in idents
        }

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", heads)
    RecordingCH().on("FROM loom.memory_records FINAL", records).install(
        monkeypatch, "server.memory.app.decision"
    )
    return asked


async def _precedents(**over: Any) -> Any:
    body: dict[str, Any] = {"org": "o", "namespace": "n", "query": "roll back the image"}
    return await h.handle_decision_precedents(DecisionPrecedentsInput(**{**body, **over}))


@pytest.mark.asyncio
async def test_named_namespaces_merge_by_similarity_to_top_k_in_all(searched: list[str]) -> None:
    out = await _precedents(namespaces=["team", "ops", "n"], top_k=3)
    assert searched == ["n", "team", "ops"], "the call's own first, each one once"
    rows = [(p.memory_key, p.namespace, p.similarity) for p in out.precedents]
    assert rows == [
        ("decision:a", "n", pytest.approx(0.91)),
        ("decision:c", "team", pytest.approx(0.88)),
        ("decision:e", "ops", pytest.approx(0.75)),
    ]
    assert [p.record_id for p in out.precedents] == [
        "rid-n-decision:a",
        "rid-team-decision:c",
        "rid-ops-decision:e",
    ]
    assert out.embedding_model == "fake-n"


@pytest.mark.asyncio
async def test_without_names_only_the_calls_namespace_is_read(searched: list[str]) -> None:
    out = await _precedents()
    assert searched == ["n"]
    assert [(p.memory_key, p.namespace) for p in out.precedents] == [
        ("decision:a", "n"),
        ("decision:b", "n"),
    ]


@pytest.mark.asyncio
async def test_an_unreadable_named_namespace_is_refused_before_any_search(
    searched: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        if namespace == "secret":
            raise PermissionError("no grant on secret")

    monkeypatch.setattr(authz, "check_authorized", check)
    with pytest.raises(AuthInsufficientError):
        await _precedents(namespaces=["team", "secret"])
    assert searched == []


@pytest.mark.asyncio
async def test_every_namespace_searched_counts_on_one_scan_slot_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.search as msearch
    from server.core import scan_slots
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    accounts: list[Any] = []

    async def search(inp: Any) -> Any:
        # As the search handler does: a claim opened here would be the namespace's own.
        with scan_slots.counting(inp.org):
            accounts.append(scan_slots.ACCOUNT.get())
        return SimpleNamespace(results=[], embedding_model="fake")

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    await _precedents(namespaces=["team", "ops"])
    assert len(accounts) == 3 and accounts[0] is not None
    assert all(a is accounts[0] for a in accounts)


@pytest.mark.asyncio
@pytest.mark.parametrize(("names", "shape"), [([], ""), (["n"], ""), (["team"], "namespaces")])
async def test_the_budget_shape_is_noted_only_for_more_than_one_namespace(
    searched: list[str], names: list[str], shape: str
) -> None:
    budget_shape.note_budget_shape("")
    await _precedents(namespaces=names)
    assert budget_shape.current_budget_shape() == shape


def test_at_most_ten_named_namespaces() -> None:
    body = {"org": "o", "namespace": "n", "query": "q"}
    DecisionPrecedentsInput(**body, namespaces=[f"ns{i}" for i in range(10)])
    with pytest.raises(pydantic.ValidationError, match="at most 10"):
        DecisionPrecedentsInput(**body, namespaces=[f"ns{i}" for i in range(11)])
