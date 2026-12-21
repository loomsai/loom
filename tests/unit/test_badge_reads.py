"""The two sidebar badge reads do not scan.

A badge needs numbers, not rows: `conflicts.list(count_only)` answers the
conflicted and pending proposal counts from one FINAL read with no value
column, cached 60 s per namespace and dropped by a resolve or a proposal
decision. `agents.connected` looks back 30 days for
`first_seen` instead of scanning the org's whole event history."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import server.insights.app.agents as agents_mod
import server.memory.app.conflicts_ops as conflicts_mod


class _FakeConflictsRepo:
    def __init__(self) -> None:
        self.counts = 0
        self.backlog_reads = 0
        self.lists = 0

    async def count_review(self, org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        self.counts += 1
        return 4, 2, 3

    async def count_conflict_backlog(
        self, org: str, namespace: str, scope: Any = None
    ) -> dict[str, dict[str, int]]:
        self.backlog_reads += 1
        return {
            "pending_judgement": {"plugin_captured": 1, "caller_written": 0, "unknown": 0},
            "resolver_judged": {"plugin_captured": 0, "caller_written": 1, "unknown": 0},
            "cosine_only": {"plugin_captured": 0, "caller_written": 0, "unknown": 1},
        }

    async def list_conflicted(self, org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        self.lists += 1
        return []


@pytest.fixture(autouse=True)
def _reset():
    conflicts_mod.reset_conflicts_count_cache()
    agents_mod.reset_connected_cache()
    yield
    conflicts_mod.reset_conflicts_count_cache()
    agents_mod.reset_connected_cache()


@pytest.mark.asyncio
async def test_count_only_answers_the_number_from_one_cached_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    fake = _FakeConflictsRepo()
    monkeypatch.setattr(conflicts_repo, "count_review", fake.count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", fake.count_conflict_backlog)
    monkeypatch.setattr(conflicts_repo, "list_conflicted", fake.list_conflicted)

    out1 = await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="team", count_only=True)
    )
    out2 = await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="team", count_only=True)
    )
    assert (out1.total, out1.proposals) == (out2.total, out2.proposals) == (4, 2)
    # Four conflicted rows, two of them a pair that names each other: three conflicts.
    assert out1.open_conflicts == out2.open_conflicts == 3
    assert out1.backlog.pending_judgement.plugin_captured == 1
    assert out1.backlog.resolver_judged.caller_written == 1
    assert out1.backlog.cosine_only.unknown == 1
    assert out1.rows == [] and out1.next_before_version is None
    assert fake.counts == 1, "one count per namespace per minute serves every badge tick"
    assert fake.backlog_reads == 1
    assert fake.lists == 0, "no row (and no value column) is read for a number"

    # another namespace is its own count; a decision drops the cached one
    await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="other", count_only=True)
    )
    assert fake.counts == 2
    conflicts_mod.forget_review_counts("acme", "team")
    await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="team", count_only=True)
    )
    assert fake.counts == 3


@pytest.mark.asyncio
async def test_a_fresh_count_skips_the_cache_and_refills_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    fake = _FakeConflictsRepo()
    monkeypatch.setattr(conflicts_repo, "count_review", fake.count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", fake.count_conflict_backlog)
    cached = ConflictsListInput(org="acme", namespace="team", count_only=True)
    fresh = ConflictsListInput(org="acme", namespace="team", count_only=True, fresh=True)
    await conflicts_mod.handle_conflicts_list(cached)
    # The review queue asks fresh: another replica's resolve may have made the cache stale.
    await conflicts_mod.handle_conflicts_list(fresh)
    assert fake.counts == 2
    assert fake.backlog_reads == 2
    # The badge's next tick takes the count the fresh read stored.
    await conflicts_mod.handle_conflicts_list(cached)
    assert fake.counts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("decided", [True, False], ids=["after-a-decision", "after-a-refresh"])
async def test_an_overtaken_count_does_not_put_its_old_number_back(
    monkeypatch: pytest.MonkeyPatch, decided: bool
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    pending = 1
    reads = 0
    held_read, release = asyncio.Event(), asyncio.Event()

    async def count_review(org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        nonlocal reads
        reads += 1
        seen = pending
        if reads == 1:  # the badge's tick reads one pending proposal, then stalls
            held_read.set()
            await release.wait()
        return 0, seen, 0

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)

    async def count_conflict_backlog(
        org: str, namespace: str, scope: Any = None
    ) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", count_conflict_backlog)
    badge = ConflictsListInput(org="acme", namespace="team", count_only=True)
    held = asyncio.create_task(conflicts_mod.handle_conflicts_list(badge))
    await held_read.wait()
    pending = 0  # the proposal is rejected
    if decided:
        conflicts_mod.forget_review_counts("acme", "team")
    fresh = await conflicts_mod.handle_conflicts_list(badge.model_copy(update={"fresh": True}))
    assert fresh.proposals == 0
    release.set()
    assert (await held).proposals == 1, "the stalled read still answers its own caller"
    assert (await conflicts_mod.handle_conflicts_list(badge)).proposals == 0
    assert reads == 2, "the next tick takes the fresh zero from the cache"


@pytest.mark.asyncio
async def test_a_decision_elsewhere_lets_a_fresh_count_replace_the_cached_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    pending = 1
    reads = 0
    held_read, release = asyncio.Event(), asyncio.Event()

    async def count_review(org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        nonlocal reads
        reads += 1
        seen = pending
        if reads == 2:  # the queue's fresh count reads zero, then stalls
            held_read.set()
            await release.wait()
        return 0, seen, 0

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)

    async def count_conflict_backlog(
        org: str, namespace: str, scope: Any = None
    ) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", count_conflict_backlog)
    badge = ConflictsListInput(org="acme", namespace="b", count_only=True)
    assert (await conflicts_mod.handle_conflicts_list(badge)).proposals == 1
    pending = 0  # another replica rejects the proposal
    fresh = asyncio.create_task(
        conflicts_mod.handle_conflicts_list(badge.model_copy(update={"fresh": True}))
    )
    await held_read.wait()
    conflicts_mod.forget_review_counts("acme", "a")
    release.set()
    assert (await fresh).proposals == 0
    assert (await conflicts_mod.handle_conflicts_list(badge)).proposals == 0
    assert reads == 2, "a decision in another namespace leaves the fresh zero to be cached"


def test_the_drop_marks_stay_bounded() -> None:
    for n in range(1100):
        conflicts_mod.forget_review_counts("acme", f"ns-{n}")
    assert len(conflicts_mod._counts_dropped_at) <= 1024


@pytest.mark.asyncio
async def test_decisions_in_many_namespaces_keep_every_other_cached_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    fake = _FakeConflictsRepo()
    monkeypatch.setattr(conflicts_repo, "count_review", fake.count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", fake.count_conflict_backlog)
    badge = ConflictsListInput(org="acme", namespace="team", count_only=True)
    await conflicts_mod.handle_conflicts_list(badge)
    for n in range(1100):
        conflicts_mod.forget_review_counts("acme", f"ns-{n}")
    await conflicts_mod.handle_conflicts_list(badge)
    assert fake.counts == 1, "the team's count is still served from the cache"


@pytest.mark.asyncio
async def test_a_read_before_a_decision_caches_nothing_after_the_cap_drops_its_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    pending = 5
    reads = 0
    held_read, release = asyncio.Event(), asyncio.Event()

    async def count_review(org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        nonlocal reads
        reads += 1
        seen = pending
        if reads == 1:  # the badge's tick reads five pending proposals, then stalls
            held_read.set()
            await release.wait()
        return 0, seen, 0

    async def count_conflict_backlog(
        org: str, namespace: str, scope: Any = None
    ) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", count_conflict_backlog)
    badge = ConflictsListInput(org="acme", namespace="team", count_only=True)
    held = asyncio.create_task(conflicts_mod.handle_conflicts_list(badge))
    await held_read.wait()
    pending = 0  # every proposal is rejected
    conflicts_mod.forget_review_counts("acme", "team")
    for n in range(1100):  # decisions elsewhere push the team's ticket past the cap
        conflicts_mod.forget_review_counts("acme", f"ns-{n}")
    assert ("acme", "team") not in conflicts_mod._counts_dropped_at
    release.set()
    assert (await held).proposals == 5, "the stalled read still answers its own caller"
    assert (await conflicts_mod.handle_conflicts_list(badge)).proposals == 0
    assert reads == 2, "the stalled read cached nothing"


@pytest.mark.asyncio
async def test_a_fresh_count_reads_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch import sequential_reads_active
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    modes: list[bool] = []

    async def count_review(org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        modes.append(sequential_reads_active())
        return 0, 0, 0

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)

    async def count_conflict_backlog(*_: Any, **__: Any) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", count_conflict_backlog)
    badge = ConflictsListInput(org="acme", namespace="team", count_only=True)
    # A replica that has yet to apply a decision must not serve the count the queue asks for.
    await conflicts_mod.handle_conflicts_list(badge.model_copy(update={"fresh": True}))
    conflicts_mod.reset_conflicts_count_cache()
    await conflicts_mod.handle_conflicts_list(badge)
    assert modes == [True, False], "only the fresh count pays for a sequential read"


@pytest.mark.asyncio
async def test_the_listing_path_is_unchanged_without_count_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    fake = _FakeConflictsRepo()
    monkeypatch.setattr(conflicts_repo, "count_review", fake.count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", fake.count_conflict_backlog)
    monkeypatch.setattr(conflicts_repo, "list_conflicted", fake.list_conflicted)
    out = await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="team")
    )
    assert out.rows == [] and out.total is None and out.proposals is None
    assert fake.lists == 1 and fake.counts == 0


@pytest.mark.asyncio
async def test_a_proposal_decision_drops_the_namespaces_cached_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.api.models_proposals import MemoryProposalDecideInput
    from server.memory.app import proposals as proposals_mod
    from server.memory.app import proposals_ops
    from server.memory.store import conflicts as conflicts_repo

    fake = _FakeConflictsRepo()
    monkeypatch.setattr(conflicts_repo, "count_review", fake.count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", fake.count_conflict_backlog)

    async def _decide(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(proposals_mod, "decide", _decide)
    count = ConflictsListInput(org="acme", namespace="team", count_only=True)
    await conflicts_mod.handle_conflicts_list(count)
    await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="other", count_only=True)
    )
    await proposals_ops.handle_memory_proposal_decide(
        MemoryProposalDecideInput(
            org="acme", namespace="team", memory_keys=["k"], decision="reject"
        )
    )
    await conflicts_mod.handle_conflicts_list(count)
    assert fake.counts == 3, "the decided namespace counts again"
    await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="other", count_only=True)
    )
    assert fake.counts == 3, "another namespace keeps its cached counts"


def test_count_review_reads_no_value_column() -> None:
    import inspect

    from server.memory.store import conflicts as conflicts_repo

    src = inspect.getsource(conflicts_repo.count_review)
    assert "countIf(" in src and "FINAL" in src
    assert "value" not in src.split('"""')[3], "the count statement selects no value column"


