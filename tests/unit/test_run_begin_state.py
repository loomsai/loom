"""The live-state rows run.begin and run.complete write beside the run row: a begin
carries what is stored (a re-begin is a retry) and sets the run's state only for its own
person, a close closes the state, and each takes the version the version rule gives it. A
close stores the checks it reports before it writes anything else, and one past the run's
limit of checks, or whose checks fail to land, writes nothing else."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch import sequential_reads_active
from server.core.errors import RunChecksLimitError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import blacklist_guard
from server.observability import degradations
from server.tasks.api.models_run import CheckIn, RunBeginInput, RunCompleteInput
from server.tasks.app import run as h
from server.tasks.app import run_progress
from server.tasks.domain.run_states import MAX_SIGNAL_GAP, RUN_CHECKS_MAX
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.test_run_ledger import _run_row

ANA, ANA_ALIAS, BEN = "human:ana@x.io", "human:ana", "human:ben@x.io"
START = datetime(2030, 1, 1, 9, 0, 0)
TASK = str(uuid.uuid4())
SESSION_RUN = "mcp-" + "0" * 40


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ana begins, and `human:ana` is her other spelling."""

    async def spellings(org: str) -> list[str]:
        return [ANA, ANA_ALIAS]

    monkeypatch.setattr(run_progress, "label_actor", lambda: ANA)
    monkeypatch.setattr(run_progress, "own_actor_spellings", spellings)


def _stored(**over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
        "run_id": "r1",
        "actor": ANA_ALIAS,  # the first begin's spelling of Ana
        "client": "claude-code",
        "repo_id": "e1dcaa3496",
        "repo_name": "acme/api",
        "branch": "main",
        "task_id": TASK,
        "task_inbox": "triage",
        "status": "completed",
        "presence": "on",
        "turn_open": False,
        "turn_changed_at": START,
        "waiting": "permission",
        "waiting_since": START,
        "signal_seq": 4_000,
        "live_signal_at": START,
        "last_activity_at": START,
        "doing": "reviewing",
        "last_action": "ran pytest",
        "started_at": START,
        "version": 10,
        **over,
    }


def _install(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any] | None) -> RecordingCH:
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.run_state FINAL", [state] if state else [])
    ch.on("FROM loom.agent_runs FINAL", [_run_row()])
    ch.install(monkeypatch, "server.tasks.app.run", "server.tasks.app.run_progress")
    return ch


def _begin(**body: Any) -> Any:
    return asyncio.run(
        h.handle_run_begin(
            RunBeginInput(
                org="o", namespace="n", agent="claude", goal="fix CI", run_id="r1", **body
            )
        )
    )


def test_a_begin_writes_the_runs_state_with_every_field(monkeypatch: pytest.MonkeyPatch) -> None:
    async def inbox(org: str, task_id: str) -> str:
        return "triage" if task_id == TASK else ""

    monkeypatch.setattr(run_progress, "task_inbox_of", inbox)
    ch = _install(monkeypatch, None)
    before = time.time_ns()
    _begin(
        repo="github.com/acme/api",
        branch="fix/ci",
        head_sha="ABC123",
        base_commit="def456",
        task_id=TASK,
        presence="off",
        environment="claude-code",
    )
    (row,) = ch.inserted("run_state")
    assert {k: row[k] for k in ("repo_id", "repo_name", "branch", "head_sha", "base_commit")} == {
        "repo_id": "e1dcaa3496",
        "repo_name": "acme/api",
        "branch": "fix/ci",
        "head_sha": "abc123",
        "base_commit": "def456",
    }
    assert (row["task_id"], row["task_inbox"], row["presence"]) == (TASK, "triage", "off")
    assert (row["actor"], row["client"], row["status"]) == (ANA, "claude-code", "active")
    assert row["live_signal_at"] is None and row["turn_open"] is None
    assert row["version"] >= before, "a begin takes the clock"
    assert (row["agent"], row["session_id"]) == ("claude", "s1"), "the run row's identity"


