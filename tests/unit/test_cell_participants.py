"""The cell commands' count of the processes writing this ClickHouse
(server/cli/cell_participants.py), on fakes: the participants' read and its window, the cell
rows that carry a participant and their window, and restore's refusal. The statements
against real stores are tests/integration/test_cell_prepare.py's."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from server.cli import cell_participants, cell_restore_stores
from server.core import instances
from server.core.provider_process import process_identity
from server.insights.app.provider_barrier import HEARTBEAT_S
from server.insights.store import provider_participants
from server.settings import settings

A = "00000000-0000-0000-0000-00000000000a"
B = "00000000-0000-0000-0000-00000000000b"


def _row(identity: str, proof: str = "pod-a|boot||ns|7|1", live: int = 1) -> dict[str, Any]:
    return {
        "participant_id": UUID(identity),
        "host_proof": proof,
        "last_beat": "2026-01-01 00:00:00.000",
        "live": live,
    }


def _recent(rows: list[dict[str, Any]], seen: list[dict[str, Any]]) -> Any:
    async def recent(_ch: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(kw)
        return rows

    return recent


def _conn(fingerprints: list[str], sent: list[tuple[Any, ...]]) -> Any:
    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, *args))
        return [{"fingerprint": f} for f in fingerprints]

    return SimpleNamespace(fetch=fetch)


async def test_a_window_spans_three_participant_beats_at_least(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A participant beats every HEARTBEAT_S whatever LOOM_INSTANCE_HEARTBEAT_SECONDS says:
    with one-second instance beats a three-second window would miss a live participant."""
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", 1.0)
    monkeypatch.setattr(provider_participants, "recent", _recent([_row(A)], seen))
    found = await cell_participants.writing(object(), window_s=3.0, since="t0")
    assert seen == [{"window_s": 3 * HEARTBEAT_S, "live_s": 3 * HEARTBEAT_S, "since": "t0"}]
    assert found == [
        cell_participants.Participant(A, "pod-a", "2026-01-01 00:00:00.000", live=True)
    ]
    assert str(found[0]) == f"participant {A} on pod-a"


async def test_a_participant_with_no_proof_names_no_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider_participants, "recent", _recent([_row(A, proof="")], []))
    (found,) = await cell_participants.writing(object(), window_s=30.0)
    assert found.host == "an unknown host"


@pytest.mark.parametrize("interval", [10.0, 30.0])
async def test_a_participant_is_accounted_by_a_recent_cell_row_that_carries_it(
    monkeypatch: pytest.MonkeyPatch, interval: float
) -> None:
    """Only the cell rows beating inside the window from `since` on Postgres's clock count:
    a restored Postgres's rows from before its recovery point carry none (the statement's
    bound). The window is widened by how far a process's last cell beat trails its last
    participant beat: one interval after a crash, and the shutdown's drains (40 s) and
    retirement (7 s) after a stop, whose beat writes no cell row. A row naming no
    participant carries none."""
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", interval)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    sent: list[tuple[Any, ...]] = []
    rows = [_row(A), _row(B)]
    monkeypatch.setattr(provider_participants, "recent", _recent(rows, []))
    malformed = ["{}", "not json", "[1]", '{"participant_id": 7}', '{"participant_id": "x"}']
    conn = _conn([json.dumps({"participant_id": B}), *malformed], sent)
    found = await cell_participants.counted(
        object(), conn, window_s=90.0, since=cell_participants.Since(at, "t0")
    )
    assert [(p.participant_id, p.accounted) for p in found] == [(A, False), (B, True)]
    assert sent == [(instances._RECENT_FINGERPRINTS, 90.0 + interval + 47.0, at)]
    assert "heartbeat_at + make_interval(secs => $1) > coalesce($2::timestamptz" in sent[0][0]
    assert [
        p.participant_id for p in await cell_participants.unaccounted(object(), conn, window_s=40.0)
    ] == [A]


async def test_the_command_does_not_count_its_own_participant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom cell prepare` and attach connect through run_connected, which registers the
    command as a participant: counting it would refuse every run."""
    me = str(process_identity())
    monkeypatch.setattr(provider_participants, "recent", _recent([_row(me), _row(A)], []))
    found = await cell_participants.unaccounted(object(), _conn([], []), window_s=30.0)
    assert [p.participant_id for p in found] == [A]


async def test_no_participant_reads_no_cell_row(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(provider_participants, "recent", _recent([], []))
    assert await cell_participants.counted(object(), _conn([], sent), window_s=30.0) == []
    assert sent == []


class _CH:
    """A stopped cell's ClickHouse: no recent worker pass; the participants come from the
    patched store read."""

    async def query_one(self, sql: str, *_a: Any) -> dict[str, Any]:
        assert "worker_status" in sql, sql
        return {"n": 0}

    async def query_all(self, sql: str, *_a: Any) -> list[dict[str, Any]]:
        raise AssertionError(sql)


async def test_restore_refuses_while_a_participant_with_no_instance_row_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `loom provider` command, or a process beating into another Postgres, has no
    instance row here: restore still refuses, naming it (fails while restore reads only
    the instance rows)."""

    async def no_live(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(instances, "read_live", no_live)
    monkeypatch.setattr(provider_participants, "recent", _recent([_row(A)], []))
    with pytest.raises(ValueError) as refused:
        await cell_restore_stores.stopped_and_schema(_CH())
    assert str(refused.value) == (
        f"a process writes this ClickHouse (participant {A} on pod-a): stop every process "
        "before restore"
    )
