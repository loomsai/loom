"""The PR history pass's read-back queue (`pr_decision_queue.enqueue_reads`): which merged
PRs of an entry it queues into `loom.code_pr_decision_reads`, one row per PR and stripped
body, and what each row holds. CH-free: the switch is stubbed and the table is a
recording client."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.clients.github import MergedPR
from server.code.app import pr_decision_queue as q
from server.code.domain import pr_decisions as pd
from server.code.domain.pr_lexemes import strip_for_read_back
from server.code.store.index import pr_decision_reads as store
from server.core.hashing import sha256_text
from server.memory.domain import pr_block as pb
from server.workers import pass_context
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config

ORG, TRUNK = "o", "code-shop"
SINCE = datetime(2026, 9, 1, 12, 0)
ON = pd.PrDecisionsState(read_back=True, read_back_since=SINCE, set_at=SINCE)
CFG = repo_config(
    org=ORG,
    namespace=TRUNK,
    repo="acme/shop",
    git_remote="https://github.com/acme/shop.git",
    git_branch="main",
)
ENTRY = pb.BlockEntry(
    key="decision:3f9a0c2e7b1d4a55",
    stage="decided",
    outcome="Retry failed upload parts with exponential backoff.",
    scenario="Retry delay for failed upload parts.",
    reasoning="A fixed delay makes clients retry in step.",
    alternatives=("A fixed 5 s delay.",),
)
BLOCK = pb.render([ENTRY], (), more=0, private=0, run_ids=["cc-1"]).text


def _pr(n: int, body: str = "Use a pool of 8 workers.", **over: Any) -> MergedPR:
    fields: dict[str, Any] = {
        "number": n,
        "title": f"PR {n}",
        "author": "ana",
        "labels": [],
        "merge_commit_sha": "f" * 40,
        "merged_at": SINCE + timedelta(hours=1),
        "updated_at": SINCE + timedelta(hours=1),
        "files": ["src/a.py"],
        "body": body,
        "author_association": "MEMBER",
    }
    return MergedPR(**{**fields, **over})


def _head(body: str, requeue: int, minutes: int, title: str = "PR 7") -> dict[str, Any]:
    """A `heads` row for PR 7, queued `minutes` after `SINCE`."""
    return {
        "pr_number": 7,
        "body_sha256": sha256_text(strip_for_read_back(title, body)).encode(),  # FixedString
        "requeue": requeue,
        "queued_at": SINCE + timedelta(minutes=minutes),
        "attempts": 0,
    }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The entry is its repository's trunk with read-back on since `SINCE`; `heads` answers
    `world["held"]`. `world["states"]` counts the switch reads."""
    w: dict[str, Any] = {"trunk": TRUNK, "switch": ON, "held": [], "states": 0}

    async def read_state(org: str, trunk: str) -> pd.PrDecisionsState:
        assert (org, trunk) == (ORG, TRUNK)
        w["states"] += 1
        return w["switch"]

    monkeypatch.setattr(q, "trunk_namespace_of", lambda org, ns: w["trunk"])
    monkeypatch.setattr(q.pr_decisions_state, "read_state", read_state)
    w["ch"] = RecordingCH().on(f"FROM {store.TABLE} FINAL", lambda _sql, _p: w["held"])
    w["ch"].install(monkeypatch, "server.code.app.pr_decision_queue")
    return w


def _queued(w: dict[str, Any]) -> list[dict[str, Any]]:
    return w["ch"].inserted(store.TABLE)


async def test_branch_entry_queues_nothing(world: dict[str, Any]) -> None:
    world["trunk"] = "code-shop-main"
    assert await q.enqueue_reads(CFG, [_pr(7)]) == q.Queued()
    assert world["states"] == 0 and world["ch"].calls == []


async def test_read_back_off_queues_nothing(world: dict[str, Any]) -> None:
    world["switch"] = pd.DEFAULT
    assert await q.enqueue_reads(CFG, [_pr(7)]) == q.Queued()
    assert world["states"] == 1 and world["ch"].calls == []


@pytest.mark.parametrize(
    "over",
    [
        {"git_remote": "https://gitlab.com/acme/shop.git"},  # no PR source
        {"git_remote": "https://git.example.org/acme/shop.git", "forge": "git"},  # no description
        {"git_remote": "", "repo": "Org/Repo"},  # no repository id
    ],
)
async def test_an_entry_without_descriptions_reads_no_switch(
    world: dict[str, Any], over: dict[str, str]
) -> None:
    assert await q.enqueue_reads(replace(CFG, **over), [_pr(7)]) == q.Queued()
    assert world["states"] == 0 and world["ch"].calls == []


async def test_merged_before_since_is_left_out(world: dict[str, Any]) -> None:
    before = _pr(6, merged_at=SINCE - timedelta(seconds=1))
    assert await q.enqueue_reads(CFG, [before, _pr(7)]) == q.Queued(queued=1)
    assert [r["pr_number"] for r in _queued(world)] == [7]
    [heads] = world["ch"].statements(store.TABLE)
    assert heads.params["prs"] == [7]


