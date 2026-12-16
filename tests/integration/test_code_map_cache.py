"""A completed index advance replaces a cached map through the HTTP operation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row
from server.core.ch import CHClient, query_tag
from server.embedding.embedder import get_embedder
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]


async def test_a_warm_map_tracks_the_completed_index_commit(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, namespace = unique_org("map-cache"), "code-map"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    body = {"org": org, "namespace": namespace, "token_budget": 2000}
    client = CHClient()
    with query_tag("integration.code_map_cache"):
        try:
            await client.connect()
            repo = CodeRepo(client)
            row = build_row(
                "code_summaries",
                org=org,
                namespace=namespace,
                embedding_model=get_embedder().model_name,
                scope_path="src/module.py",
                summary="revision-a-card",
                pagerank=0.5,
                in_degree=3,
            )
            await repo.insert_rows("code_summaries", [row])
            await repo.set_state(org, namespace, "git_head", "a" * 40)
            async with httpx.AsyncClient(
                base_url=control_plane_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            ) as http:
                first = await _map(http, body)
                assert first["commit_sha"] == "a" * 40
                assert "revision-a-card" in first["map"]

                updated = CodeRepo.moved_of("code_summaries", row, summary="revision-b-card")
                await repo.insert_rows("code_summaries", [updated])
                await repo.set_state(org, namespace, "git_head", "b" * 40)
                second = await _map(http, body)
                assert second["commit_sha"] == "b" * 40
                assert "revision-b-card" in second["map"]
                assert "revision-a-card" not in second["map"]
                repeated = await _map(http, body)
                assert repeated["map"] == second["map"]
                assert repeated["commit_sha"] == second["commit_sha"]
        finally:
            await client.disconnect()


async def _map(http: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    response = await http.post("/v1/code.map", json=body)
    assert response.status_code == 200, response.text
    return response.json()
