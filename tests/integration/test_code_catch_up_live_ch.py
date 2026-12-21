"""`code.catch_up` on live ClickHouse, in this process: a registered repository with a git
mirror and PR ledger rows merged over the last weeks, read by two people.

A first catch-up lists the last 30 days by module, oldest first, with only the files
inside the area, and keeps nothing. A folder read since a date lists what a direct read
of the ledger lists, each pull request with its stored brief's headline, its decisions,
the run linked to it with that run's checks and decision; the repository's maintainer,
who does not read the run's namespace, gets the run's presence and checks alone. With
`remember` the newest pull request listed becomes the reader's position, and the next
read lists only what merged after it, while another person still reads the whole
window. A list longer than `limit` pages by its `next_since` token without losing a pull
request merged in the same second as the last one listed. A position is erased with the
reader's other receipts. A caller who cannot read the code namespace learns nothing of
the repository.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

REMOTE = "https://github.com/acme/catchup.git"
NOW = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
COMMIT_AT = NOW - timedelta(days=7)
ALICE, BOB = "Alice@Example.com", "bob@example.com"
# (pr, merged days ago, files, branch): 3 and 4 merge in one second.
LEDGER = [
    (1, 40.0, ["src/billing/a.py"], "main"),
    (2, 10.0, ["src/billing/a.py", "src/billing/b.py"], "main"),
    (3, 5.0, ["src/db/c.py"], "main"),
    (4, 5.0, ["src/billing/a.py", "docs/x.md"], "main"),
    (5, 3.0, ["docs/y.md"], "main"),
    (6, 2.0, ["src/billing/a.py"], "26.3"),
]
BULK = 250


def _git(cwd: Path, *args: str, at: datetime | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    if at is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = at.replace(tzinfo=UTC).isoformat()
    done = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _mirror(tmp_path: Path) -> tuple[Path, str]:
    """A bare mirror holding one commit made at COMMIT_AT: (mirror, the commit)."""
    bare, work = tmp_path / "catchup.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "README.md").write_text("catch up\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "first", at=COMMIT_AT)
    _git(work, "push", "-q", str(bare), "main:main")
    return bare, _git(work, "rev-parse", "HEAD")


@contextlib.contextmanager
def _reader(org: str, subject: str, *namespaces: str, admin: bool = False) -> Iterator[None]:
    """In-process calls in this block act as `subject`, a viewer of `namespaces`, or their
    admin with `admin`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=namespaces,
            roles=(Role.ADMIN if admin else Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


def _ledger_row(org: str, ns: str, pr: int, at: datetime, files: list[str], branch: str) -> Any:
    from server.code.store.index.rows import pr_history_row

    return pr_history_row(
        org=org,
        namespace=ns,
        pr_number=pr,
        title=f"Change {pr}",
        body_excerpt="",
        author="alice",
        files=files,
        target_branch=branch,
        opened_at=at - timedelta(hours=3),
        merged_at=at,
        merge_commit_sha=f"{pr:040x}",
        head_ref=f"change/{pr}",
    )


@pytest.fixture
async def area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> AsyncIterator[dict[str, Any]]:
    """`acme/catchup` registered under a fresh org with its mirror and the ledger rows of
    LEDGER, plus BULK pull requests under `bulk/`, two to a second; PR history and read
    receipts on, every live replica able to erase a receipt."""
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.code.store.index.base import CodeRepoBase
    from server.core import instances
    from server.core.ch import get_client
    from server.memory.store import read_receipts as receipts_store
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(
        instances, "live_rows", lambda: [{"schema_version": receipts_store.MIGRATION_V2}]
    )
    nonce = uuid.uuid4().hex[:8]
    org = unique_org("catch-up")
    trunk = f"code-catchup-{nonce[:6]}"
    bare, commit = _mirror(tmp_path)
    entry = RepoConfig(
        org=org,
        namespace=trunk,
        repo="acme/catchup",
        git_dir=str(bare),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    rows = [
        _ledger_row(org, trunk, pr, NOW - timedelta(days=days), files, branch)
        for pr, days, files, branch in LEDGER
    ]
    bulk_start = NOW - timedelta(days=20)
    rows += [
        _ledger_row(
            org,
            trunk,
            1000 + i,
            bulk_start + timedelta(seconds=(i + 1) // 2),
            ["bulk/x.py"],
            "main",
        )
        for i in range(BULK)
    ]
    await CodeRepoBase().insert_rows("code_pr_history", rows)
    yield {"org": org, "trunk": trunk, "commit": commit}
    set_registry_repos([], frozenset())


@pytest.fixture
async def linked(area: dict[str, Any]) -> dict[str, Any]:
    """`area` with what a catch-up gathers for #2: a decision of the code namespace on
    `src/billing/a.py`, the stored brief of #2, and a run of a team namespace linked to #2
    by `run.complete`, with a passing check and a decision."""
    from server.code.app.index import review_brief as rb
    from server.code.app.index.review_brief_build import brief_row
    from server.code.store.index.base import CodeRepoBase
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record
    from server.memory.app.write import handle_memory_set
    from server.tasks.api.models_run import CheckIn, RunBeginInput, RunCompleteInput
    from server.tasks.app.run import handle_run_begin, handle_run_complete

    org, trunk = area["org"], area["trunk"]
    nonce = uuid.uuid4().hex[:8]
    team, run_id = f"team-{nonce}", f"run-catchup-{nonce}"
    await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=trunk,
            agent="claude-code",
            memory_key="design/billing-decimal",
            value="Decided billing amounts are Decimal, never float.",
            memory_type="decision",
            files=["src/billing/a.py"],
        )
    )
    symbols = [
        {"qualified_name": "src.billing.a::total", "path": "src/billing/a.py", "fan_in": 4},
        {"qualified_name": "src.billing.b::_round", "path": "src/billing/b.py", "fan_in": 0},
    ]
    payload = {
        "v": rb.PAYLOAD_VERSION,
        "pr_number": 2,
        "merge_sha": f"{2:040x}",
        "built_at": "2026-01-01T00:00:00Z",
        "indexed_commit": area["commit"],
        "sections": {
            "symbols": rb.section(
                rb.SERVED, verdict="touched", rows=symbols, note="2 functions changed in 2 files"
            ),
        },
    }
    await CodeRepoBase().insert_rows("code_review_briefs", [brief_row(org, trunk, payload)])
    await handle_run_begin(
        RunBeginInput(
            org=org,
            namespace=team,
            agent="claude-code",
            user_id="bob",
            run_id=run_id,
            goal=f"Total invoices in Decimal {nonce}",
            repo=REMOTE,
            branch="change/2",
            presence="on",
        )
    )
    await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=team,
            agent="claude-code",
            run_id=run_id,
            category="billing",
            scenario=f"How totals add up {nonce}",
            reasoning="Float sums drift.",
            outcome=f"Sum in Decimal {nonce}",
        )
    )
    await handle_run_complete(
        RunCompleteInput(
            org=org,
            namespace=team,
            run_id=run_id,
            status="completed",
            pr_number=2,
            checks=[CheckIn(name="pytest", command=f"pytest tests/{nonce}", result="pass")],
        )
    )
    return {**area, "team": team, "run_id": run_id, "nonce": nonce}


