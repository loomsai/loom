"""A context pack with a deadline its sections meet is the whole pack.

What a deadline cuts is a unit test's to show (`tests/unit/test_context_pack_deadline.py`
holds a section back); here the field travels the wire and the served pack says it is whole.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("pack-deadline")
FACT = "the export job retries a failed shard three times before it pages"


async def test_a_pack_that_meets_its_deadline_is_whole(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"deadline-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("export_retries", FACT, memory_type="semantic")
        request = {
            "org": ORG,
            "namespace": ns,
            "agent": "w",
            "query": "how often does the export job retry a shard",
            "only_sections": ["memories", "decisions", "procedures"],
        }

        async def packed() -> dict[str, Any]:
            pack = await a.transport.post("/v1/context.pack", {**request, "deadline_ms": 8000})
            return pack if "three times" in pack["rendered"] else {}

        pack = await eventually(packed, description="the pack serves the fact inside its deadline")
        assert (pack["partial"], pack["partial_reason"]) == (False, "")
        assert "deadline_ms" not in pack.get("ignored_args", [])
        unbounded = await a.transport.post("/v1/context.pack", request)
        assert unbounded["sections"] == pack["sections"]
        assert (unbounded["partial"], unbounded["partial_reason"]) == (False, "")
