"""The erasure of the decision lineage shape on the real schema: an edge holding a speaker
and person keys and no quote is lineage text, counted by the census until a user erasure or
a namespace erasure of its document stamps it; a decision proposal goes with the user whose
document it quotes, with the namespace of its document, and with its key's decision purge.

Handlers and the erasure saga run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import get_client
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey
from server.memory.store import decision_sources
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "design/rollout.md"
SECTION = "Rollout"
OUTCOME = "Releases go out blue-green."


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("derase")


async def _decision(org: str, namespace: str, doc_namespace: str) -> MemoryKey:
    """A decision of `namespace` mined from `URI` of `doc_namespace`; its key."""
    citation = f"knowledge:{doc_namespace}/{URI}#{SECTION}"
    key = await lineage.record_as_extractor(
        org, namespace, citation, f"How releases go out {uuid.uuid4().hex[:6]}", OUTCOME
    )
    return (namespace, EXTRACTOR_AGENT, "-", "-", key)


async def _speaker_edge(org: str, key: MemoryKey, doc_namespace: str, doc_user_id: str) -> None:
    """The key's edge citing `URI` of `doc_namespace`, written by `doc_user_id`, holding the
    outcome's speaker and person keys and no quote."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, *key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=doc_namespace,
        source_uri=URI,
        section="",
        doc_revision=1,
        doc_metadata={},
        quotes=(),
        check_flags=(),
    )
    await decision_sources.write_edges(
        [replace(fresh, speaker="Ben", speaker_keys=("k-ben",), doc_user_id=doc_user_id)]
    )


async def _propose(org: str, key: MemoryKey, doc_namespace: str, doc_user_id: str = "") -> None:
    """A pending proposal of the key quoting `URI` of `doc_namespace`."""
    namespace, agent, user_id, session_id, memory_key = key
    await get_client().insert(
        "loom.decision_proposals",
        [
            {
                "org": org,
                "namespace": namespace,
                "agent": agent,
                "user_id": user_id,
                "session_id": session_id,
                "memory_key": memory_key,
                "proposal_id": uuid.uuid4().hex,
                "record_json": json.dumps({"outcome": "Releases go out as canaries."}),
                "said_at": datetime.now(UTC),
                "doc_namespace": doc_namespace,
                "source_uri": URI,
                "doc_user_id": doc_user_id,
                "quotes": json.dumps([{"text": "We switch to canaries."}]),
                "state": "pending",
            }
        ],
    )


async def _proposals(org: str) -> int:
    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.decision_proposals WHERE org = {org:String}", {"org": org}
    )
    return int((row or {}).get("n") or 0)


async def _edge(org: str, key: MemoryKey) -> Any:
    (edge,) = (await decision_sources.edges_of_decisions(org, [key]))[key]
    return edge


async def _census(org: str, scope_type: str, scope: str | list[str]) -> dict[str, int]:
    from server.erasure.app.saga_steps import census_spellings
    from server.erasure.store import census

    spellings = await census_spellings(org, scope_type, scope)
    counted = await census.residue_census(org, scope_type, scope, spellings=spellings)
    return {t: counted[t] for t in ("loom.decision_sources", "loom.decision_proposals")}


async def _erase(org: str, scope_type: str, scope_value: str, **kw: Any) -> Any:
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers

    out = await handlers.handle_erasure_request(
        ErasureRequestInput(
            org=org,
            scope_type=scope_type,
            scope_value=scope_value,
            requester="residue-test",
            **kw,
        )
    )
    assert out.status == "completed", out
    return out


async def test_a_user_erasure_stamps_a_speaker_only_edge_and_deletes_the_users_proposals(
    org: str,
) -> None:
    """Fails when the census misses an edge that holds only a speaker of the user's
    document, the user erasure leaves its speaker or person keys, or a proposal quoting
    the user's document survives it."""
    user = "u-residue"
    key = await _decision(org, "decisions", "docs")
    await _speaker_edge(org, key, "docs", user)
    await _propose(org, key, "docs", doc_user_id=user)
    assert await _census(org, "user_id", user) == {
        "loom.decision_sources": 1,
        "loom.decision_proposals": 1,
    }

    out = await _erase(org, "user_id", user)
    assert out.residue.get("loom.decision_sources", 0) == 0, out.residue
    assert out.residue.get("loom.decision_proposals", 0) == 0, out.residue
    edge = await _edge(org, key)
    assert (edge.speaker, edge.speaker_keys, edge.cause) == ("", (), "erasure")
    assert await _proposals(org) == 0


async def test_a_namespace_erasure_stamps_another_namespaces_edge_and_its_proposals(
    org: str,
) -> None:
    """Fails when the erasure of a document's namespace leaves another namespace's edge
    holding a speaker of that document, or a proposal quoting it."""
    docs, decisions = "residue-docs", "residue-decisions"
    key = await _decision(org, decisions, docs)
    await _speaker_edge(org, key, docs, "")
    await _propose(org, key, docs)
    assert await _census(org, "namespace", [docs]) == {
        "loom.decision_sources": 1,
        "loom.decision_proposals": 1,
    }

    out = await _erase(
        org,
        "namespace_list",
        json.dumps({"namespaces": [docs], "purge": True, "external": False}),
        purge=True,
        external=False,
    )
    assert out.residue.get("loom.decision_sources", 0) == 0, out.residue
    assert out.residue.get("loom.decision_proposals", 0) == 0, out.residue
    edge = await _edge(org, key)
    assert (edge.speaker, edge.speaker_keys, edge.state) == ("", (), "live")
    assert await _census(org, "namespace", [docs]) == {
        "loom.decision_sources": 0,
        "loom.decision_proposals": 0,
    }
    assert await _proposals(org) == 0


async def test_the_decision_purge_deletes_the_keys_proposals(org: str) -> None:
    """Fails when a purged decision key keeps a proposal, or the purge reaches another
    key's."""
    from server.memory.app import decision_purge

    ns = "decisions"
    gone, kept = [await _decision(org, ns, ns) for _ in range(2)]
    await _propose(org, gone, ns)
    await _propose(org, kept, ns)
    for _ in range(60):
        if await decision_purge.purge_decisions(
            org, [gone], cause="retention", pass_id="p_dp", vectors="now"
        ):
            break
        await asyncio.sleep(0.5)
    else:
        raise AssertionError("the key never read clean")
    rows = await get_client().query_all(
        "SELECT memory_key FROM loom.decision_proposals WHERE org = {org:String}", {"org": org}
    )
    assert [str(r["memory_key"]) for r in rows] == [kept[4]]
