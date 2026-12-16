"""code.diagram over HTTP on an ingested repository: every kind parses, a second
identical call is served from the per-commit cache, a compiler tier landing at the same
commit draws the diagram again, and a change drawn from a caller's diff stays out of the
shared cache, kept for that caller alone in the web process that drew it. A repository
group's service diagram draws the contract between its members, is served again from the
process cache until a member ingests, and is refused to a caller who cannot read every
member."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.code.app.index import repo_registry as reg
from server.code.app.index.ingest import ingest_file
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.mermaid import check_flowchart
from server.code.domain.repo_groups import GroupRecord
from server.code.store import repo_groups as group_store
from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row
from server.core.ch import get_client, query_tag
from server.core.datetimes import naive_utc_now
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

SHA = "c" * 40
_FILES = {
    "pkg/store/db.py": "def query(sql):\n    return sql\n",
    "pkg/api/handlers.py": (
        "from pkg.store.db import query\n\n\n"
        "def run(x):\n    return query(x) + query(x)\n\n\n"
        "def main():\n    return run(1)\n"
    ),
}


async def test_both_kinds_parse_and_a_repeat_is_served_from_the_commit_cache(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, namespace = unique_org("diagram"), "code-diagram"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    with query_tag("integration.code_diagram"):
        await get_client().connect()
        repo = CodeRepo()
        for path, source in _FILES.items():
            await ingest_file(
                repo,
                org,
                namespace,
                path=path,
                source=source.encode(),
                commit_sha=SHA,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )
        await repo.set_state(org, namespace, "git_head", SHA)
        async with httpx.AsyncClient(
            base_url=control_plane_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        ) as http:
            module_body = {"org": org, "namespace": namespace, "kind": "module"}
            module = await _diagram(http, module_body)
            assert check_flowchart(module["mermaid"]) == []
            assert module["as_of"] == SHA and not module["cached"]
            ids = {n["label"]: n["id"] for n in module["node_index"]}
            api, store = ids["pkg/api/ (1 file)"], ids["pkg/store/ (1 file)"]
            assert module["summary"].startswith("Module diagram of (root) to depth 2")
            # the two query(x) calls share a line: one call site
            assert module["edges"] == 1
            edge = rf'^{api} -\.?->\|"1 call"\| {store}$'
            assert re.search(edge, module["mermaid"], re.MULTILINE), module["mermaid"]

            repeat = await _diagram(http, module_body)
            assert repeat["cached"] and repeat["mermaid"] == module["mermaid"]

            calls = await _diagram(
                http, {"org": org, "namespace": namespace, "kind": "calls", "name": "run"}
            )
            assert check_flowchart(calls["mermaid"]) == []
            assert calls["edges"] >= 1 and not calls["cached"]
            subject = [n for n in calls["node_index"] if n["touched"]]
            assert [n["path"] for n in subject] == ["pkg/api/handlers.py"]

            # a compiler tier landing at the same commit is a new graph stamp
            await repo.set_state(org, namespace, WATERMARK_KEYS[0], SHA)
            moved = await _diagram(http, module_body)
            assert not moved["cached"] and moved["mermaid"] == module["mermaid"]
            assert (await _diagram(http, module_body))["cached"]


_DIFF = (
    "diff --git a/pkg/api/handlers.py b/pkg/api/handlers.py\n"
    "--- a/pkg/api/handlers.py\n+++ b/pkg/api/handlers.py\n"
    "@@ -5,1 +5,1 @@\n-    return query(x) + query(x)\n+    return query(x)\n"
)


async def test_a_diffs_change_diagram_is_kept_for_its_caller_alone(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, namespace = unique_org("diagram-change"), "code-diagram"
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    with query_tag("integration.code_diagram"):
        await get_client().connect()
        repo = CodeRepo()
        for path, source in _FILES.items():
            await ingest_file(
                repo,
                org,
                namespace,
                path=path,
                source=source.encode(),
                commit_sha=SHA,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )
        await repo.set_state(org, namespace, "git_head", SHA)
        body = {"org": org, "namespace": namespace, "kind": "change", "diff": _DIFF}
        tokens = {
            subject: mint_test_token(
                org=org, namespaces=[namespace], roles=["viewer"], subject=subject
            )
            for subject in ("alice", "bob")
        }
        # one keep-alive connection: the private cache is per web process, and a server
        # with several would serve a new connection's call from any of them
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as http:
            first, again, other = [
                await _diagram(http, body, tokens[subject]) for subject in ("alice", "alice", "bob")
            ]
        assert check_flowchart(first["mermaid"]) == []
        touched = [n for n in first["node_index"] if n["touched"]]
        assert [(n["path"], n["line"]) for n in touched] == [("pkg/api/handlers.py", 4)]
        assert first["summary"].startswith("Change diagram of the diff: 1 touched symbol, ")
        assert "==>" in first["mermaid"], "the rewritten call to query is drawn thick"
        assert first["unplaced"] == [], "the line the diff adds is in `run`, drawn touched"
        assert not first["cached"] and again["cached"] and not other["cached"]
        assert again["mermaid"] == first["mermaid"] == other["mermaid"]
        rows = ch_client.query(
            "SELECT count() FROM loom.code_commit_cache "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": namespace},
        )
        assert rows.result_rows[0][0] == 0, "no caller's diff in the shared cache"


async def _diagram(
    http: httpx.AsyncClient, body: dict[str, Any], token: str | None = None
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else None
    response = await http.post("/v1/code.diagram", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


API_SHA, WEB_SHA, WEB_NEXT = "a" * 40, "b" * 40, "d" * 40


async def test_a_service_diagram_draws_the_groups_contracts_and_refuses_a_partial_reader(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, group = unique_org("diagram-svc"), "checkout"
    api, web = "code-api", "code-web"
    with query_tag("integration.code_diagram"):
        client = get_client()
        await client.connect()
        try:
            await _seed_group(org, group, api, web)
            both = mint_test_token(org=org, namespaces=[api, web], roles=["viewer"])
            body = {"org": org, "namespace": api, "kind": "service", "repo_group": group}
            async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as http:
                headers = {"Authorization": f"Bearer {both}"}
                # The server reads new registry rows within code_repos_refresh_seconds
                # (30 s); until then the group has no indexed member and answers 404.
                deadline = time.monotonic() + 45
                while (
                    r := await http.post("/v1/code.diagram", json=body, headers=headers)
                ).status_code == 404:
                    assert time.monotonic() < deadline, r.text[:300]
                    await asyncio.sleep(1)
                assert r.status_code == 200, r.text[:300]
                drawn = r.json()
                assert check_flowchart(drawn["mermaid"]) == []
                assert drawn["summary"] == (
                    f"Service diagram of {group}: 2 repositories, 1 contract edge (a lower bound)."
                )
                assert drawn["as_of"] == f"{api}@{API_SHA[:12]}, {web}@{WEB_SHA[:12]}"
                assert (drawn["tier"], drawn["epistemic"], drawn["causes"]) == (
                    "contract",
                    "lower_bound",
                    ["contract_match", "deployment_unknown"],
                )
                ids = {n["label"]: n["id"] for n in drawn["node_index"]}
                assert [n["label"] for n in drawn["node_index"] if n["touched"]] == [api]
                # the web client's two calls of the route, from consumer to provider
                edge = rf'^{ids[web]} -\.->\|"HTTP 2"\| {ids[api]}$'
                assert re.search(edge, drawn["mermaid"], re.MULTILINE), drawn["mermaid"]
                assert not drawn["cached"]

                again = await http.post("/v1/code.diagram", json=body, headers=headers)
                assert again.json()["cached"] and again.json()["mermaid"] == drawn["mermaid"]

                # a member that ingests is drawn again
                await CodeRepo().set_state(org, web, "git_head", WEB_NEXT)
                moved = (await http.post("/v1/code.diagram", json=body, headers=headers)).json()
                assert not moved["cached"] and moved["as_of"].endswith(f"{web}@{WEB_NEXT[:12]}")

                # A reader of one member is refused the group with its wording, before any
                # edge is drawn: the API is one it may ask for, or one it cannot see.
                one = mint_test_token(org=org, namespaces=[web], roles=["viewer"])
                refused = await http.post(
                    "/v1/code.diagram",
                    json={**body, "namespace": web},
                    headers={"Authorization": f"Bearer {one}"},
                )
                assert refused.status_code == 403, refused.text[:300]
                message = refused.json()["detail"]["message"]
                assert message in (
                    f"code.diagram: repository group {group!r} has members you cannot read: "
                    f"{api}; ask a maintainer of those repositories for access",
                    f"code.diagram: repository group {group!r} has 1 repository you cannot "
                    "see; ask a maintainer of those repositories for access",
                )
        finally:
            for table in ("code_repos", "code_repo_groups"):
                await client.execute(
                    f"DELETE FROM loom.{table} WHERE org = {{org:String}}", params={"org": org}
                )


async def _seed_group(org: str, group: str, api: str, web: str) -> None:
    """Two registered repositories, each at its own head: `api` serves a route that `web`
    calls at two sites; and the group of both."""
    repo = CodeRepo()
    for ns, sha in ((api, API_SHA), (web, WEB_SHA)):
        await reg.insert_entry(
            org=org,
            namespace=ns,
            repo=f"it/{ns}",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="member",
        )
        await repo.set_state(org, ns, "git_head", sha)
    route = {"org": org, "namespace": api, "indexed_commit": API_SHA}
    await repo.insert_rows(
        "code_test_facets",
        [
            build_row(
                "code_test_facets",
                **route,
                facet_kind="http_route",
                name="GET /v1/orders/{order_id}",
                path="app/orders.py",
                ordinal=1,
                line=7,
            )
        ],
    )
    calls = {"org": org, "namespace": web, "indexed_commit": WEB_SHA}
    await repo.insert_rows(
        "code_contract_facets",
        [
            build_row(
                "code_contract_facets",
                **calls,
                facet_kind="http_call",
                name="GET /v1/orders/{}",
                path=path,
                ordinal=1,
                line=4,
            )
            for path in ("src/orders.ts", "src/admin.ts")
        ],
    )
    now = naive_utc_now()
    record = GroupRecord(
        org=org,
        repo_group=group,
        members=(api, web),
        description="",
        created_at=now,
        updated_at=now,
        is_deleted=False,
        version=1,
    )
    await group_store.write_group(record, base_version=0)
