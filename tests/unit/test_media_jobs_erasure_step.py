"""A namespace erasure's `media_jobs.cut` counts the scope's audio and video jobs that wait
for or run their transcription, in the store that holds the jobs, before the first step that
deletes them, so its count is how many transcriptions the erasure cut or kept from starting.
It changes nothing, and a saga resumed past a step that deletes jobs records no count rather
than a false 0. A job row a run saves back after the delete is residue of the job store's
census key, which runs the deleting step again: the saga fails closed. CH-free."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import pg
from server.erasure.app import saga, saga_steps
from server.erasure.app.saga_steps import NAMESPACE_STEPS, authority_steps
from server.erasure.store import census
from server.knowledge.store import ingestions, pg_jobs
from server.knowledge.store.ingestions import Lane
from server.settings import settings

MIRROR = "acl-" + "0" * 24


@pytest.mark.parametrize(
    ("authority", "deletes_jobs"),
    [("postgres", "pg_knowledge.delete"), ("clickhouse", "documents.tombstone")],
)
def test_the_count_runs_after_the_sources_stop_and_before_the_jobs_are_deleted(
    monkeypatch: pytest.MonkeyPatch, authority: str, deletes_jobs: str
) -> None:
    """Fails when the step moves past the delete, where it would always count 0."""
    monkeypatch.setattr(settings, "storage_authority", authority)
    names = [name for name, _ in authority_steps(NAMESPACE_STEPS)]
    at = names.index("media_jobs.cut")
    assert names[at - 1] == "knowledge_sources.retire"
    assert at < names.index(deletes_jobs)
    assert at < names.index("documents.tombstone")


@pytest.mark.parametrize("postgres", [True, False])
def test_the_count_reads_the_transcribe_lane_of_the_store_that_holds_the_jobs(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    asked: list[tuple[str, str, list[str], Lane]] = []

    async def from_pg(org: str, names: list[str], *, lane: Lane) -> int:
        asked.append(("pg", org, names, lane))
        return 2

    async def from_ch(org: str, names: list[str], *, lane: Lane, **_: Any) -> int:
        asked.append(("ch", org, names, lane))
        return 3

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_jobs, "open_in_lane", from_pg)
    monkeypatch.setattr(ingestions, "open_in_lane", from_ch)
    n = asyncio.run(saga_steps._step_count_media_jobs_by_ns("acme", ["team", MIRROR]))
    store, count = ("pg", 2) if postgres else ("ch", 3)
    assert (n, asked) == (count, [(store, "acme", ["team", MIRROR], Lane.TRANSCRIBE)])


class _Recorder:
    def __init__(self, n: int) -> None:
        self.n = n
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return {"n": self.n}


def test_the_clickhouse_count_is_of_the_scopes_unexpired_open_jobs_of_the_lane() -> None:
    """Fails when a job whose transcript is stored, which holds no call, or an expired one
    counts."""
    ch = _Recorder(1)
    n = asyncio.run(ingestions.open_in_lane("acme", ["team", MIRROR], lane=Lane.TRANSCRIBE, ch=ch))
    assert n == 1
    ((sql, params),) = ch.sent
    assert "loom.knowledge_ingestions FINAL" in sql and ingestions.UNEXPIRED in sql
    assert (
        ingestions.lane_sql(Lane.TRANSCRIBE) in sql and "state IN ('pending', 'processing')" in sql
    )
    assert params == {"org": "acme", "ns": ["team", MIRROR]}


def test_the_postgres_count_reads_the_lanes_index_and_names_no_row_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        sent.append((sql, args))
        return 4

    monkeypatch.setattr(pg, "fetchval", fetchval)
    n = asyncio.run(pg_jobs.open_in_lane("acme", ["team", "bad\x00name"], lane=Lane.TRANSCRIBE))
    assert n == 4
    ((sql, args),) = sent
    assert "loom.knowledge_jobs" in sql and pg_jobs.TRANSCRIBE_LANE_SQL in sql
    assert pg_jobs._LIVE in sql
    assert args == ("acme", ["team"])
    assert asyncio.run(pg_jobs.open_in_lane("acme", ["bad\x00name"], lane=Lane.TRANSCRIBE)) == 0
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("completed", "counted"),
    [
        (set(), True),
        ({"knowledge_sources.retire"}, True),
        ({"documents.tombstone"}, False),
        ({"pg_knowledge.delete"}, False),
    ],
)
def test_a_saga_resumed_past_a_step_that_deletes_jobs_records_no_count(
    monkeypatch: pytest.MonkeyPatch, completed: set[str], counted: bool
) -> None:
    """A saga a build without the step started, resumed by this one after its jobs' delete:
    the count would read 0, a false figure, so the receipt has no row (not counted)."""
    ran: list[str] = []

    async def do_step(*, step_name: str, **_: Any) -> Any:
        ran.append(step_name)
        return saga._ErasureStepResult(step=step_name, rows_affected=0)

    monkeypatch.setattr(saga, "_do_step", do_step)
    monkeypatch.setattr(saga.erasure_backends, "all_backends", lambda: [])
    row: Any = {}
    asyncio.run(
        saga._saga_namespace("acme", "team", completed=set(completed), row=row, external=False)
    )
    assert ("media_jobs.cut" in ran) is counted
    assert "documents.tombstone" in ran


@pytest.mark.parametrize(
    ("residue", "step"),
    [
        ({"loom.knowledge_ingestions": 1}, "documents.tombstone"),
        ({"pg:loom.knowledge_jobs": 1}, "pg_knowledge.delete"),
    ],
)
def test_a_job_row_saved_back_after_the_delete_runs_the_deleting_step_again(
    monkeypatch: pytest.MonkeyPatch, residue: dict[str, int], step: str
) -> None:
    """A running call's heartbeat that lands after the delete: the census finds the row,
    the saga does not complete, and its next run deletes the row again; the call's watch
    then reads its job gone."""
    monkeypatch.setattr(pg, "enabled", lambda: step.startswith("pg_"))
    assert step in census.steps_to_reopen(residue, "namespace")
    assert "media_jobs.cut" not in census.steps_to_reopen(residue, "namespace")

    async def found(org: str, scope_type: str, scope_value: Any, **_: Any) -> dict[str, int]:
        return dict(residue)

    monkeypatch.setattr(census, "residue_census", found)
    with pytest.raises(saga_steps.ErasureResidueError):
        asyncio.run(saga_steps._step_verify_residue("acme", "namespace", "team", {}))