async def _catch_up(w: dict[str, Any], subject: str = ALICE, **kw: Any) -> Any:
    from server.code.api.models_history import CodeCatchUpInput
    from server.code.app.catch_up import handle_code_catch_up

    namespaces = kw.pop("namespaces", (w["trunk"],))
    with _reader(w["org"], subject, *namespaces, admin=kw.pop("admin", False)):
        return await handle_code_catch_up(
            CodeCatchUpInput(org=w["org"], repo="acme/catchup", **{"prefix": "src/", **kw})
        )


def _receipts(ch: Any, w: dict[str, Any]) -> list[dict[str, Any]]:
    return list(
        ch.query(
            "SELECT kind, item_key, version, run_id, actor, user_id FROM loom.read_receipts"
            " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY ts, version",
            parameters={"org": w["org"], "ns": w["trunk"]},
        ).named_results()
    )


def _listed(out: Any) -> list[tuple[str, list[int]]]:
    return [(g.module, [p.pr_number for p in g.prs]) for g in out.groups]


def _numbers(out: Any) -> list[int]:
    return [p.pr_number for g in out.groups for p in g.prs]


@pytest.mark.asyncio
async def test_a_first_catch_up_reads_the_last_thirty_days_and_keeps_nothing(
    area: dict[str, Any], ch_client: Any
) -> None:
    out = await _catch_up(area)
    assert out.since_resolved == "default"
    assert _listed(out) == [("src/billing/", [2, 4]), ("src/db/", [3])]
    four = out.groups[0].prs[1]
    assert four.url == "https://github.com/acme/catchup/pull/4"
    assert (four.brief_stored, four.runs, four.checks.names) == (False, [], [])
    assert out.coverage.model_dump() == {
        "pr_history": "on",
        "indexed": True,
        "pr_history_from": (NOW - timedelta(days=40)).date().isoformat(),
        "receipts": "on",
    }
    assert (out.truncated, out.remembered, out.remember_cause) == (False, False, "not_requested")
    assert (out.repo, out.namespace, out.causes) == ("acme/catchup", area["trunk"], [])
    assert _receipts(ch_client, area) == []
    # since a commit: after its commit time on the mirror
    since_commit = await _catch_up(area, since=area["commit"][:10])
    assert since_commit.since_resolved == "commit" and _numbers(since_commit) == [4, 3]
    # a file, and a symbol the index does not hold
    assert _listed(await _catch_up(area, prefix="", path="src/db/c.py")) == [("src/db/", [3])]
    assert (await _catch_up(area, prefix="", symbol="Nowhere")).groups == []


