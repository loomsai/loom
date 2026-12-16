"""Every ClickHouse read of `loom.memory`'s usage counters takes them as the usage fold
used to leave them, from the row and the usage totals, on clickhouse-local: the fold no
longer writes `loom.memory`. Under Postgres the score list takes its heads' counter rows
instead."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from server.core import usage_counters
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

if TYPE_CHECKING:
    from server.memory.api.models_crud import MemoryListOutput

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "a"
USED = "6b47c9b7-0000-0000-0000-000000000001"
SEEDED = "6b47c9b7-0000-0000-0000-000000000002"
UNUSED = "6b47c9b7-0000-0000-0000-000000000003"
RECALLED = datetime(2026, 3, 1, 12, 0, 0)
EARLIER = datetime(2026, 2, 1, 12, 0, 0)
OLD = datetime(2025, 1, 1)
NEWER = datetime(2025, 1, 2)
# (evidence_count, recall_count, last_recalled_at) each key serves.
SERVED = {
    # Three recalls and two evidence events, never folded: 1 + 2 evidence, 3 recalls.
    "used": (3, 3, RECALLED),
    # A bulk import's seeded counts stay above smaller totals; the later recall wins.
    "seeded": (7, 9, RECALLED),
    "unused": (1, 0, None),
}


async def _folded(kept: KeptCH, *rows: tuple[str, str, str, int, int, datetime]) -> None:
    """The fold's reinforcement rows: (agent, memory_key, memory_id, evidence_total,
    recall_total, last_recalled_at)."""
    from server.memory.app.reinforcement import build_reinforcement_row

    await kept.insert(
        "loom.memory_reinforcement",
        [
            build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent=agent,
                memory_key=key,
                memory_id=mid,
                evidence_total=evidence,
                recall_total=recall,
                last_recalled_at=at,
            )
            for agent, key, mid, evidence, recall, at in rows
        ],
    )


@pytest.fixture
async def kept(tmp_path: Path) -> KeptCH:
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_usage_totals"), ddl("memory_reinforcement"))
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        "created_at) VALUES "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'used', '{USED}', '\"v\"', 1, 1, 0, NULL, '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'seeded', '{SEEDED}', '\"v\"', 1, 7, 9, "
        f"'{EARLIER}', '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'unused', '{UNUSED}', '\"v\"', 1, 1, 0, NULL, "
        f"'{NEWER}')"
    )
    totals = [
        (ORG, NS, USED, 0, 3, RECALLED),
        (ORG, NS, USED, 2, 0, OLD),
        (ORG, NS, SEEDED, 1, 2, RECALLED),
        # The same ids elsewhere: another namespace and another org.
        (ORG, "b", UNUSED, 50, 50, RECALLED),
        ("o2", NS, UNUSED, 50, 50, RECALLED),
    ]
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": o,
                "namespace": ns,
                "memory_id": mid,
                "evidence_count": evidence,
                "recall_count": recall,
                "last_recalled_at": at,
                "bumped_at": at,
            }
            for o, ns, mid, evidence, recall, at in totals
        ],
    )
    # The last fold ran before `used`'s last recall.
    await _folded(
        kept,
        ("x", "used", USED, 2, 2, EARLIER),
        ("x", "seeded", SEEDED, 1, 2, RECALLED),
    )
    return kept


def _served(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int, Any]]:
    return {
        str(r["memory_key"]): (
            int(r["evidence_count"]),
            int(r["recall_count"]),
            r["last_recalled_at"],
        )
        for r in rows
    }


async def _same_rows(_org: str, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    return rows, 0


async def _no_guidance(
    _org: str, rows: list[dict[str, Any]]
) -> tuple[list[None], list[None], list[None], list[None]]:
    """`recall_guidance_with_events` with no guidance, event, upstream or trust read."""
    return [None] * len(rows), [None] * len(rows), [None] * len(rows), [None] * len(rows)


async def test_the_counters_are_the_row_raised_to_its_own_usage_totals(kept: KeptCH) -> None:
    """A select list that renames memory_id still joins each row to its own memory."""
    rows = await kept.query_all(
        f"SELECT toString(memory_id) AS memory_id, memory_key, {usage_counters.COUNTERS} "
        "FROM loom.memory FINAL "
        f"{usage_counters.usage_join('namespace')} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS},
    )
    assert _served(rows) == SERVED


async def test_the_folded_join_takes_the_writers_rows_of_its_own_memories(
    kept: KeptCH,
) -> None:
    """Fails when the folded join reads another writer's rows, or a row folded for another
    memory of the key: one N-1 wrote names the zero id, and keeps the row's counters."""
    other = "6b47c9b7-0000-0000-0000-000000000004"
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        f"created_at) VALUES ('{ORG}', '{NS}', 'y', '-', '-', 'other', '{other}', '\"v\"', "
        f"1, 1, 0, NULL, '{OLD}')"
    )
    await _folded(
        kept,
        ("y", "other", other, 5, 5, RECALLED),
        ("x", "unused", "00000000-0000-0000-0000-000000000000", 50, 50, RECALLED),
    )
    rows = await kept.query_all(
        f"SELECT memory_key, {usage_counters.COUNTERS} FROM loom.memory FINAL "
        f"{usage_counters.folded_join('agent = {agent:String}')} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS, "agent": "x"},
    )
    assert _served(rows) == {
        "used": (3, 2, EARLIER),  # as last folded, before its last recall
        "seeded": (7, 9, RECALLED),
        "unused": (1, 0, None),
        "other": (1, 0, None),
    }


