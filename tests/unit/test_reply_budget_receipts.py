"""Read receipts under a reply budget, through each transport's `_handled_within_budget`:
the handler's receipts wait for the fit and are committed after it, for the items the
fitted reply kept, over HTTP and over MCP. Without a budget they are committed as the
handler answers."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import authz
from server.auth.jwt import mint_token
from server.core.read_envelope import Coverage, LegCoverage
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import LIST_ENTRY, Item
from server.memory.store import blacklist
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import http, mcp_outcome, mcp_tools
from tests.unit.test_loom_search_mcp_render import _make_harness

_ORG, _NS = "acme", "shared"


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """In order, each fit of a request (whether it cut) and each receipt commit, with the
    keys of the items the commit keeps."""
    seen: list[tuple[str, Any]] = []

    def commit(
        name: str,
        input: Any,
        out: Any,
        items_of: Any,
        bag: Any,
        *,
        keep: Any = None,
        kept: Any = None,
    ) -> None:
        out = rr._kept_view(out, kept) if kept else out
        items = list(items_of(input, out) or ()) if items_of is not None else []
        seen.append(("commit", [i.key for i in items if keep is None or keep(i)]))

    monkeypatch.setattr(rr, "_record", commit)
    for module in (http, mcp_outcome):

        async def fit(*args: Any, _real: Any = module.fit_answer, **kwargs: Any) -> Any:
            fitted = await _real(*args, **kwargs)
            seen.append(("fit", fitted.cut is not None))
            return fitted

        monkeypatch.setattr(module, "fit_answer", fit)
    return seen


def _pattern_items(_input: Any, out: Any) -> list[Item]:
    return [Item(LIST_ENTRY, row.namespace, row.pattern_id) for row in out.rows]


@pytest.fixture
def http_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, dict[str, str]]]:
    """`blacklist.list` over HTTP, receipted, answering three long rows."""

    async def no_grant(*_a: Any, **_k: Any) -> None:
        return None

    async def rows(org: str, namespace: str, **_kw: Any) -> list[dict[str, Any]]:
        return [
            {
                "pattern_id": f"pattern-{i}",
                "org": org,
                "namespace": namespace,
                "pattern": f"rule {i} " + "harbor lantern " * 30,
                "pattern_type": "substring",
                "scope": "namespace",
                "reason": "example rule",
                "created_by": "example",
                "hit_count": 0,
                "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            }
            for i in range(3)
        ]

    op = OPERATIONS_BY_NAME["blacklist.list"]
    receipted = dataclasses.replace(op, handler=rr.records_receipts(_pattern_items)(op.handler))
    monkeypatch.setattr(http, "ALL_OPERATIONS", [receipted])
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    monkeypatch.setattr(blacklist, "list_for_scope", rows)
    app = FastAPI()
    http.attach(app)
    token = mint_token(
        subject="example-reader",
        org=_ORG,
        namespaces=[_NS],
        roles=[Role.VIEWER.name.lower()],
        ttl_seconds=300,
        is_service_account=True,
    )
    with TestClient(app) as client:
        yield client, {"Authorization": "Bearer " + token}


def test_over_http_the_receipts_follow_the_fit_for_the_rows_it_kept(
    http_client: tuple[TestClient, dict[str, str]], events: list[tuple[str, Any]]
) -> None:
    client, headers = http_client
    body = {"org": _ORG, "namespace": _NS}
    full = client.post("/v1/blacklist.list", json=body, headers=headers)
    assert full.status_code == 200, full.text
    every = [row["pattern_id"] for row in full.json()["rows"]]
    assert events == [("commit", every), ("fit", False)], "no budget: committed at once"

    events.clear()
    budget = len(json.dumps(full.json(), separators=(",", ":"))) // 2
    cut = client.post("/v1/blacklist.list", json={**body, "reply_chars": budget}, headers=headers)
    assert cut.status_code == 200, cut.text
    kept = [row["pattern_id"] for row in cut.json()["rows"]]
    assert 0 < len(kept) < 3 and cut.json()["truncated"] is True
    assert events == [("fit", True), ("commit", kept)]

    events.clear()
    refused = client.post("/v1/blacklist.list", json={**body, "reply_chars": 40}, headers=headers)
    assert refused.status_code == 422, refused.text
    assert events == [], "a refused reply commits no receipt"
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "reply_budget_too_small")
    assert detail["bound_by"] == "call"
    least = {**body, "reply_chars": detail["min_reply_chars"]}
    retried = client.post("/v1/blacklist.list", json=least, headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["rows"][0]["pattern_id"] == "pattern-0"


def test_over_mcp_the_receipts_follow_the_fit_for_the_hits_it_kept(
    monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, Any]]
) -> None:
    from server.memory.app.loom_search import handler as handler_mod

    call, _ = _make_harness(monkeypatch)
    documents = [
        {
            "source_uri": f"doc://acme/guide-{i}",
            "chunk_idx": 0,
            "revision": 1,
            "namespace": "alice",
            "content": "harbor guide text " * 40,
            "score": 0.5,
        }
        for i in range(6)
    ]

    async def sections(plan: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        payload = {
            "memory": {"results": [], "abstain": True},
            "knowledge": {"results": copy.deepcopy(documents)},
            "profile": {"results": []},
            "conversations": {"results": []},
        }
        cov = Coverage(complete=True, summary="")
        cov.legs.append(LegCoverage(leg="knowledge", state="searched", hits=len(documents)))
        return payload, cov

    monkeypatch.setattr(handler_mod, "search_sections", sections)
    try:
        result = call("s1", {"query": "q", "reply_chars": 3_000}, "full")
    finally:
        mcp_tools._INSTRUCTED.clear()
    assert result["isError"] is False
    kept = [hit["source_uri"] for hit in result["structuredContent"]["knowledge"]["results"]]
    assert 0 < len(kept) < len(documents)
    assert events == [("fit", True), ("commit", kept)]
