"""run.revision_runs: the handler over a scripted client.

Two reads of the item's range of the read record: its served pairs, then the exact
counts of the listed entries. When a listed entry was read under a run, two more: the
tally of its run labels against the run rows of the namespaces read, then the rows of
the runs the tally lists. The answer is whole or the call fails, and it carries no
content hash and no reader.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import server.core.ch as ch_core
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.tasks.api.models_revision import RunRevisionRunsInput, RunRevisionRunsOutput
from server.tasks.domain.revision_outcomes import PAIR_CAP, RUNS_LISTED
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL
from tests.unit.test_run_ledger import _FakeCH

NOW = datetime(2026, 6, 1, 9, 30, 15)
T0 = datetime(2026, 5, 20, 8, 0, 0)
V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
H1 = "a" * 64
H2 = "b" * 64


@pytest.fixture
def env():
    from server.tasks.app import revision_runs as h

    fake = _FakeCH()
    # The caller administers nothing here, so no problem report is read.
    no_reports = AsyncMock(return_value=None)
    with (
        patch.object(h, "get_client", return_value=fake),
        patch.object(h, "_now", lambda: NOW),
        patch.object(h.reports_app, "reports_on_item", no_reports),
    ):
        yield fake, h


def _pair(version: int, sha256: str, at: int, receipts: int = 1) -> dict[str, Any]:
    return {
        "version": version,
        "content_sha256": sha256,
        "receipts": receipts,
        "last_served": T0 + timedelta(seconds=at),
    }


def _counted(rev: int, **changed: Any) -> dict[str, Any]:
    row = {
        "rev": rev,
        "receipts": 2,
        "unlabelled": 0,
        "runs": 1,
        "session_runs": 0,
        "readers": 1,
        "first_served": T0,
        "last_served": T0 + timedelta(seconds=30),
    }
    return {**row, **changed}


def _tallied(rev: int, **changed: Any) -> dict[str, Any]:
    """One row of the run tally: a revision with one readable run that is not graded."""
    row = {
        "rev": rev,
        "runs": 1,
        "readable": 1,
        "elsewhere": 0,
        "ambiguous": 0,
        "passed": 0,
        "failed": 0,
        "ungraded": 1,
        "reported": 0,
        "retrieved_only": 1,
        "reliance_unknown": 0,
        "listed": ["run-a"],
    }
    return {**row, **changed}


def _stored(run_id: str, namespace: str = "n", **changed: Any) -> dict[str, Any]:
    """One run row as the read by id returns it."""
    row = {
        "namespace": namespace,
        "run_id": run_id,
        "status": "completed",
        "grade": "",
        "grade_source": "",
        "graded_at": None,
        "duration_ms": 1200,
        "names_key": 0,
    }
    return {**row, **changed}


def _call(h: Any, **fields: Any) -> RunRevisionRunsOutput:
    body = {"org": "o", "namespace": "n", "key": "metric/active-users", **fields}
    return asyncio.run(h.handle_run_revision_runs(RunRevisionRunsInput(**body)))


def test_the_two_reads_bind_the_item_the_window_and_the_listed_pairs(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10), _pair(V1, "", at=5)])
    fake.all.append([_counted(1, receipts=4, runs=2, readers=2), _counted(2, unlabelled=1)])
    fake.all.append([_tallied(1, runs=2, readable=0, elsewhere=2, ungraded=0, listed=[])])

    out = _call(h)

    (_, pairs_sql, pairs_params), (_, counts_sql, counts_params), _ = fake.calls
    item = {
        "org": "o",
        "ns": "n",
        "kind": "memory",
        "key": "metric/active-users",
        "since": datetime(2026, 5, 2, 9, 30, 15),
        "until": NOW,
        "inspectors": list(INSPECTOR_CONSUMERS),
    }
    assert pairs_params == {**item, "lim": PAIR_CAP + 1}
    assert counts_params == {
        **item,
        # The newest served entry first; a hashless read of a listed version rides with it.
        "pairs": [(V2, H2), (V1, H1), (V1, "")],
        "revs": [1, 2, 2],
        "session_form": SESSION_RUN_ID_SQL,
    }
    where = (
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
        " AND item_key = {key:String} AND ts >= {since:DateTime} AND ts < {until:DateTime}"
        " AND consumer NOT IN {inspectors:Array(String)}"
    )
    for sql in (pairs_sql, counts_sql):
        assert "FROM loom.read_receipts" in sql and where in sql and "FINAL" not in sql
    assert out.found is True and out.truncated is False and out.revisions_total == 2
    assert (out.since, out.until) == ("2026-05-02T09:30:15.000Z", "2026-06-01T09:30:15.000Z")
    newer, older = out.revisions
    assert (newer.versions, newer.receipts, newer.runs, newer.readers) == ([str(V2)], 4, 2, 2)
    assert (older.versions, older.unlabelled_receipts) == ([str(V1)], 1)
    assert newer.written_at == "2026-05-28T20:26:40.000Z"
    assert newer.statement.startswith("Written 2026-05-28T20:26:40.000Z. The record holds 4 reads")
    assert out.statement == (
        "The record holds reads of 2 revisions of this memory from"
        " 2026-05-02T09:30:15.000Z to 2026-06-01T09:30:15.000Z."
    )


def test_the_answer_has_no_hash_and_no_reader(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10), _pair(0, H2, at=5)])
    fake.all.append([_counted(1), _counted(2)])

    out = _call(h)

    text = out.model_dump_json()
    assert H1 not in text and H2 not in text
    named = {"actor", "token_id", "agent", "user_id", "session_id", "request_id", "run_id"}
    hashes = {"sha256", "content_sha256", "hash"}
    for model in (RunRevisionRunsOutput, type(out.revisions[0])):
        assert not (set(model.model_fields) & (named | hashes)), model.__name__
    # The hash still tells the two contents apart.
    assert [r.comparable for r in out.revisions] == [True, False]


def test_clickhouse_refusing_the_second_statement_is_a_typed_503_and_no_partial_answer(
    env,
) -> None:
    """The first read listed a revision; the second, which counts it, is refused. An
    answer built from the first alone would print the revision with zero reads."""
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    answered = fake.query_all
    seen: list[str] = []

    async def refusing_the_second(sql, params=None):
        seen.append(sql)
        if len(seen) == 2:
            raise BackendUnavailableError("ClickHouse refused the read; retry")
        return await answered(sql, params)

    fake.query_all = refusing_the_second

    with pytest.raises(BackendUnavailableError) as refused:
        _call(h)

    assert refused.value.status_code == 503
    assert len(seen) == 2


@pytest.mark.parametrize("failing", [3, 4], ids=["the_tally", "the_rows_by_id"])
def test_a_failed_read_of_the_run_rows_fails_the_call(env, failing: int) -> None:
    """The record listed a revision that a run read; a read of the run rows is refused.
    An answer built without it would print the revision's runs with zero grades."""
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([_counted(1)])
    fake.all.append([_tallied(1, passed=1, ungraded=0)])
    answered = fake.query_all
    seen: list[str] = []

    async def refusing(sql, params=None):
        seen.append(sql)
        if len(seen) == failing:
            raise BackendUnavailableError("ClickHouse refused the read; retry")
        return await answered(sql, params)

    fake.query_all = refusing

    with pytest.raises(BackendUnavailableError) as refused:
        _call(h)

    assert refused.value.status_code == 503
    assert len(seen) == failing


