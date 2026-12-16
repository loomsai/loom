"""The caller's own recent runs that reported a repository and branch: where a PR's
decisions are found while no run is linked to it yet."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from server.code.app.call_identity import own_actor_spellings
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.tasks.domain.run_states import BRANCH_CHARS
from server.tasks.domain.run_text import clean
from server.tasks.store import run_state as state_store

BRANCH_RUNS_MAX = 5  # not a setting: a per-request cost bound on the decisions read
BRANCH_WINDOW_S = 14 * 86_400  # not a setting: inside the 30 days run_state keeps a closed run


@dataclass(frozen=True, slots=True)
class BranchRun:
    namespace: str
    run_id: str
    last_activity_at: datetime  # naive UTC


async def runs_on_branch(
    org: str, namespaces: Sequence[str], *, repo_id: str, branch: str
) -> list[BranchRun]:
    """The caller's runs in `namespaces` (each already checked as a read) that reported
    repository `repo_id` on `branch`: active or closed, with activity in the last 14
    days, newest activity first, at most 5. Empty without a repository, a branch, a
    namespace or a spelling of the caller."""
    # Cleaned as a run's report stores it, so the two compare.
    branch = clean(branch, BRANCH_CHARS)
    if not repo_id or not branch or not namespaces:
        return []
    actors = await own_actor_spellings(org)
    if not actors:
        return []
    rows = await state_store.namespace_states(
        get_client(),
        org,
        list(dict.fromkeys(namespaces)),
        closed_within_s=BRANCH_WINDOW_S,
        actors=actors,
        repo_ids=[repo_id],
        branches=[branch],
    )
    # The read keeps every active run; an active run idle for the window is past too.
    cutoff = naive_utc_now_ms() - timedelta(seconds=BRANCH_WINDOW_S)
    runs = (
        BranchRun(str(r["namespace"]), str(r["run_id"]), to_naive_utc(r["last_activity_at"]))
        for r in rows
    )
    return [run for run in runs if run.last_activity_at >= cutoff][:BRANCH_RUNS_MAX]
