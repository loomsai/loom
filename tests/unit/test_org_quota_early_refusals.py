"""The early refusals at an org's memories limit under the Postgres authority, by the org's
count: a run that commits in batches is refused whole before its first, the curator drafts
nothing for an org a commit found at its limit, and an instance import names a target org
it would take past its limit. A ClickHouse-only deployment refuses none of them. The stores
here are the ClickHouse fakes; only the early checks run as under the Postgres authority."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.cli import instance_import
from server.cli.instance_plan import NsDecision
from server.core import org_quota, pg
from server.core.errors import QuotaExceededError
from server.identity.app import namespace_snapshot
from server.memory.app import copy_rules
from server.memory.workers import curator

NOW = datetime(2026, 6, 1)


@pytest.fixture(autouse=True)
def counts(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], int]:
    """Org `o` holds 1 counted memory of its limit of 3; org `free` has no limit."""
    org_quota.reset()
    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    counted = {("o", org_quota.MEMORIES): 1, ("free", org_quota.MEMORIES): 40}

    async def read(org: str, unit: str) -> int | None:
        return counted.get((org, unit))

    monkeypatch.setattr(org_quota, "counted_usage", read)
    org_quota.set_limit("o", org_quota.MEMORIES, 3)
    yield counted
    org_quota.reset()


def _memory(key: str, version: int, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version": version,
        "tombstoned_at": NOW if deleted else None,
    }


async def _restore(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> AsyncMock:
    """namespace.restore of `rows` into org `o`; the mock its refusal of held rows runs."""
    held = AsyncMock()
    snapshot = namespace_snapshot.memory_snapshot
    monkeypatch.setattr(snapshot, "without_erased", AsyncMock(return_value=([], 0)))
    monkeypatch.setattr(snapshot, "restore_rows", lambda *a, **k: rows)
    monkeypatch.setattr(snapshot, "checked_rows", lambda r: r)
    monkeypatch.setattr(snapshot, "refuse_held", held)
    monkeypatch.setattr(namespace_snapshot.blacklist_guard, "enforce_rows", AsyncMock())
    monkeypatch.setattr(namespace_snapshot, "writer_actor", lambda *a: "human:x")
    input: Any = SimpleNamespace(
        org="o", target_namespace="n", rebind_agent=None, payload=SimpleNamespace(memories=[])
    )
    await namespace_snapshot._restore_payload(input, 0)
    return held


@pytest.mark.asyncio
async def test_a_restore_past_the_limit_is_refused_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two keys live, one whose last row is deleted: two new heads fit.
    fits = [_memory("k1", 1), _memory("k2", 1), _memory("k3", 1), _memory("k3", 2, deleted=True)]
    assert (await _restore(monkeypatch, fits)).await_count == 1
    with pytest.raises(QuotaExceededError) as e:
        await _restore(monkeypatch, [*fits, _memory("k4", 1)])
    assert e.value.extra["adding"] == 3


def _judged(n: int) -> Any:
    outcome = SimpleNamespace(status="would_apply", reason=None)
    return SimpleNamespace(
        outcomes=[outcome] * n,
        rows=[object()] * n,
        stopped=0,
        stopped_rows=[],
        truncated=False,
    )


class _Proposed(Exception):
    """The run reached its first proposal."""


async def _copy_rule_run(monkeypatch: pytest.MonkeyPatch, proposals: int) -> None:
    """A copy rule run in org `o` that would propose `proposals` new keys, stopped at its
    first proposal (`_Proposed`)."""
    monkeypatch.setattr(copy_rules, "_evaluate", AsyncMock(return_value=_judged(proposals)))
    monkeypatch.setattr(copy_rules, "_propose", AsyncMock(side_effect=_Proposed))
    stored = {"org": "o", "namespace": "n", "rule_id": "r", "from_namespace": "s", "revision": 1}
    await copy_rules.evaluated(
        stored,
        SimpleNamespace(),  # type: ignore[arg-type]
        dry_run=False,
        scope=SimpleNamespace(),  # type: ignore[arg-type]
        actor="human:x",
        audit_actor="human:x",
        trigger="request",
        now=NOW,
        ch=None,
    )


@pytest.mark.asyncio
async def test_a_copy_rule_run_past_the_limit_proposes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(QuotaExceededError):
        await _copy_rule_run(monkeypatch, 3)
    with pytest.raises(_Proposed):
        await _copy_rule_run(monkeypatch, 2)


@pytest.mark.asyncio
async def test_the_curator_drafts_only_for_an_org_with_room(
    counts: dict[tuple[str, str], int],
) -> None:
    assert await curator._memory_room("o")  # no commit found it at its limit: nothing read
    counts[("o", org_quota.MEMORIES)] = 3
    org_quota.hold("o", org_quota.MEMORIES)  # a commit of this process was refused
    assert not await curator._memory_room("o")
    assert await curator._memory_room("free")


def _decision(action: str) -> NsDecision:
    return NsDecision("src", "ns", "o", "ns", action)  # type: ignore[arg-type]


def test_a_created_namespace_counts_every_head_and_a_merge_only_live_ones() -> None:
    superseded = SimpleNamespace(status="superseded", redacted_at=None, expires_at=None)
    active = SimpleNamespace(status="active", redacted_at=None, expires_at=None)
    assert instance_import._lands(_decision("create"), superseded, NOW)
    assert not instance_import._lands(_decision("merge"), superseded, NOW)
    assert instance_import._lands(_decision("merge"), active, NOW)
    assert not instance_import._lands(_decision("create"), None, NOW)


def _problems(landing: dict[tuple[str, str], int]) -> list[str]:
    plan: Any = SimpleNamespace(problems=[])
    asyncio.run(instance_import._quota_problems(plan, Counter(landing)))
    return plan.problems


def test_an_import_names_an_org_it_would_take_past_its_limit(
    counts: dict[tuple[str, str], int],
) -> None:
    assert _problems({("o", "memories"): 2, ("free", "memories"): 50}) == []
    assert _problems({("o", "memories"): 3}) == [
        "o: the import writes 3 live memories, past the 2 the org's limit leaves: a "
        "platform admin raises it (/v1/admin/tenant_quota.set) first"
    ]
    del counts[("o", org_quota.MEMORIES)]  # not counted yet: its commits check nothing
    assert _problems({("o", "memories"): 3}) == []


@pytest.mark.asyncio
async def test_clickhouse_only_refuses_none_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ClickHouse-only deployment holds no org to a memories limit: a restore and a copy
    rule run past it go on, the curator drafts and an import names no problem, with no
    count read."""

    async def unread(*args: object) -> None:
        raise AssertionError("a count was read")

    monkeypatch.setattr(org_quota, "pg", pg)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(org_quota, "counted_usage", unread)
    org_quota.hold("o", org_quota.MEMORIES)
    rows = [_memory(f"k{i}", 1) for i in range(5)]
    assert (await _restore(monkeypatch, rows)).await_count == 1
    with pytest.raises(_Proposed):
        await _copy_rule_run(monkeypatch, 5)
    assert await curator._memory_room("o")
    plan: Any = SimpleNamespace(problems=[])
    await instance_import._quota_problems(plan, Counter({("o", "memories"): 50}))
    assert plan.problems == []
