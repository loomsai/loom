"""A run's live state end to end: `run.begin` stores its repository, branch, head and
task, `run.progress` reports what it is doing and what waits on the person, and
`run.get` answers the state computed from them.

Pins: turn and wait values follow the client's `signal_seq`, not arrival order; a
report keeps every field it does not name; a closed run takes no report; a re-begin
opens the run again with its reported state; the idle close closes the live state with
the run.

The SDK cases need LOOM_BASE_URL; the idle close runs in this process and needs
LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

REPO = "github.com/acme/api"
HEAD, BASE = "a" * 40, "b" * 40


async def _state(agent: Any, run_id: str) -> dict[str, Any]:
    got = await agent.run.get(run_id)
    assert got["found"] is True, got
    return got["state"]


async def _begun(agent: Any, **fields: Any) -> str:
    begun = await agent.run.begin(goal="Pin the CI runner image", **fields)
    return str(begun["run_id"])


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> Any:
    from loom import Agent

    org = unique_org("run-state")
    async with Agent(
        org=org,
        namespace="ns",
        agent="w",
        base_url=control_plane_url,
        api_key=mint_test_token(org=org, namespaces=["ns"]),
    ) as a:
        yield a


@pytest.mark.asyncio
async def test_a_begin_stores_every_field_and_reads_unknown_until_the_first_report(
    agent: Any,
) -> None:
    from server.code.domain.index.remote import repo_id_of

    run_id = await _begun(
        agent,
        repo=REPO,
        branch="fix/runner",
        head_sha=HEAD.upper(),
        base_commit=BASE,
        task_id="ENG-12",
        presence="off",
        environment="sdk-python",
    )
    state = await _state(agent, run_id)
    assert (state["state"], state["reason"]) == ("unknown", "no_live_signal")
    assert (state["repo"], state["repo_id"]) == ("acme/api", repo_id_of(REPO))
    assert (state["branch"], state["head_sha"], state["base_commit"]) == ("fix/runner", HEAD, BASE)
    assert (state["task_id"], state["presence"], state["client"]) == ("ENG-12", "off", "sdk-python")
    assert state["live_signal_at"] == "" and state["turn_open"] is None

    first = await agent.run.progress(run_id, turn_open=True, doing="pinning the image")
    assert first["state_recorded"] is True and first["skipped"] == []
    assert first["live_signal_at"]
    state = await _state(agent, run_id)
    assert (state["state"], state["reason"]) == ("working", "")
    assert (state["doing"], state["turn_open"]) == ("pinning the image", True)
    assert state["live_signal_at"] == first["live_signal_at"]


@pytest.mark.asyncio
async def test_a_run_no_begin_chose_presence_for_reads_off(agent: Any) -> None:
    """A client that never asks its person sends no choice; the SDK sends `on` unless
    told otherwise."""
    unchosen = await _begun(agent, presence=None)
    assert (await _state(agent, unchosen))["presence"] == "off"
    chosen = await _begun(agent)
    assert (await _state(agent, chosen))["presence"] == "on"


@pytest.mark.asyncio
async def test_a_permission_prompt_waits_on_the_person_until_it_clears(agent: Any) -> None:
    run_id = await _begun(agent)
    await agent.run.progress(run_id, turn_open=True, signal_seq=10)
    await agent.run.progress(run_id, waiting="permission", signal_seq=11)
    state = await _state(agent, run_id)
    assert (state["state"], state["reason"]) == ("waiting_on_person", "permission")
    assert state["waiting"] == "permission" and state["waiting_since"]
    await agent.run.progress(run_id, waiting="", signal_seq=12)
    state = await _state(agent, run_id)
    assert (state["state"], state["waiting"], state["waiting_since"]) == ("working", "", "")


@pytest.mark.asyncio
async def test_a_late_tool_report_never_reopens_a_turn_a_newer_stop_closed(agent: Any) -> None:
    run_id = await _begun(agent)
    await agent.run.progress(run_id, turn_open=True, signal_seq=90)
    stop = await agent.run.progress(run_id, turn_open=False, signal_seq=100, doing="done")
    assert stop["skipped"] == []
    late = await agent.run.progress(
        run_id, turn_open=True, waiting="", signal_seq=99, last_action="ran pytest"
    )
    assert late["state_recorded"] is True
    assert late["skipped"] == ["turn_open: older signal", "waiting: older signal"]
    state = await _state(agent, run_id)
    assert (state["state"], state["reason"]) == ("waiting_on_person", "turn_ended")
    assert (state["turn_open"], state["last_action"], state["doing"]) == (
        False,
        "ran pytest",
        "done",
    )


@pytest.mark.asyncio
async def test_reports_with_disjoint_fields_keep_both(agent: Any) -> None:
    run_id = await _begun(agent, repo=REPO)
    await agent.run.progress(run_id, doing="reading the runner config")
    await agent.run.progress(run_id, branch="fix/runner", head_sha=HEAD)
    again = await agent.run.progress(run_id, repo="github.com/acme/other")
    assert again["skipped"] == ["repo: run already has a repository"]
    state = await _state(agent, run_id)
    assert (state["doing"], state["branch"], state["head_sha"]) == (
        "reading the runner config",
        "fix/runner",
        HEAD,
    )
    assert state["repo"] == "acme/api"


@pytest.mark.asyncio
async def test_a_closed_run_takes_no_report_and_a_re_begin_opens_it_again(agent: Any) -> None:
    run_id = await _begun(agent, branch="fix/runner")
    await agent.run.progress(run_id, turn_open=True, doing="pinning the image")
    await agent.run.complete(run_id, status="completed")
    late = await agent.run.progress(run_id, doing="still here", turn_open=False)
    assert late["state_recorded"] is False
    assert late["skipped"] == ["doing: run is completed", "turn_open: run is completed"]
    state = await _state(agent, run_id)
    assert (state["state"], state["reason"]) == ("completed", "completed")
    assert state["doing"] == "pinning the image" and state["turn_open"] is False

    again = await agent.run.begin(goal="Pin the CI runner image", run_id=run_id)
    assert (again["run_id"], again["status"]) == (run_id, "active")
    state = await _state(agent, run_id)
    assert state["state"] == "waiting_on_person" and state["reason"] == "turn_ended"
    assert (state["doing"], state["branch"]) == ("pinning the image", "fix/runner")
    assert state["live_signal_at"]


@pytest.mark.asyncio
async def test_an_unknown_run_is_not_found(agent: Any) -> None:
    from loom.errors import NotFound

    with pytest.raises(NotFound):
        await agent.run.progress(f"run-{uuid.uuid4().hex[:12]}", doing="x")


_LIVE_CH = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — the idle close runs in this process against a live CH",
)


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@_LIVE_CH
@pytest.mark.asyncio
async def test_the_idle_close_closes_the_live_state_one_version_above(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run its client never completed: the sweep closes its run row and its live
    state, the state one version above the row it read, so a begin since would stand."""
    from server.tasks.api.models_run import RunGetInput
    from server.tasks.app import run as run_handlers
    from server.tasks.app.run_progress import run_story
    from server.tasks.store.run_state import fetch_state
    from server.tasks.store.runs import fetch_run

    org = unique_org("run-state-idle")
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    begun = time.time_ns() - 6 * 3600 * 10**9
    started = datetime.fromtimestamp(begun / 1e9, UTC)
    every_org = run_handlers.runs_store.idle_client_runs

    async def idle_in_org(c: Any, *, idle_seconds: int, limit: int) -> list[Any]:
        rows = await every_org(c, idle_seconds=idle_seconds, limit=1_000_000)
        return [r for r in rows if r["org"] == org][:limit]

    monkeypatch.setattr(run_handlers.runs_store, "idle_client_runs", idle_in_org)
    ident = {"org": org, "namespace": "ns", "agent": "w", "run_id": run_id}
    try:
        await ch.insert(
            "loom.agent_runs",
            [{**ident, "goal": "g", "version": begun, "started_at": started}],
            settings={"async_insert": 0},
        )
        await ch.insert(
            "loom.run_state",
            [
                {
                    **ident,
                    "actor": "human:dev",
                    "turn_open": True,
                    "live_signal_at": started,
                    "last_activity_at": started,
                    "started_at": started,
                    "updated_at": started,
                    "version": begun,
                }
            ],
            settings={"async_insert": 0},
        )
        assert await run_handlers.close_idle_client_runs(14400) == 1
        state = await fetch_state(ch, org, "ns", run_id)
        assert state is not None
        assert (state["status"], state["turn_open"], state["version"]) == (
            "completed",
            False,
            begun + 1,
        )
        assert state["closed_at"] is not None
        run = await fetch_run(ch, org, "ns", run_id)
        assert run is not None
        story = await run_story(ch, run, RunGetInput(org=org, namespace="ns", run_id=run_id))
        view = story["state"]
        assert view is not None and (view.state, view.reason) == ("completed", "completed")
        assert story["own"] is False
    finally:
        for table in ("agent_runs", "run_state"):
            await ch.execute(
                f"DELETE FROM loom.{table} WHERE org = {{org:String}}", params={"org": org}
            )
