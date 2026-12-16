"""A session capture held for its writer's review (`proposed`): the extraction marks its
bulk write, every row lands waiting, a text its writer dropped in review before is
refused, an exact repeat folds into a waiting row, and no raw-turn chunk names a
waiting memory as its parent. `proposals.rejected_by` runs on clickhouse-local."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_bulk import (
    REJECTED_BEFORE,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.app import bulk_set, capture_review, pipeline
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store import proposals as proposals_repo
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_KEPT = "Deploys run on Tuesdays."
_DROPPED = "Standup moves to ten."


def _entry(memory_key: str, value: str) -> _BulkSetEntry:
    return _BulkSetEntry(
        memory_key=memory_key,
        value=value,
        memory_type="semantic",
        source_trace="pipeline:set_from_messages",
    )


async def _bulk(
    monkeypatch: pytest.MonkeyPatch, *, propose: bool, dropped: set[str]
) -> tuple[MemoryBulkSetOutput, StubCH, list[tuple[str, ...]]]:
    """One bulk write of `_KEPT` and `_DROPPED`, with `_propose` set or not, where the
    writer dropped the texts of `dropped` before. Returns the answer, the client and the
    statuses each identity dedup read took as keepers."""
    ch, embedder = StubCH(), BatchEmbedder()
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, embedder, [])

    async def rejected_before(_ch: Any, _input: Any, shas: list[str]) -> set[str]:
        return {sha256_value(text) for text in dropped} & set(shas)

    async def no_facts(*_a: Any, **_k: Any) -> set[str]:
        return set()

    keepers: list[tuple[str, ...]] = []

    async def identity_dupes(_ch: Any, _input: Any, statuses: Any = LIVE_STATUSES) -> dict:
        keepers.append(tuple(statuses))
        return {}

    monkeypatch.setattr(capture_review, "rejected_before", rejected_before)
    monkeypatch.setattr("server.memory.store.keys_holding_facts", no_facts)
    monkeypatch.setattr(bulk_set, "_bulk_identity_dupes", identity_dupes)
    batch = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[_entry("deploy_day", _KEPT), _entry("standup_time", _DROPPED)],
    )
    batch._propose = propose
    return await bulk_set.handle_memory_bulk_set(batch), ch, keepers


async def test_a_held_capture_lands_waiting_and_a_dropped_text_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a held capture serves a row, proposes a text its writer dropped in
    review before, or folds into no waiting row of the same text."""
    out, ch, keepers = await _bulk(monkeypatch, propose=True, dropped={_DROPPED})

    kept, refused = out.written
    assert kept.memory_key == "deploy_day" and kept.version > 0
    assert (refused.memory_key, refused.version, refused.conflict_verdict) == (
        "standup_time",
        0,
        REJECTED_BEFORE,
    )
    assert out.proposed == ["deploy_day"]
    (row,) = ch.rows_for("loom.memory")
    assert (row["memory_key"], row["status"], row["requires_review"]) == (
        "deploy_day",
        "proposed",
        1,
    )
    assert keepers == [(*LIVE_STATUSES, "proposed")]