@pytest.mark.asyncio
async def test_agents_connected_bounds_first_seen_to_the_lookback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.api.models_agents import AgentsConnectedInput

    seen: dict[str, Any] = {}

    class _FakeCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            seen["sql"], seen["params"] = sql, dict(params or {})
            return []

    monkeypatch.setattr(agents_mod, "get_client", lambda: _FakeCH())
    out = await agents_mod.handle_agents_connected(
        AgentsConnectedInput(org="acme", namespace="team")
    )
    assert out.rows == []
    cte = seen["sql"].split("SELECT")[2] if "WITH all_time" in seen["sql"] else ""
    assert "toIntervalDay({lb:UInt16})" in seen["sql"], "first_seen is bounded, not all-time"
    assert seen["params"]["lb"] == agents_mod._FIRST_SEEN_LOOKBACK_DAYS == 30
    # the bound sits inside the first_seen CTE, before the window subquery
    assert seen["sql"].index("toIntervalDay({lb:UInt16})") < seen["sql"].index(
        "max(ts) AS last_seen"
    ), cte


@pytest.mark.asyncio
async def test_a_failed_backlog_read_still_answers_the_counts_and_a_decision_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.store import conflicts as conflicts_repo

    backlog_reads = 0

    async def count_review(org: str, namespace: str, **_: Any) -> tuple[int, int, int]:
        return 3, 1, 2

    async def count_conflict_backlog(*_: Any, **__: Any) -> dict[str, dict[str, int]]:
        nonlocal backlog_reads
        backlog_reads += 1
        raise OSError("backlog read failed")

    monkeypatch.setattr(conflicts_repo, "count_review", count_review)
    monkeypatch.setattr(conflicts_repo, "count_conflict_backlog", count_conflict_backlog)
    out = await conflicts_mod.handle_conflicts_list(
        ConflictsListInput(org="acme", namespace="team", count_only=True, fresh=True)
    )
    assert (out.total, out.open_conflicts, out.proposals, out.backlog) == (3, 2, 1, None)
    assert backlog_reads == 1
    total, _, _, split = await conflicts_mod._review_counts_cached(
        conflicts_repo, "acme", "team", conflicts_mod.WHOLE_NAMESPACE, fresh=True
    )
    assert (total, split, backlog_reads) == (3, None, 1)