def test_the_run_reads_bind_the_named_namespaces_and_the_listed_labels(env) -> None:
    """Fails when the run rows are read outside the namespaces the check returned, when
    the tally numbers its revisions otherwise than the counts, or when the read by id
    takes a label the tally did not list."""
    fake, h = env
    graded = datetime(2026, 5, 21, 9, 0, 0)
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_counted(1, runs=3), _counted(2)])
    fake.all.append(
        [
            _tallied(
                1,
                runs=4,
                readable=2,
                elsewhere=1,
                ambiguous=1,
                passed=1,
                failed=1,
                ungraded=0,
                reported=1,
                retrieved_only=0,
                reliance_unknown=1,
                listed=["run-c", "run-b"],
            ),
            _tallied(2, failed=1, ungraded=0, listed=["run-b"]),
        ]
    )
    fake.all.append(
        [
            _stored("run-b", grade="fail", grade_source="ci", graded_at=graded, names_key=1),
            _stored("run-c", "alice-home", grade="pass", grade_source="human", graded_at=graded),
        ]
    )
    asked: list[tuple[str, str, list[str]]] = []

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        asked.append((org, namespace, names))
        return [namespace, "alice-home"]

    with patch.object(h, "readable_namespaces", readable):
        out = _call(h, run_namespaces=["@me"])

    assert asked == [("o", "n", ["@me"])]
    _, (_, _, counts_params), (_, tally_sql, tally_params), (_, rows_sql, rows_params) = fake.calls
    assert tally_params == {**counts_params, "nss": ["n", "alice-home"], "listed": RUNS_LISTED}
    assert rows_params == {
        "org": "o",
        "nss": ["n", "alice-home"],
        "key": "metric/active-users",
        "ids": ["run-b", "run-c"],
    }
    for sql in (tally_sql, rows_sql):
        assert "FROM loom.agent_runs FINAL" in sql
        assert "WHERE org = {org:String} AND namespace IN {nss:Array(String)}" in sql
    newer, older = out.revisions
    # `runs` is the tally's: the three sums are of one statement.
    assert (newer.runs, newer.runs_readable, newer.runs_elsewhere, newer.runs_ambiguous) == (
        4,
        2,
        1,
        1,
    )
    assert newer.grades == {"pass": 1, "fail": 1, "ungraded": 0}
    assert (newer.reported, newer.retrieved_only, newer.reliance_unknown) == (1, 0, 1)
    assert newer.flags == []
    assert [run.model_dump() for run in newer.runs_listed] == [
        {
            "namespace": "alice-home",
            "run_id": "run-c",
            "status": "completed",
            "grade": "pass",
            "grade_source": "human",
            "graded_at": "2026-05-21T09:00:00.000Z",
            "duration_ms": 1200,
            "reported": None,
        },
        {
            "namespace": "n",
            "run_id": "run-b",
            "status": "completed",
            "grade": "fail",
            "grade_source": "ci",
            "graded_at": "2026-05-21T09:00:00.000Z",
            "duration_ms": 1200,
            "reported": True,
        },
    ]
    assert [run.run_id for run in older.runs_listed] == ["run-b"]
    assert newer.statement.endswith(
        " 4 runs read it. 2 runs can be read here: 1 graded pass, 1 graded fail, 0 not graded."
        " Of the runs stored in its namespace, 1 reported relying on it and 0 did not."
        " 1 run stored in another namespace cannot report it: a report names keys of the"
        " run's own namespace."
        " 1 run is not shown: its row is in a namespace this call did not read, was erased,"
        " or was never opened."
        " 1 run label matched a run in more than one namespace read and took no grade."
    )


