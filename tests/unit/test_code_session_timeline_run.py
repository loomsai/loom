"""`code.session_timeline` by run id: the run's session on a namespace the caller reads,
read over the run's span with an hour on each side, and a run the caller cannot read
answering exactly as a missing one, its session unnamed."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app import session_timeline as app
from server.code.domain.agent_use import Window
from server.operations.base import Role
from server.tasks.store.runs import RunSession
from tests.unit import test_code_session_timeline as base

T0 = base.T0
# The fixture of the timeline's handler tests.
wired = base.wired


def _run(namespace: str, session_id: str, *, completed: datetime | None = None) -> RunSession:
    return RunSession(
        namespace=namespace,
        session_id=session_id,
        started_at=T0 + timedelta(milliseconds=250),
        completed_at=completed,
    )


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Answers `run_sessions` from `rows` per run id, and `row_in_scope` for the namespaces
    in `readable`; keeps each scope check."""
    state: dict[str, Any] = {"rows": {}, "readable": set(), "checked": []}

    async def run_sessions(org: str, run_id: str) -> list[RunSession]:
        return state["rows"].get(run_id, [])

    async def row_in_scope(org: str, ns: str, role: Role) -> bool:
        state["checked"].append((ns, role))
        return ns in state["readable"]

    monkeypatch.setattr(app, "run_sessions", run_sessions)
    monkeypatch.setattr(app, "row_in_scope", row_in_scope)
    return state


def test_a_run_reads_the_session_of_its_first_readable_row_over_its_span(
    wired: Any, runs: Any
) -> None:
    repo = wired(admin={"ns-b"}, own=[])
    ended = T0 + timedelta(minutes=10)
    runs["rows"]["r1"] = [
        _run("ns-a", "-"),  # names no session
        _run("ns-a0", "s-secret"),  # on a namespace the caller does not read
        _run("ns-b", "s1", completed=ended),
        _run("ns-c", "s3"),
    ]
    runs["readable"] = {"ns-a", "ns-b", "ns-c"}
    repo.session("s1", base.ev(T0 + timedelta(minutes=5), namespace="ns-b"))
    out = base.ask(run_id="r1")
    assert (out.session_id, out.empty_reason, len(out.steps)) == ("s1", "", 1)
    assert runs["checked"] == [("ns-a0", Role.VIEWER), ("ns-b", Role.VIEWER)]
    sid, window, _ = repo.asked[0][1]
    assert sid == "s1"
    assert window == Window(since=T0 - timedelta(hours=1), until=ended + timedelta(hours=1))


def test_a_run_still_running_reads_to_the_end_of_the_window(wired: Any, runs: Any) -> None:
    repo = wired(admin={"ns-b"}, own=[])
    runs["rows"]["r1"] = [_run("ns-b", "s1")]
    runs["readable"] = {"ns-b"}
    repo.session("s1", base.ev(T0, namespace="ns-b"))
    base.ask(run_id="r1")
    assert repo.asked[0][1][1].until == base.NOW.replace(microsecond=0)


def test_a_run_the_caller_cannot_read_answers_as_a_missing_one(wired: Any, runs: Any) -> None:
    repo = wired(admin={"ns-b"}, own=["user:alice"])
    runs["rows"]["r-secret"] = [_run("ns-secret", "s-secret")]
    runs["rows"]["r-unnamed"] = [_run("ns-b", "-"), _run("ns-b", "")]
    runs["readable"] = {"ns-b"}
    hidden = base.ask(run_id="r-secret")
    assert (hidden.session_id, hidden.empty_reason, hidden.steps) == ("", "no_such_session", [])
    assert repo.asked == []  # no statement read
    missing = base.ask(run_id="r-missing")
    unnamed = base.ask(run_id="r-unnamed")
    assert hidden.model_dump() == missing.model_dump() == unnamed.model_dump()


def test_an_sdk_body_reads_the_runs_session_and_a_missing_run_names_none(
    wired: Any, runs: Any
) -> None:
    """An SDK Agent sends session_id '-' beside the caller's run_id: the run's session is
    read, and a run that names none the caller sees answers session_id '', never '-'."""
    repo = wired(admin={"ns-b"}, own=[])
    runs["rows"]["r1"] = [_run("ns-b", "s1")]
    runs["readable"] = {"ns-b"}
    repo.session("s1", base.ev(T0, namespace="ns-b"))
    out = base.ask(session_id="-", run_id="r1")
    assert (out.session_id, out.empty_reason, len(out.steps)) == ("s1", "", 1)
    missing = base.ask(session_id="-", run_id="r-missing")
    assert (missing.session_id, missing.empty_reason) == ("", "no_such_session")
