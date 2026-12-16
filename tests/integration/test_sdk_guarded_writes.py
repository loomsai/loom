"""The SDK's check of each answer against `APPLIED_FIELDS` passes every answer this server
gives a guarded write: `published`, `unchanged`, `conflict`, `updated` and `deleted` from
the single-document writes, and the `outcomes` of a `knowledge.bulk_add` whose entry is
guarded. An answer without its proof field would make the SDK raise `OlderReplicaError`
on a write this server did check. A guarded edit that sends back what `knowledge.get`
answered keeps the description, which an upsert replaces whole."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_guarded_document_writes_pass_the_sdk_check(agent) -> None:
    uri = "docs/guarded.md"
    created = await agent.knowledge.add("First text.", source_uri=uri, expected_revision=0)
    assert (created["outcome"], created["revision"], created["written"]) == ("published", 1, True)
    again = await agent.knowledge.upsert("First text.", source_uri=uri, expected_revision=1)
    assert (again["outcome"], again["revision"], again["written"]) == ("unchanged", 1, False)
    edited = await agent.knowledge.upsert("Second text.", source_uri=uri, expected_revision=1)
    assert (edited["outcome"], edited["revision"]) == ("published", 2)
    stale = await agent.knowledge.upsert("Third text.", source_uri=uri, expected_revision=1)
    assert (stale["outcome"], stale["written"], stale["current"]["revision"]) == (
        "conflict",
        False,
        2,
    )
    retitled = await agent.call(
        "knowledge.update_metadata", {"source_uri": uri, "title": "Guarded", "expected_revision": 2}
    )
    assert (retitled["outcome"], retitled["revision"]) == ("updated", 2)
    doc = await agent.knowledge.get(uri)
    assert (doc["revision"], doc["content"], doc["title"]) == (2, "Second text.", "Guarded")
    kept = await agent.knowledge.delete(uri, expected_revision=1)
    assert (kept["outcome"], kept["deleted"], kept["revision"]) == ("conflict", False, 2)
    gone = await agent.knowledge.delete(uri, expected_revision=2)
    assert (gone["outcome"], gone["deleted"], gone["revision"]) == ("deleted", True, 0)
    assert await agent.knowledge.get(uri) is None


@pytest.mark.asyncio
async def test_a_guarded_bulk_entry_passes_the_sdk_check(agent) -> None:
    guarded = {"content": "Alpha.", "source_uri": "docs/a.md", "expected_revision": 0}
    first = await agent.knowledge.bulk_add(
        [guarded, {"content": "Beta.", "source_uri": "docs/b.md"}]
    )
    assert [(o["source_uri"], o["outcome"]) for o in first["outcomes"]] == [
        ("docs/a.md", "published"),
        ("docs/b.md", "published"),
    ]
    second = await agent.knowledge.bulk_add([{**guarded, "content": "Alpha again."}])
    [outcome] = second["outcomes"]
    assert (outcome["outcome"], outcome["written"], outcome["current"]["revision"]) == (
        "conflict",
        False,
        1,
    )
    doc = await agent.knowledge.get("docs/a.md")
    assert (doc["revision"], doc["content"]) == (1, "Alpha.")


@pytest.mark.asyncio
async def test_a_guarded_edit_that_sends_back_what_it_read_keeps_the_description(agent) -> None:
    uri = "docs/described.md"
    kept = {
        "title": "Rollback",
        "description": "How the team rolls back a release.",
        "tags": ["ops"],
        "metadata": {"owner": "ops"},
    }
    await agent.knowledge.add("First text.", source_uri=uri, **kept)
    doc = await agent.knowledge.get(uri)
    assert {f: doc[f] for f in kept} == kept
    edited = await agent.knowledge.upsert(
        "Second text.",
        source_uri=uri,
        title=doc["title"],
        description=doc["description"],
        tags=doc["tags"],
        metadata=doc["metadata"],
        expected_revision=doc["revision"],
    )
    assert (edited["outcome"], edited["revision"]) == ("published", 2)
    after = await agent.knowledge.get(uri)
    assert {f: after[f] for f in ("content", *kept)} == {"content": "Second text.", **kept}
