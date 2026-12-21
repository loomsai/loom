"""A resumed saga re-runs the steps that own the last census's
residue, and the census and the sagas' step lists derive from one registry.
CH-free."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from typing import Any

import pytest

import server.erasure.app.saga as h
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.store import census as erasure_census
from server.erasure.store import health as erasure_health
from server.erasure.store import ledger as erasure_ledger

pytestmark = pytest.mark.usefixtures("no_mirrors")


_OPERATOR_RESIDUE = {
    "loom.memory_belief_sources": 454610,
    "loom.memory_chunk_sources": 1812448,
    "loom.memory_chunks": 176246,
    "loom.session_summaries": 9058,
}


def _now():
    return h.datetime.now(h.UTC).replace(tzinfo=None)


async def _async_noop(*a, **kw):
    return None


def _record_steps(monkeypatch) -> list[str]:
    calls: list[str] = []

    async def fake_do_step(*, step_name, step_fn, completed, row, **kw):
        calls.append(step_name)
        return SimpleNamespace(step=step_name, rows_affected=0, notes="")

    monkeypatch.setattr(h, "_do_step", fake_do_step)
    return calls


# ---------------------------------------------------------------------------
# one registry: census tables ⇄ saga steps
# ---------------------------------------------------------------------------


def test_every_census_table_names_an_owner_step_in_each_scope_it_is_counted_in() -> None:
    for sub in erasure_census._CENSUS:
        assert sub.ns_step, sub.table
        assert (sub.user_pred is None) == (sub.user_step is None), sub.table
    owners_ns = erasure_census.step_owners("namespace")
    owners_user = erasure_census.step_owners("user_id")
    assert set(sum(owners_ns.values(), ())) == set(erasure_census.census_tables("namespace"))
    assert set(sum(owners_user.values(), ())) == set(erasure_census.census_tables("user_id"))
    # the four tables of the operator's residue are owned by three steps in both scopes
    assert erasure_census.steps_to_reopen(_OPERATOR_RESIDUE, "namespace") == {
        "memory_chunks.tombstone",
        "source_links.tombstone",
        "summaries.tombstone",
    }
    assert erasure_census.steps_to_reopen(_OPERATOR_RESIDUE, "user_id") == {
        "memory_chunks.tombstone",
        "source_links.tombstone",
        "summaries.tombstone",
    }


async def test_the_namespace_saga_runs_exactly_the_owner_steps_plus_the_documented_step_only_ones(
    monkeypatch,
) -> None:
    calls = _record_steps(monkeypatch)
    await h._saga_namespace("o", ["ns-1"], completed=set(), row={}, external=False)
    ran = set(calls) - {"verify.residue"}
    owners = set(erasure_census.step_owners("namespace"))
    assert owners <= ran, owners - ran  # every census table's owner step runs
    unexplained = ran - owners - set(erasure_census.STEP_ONLY_TABLES)
    assert not unexplained, (
        unexplained
    )  # a step without a census row must say so in STEP_ONLY_TABLES
    assert calls[-1] == "verify.residue"


async def test_the_user_saga_runs_exactly_the_owner_steps_plus_the_documented_step_only_ones(
    monkeypatch,
) -> None:
    import server.erasure.app.backends as eb

    monkeypatch.setattr(eb, "all_backends", list)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", _async_noop)
    calls = _record_steps(monkeypatch)
    await h._saga_user_id("o", "alice", completed=set(), row={})
    ran = set(calls) - {"verify.residue"}
    owners = set(erasure_census.step_owners("user_id"))
    assert owners <= ran, owners - ran
    # memory.tombstone owns loom.memory in the namespace census; in the user saga it stamps
    # the rows that memory.retire owns.
    unexplained = (
        ran
        - owners
        - set(erasure_census.step_owners("namespace"))
        - set(erasure_census.STEP_ONLY_TABLES)
    )
    assert not unexplained, unexplained
    assert calls[-1] == "verify.residue"


def test_step_only_tables_are_not_census_tables() -> None:
    """A table is either counted (and owned) or documented as uncounted — the
    same table cannot be both, or the registry lies about coverage."""
    census = set(erasure_census.census_tables("namespace"))
    for step, tables in erasure_census.STEP_ONLY_TABLES.items():
        if step == "consolidated.tombstone":
            continue  # a second pass over loom.memory / memory_embeddings under another identity
        assert not (set(tables) & census), (step, set(tables) & census)


def test_steps_to_reopen_reads_the_ledgers_json_and_ignores_zero_and_unknown_tables() -> None:
    ledger = json.dumps({"loom.memory_embeddings": 500, "loom.memory": 0, "loom.not_a_table": 9})
    assert erasure_census.steps_to_reopen(ledger, "namespace") == {"memory_embeddings.tombstone"}
    assert erasure_census.steps_to_reopen({"memory_chunks": 2}, "namespace") == {
        "memory_chunks.tombstone"
    }  # bare name
    assert erasure_census.steps_to_reopen("", "namespace") == set()
    assert erasure_census.steps_to_reopen(None, "user_id") == set()
    assert erasure_census.steps_to_reopen("not json", "namespace") == set()
    assert erasure_census.steps_to_reopen({"loom.entity_edges": 3}, "namespace") == {
        "entity_graph.delete"
    }
    # no user axis on the graph tables: the user census never names them
    assert erasure_census.steps_to_reopen({"loom.entity_edges": 3}, "user_id") == set()


# ---------------------------------------------------------------------------
# the resume path: the census wins over the checkpoint
# ---------------------------------------------------------------------------


async def _drive(monkeypatch, *, previously_completed, residue):
    seen: dict[str, Any] = {}

    async def fake_saga(org, namespace, *, completed, row, verify=None, external=True):
        seen["completed_at_entry"] = set(completed)
        if verify is not None:
            verify.update({"per_table": {}, "count": 0, "verified_at": _now()})
        return []

    monkeypatch.setattr(h, "_saga_namespace", fake_saga)
    monkeypatch.setattr(h, "checkpoint", _async_noop)
    monkeypatch.setattr(h.audit, "emit", _async_noop)
    inp = ErasureRequestInput(
        org="o",
        scope_type="namespace_list",
        scope_value='{"namespaces": ["lme-1"], "purge": true, "external": false}',
        requester="t",
    )
    out = await h.run_saga(
        input=inp,
        row={"id": "e1", "actor": "human:t"},
        erasure_id="e1",
        requested_at=_now(),
        previously_completed=set(previously_completed),
        residue=residue,
    )
    return out, seen


async def test_a_resumed_saga_reopens_the_owners_of_the_residue_tables(monkeypatch) -> None:
    done = {
        "memory.tombstone",
        "memory_chunks.tombstone",
        "source_links.tombstone",
        "summaries.tombstone",
        "entity_graph.delete",
    }
    out, seen = await _drive(
        monkeypatch, previously_completed=done, residue=json.dumps(_OPERATOR_RESIDUE)
    )
    assert out.status == "completed"
    assert seen["completed_at_entry"] == {"memory.tombstone", "entity_graph.delete"}


@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("resumes_abandoned", [False, True])
async def test_a_run_again_of_an_abandoned_saga_reads_in_progress_before_any_step(
    monkeypatch, postgres, resumes_abandoned
) -> None:
    """A run again of an abandoned saga checkpoints `in_progress` before any step, without
    the steps the census reopens, and under Postgres reopens the ledger row after that
    checkpoint. Any other run's first checkpoint is its first step's (or `begin_erasure`'s)."""
    calls: list[str] = []
    checkpoints: list[dict[str, Any]] = []

    async def checkpoint(**kw):
        calls.append(f"checkpoint:{kw['status']}")
        checkpoints.append(kw)

    async def record(row):
        calls.append("record")

    async def reopen(org, erasure_id):
        calls.append("reopen")

    async def saga(org, namespace, *, completed, row, verify=None, external=True):
        calls.append("saga")
        verify.update({"per_table": {}, "count": 0, "verified_at": _now()})
        return []

    monkeypatch.setattr(h.pg, "enabled", lambda: postgres)
    monkeypatch.setattr(h.pg, "verify_deployment", _async_noop)
    monkeypatch.setattr(h.erasure_pg_ledger, "record", record)
    monkeypatch.setattr(h.erasure_pg_ledger, "reopen", reopen)
    monkeypatch.setattr(h.erasure_pg_ledger, "complete", _async_noop)
    monkeypatch.setattr(h.webhooks, "announce_erasure", _async_noop)
    monkeypatch.setattr(h, "_saga_namespace", saga)
    monkeypatch.setattr(h, "checkpoint", checkpoint)
    monkeypatch.setattr(h.audit, "emit", _async_noop)
    out = await h.run_saga(
        input=ErasureRequestInput(org="o", scope_type="namespace", scope_value="ns", requester="t"),
        row={"org": "o", "id": "e1", "actor": "human:t", "attempts": 6},
        erasure_id="e1",
        requested_at=_now(),
        previously_completed={"memory.tombstone", "memory_chunks.tombstone"},
        residue={"loom.memory_chunks": 3},
        resumes_abandoned=resumes_abandoned,
    )
    assert out.status == "completed"
    first = ["checkpoint:in_progress"] + (["reopen"] if postgres else [])
    expected = (["record"] if postgres else []) + (first if resumes_abandoned else [])
    assert calls[: calls.index("saga")] == expected
    if resumes_abandoned:
        assert checkpoints[0]["steps_completed"] == ["memory.tombstone"]
        assert checkpoints[0]["current_step"] == 1


@pytest.mark.parametrize("postgres", [False, True])
async def test_a_step_checkpoint_reopens_an_abandonment_written_while_the_step_ran(
    monkeypatch, postgres
) -> None:
    """The recovery pass abandons a saga whose step outlasts its stale threshold while the
    step runs. The step's `in_progress` checkpoint replaces that in ClickHouse, and under
    Postgres the ledger row then reopens; ClickHouse-only sends Postgres nothing."""
    calls: list[str] = []

    async def checkpoint(**kw):
        calls.append(f"checkpoint:{kw['status']}:{kw['steps_completed']}")

    async def reopen(org, erasure_id):
        calls.append(f"reopen:{org}/{erasure_id}")

    async def step():
        calls.append("abandoned meanwhile")
        return 1

    monkeypatch.setattr(h.pg, "enabled", lambda: postgres)
    monkeypatch.setattr(h, "checkpoint", checkpoint)
    monkeypatch.setattr(h.erasure_pg_ledger, "reopen", reopen)
    await h._do_step(
        step_name="memory.tombstone",
        step_fn=step,
        completed=set(),
        row={"org": "o", "id": "e1"},  # type: ignore[typeddict-item]
    )
    assert calls == [
        "abandoned meanwhile",
        "checkpoint:in_progress:['memory.tombstone']",
        *(["reopen:o/e1"] if postgres else []),
    ]


async def test_a_resume_without_residue_keeps_every_checkpointed_step(monkeypatch) -> None:
    done = {"memory.tombstone", "memory_chunks.tombstone"}
    _out, seen = await _drive(monkeypatch, previously_completed=done, residue=None)
    assert seen["completed_at_entry"] == done
    _out, seen = await _drive(monkeypatch, previously_completed=done, residue='{"loom.memory": 0}')
    assert seen["completed_at_entry"] == done


async def test_the_recovery_worker_hands_the_ledgers_residue_to_the_saga(monkeypatch) -> None:
    from server.erasure.workers import recovery as w

    seen: dict[str, Any] = {}

    async def fake_run_saga(
        *, input, row, erasure_id, requested_at, previously_completed, residue=None
    ):
        seen["residue"] = residue
        seen["previously_completed"] = set(previously_completed)
        seen["actor"] = row["actor"]
        return SimpleNamespace(
            status="completed", failure_reason="", steps_completed=[], residue_count=0
        )

    monkeypatch.setattr(h, "run_saga", fake_run_saga)
    monkeypatch.setattr(w.audit, "emit", _async_noop)
    row = {
        "id": "e9",
        "org": "o",
        "scope_type": "namespace_list",
        "scope_value": '{"namespaces": ["lme-1"], "purge": true}',
        "requester": "t",
        "actor": "human:t",
        "urgency": "normal",
        "purge": True,
        "attempts": 1,
        "steps_completed": ["memory_chunks.tombstone"],
        "requested_at": _now(),
        "failure_reason": "verify.residue: …",
        "residue": json.dumps(_OPERATOR_RESIDUE),
    }
    result = w.RecoveryResult()
    await w._recover_one(row=row, cfg=w.RecoveryConfig(), result=result)
    assert seen["residue"] == json.dumps(_OPERATOR_RESIDUE)
    assert seen["previously_completed"] == {"memory_chunks.tombstone"}
    assert result.completed == 1
    assert seen["actor"] == "human:t"  # the ledger's actor, carried into the resumed run


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_the_recovery_worker_reopens_what_an_older_builds_saga_stamped(
    monkeypatch, scope_type
) -> None:
    """A row that records `purge` false is an older build's saga that tombstoned: its
    finished steps that own a table it stamped run again in the first attempt, which
    would otherwise fail its census on their tombstones and spend an attempt."""
    from server.erasure.store import stamped
    from server.erasure.workers import recovery as w

    seen: dict[str, Any] = {}

    async def fake_run_saga(**kw):
        seen["previously_completed"] = set(kw["previously_completed"])
        return SimpleNamespace(
            status="completed", failure_reason="", steps_completed=[], residue_count=0
        )

    monkeypatch.setattr(h, "run_saga", fake_run_saga)
    monkeypatch.setattr(w.audit, "emit", _async_noop)
    owners = stamped.owner_steps(scope_type)
    done = sorted(owners) + ["code_links.delete", "graph_links.delete"]
    row = {
        "id": "e9",
        "org": "o",
        "scope_type": scope_type,
        "scope_value": "lme-1",
        "requester": "t",
        "actor": "human:t",
        "urgency": "normal",
        "purge": False,
        "attempts": 1,
        "steps_completed": done,
        "requested_at": _now(),
        "failure_reason": "",
        "residue": "",
    }
    await w._recover_one(row=row, cfg=w.RecoveryConfig(), result=w.RecoveryResult())
    assert seen["previously_completed"] == {"code_links.delete", "graph_links.delete"}
    assert "memory.tombstone" in owners or "memory.retire" in owners
    # a row this build wrote keeps its checkpoint
    row["purge"] = True
    await w._recover_one(row=row, cfg=w.RecoveryConfig(), result=w.RecoveryResult())
    assert seen["previously_completed"] == set(done)


@pytest.mark.parametrize(
    ("reason", "resumes_abandoned"),
    [("verify.residue: …", False), ("max_attempts (5) exceeded; last: verify.residue: …", True)],
)
async def test_the_cli_resume_reopens_from_the_fresh_census_and_reports_what_ran(
    monkeypatch, capsys, reason, resumes_abandoned
) -> None:
    from server.cli import hygiene

    seen: dict[str, Any] = {}
    row = {
        "id": "e9",
        "org": "o",
        "scope_type": "namespace_list",
        "scope_value": '{"namespaces": ["lme-1"], "purge": true, "external": false}',
        "requester": "t",
        "actor": "human:t",
        "urgency": "normal",
        "attempts": 6,
        "requested_at": _now(),
        "failure_reason": reason,
        "steps_completed": [
            "memory.tombstone",
            "memory_chunks.tombstone",
            "source_links.tombstone",
            "summaries.tombstone",
        ],
        "residue": "",
        "residue_count": 0,
        "verified_at": None,
    }

    async def fake_list(*, org=None, ch=None):
        return [row]

    async def fake_census(org, st, sv, *, ch=None, spellings=()):
        return dict(_OPERATOR_RESIDUE)

    async def fake_counts(*, ch=None):
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    async def fake_run_saga(
        *,
        input,
        row,
        erasure_id,
        requested_at,
        previously_completed,
        residue=None,
        resumes_abandoned,
    ):
        seen["previously_completed"] = set(previously_completed)
        seen["residue"] = residue
        seen["actor"] = row["actor"]
        seen["resumes_abandoned"] = resumes_abandoned
        steps = [
            SimpleNamespace(
                step="memory.tombstone", rows_affected=0, notes="skipped (resumed from checkpoint)"
            ),
            SimpleNamespace(step="memory_chunks.tombstone", rows_affected=176246, notes=""),
            SimpleNamespace(step="source_links.tombstone", rows_affected=2267058, notes=""),
            SimpleNamespace(step="summaries.tombstone", rows_affected=9058, notes=""),
            SimpleNamespace(step="verify.residue", rows_affected=0, notes=""),
        ]
        return SimpleNamespace(
            status="completed",
            steps=steps,
            residue_count=0,
            residue={},
            verified_at=_now(),
            failure_reason="",
            steps_completed=[],
        )

    monkeypatch.setattr(erasure_ledger, "list_failed_requests", fake_list)
    monkeypatch.setattr(erasure_census, "residue_census", fake_census)
    monkeypatch.setattr(erasure_census, "table_residue", fake_census)
    monkeypatch.setattr(erasure_health, "integrity_counts", fake_counts)
    monkeypatch.setattr(h, "run_saga", fake_run_saga)
    args = argparse.Namespace(
        org="o",
        id=None,
        resume=True,
        skip_external=True,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="t",
        purge=False,
        completed_since=None,
    )
    assert await hygiene._re_verify_run(object(), args) == 0
    # an abandoned saga's row reads `in_progress` before any step of the run
    assert seen["resumes_abandoned"] is resumes_abandoned
    # the checkpoint as the ledger holds it, and the fresh census, which reopens the owners
    # of its tables in `run_saga`
    assert seen["previously_completed"] == set(row["steps_completed"])
    assert {t: n for t, n in seen["residue"].items() if n} == _OPERATOR_RESIDUE
    assert erasure_census.steps_to_reopen(seen["residue"], "namespace") == {
        "memory_chunks.tombstone",
        "source_links.tombstone",
        "summaries.tombstone",
    }
    assert seen["actor"] == "human:t"  # the ledger's actor, carried into the resumed run
    text = capsys.readouterr().out
    assert '"source_links.tombstone": 2267058' in text and "skipped=1 ran=4" in text


async def test_the_cli_resume_also_reopens_what_the_ledgers_census_found(monkeypatch) -> None:
    """A store the fresh census could not read keeps the ledger's counts for its tables."""
    from server.cli import hygiene

    seen: dict[str, Any] = {}
    row = {
        "id": "e9",
        "org": "o",
        "scope_type": "namespace",
        "scope_value": "lme-1",
        "requester": "t",
        "actor": "human:t",
        "urgency": "normal",
        "attempts": 6,
        "requested_at": _now(),
        "failure_reason": "verify.residue: …",
        "steps_completed": ["memory.tombstone", "pg_memory.delete"],
        "residue": json.dumps({"pg:memory_current": 2, "loom.memory": 0}),
    }

    async def fake_list(*, org=None, ch=None):
        return [row]

    async def fake_census(org, st, sv, *, ch=None, spellings=()):
        return {"loom.memory": 3, "loom.shared": 0}, {"postgres": ConnectionError("down")}

    async def fake_run_saga(**kw):
        seen["residue"] = kw["residue"]
        return SimpleNamespace(
            status="completed", steps=[], residue_count=0, residue={}, failure_reason=""
        )

    async def fake_counts(*, ch=None):
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    monkeypatch.setattr(erasure_ledger, "list_failed_requests", fake_list)
    monkeypatch.setattr(erasure_census, "evidence_census", fake_census)
    monkeypatch.setattr(erasure_health, "integrity_counts", fake_counts)
    monkeypatch.setattr(h, "run_saga", fake_run_saga)
    args = argparse.Namespace(
        org="o",
        id=None,
        resume=True,
        skip_external=False,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="t",
        purge=False,
        completed_since=None,
    )
    assert await hygiene._re_verify_run(object(), args) == 0
    assert seen["residue"] == {"pg:memory_current": 2, "loom.memory": 3, "loom.shared": 0}


def test_the_stuck_scan_selects_the_residue_column() -> None:
    import inspect

    src = inspect.getsource(erasure_ledger.list_stuck_in_progress)
    assert "failure_reason, residue" in src


@pytest.mark.parametrize("scope", ["namespace", "user_id"])
def test_census_tables_and_step_owner_tables_are_the_same_set(scope) -> None:
    assert set(erasure_census.census_tables(scope)) == set(
        sum(erasure_census.step_owners(scope).values(), ())
    )


def test_a_ledger_row_resumes_as_the_request_it_records() -> None:
    row = {
        "org": "o",
        "scope_type": "namespace",
        "scope_value": "ns",
        "requester": "t",
        "actor": "human:t",
        "urgency": "",
    }
    inp = h.input_from_ledger_row(row)
    assert (inp.org, inp.scope_type, inp.scope_value, inp.requester) == (
        "o",
        "namespace",
        "ns",
        "t",
    )
    assert inp.urgency == "normal" and inp.purge is False and inp.external is True


async def test_a_ledger_row_that_no_longer_validates_is_counted_and_never_runs(monkeypatch) -> None:
    from server.erasure.workers import recovery as w

    ran: list[str] = []

    async def fake_run_saga(**kw):
        ran.append(kw["erasure_id"])

    monkeypatch.setattr(h, "run_saga", fake_run_saga)
    row = {
        "id": "e10",
        "org": "o",
        "scope_type": "namespace_list",
        "scope_value": "not json",
        "requester": "t",
        "actor": "human:t",
        "urgency": "normal",
        "attempts": 1,
        "steps_completed": [],
        "requested_at": _now(),
        "failure_reason": "",
    }
    result = w.RecoveryResult()
    await w._recover_one(row=row, cfg=w.RecoveryConfig(), result=result)
    assert ran == [] and result.completed == 0
    assert [e["erasure_id"] for e in result.errors] == ["e10"]
    assert "namespace_list scope_value" in result.errors[0]["error"]


async def test_a_resume_always_runs_the_census_again(monkeypatch) -> None:
    """A run that stopped between its census and the terminal row left no census on the
    ledger: a resume that skipped `verify.residue` would complete without one."""
    done = {"memory.tombstone", "verify.residue"}
    out, seen = await _drive(monkeypatch, previously_completed=done, residue=None)
    assert seen["completed_at_entry"] == {"memory.tombstone"}
    assert (
        out.census == {"provider_rebuild_copies": 0}
        and out.verified_at is not None
        and out.purge is True
    )


def _speaker_row() -> dict[str, Any]:
    """A failed speaker saga's ledger row: its stored scope, ticket id and counts."""
    from server.erasure.domain import scopes
    from tests.unit import speaker_world as sw

    value = scopes.hash_speaker_scope(
        sw.ORG,
        scopes.parse_speaker_scope(json.dumps(sw.request())),
        preview_sha256="0" * 64,
        narrowed={},
        decisions_reach="scope",
    )
    return {
        "id": sw.ERASURE_ID,
        "org": sw.ORG,
        "scope_type": "speaker",
        "scope_value": value,
        "requester": "ops@acme.com",
        "actor": "human:ada",
        "urgency": "normal",
        "attempts": 2,
        "requested_at": _now(),
        "failure_reason": "verify.residue: …",
        "steps_completed": [
            "speaker.suppress",
            "speaker.decisions",
            "speaker.rewrite",
            "speaker.purge_versions",
        ],
        "residue": json.dumps({"decisions:loom.memory": 2}),
        "reference": "T-1",
        "detail": json.dumps({"counts": {"documents_rewritten": 3}}),
    }


def _speaker_census(monkeypatch, residue: dict[str, int]) -> list[dict[str, Any]]:
    """The speaker saga's own census answering `residue`; the `run_saga` calls made."""
    from server.erasure.app import speaker_saga

    ran: list[dict[str, Any]] = []

    async def start_run(org, erasure_id, scope_value, row):
        return SimpleNamespace(org=org, erasure_id=erasure_id)

    async def speaker_residue(run):
        return dict(residue)

    async def run_saga(**kw):
        ran.append(kw)
        return SimpleNamespace(status="completed", residue_count=0, residue={})

    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    monkeypatch.setattr(speaker_saga, "speaker_residue", speaker_residue)
    monkeypatch.setattr(h, "run_saga", run_saga)
    return ran


async def test_a_speaker_re_verify_reports_its_own_census_and_runs_nothing(
    monkeypatch, capsys
) -> None:
    from server.cli import hygiene

    ran = _speaker_census(monkeypatch, {"loom.discussion_turns": 2})
    assert await hygiene._re_verify_speaker(_speaker_row(), resume=False) == 1
    assert '"loom.discussion_turns": 2' in capsys.readouterr().out
    ran += _speaker_census(monkeypatch, {})
    assert await hygiene._re_verify_speaker(_speaker_row(), resume=False) == 0
    assert ran == []


async def test_a_speaker_resume_reopens_both_censuses_and_keeps_its_reference_and_counts(
    monkeypatch,
) -> None:
    """The fresh census reopens what owns its keys, the ledger's census what owns its
    own; the resumed row keeps the ticket id and the saga's counts, so its next
    checkpoint blanks neither."""
    from server.cli import hygiene

    row = _speaker_row()
    ran = _speaker_census(monkeypatch, {"versions:loom.documents": 1})
    assert await hygiene._re_verify_speaker(row, resume=True) == 0
    [kw] = ran
    assert kw["previously_completed"] == {"speaker.suppress", "speaker.rewrite"}
    assert (kw["row"]["reference"], kw["row"]["detail"]) == (row["reference"], row["detail"])
    assert (kw["row"]["attempts"], kw["row"]["actor"]) == (3, "human:ada")
    assert kw["input"].scope_value == row["scope_value"] and kw["input"].reference == "T-1"
