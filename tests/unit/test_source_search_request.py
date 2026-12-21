"""Search recipes snapshot authorized scopes before shared-plan provider work."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.core.diagnostics import codes_only
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search as app
from server.knowledge.app import source_access
from server.knowledge.app.search import ChunkHit


@pytest.fixture
def world(monkeypatch):
    import server.auth.gateway as gateway

    monkeypatch.setattr(gateway, "is_end_user", lambda _: False)
    readable = AsyncMock(return_value=["team"])
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    ordinary = [("team", [ChunkHit("team", "ordinary:one", 0, "Ordinary", [], 0.1, score=0.9)])]
    monkeypatch.setattr(app, "readable_namespaces", readable)
    monkeypatch.setattr(app, "get_embedder", Mock(return_value=embedder))
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=ordinary))
    monkeypatch.setattr(app, "_namespaces_search", Mock())
    monkeypatch.setattr(source_access, "prepare", AsyncMock())
    return readable, embedder


async def test_resolved_recipe_is_snapshotted_and_execution_never_resolves_scope_again(world):
    readable, embedder = world
    original = KnowledgeSearchInput(
        org="acme", namespace="@me", namespaces=["team"], query="Question", rerank="none"
    )
    recipe = await app.resolve_search(original)
    original.namespaces.append("another-team")
    original.query = "Changed"
    readable.side_effect = AssertionError("authorized scope already resolved")
    result = await app.run_checked_search(recipe, source_access.ReadPlan("acme"))
    assert recipe.namespaces == ("team",) and recipe.input.namespaces == ["team"]
    assert recipe.input.query == "Question" and not result.lost
    assert result.output.results[0].source_uri == "ordinary:one"
    embedder.embed.assert_awaited_once_with("Question")
    source_access.prepare.assert_not_awaited()
    assert await result.current() is await result.ordinary() is result.output


async def test_recipe_execution_refuses_another_org_before_providers_or_document_reads(world):
    _readable, embedder = world
    recipe = await app.resolve_search(
        KnowledgeSearchInput(org="acme", namespace="team", namespaces=["team"], query="Question")
    )
    with pytest.raises(ValueError, match="document read scope changed"):
        await app.run_checked_search(recipe, source_access.ReadPlan("another-org"))
    embedder.embed.assert_not_awaited()
    app._search_private_first.assert_not_awaited()


@pytest.mark.parametrize("marked", [False, True])
async def test_entire_recipe_execution_is_private_when_the_shared_plan_is_marked(
    world, monkeypatch, marked
):
    recipe = await app.resolve_search(
        KnowledgeSearchInput(org="acme", namespace="team", namespaces=["team"], query="Question")
    )
    expected = object()

    async def execute(actual, plan):
        assert actual is recipe and plan.org == "acme"
        assert codes_only() is marked
        return expected

    monkeypatch.setattr(app, "_run_search", execute)
    assert not codes_only()
    assert (
        await app.run_checked_search(recipe, source_access.ReadPlan("acme", marked=marked))
        is expected
    )
    assert not codes_only()


@pytest.fixture
def collection_tree(monkeypatch):
    """A tree under `col-eng`, a gate that refuses `col-eng-secret`, and the names each
    search asked the gate about."""
    import server.auth.gateway as gateway
    from server.auth import authz, sharing

    monkeypatch.setattr(gateway, "is_end_user", lambda _: False)
    tree = sharing.Tree(
        parent={
            "col-eng": "",
            "col-eng-db": "col-eng",
            "col-eng-api": "col-eng",
            "col-eng-secret": "col-eng",
            "col-eng-db-pg": "col-eng-db",
            "col-other": "",
        }
    )
    monkeypatch.setattr(app.sharing, "tree", AsyncMock(return_value=tree))
    asked: list[str] = []

    async def check(_auth, _role, *, org, namespace):
        assert org == "acme"
        asked.append(namespace)
        if namespace == "col-eng-secret":
            raise PermissionError("no grant")

    monkeypatch.setattr(authz, "check_authorized", check)
    return asked


async def test_a_collection_search_reads_the_collections_inside_it_the_caller_reads(
    collection_tree, settings_override
):
    """Fails when a search of a collection under `this` reads the collection alone, reads
    one inside it the caller may not read, refuses the search for it, or cuts past the cap
    without naming the collections it left out."""
    settings_override(knowledge_search_max_namespaces=8)
    this = KnowledgeSearchInput(org="acme", namespace="col-eng", query="q", namespace_scope="this")
    recipe = await app.resolve_search(this)
    assert recipe.namespaces == ("col-eng", "col-eng-api", "col-eng-db", "col-eng-db-pg")
    assert recipe.skipped == ()
    assert collection_tree == ["col-eng-api", "col-eng-db", "col-eng-secret", "col-eng-db-pg"]

    settings_override(knowledge_search_max_namespaces=1)
    recipe = await app.resolve_search(this)
    assert recipe.namespaces == ("col-eng", "col-eng-api")
    assert recipe.skipped == ("col-eng-db", "col-eng-db-pg")


@pytest.mark.parametrize(
    "fields",
    [
        {"namespace": "col-eng", "namespaces": ["col-other"]},
        {"namespace": "col-eng", "known_as_of": "2026-01-01T00:00:00Z"},
        {"namespace": "team"},
    ],
)
async def test_a_search_that_names_its_places_reads_no_collection_inside(
    collection_tree, monkeypatch, fields
):
    """Fails when a search that names its namespaces, one at a record time (which reads one
    namespace) or one of a namespace that is no collection reads the tree."""
    monkeypatch.setattr(app, "readable_namespaces", AsyncMock(return_value=["col-eng"]))
    tree = app.sharing.tree
    await app.resolve_search(
        KnowledgeSearchInput(org="acme", query="q", namespace_scope="this", **fields)
    )
    tree.assert_not_awaited()