async def test_a_queued_row_holds_the_pr(world: dict[str, Any]) -> None:
    pr = _pr(7, files=["src/a.py", "src/b.py"], author_association="CONTRIBUTOR")
    await q.enqueue_reads(CFG, [pr])
    [row] = _queued(world)
    body = strip_for_read_back(pr.title, pr.body)
    assert row == {
        "org": ORG,
        "namespace": TRUNK,
        "pr_number": 7,
        "body_sha256": sha256_text(body),
        "repo_id": q.repo_id_of_entry(CFG),
        "title": "PR 7",
        "body": body,
        "block_claims": (),
        "files": ("src/a.py", "src/b.py"),
        "merged_at": pr.merged_at,
        "author_association": "CONTRIBUTOR",
        "forge": "github",
        "queued_at": row["queued_at"],
        "agent": "loom-decisions",
        "user_id": "-",
        "session_id": "-",
        "requeue": 0,
        "state": "queued",
        "reason": "",
        "attempts": 0,
        "read_at": None,
        "decisions_written": 0,
        "decisions_already_in_block": 0,
        "version": store.QUEUED_VERSION,
    }
    assert row["repo_id"] and row["queued_at"].tzinfo is None


async def test_a_lost_lease_queues_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease moved during the switch and `heads` reads: the pass stops before its insert."""

    def stop() -> None:
        raise pass_context.PassStopped

    monkeypatch.setattr(q.pass_context, "check_stop", stop)
    with pytest.raises(pass_context.PassStopped):
        await q.enqueue_reads(CFG, [_pr(7)])
    assert world["states"] == 1 and len(world["ch"].statements(store.TABLE)) == 1
    assert _queued(world) == []


async def test_newest_body_counts_unchanged(world: dict[str, Any]) -> None:
    """AC 15, queue side: a PR read again with the body last queued writes nothing."""
    body = "Use a pool of 8 workers."
    world["held"] = [_head("an older body", 0, 1), _head(body, 0, 5)]
    assert await q.enqueue_reads(CFG, [_pr(7, body)]) == q.Queued(unchanged=1)
    assert _queued(world) == []


async def test_a_revert_to_an_older_body_is_queued_again(world: dict[str, Any]) -> None:
    a, b = "Use a pool of 8 workers.", "Use a pool of 16 workers."
    world["held"] = [_head(a, 0, 1), _head(b, 0, 5)]
    assert await q.enqueue_reads(CFG, [_pr(7, a)]) == q.Queued(queued=1)
    [row] = _queued(world)
    assert (row["body_sha256"], row["requeue"]) == (sha256_text(strip_for_read_back("PR 7", a)), 1)


async def test_a_second_return_takes_the_next_requeue(world: dict[str, Any]) -> None:
    a, b = "Use a pool of 8 workers.", "Use a pool of 16 workers."
    world["held"] = [_head(a, 0, 1), _head(b, 0, 2), _head(a, 1, 3), _head(b, 1, 4)]
    await q.enqueue_reads(CFG, [_pr(7, a)])
    assert [r["requeue"] for r in _queued(world)] == [2]


async def test_a_title_edit_is_a_new_body(world: dict[str, Any]) -> None:
    body = "Use a pool of 8 workers."
    world["held"] = [_head(body, 0, 1)]
    assert await q.enqueue_reads(CFG, [_pr(7, body, title="Pool size")]) == q.Queued(queued=1)


async def test_one_row_per_pr_in_a_batch(world: dict[str, Any]) -> None:
    a, b = "Use a pool of 8 workers.", "Use a pool of 16 workers."
    assert await q.enqueue_reads(CFG, [_pr(7, a), _pr(7, b)]) == q.Queued(queued=1)
    [row] = _queued(world)
    assert row["body"] == strip_for_read_back("PR 7", b)


async def test_row_hashes_the_stripped_body(world: dict[str, Any]) -> None:
    body = "Keep the 8 MiB part size.\n<!-- a template hint -->\n- [x] Tests added\n\n" + BLOCK
    await q.enqueue_reads(CFG, [_pr(7, body)])
    [row] = _queued(world)
    assert row["body"] == "PR 7\n\nKeep the 8 MiB part size."
    assert row["body_sha256"] == sha256_text(row["body"])


async def test_block_claims_only_from_an_unedited_block(world: dict[str, Any]) -> None:
    edited = BLOCK.replace("exponential backoff", "linear backoff")
    await q.enqueue_reads(CFG, [_pr(7, "Why.\n\n" + BLOCK), _pr(8, "Why.\n\n" + edited)])
    claims = {r["pr_number"]: r["block_claims"] for r in _queued(world)}
    assert claims == {7: (f"{ENTRY.outcome} because {ENTRY.reasoning}",), 8: ()}


async def test_only_a_block_is_queued_short(world: dict[str, Any]) -> None:
    """AC 16, queue side: a description that is only a block is queued as its title alone,
    for the worker to skip as too short."""
    await q.enqueue_reads(CFG, [_pr(7, BLOCK, title="  Retry   uploads ")])
    [row] = _queued(world)
    assert row["body"] == "Retry uploads" and row["state"] == "queued"


async def test_a_body_with_a_lone_surrogate_is_stored_valid(world: dict[str, Any]) -> None:
    await q.enqueue_reads(CFG, [_pr(7, "Pool \ud800 size.")])
    [row] = _queued(world)
    assert row["body"] == "PR 7\n\nPool ? size." and row["body_sha256"] == sha256_text(row["body"])
