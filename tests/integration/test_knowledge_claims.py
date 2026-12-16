"""Knowledge writes hold their source's claim and answer what they did: parallel writes
of one document number distinct revisions, and every write route answers `outcome`,
`revision`, `written` and `conflict`, read back against the stored document."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kclaim")


def _ns() -> str:
    return f"kc-{uuid.uuid4().hex[:8]}"


def _answer(out: dict[str, Any]) -> tuple[str, int, bool, bool]:
    return out["outcome"], out["revision"], out["written"], out["conflict"]


async def _get(a: Any, uri: str) -> dict[str, Any]:
    return await a.call("knowledge.get", {"source_uri": uri})


@pytest.mark.asyncio
async def test_parallel_unguarded_upserts_number_distinct_revisions(
    control_plane_url: str,
) -> None:
    """Fails when two writes of one document that raced take one revision number, or
    one lands under another: each waits for the source's claim and reads the head the
    one before it wrote."""
    from loom import Agent

    uri = f"doc://race-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=_ns(), agent="w", base_url=control_plane_url) as a:
        first = await a.call("knowledge.add", {"source_uri": uri, "content": "v1", "title": "T"})
        assert _answer(first) == ("published", 1, True, False)
        outs = await asyncio.gather(
            *(
                a.call("knowledge.upsert", {"source_uri": uri, "content": f"v{i}", "title": "T"})
                for i in range(2, 22)
            )
        )
        assert sorted(out["revision"] for out in outs) == list(range(2, 22))
        assert {out["outcome"] for out in outs} == {"published"}
        last = max(outs, key=lambda out: out["revision"])
        doc = await _get(a, uri)
        assert doc["revision"] == 21 and doc["doc_id"] == last["doc_id"]
        report = await a.call("knowledge.inspect", {"source_uri": uri})
    [listed] = report["listed"]
    assert sorted(r["revision"] for r in listed["revisions"]) == list(range(1, 22))


@pytest.mark.asyncio
async def test_unguarded_writes_answer_outcome(control_plane_url: str) -> None:
    from loom import Agent

    uri = f"doc://outcome-{uuid.uuid4().hex[:6]}"
    other = f"doc://other-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=_ns(), agent="w", base_url=control_plane_url) as a:
        added = await a.call("knowledge.add", {"source_uri": uri, "content": "one", "title": "T"})
        assert _answer(added) == ("published", 1, True, False)
        upserted = await a.call(
            "knowledge.upsert", {"source_uri": uri, "content": "two", "title": "T"}
        )
        assert _answer(upserted) == ("published", 2, True, False)
        doc = await _get(a, uri)
        assert (doc["revision"], doc["content"], doc["title"]) == (2, "two", "T")
        assert doc["doc_id"] == upserted["doc_id"]

        same = await a.call("knowledge.update_metadata", {"source_uri": uri, "title": "T"})
        assert _answer(same) == ("unchanged", 2, False, False) and same["updated"] is False
        edited = await a.call("knowledge.update_metadata", {"source_uri": uri, "title": "New"})
        assert _answer(edited) == ("updated", 2, True, False) and edited["updated"] is True
        doc = await _get(a, uri)
        assert (doc["revision"], doc["title"], doc["content"]) == (2, "New", "two")
        reindexed = await a.call("knowledge.update_metadata", {"source_uri": uri, "reindex": True})
        assert _answer(reindexed) == ("updated", 3, True, False)
        assert (await _get(a, uri))["revision"] == 3

        entries = [
            {"source_uri": uri, "content": "two", "title": "New"},
            {"source_uri": other, "content": "fresh", "title": "O"},
        ]
        bulk = await a.call("knowledge.bulk_add", {"entries": entries, "replace": True})
        assert [
            (o["source_uri"], o["outcome"], o["revision"], o["written"]) for o in bulk["outcomes"]
        ] == [(uri, "unchanged", 3, False), (other, "published", 1, True)]
        assert bulk["unchanged"] == [uri] and [w["source_uri"] for w in bulk["written"]] == [other]
        assert (await _get(a, other))["revision"] == 1

        deleted = await a.call("knowledge.delete", {"source_uri": uri})
        assert _answer(deleted) == ("deleted", 0, True, False) and deleted["deleted"] is True
        again = await a.call("knowledge.delete", {"source_uri": uri})
        assert _answer(again) == ("unchanged", 0, False, False) and again["deleted"] is False
        assert (await _get(a, uri)).get("found") is False