async def test_a_python_read_raises_the_counters_as_the_statement_does(kept: KeptCH) -> None:
    """`memory.get`, `memory.list` and the bulk get serve the counters the statements do."""
    from server.memory.store import reads
    from server.memory.store.sql import _MEMORY_FINAL_PROJECTION

    stored = await kept.query_all(
        f"{_MEMORY_FINAL_PROJECTION} WHERE org = {{org:String}}", {"org": ORG}
    )
    raised = await reads.overlay_usage_totals_many(
        [reads._hydrate(r) for r in stored],
        ch=kept,  # type: ignore[arg-type]
    )
    assert {
        r.memory_key: (r.evidence_count, r.recall_count, r.last_recalled_at) for r in raised
    } == SERVED


async def test_the_score_list_orders_and_serves_the_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordered by the folded counters (`unused`, written later, would come before `used`
    by its row alone) and served at the totals (`used` was recalled since its fold)."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    monkeypatch.setattr(query, "get_client", lambda: kept)
    out = await query._list_by_score(
        MemoryListInput(org=ORG, namespace=NS, agent="x", sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": None, "id_prefix": ""},
    )
    assert [e.memory_key for e in out.entries] == ["seeded", "used", "unused"]
    assert {
        e.memory_key: (e.evidence_count, e.recall_count, e.last_recalled_at) for e in out.entries
    } == SERVED


async def test_the_stacks_recent_recall_finds_rows_by_their_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory recalled since its write is a recent recall once folded, served at its
    totals."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_recent(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert [(e.memory_key, e.recall_count, e.last_recalled_at) for e in fill.entries] == [
        ("seeded", 9, RECALLED),
        ("used", 3, RECALLED),
    ]