async def test_a_batch_not_held_is_served_and_dedups_against_live_rows_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch that is no held capture is refused a text, stored waiting, or
    folds into a waiting row, which would leave its fact unserved."""
    out, ch, keepers = await _bulk(monkeypatch, propose=False, dropped={_DROPPED})

    assert [(r.memory_key, r.version > 0) for r in out.written] == [
        ("deploy_day", True),
        ("standup_time", True),
    ]
    assert out.proposed == []
    assert {r["status"] for r in ch.rows_for("loom.memory")} == {"active"}
    assert keepers == [LIVE_STATUSES]


@pytest.mark.parametrize("propose", [True, False])
async def test_the_extraction_marks_its_write_and_counts_each_dropped_text(
    monkeypatch: pytest.MonkeyPatch, propose: bool
) -> None:
    """Fails when the extraction's bulk write is not held as the request asked, or when a
    text refused as dropped before is missing from the drop ledger."""
    from server.memory.app import drops

    sent: list[MemoryBulkSetInput] = []

    async def bulk(batch: MemoryBulkSetInput, **_: Any) -> MemoryBulkSetOutput:
        sent.append(batch)
        return MemoryBulkSetOutput(
            written=[
                _BulkSetResult(memory_key="deploy_day", version=1, memory_id="m1"),
                _BulkSetResult(
                    memory_key="standup_time", version=0, conflict_verdict=REJECTED_BEFORE
                ),
            ],
            proposed=["deploy_day"] if propose else [],
        )

    async def keep_all(_ch: Any, _scope: Any, entries: list[Any]) -> tuple[list[Any], list[Any]]:
        return entries, []

    async def no_facts(*_a: Any, **_k: Any) -> dict[str, list[str]]:
        return {}

    dropped: list[tuple[str, str, str]] = []
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr("server.memory.store.fact_ids_by_keys", no_facts)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(pipeline, "drop_deleted_values", keep_all)
    monkeypatch.setattr(
        drops,
        "record_drop",
        lambda org, ns, stage, reason, **kw: dropped.append((stage, reason, kw["item"])),
    )
    state = WorkflowState(org="o", namespace="n", agent="a", session_id="s1", propose=propose)
    await pipeline._write_entries(state, [_entry("deploy_day", _KEPT)], {})

    assert [b._propose for b in sent] == [propose]
    assert state.refused == [{"memory_key": "standup_time", "verdict": REJECTED_BEFORE}]
    assert dropped == [("capture_review", REJECTED_BEFORE, "standup_time")]


async def test_raw_turn_chunks_name_no_waiting_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a chunk of the session names a memory still waiting for review as its
    parent: a chunk hit folds onto its parent's key and would bring that key into an
    answer. The chunk itself is still written."""
    from server.memory.app.extract import handler

    parents: list[list[str]] = []

    async def write_chunks(
        _input: Any, _msgs: Any, *, parent_memory_keys: list[str], **_: Any
    ) -> None:
        parents.append(parent_memory_keys)

    async def nothing(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(handler, "write_memory_chunks", write_chunks)
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", nothing)
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": _KEPT}]
    )
    state = WorkflowState(
        written=[{"memory_key": "served"}, {"memory_key": "waiting"}], proposed=["waiting"]
    )
    await handler._project_extraction(request, [{"role": "user", "content": _KEPT}], state, [])
    assert parents == [["served"]]
    # A repeat folded into a waiting capture wrote no row: its result is not in `proposed`.
    parents.clear()
    state = WorkflowState(propose=True, written=[{"memory_key": "deploy_day", "version": 0}])
    await handler._project_extraction(request, [{"role": "user", "content": _KEPT}], state, [])
    assert parents == [[]]


# Each case is one identity's versions, oldest first: (status, reason, actor, tombstoned).
_WRITER = "process:sa:agent"
_HISTORIES: dict[str, list[tuple[str, str, str, bool]]] = {
    "dropped": [
        ("proposed", "", _WRITER, False),
        ("rejected", "dropped in review", _WRITER, False),
    ],
    "reopened": [
        ("proposed", "", _WRITER, False),
        ("rejected", "dropped in review", _WRITER, False),
        ("proposed", "", _WRITER, False),
    ],
    "expired": [("proposed", "", _WRITER, False), ("rejected", "expired", _WRITER, False)],
    "backlog": [("proposed", "", _WRITER, False), ("rejected", "backlog", _WRITER, False)],
    "theirs": [
        ("proposed", "", "process:sa:other", False),
        ("rejected", "no", "process:sa:other", False),
    ],
    "deleted": [("proposed", "", _WRITER, False), ("rejected", "dropped in review", _WRITER, True)],
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_rejected_by_reads_each_identitys_newest_row(tmp_path: Path) -> None:
    """Fails when a text counts as dropped though its newest row was reopened, deleted,
    rejected by the expiry rule or written by another actor, or when a text the writer
    dropped is not found."""
    ch = KeptCH(tmp_path, ddl("memory"))
    for n, (case, history) in enumerate(_HISTORIES.items()):
        for version, (status, reason, actor, tombstoned) in enumerate(history, start=1):
            await ch.insert(
                "loom.memory",
                [
                    {
                        "org": "o",
                        "namespace": "n",
                        "agent": "a",
                        "user_id": "-",
                        "session_id": f"s{n}",
                        "memory_key": case,
                        "memory_id": f"00000000-0000-0000-0000-00000000000{n}",
                        "version": version,
                        "value": f'"{case}"',
                        "content_sha256": sha256_value(case),
                        "status": status,
                        "rejection_reason": reason,
                        "actor": actor,
                        "source_class": "extracted",
                        "tombstoned_at": "2026-01-02 00:00:00" if tombstoned else None,
                    }
                ],
            )
    asked = [sha256_value(case) for case in _HISTORIES] + [sha256_value("never written")]
    found = await proposals_repo.rejected_by(ch, "o", "n", _WRITER, asked)
    assert found == {sha256_value("dropped")}
    assert await proposals_repo.rejected_by(ch, "o", "other", _WRITER, asked) == set()
