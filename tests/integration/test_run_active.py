"""`run.active` end to end: the runs coding clients report are listed with their goal,
branch, last activity and state; a run begun and never reported reads unknown; a
closed run is listed only inside the call's window; the idle setting and one call's own
window decide `stuck`; and the read never touches the request ledger.

Needs LOOM_BASE_URL; the idle case writes a live-state version and the request-ledger
case reads `system.query_log`, both on the configured ClickHouse.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import overrides_adopted  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

REPO = "github.com/acme/api"


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> Any:
    from loom import Agent

    org = unique_org("run-active")
    async with Agent(
        org=org,
        namespace="ns",
        agent="w",
        base_url=control_plane_url,
        api_key=mint_test_token(org=org, namespaces=["ns"]),
    ) as a:
        yield a


async def _begun(agent: Any, client: str, **fields: Any) -> str:
    begun = await agent.run.begin(goal=f"Fix the {client} flake", environment=client, **fields)
    return str(begun["run_id"])


def _by_id(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {run["run_id"]: run for run in answer["runs"]}


def _idle_for(ch_client: Any, org: str, run_id: str, seconds: int) -> None:
    """A newer live-state version of the run, its last activity `seconds` earlier."""
    ch_client.command(
        "INSERT INTO loom.run_state SELECT * REPLACE ("
        " last_activity_at - toIntervalSecond({s:UInt32}) AS last_activity_at,"
        " version + 1 AS version)"
        " FROM loom.run_state FINAL"
        " WHERE org = {org:String} AND namespace = 'ns' AND run_id = {run:String}",
        parameters={"org": org, "run": run_id, "s": seconds},
    )


@pytest.mark.asyncio
async def test_coding_runs_are_listed_with_their_reports(agent: Any) -> None:
    claude = await _begun(agent, "claude-code", repo=REPO, branch="fix/flake")
    codex = await _begun(agent, "codex", branch="fix/codex")
    quiet = await _begun(agent, "sdk-python")
    await agent.run.progress(claude, turn_open=True, doing="rerunning the suite", signal_seq=1)
    await agent.run.progress(codex, turn_open=False, last_action="replied", signal_seq=1)

    answer = await agent.run.active()
    assert answer["namespaces_read"] == ["ns"] and answer["truncated"] is False
    runs = _by_id(answer)
    assert set(runs) == {claude, codex, quiet}
    first = runs[claude]
    assert (first["client"], first["goal"], first["branch"], first["repo"]) == (
        "claude-code",
        "Fix the claude-code flake",
        "fix/flake",
        "acme/api",
    )
    assert (first["state"], first["doing"]) == ("working", "rerunning the suite")
    assert first["last_activity_at"] and first["started_at"] and first["closed_at"] == ""
    assert (runs[codex]["client"], runs[codex]["branch"]) == ("codex", "fix/codex")
    assert (runs[codex]["state"], runs[codex]["reason"]) == ("waiting_on_person", "turn_ended")
    assert (runs[quiet]["state"], runs[quiet]["reason"]) == ("unknown", "no_live_signal")
    assert runs[quiet]["checks"] == []
    # Every run is the caller's alike, so the states order the list.
    assert [run["run_id"] for run in answer["runs"]] == [codex, claude, quiet]

    waiting = await agent.run.active(states=["waiting_on_person"], clients=["codex"])
    assert [run["run_id"] for run in waiting["runs"]] == [codex]


@pytest.mark.asyncio
async def test_a_closed_run_is_listed_inside_the_window(agent: Any) -> None:
    run_id = await _begun(agent, "claude-code")
    await agent.run.progress(run_id, turn_open=True, signal_seq=1)
    await agent.run.complete(run_id, status="completed")
    assert _by_id(await agent.run.active()) == {}
    (closed,) = (await agent.run.active(closed_within_seconds=3600))["runs"]
    assert (closed["run_id"], closed["state"], closed["reason"]) == (
        run_id,
        "completed",
        "completed",
    )
    assert closed["closed_at"]


@pytest.mark.asyncio
async def test_mine_keeps_the_callers_runs(control_plane_url: str, mint_test_token: Any) -> None:
    """Each person sees their own runs first and alone with `mine`. Every call sends a
    person's token, which the server verifies whether or not it requires one, so each run
    records its person as its actor."""
    from loom import Agent

    org = unique_org("run-active-mine")

    def person(subject: str) -> Any:
        token = mint_test_token(
            org=org, namespaces=["ns"], subject=subject, is_service_account=False
        )
        return Agent(org=org, namespace="ns", agent="w", base_url=control_plane_url, api_key=token)

    async with person("ana@acme.test") as ana, person("ben@acme.test") as ben:
        ana_run = await _begun(ana, "claude-code")
        ben_run = await _begun(ben, "codex")
        everyone = await ana.run.active()
        assert {run["run_id"] for run in everyone["runs"]} == {ana_run, ben_run}
        mine = await ana.run.active(mine=True)
        assert {run["run_id"]: run["actor"] for run in everyone["runs"]} == {
            ana_run: "human:ana@acme.test",
            ben_run: "human:ben@acme.test",
        }
        assert [run["run_id"] for run in mine["runs"]] == [ana_run]
        assert mine["runs"][0]["own"] is True
        assert [run["run_id"] for run in everyone["runs"]][0] == ana_run
        assert {run["run_id"]: run["own"] for run in everyone["runs"]} == {
            ana_run: True,
            ben_run: False,
        }


@pytest.mark.asyncio
async def test_the_idle_setting_and_one_calls_window_decide_stuck(
    agent: Any, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """With the deployment's idle window at ten minutes, a turn idle for twenty reads
    stuck; the same call with an hour of its own reads working. The run's last activity
    is moved back rather than waited for, so the window set for the whole deployment is
    one that no other test's run stays idle through."""
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="run-active-operator")

    async def idle_setting(body: dict[str, Any]) -> None:
        async with httpx.AsyncClient(timeout=30.0) as http:
            r = await http.post(
                f"{control_plane_url}/v1/admin/settings.set",
                json={"name": "run_stuck_idle_seconds", **body},
                headers={"Authorization": f"Bearer {operator}"},
            )
        assert r.status_code == 200, r.text
        await overrides_adopted()

    run_id = await _begun(agent, "claude-code")
    await agent.run.progress(run_id, turn_open=True, signal_seq=1)
    _idle_for(ch_client, agent.org, run_id, seconds=1200)
    await idle_setting({"value": 600})
    try:
        (stuck,) = (await agent.run.active())["runs"]
        assert (stuck["state"], stuck["reason"]) == ("stuck", "idle")
        (working,) = (await agent.run.active(stuck_idle_seconds=3600))["runs"]
        assert (working["state"], working["reason"]) == ("working", "")
    finally:
        await idle_setting({"clear": True})


