"""A curator pass's run id (`cur-` and ten digits) is the server's alone, over HTTP on
live ClickHouse: `run.begin` opens no run under one, `run.complete` and `run.grade`
answer as for a run that does not exist, `run.get` and `run.list` serve a pass's row,
and the row is no ungraded work and no run of the namespace's tally. The id of a request
for the curator's opinions (`curq-` and ten digits) is the server's alone too: `run.begin`
opens no run under one, and `run.get` and `run.complete` answer as for an id no run holds.

The pass rows are planted through `ch_client`: no op writes one.
Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.tasks.domain.session_runs import is_curator_run_id, is_pass_run_id
from tests.integration._resources import unique_org

NS = "curator-pass"
GOAL = "curator pass"


def _pass_id(seconds_ago: int = 0) -> str:
    return f"cur-{int(time.time()) - seconds_ago:010d}"


def _plant(ch_client: Any, org: str, run_id: str, *, status: str, session_id: str = "-") -> None:
    """A pass's row as the server would hold it: under the lowest version, so any
    write an op makes to it would replace it."""
    now = datetime.now(UTC)
    ch_client.insert(
        "loom.agent_runs",
        [[org, NS, "curator", session_id, run_id, GOAL, status, now, 1]],
        column_names=[
            "org",
            "namespace",
            "agent",
            "session_id",
            "run_id",
            "goal",
            "status",
            "started_at",
            "version",
        ],
    )


def _client(control_plane_url: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=control_plane_url, timeout=60, headers={"Authorization": f"Bearer {token}"}
    )


async def _ok(c: httpx.AsyncClient, op: str, body: dict[str, Any]) -> Any:
    r = await c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return r.json()


async def _refusal(c: httpx.AsyncClient, op: str, body: dict[str, Any], named: str) -> Any:
    """The status and error of a refused call, with the id it named masked so two
    refusals compare equal when they differ in nothing else."""
    r = await c.post(f"/v1/{op}", json=body)
    assert r.status_code != 200, f"{op} answered 200: {r.text[:400]}"
    detail = r.json()["detail"]
    return r.status_code, detail["code"], detail["message"].replace(named, "<id>")


async def _closed_run(c: httpx.AsyncClient, scope: dict[str, str]) -> str:
    """An agent's own run, opened and closed: the sentinel that the ops work here."""
    run_id = (await _ok(c, "run.begin", {**scope, "agent": "a", "goal": "an agent's run"}))[
        "run_id"
    ]
    await _ok(c, "run.complete", {**scope, "run_id": run_id, "status": "completed"})
    return str(run_id)