def test_a_run_namespace_the_caller_may_not_read_refuses_the_call_before_any_read(env) -> None:
    fake, h = env

    async def refusing(org: str, namespace: str, names: list[str]) -> list[str]:
        raise AuthInsufficientError("viewer on alice-home is required")

    with patch.object(h, "readable_namespaces", refusing), pytest.raises(AuthInsufficientError):
        _call(h, run_namespaces=["alice-home"])

    assert fake.calls == []


def test_an_entry_no_run_read_makes_no_read_of_the_run_rows(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([_counted(1, runs=0, unlabelled=2)])

    out = _call(h)

    assert len(fake.calls) == 2
    [revision] = out.revisions
    assert (revision.runs, revision.runs_readable, revision.runs_elsewhere) == (0, 0, 0)
    assert revision.grades == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (revision.reported, revision.retrieved_only, revision.reliance_unknown) == (0, 0, 0)
    assert (revision.runs_ambiguous, revision.flags, revision.runs_listed) == (0, [], [])


def test_a_document_has_no_reliance_counts(env) -> None:
    fake, h = env
    fake.all.append([_pair(3, H1, at=10)])
    fake.all.append([_counted(1)])
    fake.all.append([_tallied(1, failed=1, ungraded=0)])
    fake.all.append([_stored("run-a", grade="fail", names_key=1)])

    [revision] = _call(h, kind="document", key="docs://guide").revisions

    assert (revision.runs_readable, revision.grades["fail"]) == (1, 1)
    assert (revision.reported, revision.retrieved_only, revision.reliance_unknown) == (
        None,
        None,
        None,
    )
    assert [run.reported for run in revision.runs_listed] == [None]


def test_a_listed_run_whose_row_is_gone_at_the_read_by_id_is_left_out(env) -> None:
    """A run row can be erased between the tally and the read by id. Fails on an error,
    or on a listed run with no row behind it."""
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([_counted(1, runs=2)])
    fake.all.append([_tallied(1, runs=2, readable=2, ungraded=2, listed=["run-b", "run-a"])])
    fake.all.append([_stored("run-a")])

    [revision] = _call(h).revisions

    assert [run.run_id for run in revision.runs_listed] == ["run-a"]


def test_two_failed_runs_raise_the_flag_with_its_title(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([_counted(1, runs=2)])
    fake.all.append([_tallied(1, runs=2, readable=2, failed=2, ungraded=0, listed=[])])

    [revision] = _call(h).revisions

    title = "2 or more runs that read this revision were graded fail"
    assert [flag.model_dump() for flag in revision.flags] == [
        {"code": "repeated_failures", "title": title}
    ]
    assert revision.statement.endswith(f" {title}.")


def test_clickhouse_refusing_the_first_statement_fails_the_call(env) -> None:
    fake, h = env

    async def refusing(sql, params=None):
        raise BackendUnavailableError("ClickHouse refused the read; retry")

    fake.query_all = refusing

    # Never `found: false`: that would say the item was not served.
    with pytest.raises(BackendUnavailableError):
        _call(h)


def test_no_served_pair_reads_once_and_is_not_found(env) -> None:
    fake, h = env

    out = _call(h, kind="document", key="docs://guide")

    assert [kind for kind, _, _ in fake.calls] == ["all"]
    assert (out.found, out.revisions, out.revisions_total, out.truncated) == (False, [], 0, False)
    assert (out.kind, out.key) == ("document", "docs://guide")
    assert out.statement.startswith("No served read of this document is on record from ")


def test_a_listed_entry_with_no_counted_row_is_left_out(env) -> None:
    """Receipts can expire or be erased between the two reads. The entry they held has
    no row in the second: it is not listed with zeros, and with none left nothing is
    found."""
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_counted(2)])
    fake.all.append([_tallied(2)])
    fake.all.append([_stored("run-a")])
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([])

    one_left, none_left = _call(h), _call(h)

    assert [r.versions for r in one_left.revisions] == [[str(V1)]]
    assert (one_left.found, one_left.revisions_total) == (True, 1)
    assert (none_left.found, none_left.revisions, none_left.revisions_total) == (False, [], 0)
    assert none_left.statement.startswith("No served read of this memory is on record")