def test_a_begin_reads_the_task_after_the_stored_state_and_outside_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the state read, which the new version is computed from, is sequentially
    consistent; the task read and its grant checks are not, and start once the stored row
    says the task changed."""
    reads: list[tuple[str, bool]] = []

    async def fetch_state(ch: Any, org: str, ns: str, run_id: str) -> dict[str, Any]:
        reads.append(("state", sequential_reads_active()))
        return _stored(task_id="T-1", task_inbox="")

    async def inbox(org: str, task_id: str) -> str:
        reads.append(("inbox", sequential_reads_active()))
        return "triage"

    ch = _install(monkeypatch, None)
    monkeypatch.setattr(run_progress.state_store, "fetch_state", fetch_state)
    monkeypatch.setattr(run_progress, "task_inbox_of", inbox)
    _begin(task_id=TASK)
    assert ch.inserted("run_state")[0]["task_inbox"] == "triage"
    assert reads == [("state", True), ("inbox", False)]


@pytest.mark.parametrize(
    "repo",
    [
        "https://ci@corp.example:made-up@git.example/acme/api.git",
        "https://ci:made/up@git.example/acme/api.git",
        "\ufeffhttps://ci:made-up@git.example/acme/api.git",
    ],
    ids=["at-in-user", "raw-slash", "u+feff"],
)
def test_a_begin_files_a_url_with_user_info_under_the_repository_it_names(
    monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    """Fails when a run begun with a URL that holds user info is filed under another id
    than the URL without it derives, or stores a part of the user info as its name."""
    ch = _install(monkeypatch, None)
    _begin(repo=repo)
    (row,) = ch.inserted("run_state")
    assert (row["repo_id"], row["repo_name"]) == ("f838eeb29e", "acme/api")


@pytest.mark.parametrize(
    "repo",
    [
        "https:/made-up@git.example/acme/api",
        "ci:made/up/more@git.example/acme/api",
        "https://git.example/acme/api.git?name=made-up",
    ],
    ids=["at-in-the-name", "at-past-the-name", "query"],
)
def test_a_begin_stores_no_id_and_no_name_for_a_reference_that_names_no_repository(
    monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    """Fails when a run begun with a reference whose reduction holds an `@` or a `?` in
    a part stores an id or a name taken from it: with no repository of that name in the
    registry the run has no repository."""
    ch = _install(monkeypatch, None)
    _begin(repo=repo)
    (row,) = ch.inserted("run_state")
    assert (row["repo_id"], row["repo_name"]) == ("", "")


def test_a_re_begin_reads_neither_its_task_nor_its_repository_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored task is the one sent and the run has its repository: nothing to read."""
    resolved: list[str] = []

    async def resolve(org: str, ref: str) -> Any:
        resolved.append(ref)
        return run_progress.repo_ref.NO_REPO

    ch = _install(monkeypatch, _stored())
    monkeypatch.setattr(run_progress.repo_ref, "resolve", resolve)
    _begin(task_id=TASK, repo="acme/api")
    assert ch.statements("FROM loom.tasks") == [] and not any(resolved)
    (row,) = ch.inserted("run_state")
    assert (row["task_id"], row["task_inbox"]) == (TASK, "triage")


def test_a_known_repository_outlives_a_reference_that_resolves_to_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An `owner/name` while the registry cannot be read resolves to no id: the run keeps
    the repository it has, as a report does, and takes one only while it has none."""

    async def unread(org: str, ref: str) -> Any:
        return run_progress.repo_ref.RepoRef("", "acme/api")

    resolve = run_progress.repo_ref.resolve
    monkeypatch.setattr(run_progress.repo_ref, "resolve", unread)
    ch = _install(monkeypatch, _stored())
    _begin(repo="acme/api")
    (row,) = ch.inserted("run_state")
    assert (row["repo_id"], row["repo_name"]) == ("e1dcaa3496", "acme/api")

    monkeypatch.setattr(run_progress.repo_ref, "resolve", resolve)
    ch = _install(monkeypatch, _stored(repo_id="", repo_name="acme/api"))
    _begin(repo="github.com/acme/api")
    (row,) = ch.inserted("run_state")
    assert (row["repo_id"], row["repo_name"]) == ("e1dcaa3496", "acme/api")


def test_a_new_run_reads_no_live_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server-made id has no run row before this begin, so no state row to carry: the
    state row takes the clock without a read."""
    ch = _install(monkeypatch, None)
    before = time.time_ns()
    out = asyncio.run(
        h.handle_run_begin(RunBeginInput(org="o", namespace="n", agent="claude", goal="fix CI"))
    )
    (row,) = ch.inserted("run_state")
    assert row["run_id"] == out.run_id and row["version"] >= before
    assert ch.statements("FROM loom.run_state") == []


def test_a_re_begin_carries_the_live_state_its_task_and_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _install(monkeypatch, _stored())
    _begin(environment="claude-code")
    (row,) = ch.inserted("run_state")
    carried = ("turn_open", "waiting", "waiting_since", "signal_seq", "live_signal_at", "doing")
    assert {k: row[k] for k in carried} == {k: _stored()[k] for k in carried}
    assert (row["repo_id"], row["branch"], row["task_id"], row["task_inbox"]) == (
        "e1dcaa3496",
        "main",
        TASK,
        "triage",
    )
    assert (row["actor"], row["status"], row["closed_at"]) == (ANA_ALIAS, "active", None)
    assert ch.statements("FROM loom.tasks") == [], "the task did not change"