async def test_a_key_in_two_sessions_orders_by_the_memory_the_fold_wrote_last(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fold's table holds one row per (agent, user_id, memory_key), so of `k` in s1
    and s2, both recalled, only s2's memory, folded last, takes its totals: the stack of
    s1 leaves `k` out, and s1's score list ranks `k` at its write's counts, below `j`."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import query, stack
    from server.memory.app.reinforcement import build_reinforcement_row

    s1_k = "6b47c9b7-0000-0000-0000-000000000011"
    s2_k = "6b47c9b7-0000-0000-0000-000000000012"
    s1_j = "6b47c9b7-0000-0000-0000-000000000013"
    memories = [("s1", "k", s1_k), ("s2", "k", s2_k), ("s1", "j", s1_j)]
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        "created_at) VALUES "
        + ", ".join(
            f"('{ORG}', '{NS}', 'z', '-', '{sid}', '{key}', '{mid}', '\"v\"', 1, 1, 0, "
            f"NULL, '{OLD}')"
            for sid, key, mid in memories
        )
    )
    recalls = {s1_k: 2, s2_k: 3, s1_j: 1}
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": ORG,
                "namespace": NS,
                "memory_id": mid,
                "evidence_count": 0,
                "recall_count": recall,
                "last_recalled_at": RECALLED,
                "bumped_at": RECALLED,
            }
            for mid, recall in recalls.items()
        ],
    )
    await kept.insert(
        "loom.memory_reinforcement",
        [
            build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent="z",
                memory_key=key,
                memory_id=mid,
                recall_total=recalls[mid],
                last_recalled_at=RECALLED,
                version=version,
            )
            for version, (_, key, mid) in enumerate(memories, start=1)
        ],
    )
    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    recent: dict[str, list[tuple[str, int]]] = {}
    for sid in ("s1", "s2"):
        fill = stack._StackFill(budget=4000)
        await stack._stack_recent(
            kept, MemoryStackInput(org=ORG, namespace=NS, agent="z", session_id=sid), fill
        )
        recent[sid] = [(e.memory_key, e.recall_count) for e in fill.entries]
    assert recent == {"s1": [("j", 1)], "s2": [("k", 3)]}

    monkeypatch.setattr(query, "get_client", lambda: kept)
    out = await query._list_by_score(
        MemoryListInput(org=ORG, namespace=NS, agent="z", session_id="s1", sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": None, "id_prefix": ""},
    )
    # Served at its totals, ranked at its write's counts.
    assert [(e.memory_key, e.recall_count) for e in out.entries] == [("j", 1), ("k", 2)]


def _under_postgres(
    monkeypatch: pytest.MonkeyPatch,
    kept: KeptCH,
    counters: dict[str, tuple[int, int, Any]],
    moved: str = "",
) -> None:
    """Postgres on, each key's head at the version ClickHouse holds (`moved`'s one past it)
    with the counters `counters` names, (1, 0, None) for any other key."""
    from server.core import pg
    from server.memory.app import query
    from server.memory.store import pg_memory

    async def heads_by_keys(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, Any]:
        heads = {}
        for key in keys:
            evidence, recall, recalled = counters.get(key[-1], (1, 0, None))
            heads[key] = {
                "version": 2 if key[-1] == moved else 1,
                "redacted_at": None,
                "evidence_count": evidence,
                "recall_count": recall,
                "last_recalled_at": recalled,
            }
        return heads

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(query, "get_client", lambda: kept)


async def _score_list() -> MemoryListOutput:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    return await query._list_by_score(
        MemoryListInput(org=ORG, namespace=NS, agent="x", sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": None, "id_prefix": ""},
    )


async def test_under_postgres_the_score_list_serves_and_ranks_the_heads_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres each row takes the counters its head read carries and the page is
    ordered by them: `unused`, ranked last by the fold's table, has the most recalls in its
    counter row. `used` was rewritten, so its head moved on and it leaves the page. No
    ClickHouse usage totals are read."""
    counters = {"seeded": (7, 9, RECALLED), "unused": (1, 30, RECALLED)}
    sent: list[str] = []
    query_all = kept.query_all

    async def recorded(sql: str, params: Any = None, **kwargs: Any) -> list[Any]:
        sent.append(sql)
        return await query_all(sql, params, **kwargs)

    monkeypatch.setattr(kept, "query_all", recorded)
    _under_postgres(monkeypatch, kept, counters, moved="used")
    out = await _score_list()
    assert [e.memory_key for e in out.entries] == ["unused", "seeded"]
    assert {
        e.memory_key: (e.evidence_count, e.recall_count, e.last_recalled_at) for e in out.entries
    } == counters
    assert sent and not [sql for sql in sent if "memory_usage_totals" in sql]


async def test_under_postgres_equal_counters_list_the_newest_first(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when rows with equal head counters keep the fold's order: the fold's table
    ranks `unused` last, and it is the newest row."""
    _under_postgres(monkeypatch, kept, {})
    out = await _score_list()
    assert out.entries[0].memory_key == "unused"


async def test_the_stacks_pinned_rows_serve_their_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned rows, chosen without the counters, are raised once chosen."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    await kept.execute(
        "ALTER TABLE loom.memory UPDATE pinned = 1 WHERE 1 SETTINGS mutations_sync = 2"
    )
    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_pinned(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert {e.memory_key: (e.recall_count, e.last_recalled_at) for e in fill.entries} == {
        key: (recall, recalled) for key, (_, recall, recalled) in SERVED.items()
    }


async def test_a_snapshot_keeps_the_raised_counters(kept: KeptCH) -> None:
    from server.memory.app import snapshot_rows

    rows = await snapshot_rows.read_namespace(kept, org=ORG, namespace=NS)
    assert _served(rows) == SERVED


async def test_namespace_gc_counts_rows_recalled_since_their_write(kept: KeptCH) -> None:
    from server.cli import hygiene

    [row] = await hygiene._gc_candidates(
        kept,
        org=ORG,
        prefixes=(),
        idle_hours=1,
        include_registered=True,
        explicit=(NS,),
    )
    assert int(row["recalled_rows"]) == 2


@pytest.mark.parametrize(
    ("key", "memory_id", "row_count", "after"),
    [
        ("used", USED, 1, 3),
        ("seeded", SEEDED, 7, 7),
    ],
)
async def test_an_outcome_answers_the_evidence_count_a_read_serves(
    kept: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    memory_id: str,
    row_count: int,
    after: int,
) -> None:
    """Fails when `memory.outcome`'s count misses the memory's totals, whose id the store
    answers as a UUID: `used`'s two evidence events make 1 + 2, and `seeded`'s count of 7
    stays above its one."""
    from uuid import UUID

    import server.core.ch as ch_mod
    from server.memory import store as memory_repo
    from server.memory.api.models_temporal import MemoryOutcomeInput
    from server.memory.app.ops import handle_memory_outcome

    async def get_by_id(_memory_id: str, **_: Any) -> Any:
        return SimpleNamespace(
            memory_id=UUID(memory_id), memory_key=key, namespace=NS, evidence_count=row_count
        )

    async def record(**_: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(ch_mod, "get_client", lambda: kept)
    out = await handle_memory_outcome(
        MemoryOutcomeInput(org=ORG, namespace=NS, memory_id=memory_id, outcome="used")
    )
    assert (out.recorded, out.evidence_count_after) == (True, after)