@pytest.mark.asyncio
async def test_a_caller_cannot_open_a_run_under_a_pass_id(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """A begin that kept the supplied id would let a caller forge a pass, or replace
    the row of one that exists."""
    org = unique_org("curator-pass")
    scope = {"org": org, "namespace": NS}
    held, free = _pass_id(60), _pass_id()
    _plant(ch_client, org, held, status="completed")
    async with _client(control_plane_url, mint_test_token(org=org)) as c:
        # A namespace-wide caller keeps an ordinary id it supplies.
        ordinary = f"own-{uuid.uuid4().hex[:8]}"
        kept = await _ok(c, "run.begin", {**scope, "agent": "a", "run_id": ordinary, "goal": "g"})
        assert kept["run_id"] == ordinary
        for supplied in (held, free):
            body = {**scope, "agent": "a", "run_id": supplied, "goal": "forged"}
            opened = await _ok(c, "run.begin", body)
            assert opened["run_id"] != supplied, supplied
            assert not is_pass_run_id(opened["run_id"])
            # The begin sent again lands on the same run, as for any id not the caller's.
            assert (await _ok(c, "run.begin", body))["run_id"] == opened["run_id"]
        untouched = await _ok(c, "run.get", {**scope, "run_id": held})
        assert (untouched["run"]["goal"], untouched["run"]["status"]) == (GOAL, "completed")
        assert (await _ok(c, "run.get", {**scope, "run_id": free}))["found"] is False


@pytest.mark.asyncio
async def test_a_caller_cannot_open_or_close_a_run_under_a_request_id(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """A begin that kept the supplied id would let a caller file a request the worker
    serves with model calls, and a complete that wrote would close one that waits."""
    org = unique_org("curator-pass")
    scope = {"org": org, "namespace": NS}
    held, free = f"curq-{int(time.time()) - 60:010d}", f"curq-{int(time.time()):010d}"
    _plant(ch_client, org, held, status="active")
    async with _client(control_plane_url, mint_test_token(org=org)) as c:
        for supplied in (held, free):
            body = {**scope, "agent": "a", "run_id": supplied, "goal": "forged"}
            opened = await _ok(c, "run.begin", body)
            assert opened["run_id"] != supplied, supplied
            assert not is_curator_run_id(opened["run_id"])
            assert (await _ok(c, "run.get", {**scope, "run_id": supplied}))["found"] is False
        missing = f"r-{uuid.uuid4().hex}"
        complete = {**scope, "status": "completed"}
        assert await _refusal(
            c, "run.complete", {**complete, "run_id": held}, held
        ) == await _refusal(c, "run.complete", {**complete, "run_id": missing}, missing)
    still = ch_client.query(
        "SELECT status, goal FROM loom.agent_runs FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND run_id = {id:String}",
        parameters={"org": org, "ns": NS, "id": held},
    ).result_rows
    assert still == [("active", GOAL)]


@pytest.mark.asyncio
async def test_a_pass_is_not_completed_or_graded_by_a_caller(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Either op answering a pass id differently from an id no run holds would confirm
    the pass, and one that wrote would let a caller close or grade it."""
    org = unique_org("curator-pass")
    scope = {"org": org, "namespace": NS}
    open_pass, closed_pass = _pass_id(60), _pass_id()
    pass_session = f"pass-{uuid.uuid4().hex[:8]}"
    _plant(ch_client, org, open_pass, status="active")
    _plant(ch_client, org, closed_pass, status="completed", session_id=pass_session)
    async with _client(control_plane_url, mint_test_token(org=org)) as c:
        # Both ops write in this namespace: an agent's run closes and takes a grade.
        own = await _closed_run(c, scope)
        graded = await _ok(c, "run.grade", {**scope, "run_id": own, "grade": "pass"})
        assert graded["run_ids"] == [own]

        missing = f"r-{uuid.uuid4().hex}"
        complete = {**scope, "status": "completed"}
        grade = {**scope, "grade": "pass"}
        assert await _refusal(
            c, "run.complete", {**complete, "run_id": open_pass}, open_pass
        ) == await _refusal(c, "run.complete", {**complete, "run_id": missing}, missing)
        assert await _refusal(
            c, "run.grade", {**grade, "run_id": closed_pass}, closed_pass
        ) == await _refusal(c, "run.grade", {**grade, "run_id": missing}, missing)
        # Nor by the session its row names.
        assert await _refusal(
            c, "run.grade", {**grade, "session_id": pass_session}, pass_session
        ) == await _refusal(c, "run.grade", {**grade, "session_id": missing}, missing)

        still_open = (await _ok(c, "run.get", {**scope, "run_id": open_pass}))["run"]
        assert (still_open["status"], still_open["completed_at"]) == ("active", "")
        ungraded = (await _ok(c, "run.get", {**scope, "run_id": closed_pass}))["run"]
        assert (ungraded["grade"], ungraded["graded_at"]) == ("", "")


@pytest.mark.asyncio
async def test_a_pass_is_not_ungraded_work(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """A pass under `grade="ungraded"` is a run a grader is asked to judge and cannot;
    one in the tally is a run of the namespace no agent made."""
    org = unique_org("curator-pass")
    scope = {"org": org, "namespace": NS}
    a_pass = _pass_id()
    _plant(ch_client, org, a_pass, status="completed")
    async with _client(control_plane_url, mint_test_token(org=org)) as c:
        own = await _closed_run(c, scope)
        owed = await _ok(c, "run.list", {**scope, "grade": "ungraded"})
        assert ([r["run_id"] for r in owed["runs"]], owed["total"]) == ([own], 1)
        # A reader of the namespace's runs is still served the pass.
        every = await _ok(c, "run.list", scope)
        assert ({r["run_id"] for r in every["runs"]}, every["total"]) == ({own, a_pass}, 2)
        got = await _ok(c, "run.get", {**scope, "run_id": a_pass})
        assert got["found"] and got["run"]["goal"] == GOAL
        inventory = await _ok(c, "namespace.inventory", scope)
        (runs,) = [s for s in inventory["sections"] if s["plane"] == "runs"]
        assert runs["count"] == 1