@pytest.mark.asyncio
async def test_a_folder_since_a_date_lists_the_ledger_with_briefs_decisions_and_runs(
    linked: dict[str, Any], ch_client: Any
) -> None:
    w = linked
    since = (NOW - timedelta(days=12)).date()
    truth = [
        int(r["pr_number"])
        for r in ch_client.query(
            "SELECT pr_number FROM loom.code_pr_history FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL"
            " AND merged_at >= {since:Date} AND target_branch IN ('', 'main')"
            " AND arrayExists(f -> startsWith(f, 'src/'), files)"
            " ORDER BY merged_at, pr_number",
            parameters={"org": w["org"], "ns": w["trunk"], "since": since},
        ).named_results()
    ]
    assert truth == [2, 3, 4]

    async def gathered() -> Any:
        out = await _catch_up(w, since=since.isoformat(), namespaces=(w["trunk"], w["team"]))
        two = out.groups[0].prs[0]
        return out if any(d.via == "path" for d in two.decisions) else None

    out = await eventually(gathered, description="the decision on src/billing/a.py")
    assert (out.since_resolved, out.since_at) == ("date", f"{since.isoformat()}T00:00:00Z")
    assert sorted(_numbers(out)) == sorted(truth)
    assert _listed(out) == [("src/billing/", [2, 4]), ("src/db/", [3])]
    assert out.causes == []
    two, four = out.groups[0].prs
    assert (two.headline, two.brief_stored) == ("2 functions changed in 2 files", True)
    assert [c.model_dump() for c in two.callers_changed] == [
        {"symbol": "src.billing.a::total", "path": "src/billing/a.py", "fan_in": 4}
    ]
    [run] = two.runs
    assert (run.run_id, run.namespace, run.link_source) == (w["run_id"], w["team"], "explicit")
    assert run.goal == f"Total invoices in Decimal {w['nonce']}"
    assert run.checks is None and run.decisions is None
    assert two.checks.model_dump() == {"passed": 1, "failed": 0, "names": ["pytest"]}
    assert [(d.memory_key, d.namespace, d.via) for d in two.decisions][0] == (
        "design/billing-decimal",
        w["trunk"],
        "path",
    )
    [by_run] = [d for d in two.decisions if d.via == "run"]
    assert (by_run.namespace, by_run.run_id) == (w["team"], w["run_id"])
    assert by_run.line == f"How totals add up {w['nonce']} -> Sum in Decimal {w['nonce']}"
    # #4 changed the decided file too, with no brief and no run
    assert [d.memory_key for d in four.decisions] == ["design/billing-decimal"]
    assert (four.brief_stored, four.runs, four.checks.names) == (False, [], [])
    # a reader of the code namespace alone gets the same list without the run
    alone = await _catch_up(w, since=since.isoformat())
    assert _listed(alone) == _listed(out) and alone.groups[0].prs[0].runs == []
    assert w["nonce"] not in str(alone.model_dump(mode="json"))
    # its maintainer gets the run's presence and its checks, not its goal or decisions
    from server.tasks.domain.run_visibility import LINKED_PRESENCE_KEYS

    kept = await _catch_up(w, since=since.isoformat(), admin=True)
    assert _listed(kept) == _listed(out)
    two = kept.groups[0].prs[0]
    [run] = two.runs
    shown = run.model_dump(mode="json")
    assert (shown["run_id"], shown["presence_only"]) == (w["run_id"], True)
    assert set(shown) <= LINKED_PRESENCE_KEYS and "goal" not in shown
    assert two.checks.model_dump() == {"passed": 1, "failed": 0, "names": ["pytest"]}
    assert two.decisions and all(d.via == "path" for d in two.decisions)
    # The nonce is in the run's id and namespace too: its texts are what must not show.
    wire = str(kept.model_dump(mode="json"))
    for text in ("Total invoices", "How totals add up", "Sum in Decimal", "pytest tests/"):
        assert text not in wire, text


