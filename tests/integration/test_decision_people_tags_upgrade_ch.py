"""People tags a client stored on a decision row before they were reserved: a lowercase
`decision:owner:<key>` stays on the row through `memory.update_by_id` setting other tags,
and the people read finds the decision by it; a mixed-case one is dropped at that write
(docs/architecture/rolling-upgrades.md).

Handlers run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import uuid

import pytest

from server.core.ch import get_client
from server.memory.app.decision_people_read import naming
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
AGENT = "claude-code"


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("dpeople")


async def _seeded(org: str, client_tag: str) -> str:
    """A decision whose row a client tagged `client_tag` on a build where the tag was
    plain, written as a new version of the stored row; its memory id."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record
    from server.memory.store import lifecycle

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent=AGENT,
            category="deploy",
            scenario=f"Who runs the release {uuid.uuid4().hex[:6]}",
            reasoning="One person holds the release checklist.",
            outcome="The on-call engineer",
        )
    )
    row = await get_client().query_one(
        "SELECT toString(memory_id) AS id, tags FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        {"org": org, "ns": NS, "key": out.memory_key},
    )
    assert row is not None
    tags = [*row["tags"], client_tag]
    assert await lifecycle.write_versions_by_ids(
        org, [row["id"]], lambda _row: {"tags": tags}, namespace=NS
    )
    return str(row["id"])


async def _retagged(org: str, memory_id: str) -> list[str]:
    """`memory.update_by_id` replacing the row's tags with a plain one; the tags stored."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app.update import handle_memory_update_by_id

    await handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=org, memory_id=memory_id, tags=["release"])
    )
    row = await get_client().query_one(
        "SELECT tags FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_id = {id:UUID}",
        {"org": org, "ns": NS, "id": memory_id},
    )
    assert row is not None
    return [str(t) for t in row["tags"]]


async def test_a_lowercase_people_tag_a_client_stored_stays_and_names_the_decision(
    org: str,
) -> None:
    """Fails when a write that sets other tags drops a people tag the row held in exact
    case, or the people read does not find the decision by it."""
    memory_id = await _seeded(org, "decision:owner:x")
    tags = await _retagged(org, memory_id)
    assert "release" in tags and "decision:owner:x" in tags, tags
    (found,) = await naming(org, [NS], ["x"], limit=5)
    assert found.fields == frozenset({"owner"})


async def test_a_mixed_case_people_tag_is_dropped_at_the_next_write_that_sets_tags(
    org: str,
) -> None:
    """Fails when a people tag in another case survives a write that sets the row's tags,
    or the people read finds the decision by it."""
    memory_id = await _seeded(org, "Decision:Owner:x")
    tags = await _retagged(org, memory_id)
    assert "release" in tags and not any(t.lower().startswith("decision:owner:") for t in tags)
    assert await naming(org, [NS], ["x"], limit=5) == []