@pytest.mark.asyncio
async def test_one_call_reads_no_request_ledger(
    agent: Any, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    run_id = await _begun(agent, "claude-code")
    await agent.run.progress(run_id, turn_open=True, signal_seq=1)
    await agent.run.progress(run_id, checks=[{"name": "pytest", "result": "pass"}])
    request_id = f"run-active-{uuid.uuid4().hex}"
    async with httpx.AsyncClient(timeout=30.0) as http:
        r = await http.post(
            f"{control_plane_url}/v1/run.active",
            json={"org": agent.org, "namespace": agent.namespace},
            headers={
                "Authorization": f"Bearer {mint_test_token(org=agent.org, namespaces=['ns'])}",
                "X-Request-Id": request_id,
            },
        )
    assert r.status_code == 200, r.text
    assert [run["run_id"] for run in r.json()["runs"]] == [run_id]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    tag = f"run.active {request_id}"
    logged = ch_client.query(
        "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        parameters={"tag": tag, "tag_sp": f"{tag} "},
    ).result_rows
    statements = [row[0] for row in logged]
    assert any("FROM loom.run_state FINAL" in sql for sql in statements), statements
    assert any("FROM loom.agent_runs FINAL" in sql for sql in statements), statements
    assert any("FROM loom.run_checks FINAL" in sql for sql in statements), statements
    assert not any("agent_events" in sql for sql in statements), statements