def test_another_writers_re_begin_reopens_the_run_and_sets_none_of_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ben's run, closed, with presence off: Ana's begin under its id opens it again at the
    clock, and her presence, repository, branch, task and client leave Ben's as they were."""
    stored = _stored(actor=BEN, presence="off", head_sha="abc")
    ch = _install(monkeypatch, stored)
    before = time.time_ns()
    _begin(
        presence="on",
        repo="github.com/other/repo",
        branch="hijack",
        head_sha="ffff",
        task_id="T-9",
        environment="codex",
    )
    (row,) = ch.inserted("run_state")
    assert (row["status"], row["closed_at"], row["presence"]) == ("active", None, "off")
    assert row["version"] >= before
    kept = ("actor", "client", "repo_id", "repo_name", "branch", "head_sha", "task_id", "doing")
    assert {k: row[k] for k in kept} == {k: stored[k] for k in kept}


def test_a_begin_cleans_the_branch_and_the_task_id(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, None)
    _begin(branch="fix/\x1b[31mci", task_id="T-1\x07")
    (row,) = ch.inserted("run_state")
    assert (row["branch"], row["task_id"]) == ("fix/[31mci", "T-1")


def test_a_begin_without_a_presence_choice_keeps_the_stored_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run no begin chose for stays off, as a client that never asks its person begins it;
    a re-begin without a choice leaves the stored one as it was, so a retry never turns
    presence on, and a stored value this build does not know reads off."""
    ch = _install(monkeypatch, None)
    _begin()
    assert ch.inserted("run_state")[0]["presence"] == "off"
    for stored, sent, kept in (
        ("on", None, "on"),
        ("off", None, "off"),
        ("on", "off", "off"),
        ("off", "on", "on"),
        ("later", None, "off"),
    ):
        ch = _install(monkeypatch, _stored(presence=stored))
        _begin(**({"presence": sent} if sent else {}))
        assert ch.inserted("run_state")[0]["presence"] == kept, (stored, sent)


def test_off_the_record_forces_presence_off(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, None)
    _begin(presence="on", metadata={"off_record": True})
    assert ch.inserted("run_state")[0]["presence"] == "off"


def test_an_mcp_session_run_gets_no_state_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, None)
    asyncio.run(
        h.begin_session_run(
            RunBeginInput(org="o", namespace="n", agent="claude", goal="g", run_id=SESSION_RUN),
            started_at=START,
        )
    )
    assert ch.inserted("agent_runs") and ch.inserted("run_state") == []
    assert ch.statements("FROM loom.run_state") == []


def test_a_clients_close_takes_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, _stored(status="active", version=10))
    before = time.time_ns()
    asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="failed")
        )
    )
    (row,) = ch.inserted("run_state")
    assert (row["status"], row["turn_open"], row["waiting"], row["waiting_since"]) == (
        "failed",
        False,
        "",
        None,
    )
    assert row["closed_at"] is not None and row["version"] >= before


@pytest.mark.parametrize("close", [False, True])
def test_a_begin_or_close_stands_over_any_report_of_the_row_it_read(
    monkeypatch: pytest.MonkeyPatch, close: bool
) -> None:
    """A row at the clock (a begin a moment ago): a report built from it may move up to
    the signal gap's cap past it, so the next begin or close takes more than the clock."""
    stored = time.time_ns()
    ch = _install(monkeypatch, _stored(status="active", version=stored))
    if close:
        asyncio.run(
            h.handle_run_complete(
                RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed")
            )
        )
    else:
        _begin()
    (row,) = ch.inserted("run_state")
    assert row["version"] > stored + 1 + MAX_SIGNAL_GAP


def _idle_close(ch: RecordingCH, idle_since: datetime) -> None:
    asyncio.run(
        h._complete(
            ch,
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed"),
            _run_row(),
            scope=WHOLE_NAMESPACE,
            version=9_999_999,
            idle_since=idle_since,
        )
    )


def test_the_idle_close_takes_one_above_the_state_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never the run row's version the sweep passes in: the state row's own, plus one."""
    ch = _install(
        monkeypatch, _stored(status="active", version=10, turn_open=None, updated_at=START)
    )
    _idle_close(ch, START + timedelta(hours=1))
    (row,) = ch.inserted("run_state")
    assert (row["version"], row["status"]) == (11, "completed")
    assert row["turn_open"] is None, "a client that reports no turns has none to close"


def test_the_idle_close_leaves_a_state_written_inside_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A begin that lands after the sweep judged the run idle since START writes the
    state row at the clock: the close that read it writes nothing, and the run's state
    stays open."""
    begun = _stored(status="active", version=time.time_ns(), updated_at=START + timedelta(hours=4))
    ch = _install(monkeypatch, begun)
    _idle_close(ch, START)
    assert ch.inserted("agent_runs"), "the run row's close stands"
    assert ch.inserted("run_state") == []


