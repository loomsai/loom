"""`memory.proposals` advises each returned proposal, over real rows: a proposal at the
pass threshold is advised `accept` until a conflict is recorded on it, `only="ready"`
keeps filtering on `ready`, and a count or a row beyond the page is not advised.

A conflict is recorded the way the conflict mark writes it: the proposal's next version,
still `proposed`, with the contradicting fact's id in `conflict_with`. The fact is live,
so an accept would flag it (`flagged_total`).

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

_TEXTS = {
    "lesson_parts": "Check patch parts before trusting the codes-first vector read",
    "lesson_merges": "Merges of wide parts are throttled by the background pool",
    "lesson_mutations": "A mutation waits for the merges of the parts it rewrites",
}


class _Trial:
    """One fresh org and namespace with an admin token, and the calls a trial is made of."""

    def __init__(self, http: httpx.AsyncClient, mint: Callable[..., str], authority: str) -> None:
        self.http = http
        # The storage authority of the server under test.
        self.postgres = authority == "postgres"
        self.org = unique_org("advice")
        self.namespace = f"advice-{uuid.uuid4().hex[:6]}"
        self.scope = {"org": self.org, "namespace": self.namespace}
        self.headers = {"Authorization": f"Bearer {mint(org=self.org, roles=['admin'])}"}

    async def call(self, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = await self.http.post(
            f"/v1/{op}", json={**self.scope, **(body or {})}, headers=self.headers
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def propose(self, key: str) -> None:
        wrote = await self.call(
            "memory.set", {"agent": "w", "memory_key": key, "value": _TEXTS[key], "proposed": True}
        )
        assert wrote["status"] == "proposed", wrote

    async def published(self, n: int) -> None:
        """The `n` proposals a case wrote are in ClickHouse, which the listing and a run's
        close read. Under the Postgres authority a write of a new key answers at its
        commit and is published afterwards, so this waits until the namespace counts
        them. Under the ClickHouse authority the write stored the row: nothing waits,
        and a row that lands late fails the case."""
        if not self.postgres:
            return

        async def counted() -> bool:
            return (await self.call("memory.proposals", {"count_only": True}))["total"] == n

        await eventually(counted, description=f"{n} pending proposals counted")

    async def pass_twice(self, key: str) -> None:
        """Two graded runs that relied on `key`: the default policy's pass threshold."""
        session = f"pr-{uuid.uuid4().hex[:6]}"
        for i in (1, 2):
            run = await self.call(
                "run.begin", {"agent": "w", "goal": f"review {i}", "session_id": session}
            )
            await self.call(
                "run.complete",
                {"run_id": run["run_id"], "status": "completed", "memories_used": [key]},
            )
        graded = await self.call(
            "run.grade", {"session_id": session, "grade": "pass", "source": "maintainer"}
        )
        assert graded["graded"] == 2, graded

    async def listed(self, **asked: Any) -> dict[str, dict[str, Any]]:
        """The listing's proposals by key."""
        answer = await self.call("memory.proposals", asked)
        return {p["memory_key"]: p for p in answer["proposals"]}

    def record_conflict(self, ch: Any, memory_id: str, with_id: str) -> None:
        ch.command(
            """
            INSERT INTO loom.memory
            SELECT * REPLACE (version + 1 AS version, [{peer:String}] AS conflict_with)
            FROM loom.memory FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {mid:UUID}
            """,
            parameters={"org": self.org, "ns": self.namespace, "mid": memory_id, "peer": with_id},
        )


@pytest.fixture
async def trial(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[_Trial]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as http:
        authority = str((await http.get("/v1/health")).json()["storage_authority"])
        yield _Trial(http, mint_test_token, authority)


def _codes(proposal: dict[str, Any]) -> list[str]:
    return [r["code"] for r in proposal["advice_reasons"]]


async def test_a_ready_proposal_is_advised_accept_until_a_conflict_is_recorded(
    trial: _Trial, ch_client: Any
) -> None:
    """Fails when the advice survives the conflict, or `ready` changes."""
    fact = await trial.call(
        "memory.set", {"agent": "w", "memory_key": "fact_parts", "value": "Patch parts are final"}
    )
    await trial.propose("lesson_parts")
    await trial.published(1)
    untested = (await trial.listed())["lesson_parts"]
    assert (untested["ready"], untested["advice"], _codes(untested)) == ("", "", ["untested"])

    await trial.pass_twice("lesson_parts")
    ready = (await trial.listed())["lesson_parts"]
    assert (ready["ready"], ready["advice"]) == ("accept", "accept")
    assert ready["advice_reasons"] == [
        {"code": "policy_ready", "title": "Meets the evidence thresholds"}
    ]

    trial.record_conflict(ch_client, ready["memory_id"], fact["memory_id"])
    blocked = (await trial.listed())["lesson_parts"]
    assert blocked["conflict_with"] == [fact["memory_id"]]
    assert (blocked["ready"], blocked["advice"]) == ("accept", "")
    assert blocked["advice_reasons"] == [
        {"code": "policy_ready", "title": "Meets the evidence thresholds"},
        {"code": "contradicts_fact", "title": "A conflict is recorded"},
    ]
    assert (blocked["graded_passes"], blocked["graded_fails"]) == (2, 0)


async def test_only_ready_filters_on_ready(trial: _Trial, ch_client: Any) -> None:
    """Fails when a blocked row leaves the `only="ready"` listing."""
    # A live fact: an accept flags it, so the conflict blocks.
    fact = await trial.call(
        "memory.set", {"agent": "w", "memory_key": "fact_parts", "value": "Patch parts are final"}
    )
    for key in ("lesson_parts", "lesson_merges", "lesson_mutations"):
        await trial.propose(key)
    await trial.published(3)
    for key in ("lesson_parts", "lesson_merges"):
        await trial.pass_twice(key)
    every = await trial.listed()
    trial.record_conflict(ch_client, every["lesson_parts"]["memory_id"], fact["memory_id"])

    ready = await trial.listed(only="ready")
    # The untested proposal is filtered out; the blocked one stays, with its blocker.
    assert {k: (p["ready"], p["advice"], _codes(p)) for k, p in ready.items()} == {
        "lesson_parts": ("accept", "", ["policy_ready", "contradicts_fact"]),
        "lesson_merges": ("accept", "accept", ["policy_ready"]),
    }


async def test_count_only_and_a_cut_page_compute_no_advice(
    trial: _Trial, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `count_only` returns rows or a row beyond `limit` is computed: the
    handler runs here, on the server's store, with the function counted."""
    from server.core.ch import get_client
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app.proposals_ops import handle_memory_proposals
    from server.memory.domain import proposal_advice

    for key in _TEXTS:
        await trial.propose(key)
    await trial.published(len(_TEXTS))
    advise = proposal_advice.advise
    advised: list[str] = []

    def _counted(**row: Any) -> Any:
        advised.append(row["ready"])
        return advise(**row)

    monkeypatch.setattr(proposal_advice, "advise", _counted)
    ch = get_client()
    await ch.connect()
    try:
        page = await handle_memory_proposals(MemoryProposalsInput(**trial.scope, limit=2))
        assert (page.total, len(page.proposals), len(advised)) == (3, 2, 2)
        assert all([r.code for r in p.advice_reasons] == ["untested"] for p in page.proposals)

        advised.clear()
        count = await handle_memory_proposals(MemoryProposalsInput(**trial.scope, count_only=True))
        assert (count.total, count.proposals, advised) == (3, [], [])
    finally:
        await ch.disconnect()
