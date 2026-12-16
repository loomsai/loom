"""`run.active` with `pr_number` end to end: a run that reported a pull request and then
completed is listed for it inside 30 days, from every namespace the caller reads and
with the number; a run that reported another pull request is not; a call without
exactly one repository is refused; and a caller who reads neither namespace of the
linked runs is answered an empty list.

Needs LOOM_BASE_URL. The repository is a `host/owner/name` reference, which carries its
own id, so no code index is needed.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

THIRTY_DAYS = 2_592_000


@pytest.fixture
def org() -> str:
    return unique_org("run-active-pr")


@pytest.fixture
def repo() -> str:
    return f"github.com/acme/api-{uuid.uuid4().hex[:8]}"


def _agent(base_url: str, token: str, org: str, namespace: str) -> Any:
    from loom import Agent

    return Agent(org=org, namespace=namespace, agent="w", base_url=base_url, api_key=token)


async def _reported(agent: Any, repo: str, pr_number: int, *, complete: bool = True) -> str:
    """A run in `repo` that reported `pr_number`, completed unless `complete` is false."""
    begun = await agent.run.begin(goal=f"Ship PR {pr_number}", environment="codex", repo=repo)
    run_id = str(begun["run_id"])
    out = await agent.run.progress(run_id, pr_number=pr_number, turn_open=True, signal_seq=1)
    assert out["skipped"] == [], out
    if complete:
        await agent.run.complete(run_id, status="completed")
    return run_id


@pytest.mark.asyncio
async def test_a_completed_run_is_found_by_the_pr_it_reported(
    control_plane_url: str, mint_test_token: Any, org: str, repo: str
) -> None:
    token = mint_test_token(org=org, namespaces=["ns", "team"])
    async with (
        _agent(control_plane_url, token, org, "ns") as agent,
        _agent(control_plane_url, token, org, "team") as team,
    ):
        shipped = await _reported(agent, repo, 851)
        teammate = await _reported(team, repo, 851, complete=False)
        await _reported(agent, repo, 852)

        found = await agent.run.active(
            repos=[repo], pr_number=851, closed_within_seconds=THIRTY_DAYS
        )
        runs = {run["run_id"]: run for run in found["runs"]}
        # The run of `team` is listed though the call names only its own namespace.
        assert set(runs) == {shipped, teammate}
        assert found["namespaces_read"] == ["ns"] and found["truncated"] is False
        ours = runs[shipped]
        assert (ours["namespace"], ours["state"], ours["reason"]) == (
            "ns",
            "completed",
            "completed",
        )
        assert (ours["pr_numbers"], ours["client"], ours["goal"]) == ([851], "codex", "Ship PR 851")
        assert ours["repo"] == repo.removeprefix("github.com/") and ours["closed_at"]
        assert (runs[teammate]["namespace"], runs[teammate]["state"]) == ("team", "working")

        # Closed runs are listed only inside the window; the other PR's run never.
        active = await agent.run.active(repos=[repo], pr_number=851)
        assert [run["run_id"] for run in active["runs"]] == [teammate]
        # The fleet read without a PR carries no number.
        fleet = await agent.run.active(closed_within_seconds=3600)
        assert shipped in {run["run_id"] for run in fleet["runs"]}
        assert all("pr_numbers" not in run for run in fleet["runs"])


@pytest.mark.asyncio
async def test_a_pr_needs_exactly_one_repository(
    control_plane_url: str, mint_test_token: Any, org: str, repo: str
) -> None:
    from loom.errors import ValidationError

    token = mint_test_token(org=org, namespaces=["ns"])
    async with _agent(control_plane_url, token, org, "ns") as agent:
        for repos in ([], [repo, f"{repo}-web"]):
            with pytest.raises(ValidationError) as raised:
                await agent.run.active(repos=repos, pr_number=851)
            assert raised.value.code == "ONE_REPO_REQUIRED", raised.value


@pytest.mark.asyncio
async def test_a_reader_of_neither_namespace_gets_an_empty_list(
    control_plane_url: str, mint_test_token: Any, org: str, repo: str
) -> None:
    """Every call sends a token, which the server verifies whether or not it requires
    one, so the namespaces each caller reads are the token's."""
    writer = mint_test_token(org=org, namespaces=["ns", "team"])
    outsider = mint_test_token(org=org, namespaces=["elsewhere"])
    async with (
        _agent(control_plane_url, writer, org, "ns") as agent,
        _agent(control_plane_url, writer, org, "team") as team,
        _agent(control_plane_url, outsider, org, "elsewhere") as other,
    ):
        await _reported(agent, repo, 851)
        await _reported(team, repo, 851)
        asked = {"repos": [repo], "pr_number": 851, "closed_within_seconds": THIRTY_DAYS}
        assert len((await agent.run.active(**asked))["runs"]) == 2
        for named in (None, ["ns", "team"]):
            answer = await other.run.active(namespaces=named, **asked)
            assert (answer["runs"], answer["truncated"]) == ([], False), answer
            assert answer["namespaces_read"] == ["elsewhere"], answer