def test_a_failed_state_write_leaves_the_close_standing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run row's close and its usage credit have landed: run.complete answers, and
    the unwritten state is noted, not raised."""

    def unreachable(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Table loom.run_state does not exist", code=60)

    ch = RecordingCH(strict=False)
    ch.on("FROM loom.run_state FINAL", unreachable)
    ch.on("FROM loom.agent_runs FINAL", [_run_row()])
    ch.install(monkeypatch, "server.tasks.app.run", "server.tasks.app.run_progress")
    with degradations.scoped():
        out = asyncio.run(
            h.handle_run_complete(
                RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed")
            )
        )
        notes = degradations.current()
    assert out.status == "completed" and ch.inserted("agent_runs")
    assert ch.inserted("run_state") == []
    assert any("run_state: close_unwritten" in n for n in notes), notes


def test_a_close_of_a_run_with_no_state_writes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, None)
    asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed")
        )
    )
    assert ch.inserted("agent_runs") and ch.inserted("run_state") == []


def _close_with_checks(ch: RecordingCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def no_match(**kw: Any) -> None:
        return None

    monkeypatch.setattr(blacklist_guard, "find_match", no_match)
    check = CheckIn(check_id="c1", name="pytest", result="pass", requirement="R1")
    return asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(
                org="o", namespace="n", run_id="r1", status="completed", checks=[check]
            )
        )
    )


def test_a_close_stores_its_checks_with_the_run_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, _stored(status="active"))
    out = _close_with_checks(ch, monkeypatch)
    assert out.checks_recorded == 1 and ch.inserted("agent_runs")
    (row,) = ch.inserted("run_checks")
    assert (row["run_id"], row["check_id"], row["requirement"], row["actor"]) == (
        "r1",
        "c1",
        "R1",
        ANA,
    )
    assert (row["agent"], row["session_id"]) == ("claude", "s1"), "the run row's identity"


def test_a_close_past_the_runs_limit_of_checks_closes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is read before any write, with sequential consistency: a refused close
    leaves the run open, so the client can close it again without the checks."""
    ch = _install(monkeypatch, _stored(status="active"))
    consistent: list[bool] = []

    def held(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        consistent.append(sequential_reads_active())
        return [{"n": RUN_CHECKS_MAX, "present": 0}]

    ch.on("FROM loom.run_checks", held)
    with pytest.raises(RunChecksLimitError):
        _close_with_checks(ch, monkeypatch)
    assert [s.table for s in ch.calls if s.kind == "insert"] == [] and consistent == [True]


def test_a_close_whose_checks_fail_to_land_closes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checks land before the close writes anything or counts any usage: a failed
    insert leaves the run open, so its retry counts the run's usage once."""
    ch = _install(monkeypatch, _stored(status="active"))

    async def unwritten(ch: Any, rows: Any) -> None:
        raise server_error("Table loom.run_checks does not exist", code=60)

    monkeypatch.setattr(run_progress.checks_store, "insert_checks", unwritten)
    with pytest.raises(DatabaseError):
        _close_with_checks(ch, monkeypatch)
    assert [s.table for s in ch.calls if s.kind == "insert"] == []


def test_a_close_stores_its_commits_and_pr_before_it_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The links land before the close writes anything, read on the run's live state with
    sequential consistency, so a failed close's retry stores no sha twice."""
    ch = _install(monkeypatch, _stored(status="active", branch="fix/ci"))
    consistent: list[bool] = []

    def links(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        consistent.append(sequential_reads_active())
        return []

    ch.on("FROM loom.code_run_links FINAL", links)
    ch.install(monkeypatch, "server.code.app.run_links")
    out = asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(
                org="o",
                namespace="n",
                run_id="r1",
                status="completed",
                commits=[{"sha": "c" * 40}],
                pr_number=77,
            )
        )
    )
    assert out.commits_recorded == 1 and consistent == [True]
    tables = [s.table for s in ch.calls if s.kind == "insert"]
    assert tables.index("loom.code_run_links") < tables.index("loom.agent_runs")
    rows = ch.inserted("code_run_links")
    assert {(r["pr_number"], r["sha"]) for r in rows} == {(77, "c" * 40), (77, "")}
    assert {r["actor"] for r in rows} == {ANA_ALIAS}, "the run's person, as its state holds it"
