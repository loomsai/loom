"""`search.query` answers by its deadline when one section hangs: the sections that
finished are served, the hung one is reported cut off and cancelled, and the answer is
incomplete.

The memory and the document are written through the server under test; the search runs
in this process against the same ClickHouse, with the conversations section stood in
by one that never answers and a 1,500 ms budget for the op.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

BUDGET_MS = 1500
# How far past its deadline the answer may leave.
CUT_GRACE_S = 0.25
FACT = "the harbor ferry leaves pier seven at quarter past six every weekday"
QUESTION = "when does the harbor ferry leave pier seven"


async def _call(base: str, token: str, op: str, **body: Any) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=60.0) as client:

        async def send() -> httpx.Response:
            return await client.post(
                f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}
            )

        answer = await past_rate_limit(send)
    assert answer.status_code == 200, (op, answer.text[:300])
    return dict(answer.json())


async def test_a_hung_section_is_cut_off_and_the_others_are_served_by_the_deadline(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the search waits for a hung section past its deadline plus the grace,
    leaves it running, drops the sections that answered, or calls the answer complete.
    The deadline leaves out the waits on model providers, as the budget does."""
    from server.core import request_work
    from server.core.ch import get_client
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import handler, sections
    from server.observability import budgets
    from server.settings import settings

    org, namespace = unique_org("section-deadline"), f"sd-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    at = {"org": org, "namespace": namespace}
    await _call(
        control_plane_url, token, "memory.set", **at, agent="w", memory_key="ferry", value=FACT
    )
    await _call(
        control_plane_url,
        token,
        "knowledge.add",
        **at,
        content=f"Timetable. {FACT}.",
        source_uri="doc://timetable/ferry",
    )

    async def both_found() -> bool:
        out = await _call(
            control_plane_url, token, "search.query", **at, query=QUESTION, namespace_scope="this"
        )
        return bool(out["memory"]["results"] and out["knowledge"]["results"])

    await eventually(both_found, max_wait=60.0, description="the memory and the document")

    search = SearchInput(**at, agent="w", query=QUESTION, namespace_scope="this")
    client = get_client()
    await client.connect()
    overrides = budgets.get_overrides()
    try:
        # Warm this process's client, embedder and caches with no deadline, so the
        # timed call measures the sections and not the first connection.
        await handler.handle_search(search)

        cancelled = asyncio.Event()

        async def hung(self: Any, plan: Any) -> Any:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        monkeypatch.setattr(type(sections._SECTIONS["conversations"]), "run", hung)
        monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)
        overrides.set("search.query", BUDGET_MS)

        async def timed() -> tuple[Any, float]:
            with request_work.bind(request_work.begin()):
                began = time.monotonic()
                out = await handler.handle_search(search)
                took = time.monotonic() - began
                return out, took - request_work.provider_wait_ms() / 1000

        out, took = await asyncio.create_task(timed())
    finally:
        overrides.clear("search.query")
        await client.disconnect()

    assert took < BUDGET_MS / 1000 + CUT_GRACE_S, took
    assert cancelled.is_set()
    assert out.coverage is not None
    legs = {leg.leg: leg for leg in out.coverage.legs}
    assert (legs["memory"].state, legs["knowledge"].state) == ("searched", "searched")
    assert legs["memory"].hits and legs["knowledge"].hits
    assert (legs["conversations"].state, legs["conversations"].reason) == ("cut_off", "deadline")
    assert out.conversations == {"results": [], "cut_off": "deadline"}
    assert FACT in str(out.memory["results"])
    assert not out.coverage.complete
    assert "conversations" in out.coverage.summary
