"""A context pack leaves out the keys its caller holds, and the next hits take their places.

The search drops `exclude_keys` from its pool before it cuts `top_k` hits
(`tests/unit/test_context_pack_session_reads.py` shows the field reach it); here the field
travels the wire and the served pack cites the row that the two excluded ones outranked.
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

ORG = unique_org("pack-exclude")
ROWS = {
    "export/test-cost": "a whole run of the export job test file takes 140 seconds",
    "export/command-flags": "sessions run the export job linter with the strict flag",
    "export/retries": "the export job retries a failed shard three times before it pages",
}


async def test_a_pack_serves_the_next_hit_in_the_place_of_an_excluded_key(
    control_plane_url: str,
) -> None:
    from loom import Agent

    ns = f"exclude-{uuid.uuid4().hex[:6]}"
    held = ["export/test-cost", "export/command-flags"]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        for key, value in ROWS.items():
            await a.memory.set(key, value, memory_type="semantic")
        request = {
            "org": ORG,
            "namespace": ns,
            "agent": "w",
            "query": "a whole run of the export job test file with the linter's strict flag",
            "only_sections": ["memories", "decisions", "procedures"],
        }

        def cited(pack: dict[str, Any]) -> set[str]:
            return set(pack["section_meta"].get("memories", {}).get("citations", []))

        async def all_three() -> dict[str, Any]:
            pack = await a.transport.post("/v1/context.pack", {**request, "top_k": 3})
            return pack if cited(pack) == {f"memory:{ns}/{key}" for key in ROWS} else {}

        await eventually(all_three, description="the pack serves the three rows")
        # The two held rows are the first two hits, so the third is served only in their place.
        two = await a.transport.post("/v1/context.pack", {**request, "top_k": 2})
        assert cited(two) == {f"memory:{ns}/{key}" for key in held}
        pack = await a.transport.post(
            "/v1/context.pack", {**request, "top_k": 2, "exclude_keys": held}
        )
        assert cited(pack) == {f"memory:{ns}/export/retries"}
        assert "three times" in pack["rendered"] and "140 seconds" not in pack["rendered"]
        assert "exclude_keys" not in pack.get("ignored_args", [])