def test_more_entries_than_the_limit_lists_the_most_recently_served(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1 + n, f"{n:064x}", at=n) for n in range(5, 0, -1)])
    fake.all.append([_counted(1), _counted(2)])

    out = _call(h, limit=2)

    assert [r.versions for r in out.revisions] == [[str(V1 + 5)], [str(V1 + 4)]]
    assert (out.revisions_total, out.truncated) == (5, True)
    assert out.statement.endswith("The 2 served most recently are listed.")
    # Only the listed entries are counted.
    assert fake.calls[-1][2]["revs"] == [1, 2]


def test_more_pairs_than_the_cap_are_cut_and_the_total_is_not_known(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1 + n, f"{n:064x}", at=PAIR_CAP - n) for n in range(PAIR_CAP + 1)])
    fake.all.append([_counted(1)])

    out = _call(h, limit=1)

    assert (out.found, out.truncated, out.revisions_total) == (True, True, None)
    assert "the oldest are left out and the total is not known" in out.statement
    # The pair past the cap, the oldest served, is in no entry.
    assert fake.calls[-1][2]["pairs"] == [(V1, f"{0:064x}")]


def test_every_read_runs_under_the_caller_shaped_ceilings_and_says_what_narrows_it(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    shaped: list[tuple[bool, str]] = []
    answered = fake.query_all

    async def watching(sql, params=None):
        shaped.append((ch_core.caller_shaped_var.get(), ch_core._narrow_var.get()))
        return await answered(sql, params)

    fake.query_all = watching
    fake.all.append([_counted(1)])
    fake.all.append([_tallied(1)])
    fake.all.append([_stored("run-a")])
    _call(h)
    runs = "fewer run namespaces or a shorter window"
    assert shaped == [
        (True, "a shorter window"),
        (True, "a shorter window"),
        (True, runs),
        (True, runs),
    ]

    over = RuntimeError(
        "Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting)"
        " exceeded, max rows: 1.00 thousand, current rows: 8.19 thousand. (TOO_MANY_ROWS)"
    )

    async def capped(sql, params=None):
        ch_core._raise_if_caller_cap(over)
        raise over

    fake.query_all = capped
    with pytest.raises(ValidationError) as refused:
        _call(h)
    assert str(refused.value).endswith("narrow it (a shorter window)")


@pytest.mark.parametrize(
    ("window", "message"),
    [
        (
            {"since": "2026-05-30T00:00:00Z", "until": "2026-05-30T00:00:00Z"},
            "since must be before until and before now",
        ),
        ({"since": "2026-06-02T00:00:00Z"}, "since must be before until and before now"),
        (
            {"since": "2025-11-01T00:00:00Z"},
            "the window spans at most 190 days, as long as a read receipt is kept; shorten it",
        ),
    ],
    ids=["empty", "after_now", "too_long"],
)
def test_a_refused_window_is_a_validation_error_and_reads_nothing(
    env, window: dict[str, str], message: str
) -> None:
    fake, h = env

    with pytest.raises(ValidationError) as refused:
        _call(h, **window)

    assert str(refused.value) == message
    assert fake.calls == []


def test_the_op_is_viewer_read_only_experimental_unlisted_and_refused_to_narrowed_tokens() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.operations.dashboard import NOT_IN_DASHBOARD
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all

    op = OPERATIONS_BY_NAME["run.revision_runs"]
    assert op.required_role == Role.VIEWER and op.read_only and op.idempotent and not op.audit
    assert op.maturity == "experimental"
    # Callable by name through `loom_op`, in no listing.
    assert not listed_under_all(op) and op.name not in _MCP_HIDDEN_OPS
    # An item's receipts count reads other users made: a narrowed token is refused.
    assert not honours_read_scope(op.name)
    # The dashboard's Served revisions section reads it.
    assert op.name not in NOT_IN_DASHBOARD