@pytest.mark.asyncio
async def test_remember_keeps_the_newest_pr_and_the_next_read_starts_after_it(
    area: dict[str, Any], ch_client: Any
) -> None:
    from server.code.domain import catch_up as cu
    from server.code.domain.time_window import iso_z
    from server.code.store.index.base import CodeRepoBase

    kept = await _catch_up(area, remember=True)
    assert (kept.remembered, kept.remember_cause) == (True, "")
    [receipt] = _receipts(ch_client, area)
    merged_4 = NOW - timedelta(days=5)
    assert receipt == {
        "kind": "code_catch_up",
        "item_key": "prefix:src/",
        "version": cu.encode_cursor(merged_4, 4),
        "run_id": "-",
        "actor": ALICE,
        "user_id": "-",
    }
    again = await _catch_up(area)
    assert (again.since_resolved, again.groups) == ("receipt", [])
    assert again.since_at == iso_z(merged_4)
    # a read without remember leaves the position where it was
    assert len(_receipts(ch_client, area)) == 1
    # so does a list from a date that ends before it
    older = await _catch_up(
        area,
        since=iso_z(NOW - timedelta(days=11)),
        until=iso_z(NOW - timedelta(days=9)),
        remember=True,
    )
    assert _numbers(older) == [2]
    assert (older.remembered, older.remember_cause) == (False, "already_past")
    assert len(_receipts(ch_client, area)) == 1
    # what merges next is listed alone
    newer = _ledger_row(
        area["org"], area["trunk"], 7, NOW - timedelta(hours=1), ["src/db/d.py"], "main"
    )
    await CodeRepoBase().insert_rows("code_pr_history", [newer])
    assert _listed(await _catch_up(area)) == [("src/db/", [7])]
    # another person, and another scope, start from the default window
    bob = await _catch_up(area, BOB)
    assert bob.since_resolved == "default" and _numbers(bob) == [2, 4, 3, 7]
    folder = await _catch_up(area, prefix="src/billing")
    assert folder.since_resolved == "default" and _numbers(folder) == [2, 4]


@pytest.mark.asyncio
async def test_a_long_list_pages_without_losing_a_pr_merged_in_the_same_second(
    area: dict[str, Any],
) -> None:
    first = await _catch_up(area, prefix="bulk", limit=200, remember=True)
    numbers = _numbers(first)
    assert numbers == list(range(1000, 1200)) and first.truncated and first.remembered
    # 1199, the last listed, merged in the same second as 1200
    assert first.next_since.endswith("#1199")
    rest = await _catch_up(area, prefix="bulk", limit=200, since=first.next_since)
    assert _numbers(rest) == list(range(1200, 1250)) and not rest.truncated
    # the position kept starts the next read at the same place
    after = await _catch_up(area, prefix="bulk", limit=200)
    assert after.since_resolved == "receipt" and _numbers(after) == list(range(1200, 1250))


@pytest.mark.asyncio
async def test_a_users_erasure_deletes_the_position(area: dict[str, Any], ch_client: Any) -> None:
    from server.erasure.store.steps_ledgers import delete_read_receipts_by_user

    await _catch_up(area, remember=True)
    await _catch_up(area, BOB, remember=True)
    assert {r["actor"] for r in _receipts(ch_client, area)} == {ALICE, BOB}
    assert await delete_read_receipts_by_user(area["org"], [ALICE.lower()]) == 1
    assert [r["actor"] for r in _receipts(ch_client, area)] == [BOB]
    out = await _catch_up(area)
    assert out.since_resolved == "default" and _numbers(out) == [2, 4, 3]


@pytest.mark.asyncio
async def test_a_caller_who_cannot_read_the_code_namespace_learns_nothing(
    area: dict[str, Any], ch_client: Any
) -> None:
    out = await _catch_up(area, namespaces=("team-other",), remember=True)
    assert out.coverage.indexed is False and out.groups == [] and out.repo == ""
    assert out.remember_cause == "nothing_returned"
    assert _receipts(ch_client, area) == []
