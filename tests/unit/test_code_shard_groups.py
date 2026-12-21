"""Shard groups: a pod serves one group (`code_shard_group`), runs the entries whose namespace
`code_shard_group_namespaces` lists in it, and wins them by the rendezvous hash among the
pods of that group. Nothing is stored."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.code.app.index import mirrors, shards
from server.core import leases
from server.settings import Settings, settings
from server.workers import leader
from tests.unit.claims_fake import FakeLeaseRows, lease_rows
from tests.unit.code_fixtures import repo_config

DEFAULT_PODS = ("loom-workers-0", "loom-workers-1")
HEAVY_PODS = ("loom-workers-heavy-0", "loom-workers-heavy-1")
GRACE_S = 600


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    shards._reset_for_tests()
    monkeypatch.setattr(settings, "code_shard_grace_s", GRACE_S)
    monkeypatch.setattr(settings, "code_shard_forming_s", 300)
    yield
    shards._reset_for_tests()


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> FakeLeaseRows:
    """Two default-group pods and two pods of the group `heavy`, presence rows renewed now."""
    rows = lease_rows(monkeypatch)
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    for pod in DEFAULT_PODS:
        rows.seed(shards.MEMBER_PREFIX + pod, f"{pod}:1")
    for pod in HEAVY_PODS:
        rows.seed(f"code_shard_group/heavy/{pod}", f"{pod}:1")
    return rows


def _on(monkeypatch: pytest.MonkeyPatch, pod: str, group: str = "", **listed: list[str]) -> None:
    """This process is `pod`, serving `group`; every process lists the same namespaces."""
    monkeypatch.setattr(shards, "host", lambda: pod)
    monkeypatch.setattr(settings, "code_shard_group", group)
    monkeypatch.setattr(settings, "code_shard_group_namespaces", json.dumps(listed))


def _entries(prefix: str, count: int = 24) -> list[Any]:
    return [
        repo_config(org="o", namespace=f"code-{prefix}-{n}", git_dir=f"/repos/o__{prefix}{n}.git")
        for n in range(count)
    ]


@pytest.mark.asyncio
async def test_a_pod_hashes_among_the_pods_of_its_own_group(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    assert await shards.members() == sorted(HEAVY_PODS)
    _on(monkeypatch, DEFAULT_PODS[0])
    assert await shards.members() == sorted(DEFAULT_PODS)
    # A build that reads `code_shard/` never meets a group's row.
    assert sorted(await leases.rows_renewed_within(shards.MEMBER_PREFIX, GRACE_S)) == sorted(
        shards.MEMBER_PREFIX + p for p in DEFAULT_PODS
    )


@pytest.mark.asyncio
async def test_each_pod_runs_only_its_groups_entries_and_nothing_runs_twice_or_by_nobody(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """One remote with two definitions, one in each group, and definitions no group lists."""
    kw = {"org": "o", "repo": "o/a", "git_dir": "/repos/o__a.git"}
    trunk = repo_config(namespace="code-a", git_branch="master", **kw)
    release = repo_config(namespace="code-a-26-8", git_branch="26.8", **kw)
    rest = _entries("r")
    everything = [trunk, release, *rest]
    ran: dict[str, list[str]] = {}
    for pod, group in [(p, "") for p in DEFAULT_PODS] + [(p, "heavy") for p in HEAVY_PODS]:
        _on(monkeypatch, pod, group, heavy=["code-a-26-8"])
        ran[pod] = [c.namespace for c in await shards.owned(everything)]
        pairs = [("o", c.namespace) for c in everything]
        by_name = {ns for _, ns in await shards.owned_namespaces(pairs)}
        assert by_name <= (
            {"code-a-26-8"} if group else {c.namespace for c in everything[:1] + rest}
        )
    assert set(ran[HEAVY_PODS[0]]) | set(ran[HEAVY_PODS[1]]) == {"code-a-26-8"}
    seen = [ns for names in ran.values() for ns in names]
    assert sorted(seen) == sorted(c.namespace for c in everything), "once each, none missed"
    assert "code-a" in ran[DEFAULT_PODS[0]] + ran[DEFAULT_PODS[1]]


@pytest.mark.asyncio
async def test_changing_the_list_and_restarting_moves_an_entry(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    (entry,) = _entries("m", 1)
    _on(monkeypatch, shards.owner(shards.mirror_key(entry), DEFAULT_PODS) or "")
    assert await shards.owned([entry]) == [entry]
    now = shards.owner(shards.mirror_key(entry), HEAVY_PODS) or ""
    _on(monkeypatch, now, "heavy", heavy=[entry.namespace])
    assert await shards.owned([entry]) == [entry]
    _on(monkeypatch, DEFAULT_PODS[0], heavy=[entry.namespace])
    assert await shards.owned([entry]) == [] and not await shards.kept([entry])


@pytest.mark.asyncio
async def test_the_backport_gap_worker_places_a_trunk_by_its_namespace(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    from server.code.app.index import bootstrap
    from server.code.workers import backport_gaps

    trunk = repo_config(org="o", namespace="code-t", git_dir="/repos/t.git", git_branch="master")
    reached: list[str] = []

    async def first_index(cfg: Any, _repo: Any) -> bool:
        reached.append(cfg.namespace)
        return True

    async def refused() -> set[str]:
        return set()

    monkeypatch.setattr(backport_gaps, "trunks", lambda: [(trunk, [])])
    monkeypatch.setattr(bootstrap, "awaits_first_index", first_index)
    monkeypatch.setattr(backport_gaps.org_registry, "work_refused", refused)
    run = backport_gaps.BackportGapsResult()
    pod = shards.owner(shards.mirror_key(trunk), HEAVY_PODS) or ""
    _on(monkeypatch, pod, "heavy", heavy=["code-t"])
    await backport_gaps._run(run, repo=object(), code_repo=object())
    assert reached == ["code-t"]
    reached.clear()
    _on(monkeypatch, DEFAULT_PODS[0], heavy=["code-t"])
    await backport_gaps._run(run, repo=object(), code_repo=object())
    assert reached == []


@pytest.mark.asyncio
async def test_the_release_branch_of_another_group_is_fetched_into_the_trunks_clone(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """`host_round` groups every configured entry by clone, whichever pod indexes it, and
    fetches the tips they published."""
    kw = {"org": "o", "repo": "o/a", "git_dir": "/repos/o__a.git"}
    trunk = repo_config(namespace="code-a", git_branch="master", **kw)
    release = repo_config(namespace="code-a-26-8", git_branch="26.8", **kw)
    _on(monkeypatch, DEFAULT_PODS[0], heavy=["code-a-26-8"])
    tips = {"code-a": "a" * 40, "code-a-26-8": "b" * 40}

    class _Repo:
        async def get_state(self, org: str, namespace: str, key: str) -> str:
            return tips[namespace]

        async def open_pr_heads(self, org: str, namespace: str) -> dict[int, str]:
            return {}

    (cfgs,) = mirrors._groups([trunk, release]).values()
    branches, _ = await mirrors._published_refs(_Repo(), cfgs)
    assert branches == {"master": "a" * 40, "26.8": "b" * 40}


@pytest.mark.parametrize(
    "raw",
    [
        '{"heavy": ["code-a"], "other": ["code-a"]}',
        '{"Heavy Pods": ["code-a"]}',
        '{"heavy": "code-a"}',
        '{"heavy": null}',
        '{"heavy": [["code-a"]]}',
        '{"heavy": [123]}',
        '{"heavy": [""]}',
    ],
)
def test_a_list_that_places_a_namespace_twice_or_names_a_bad_group_is_refused(raw: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(code_shard_group_namespaces=raw)  # type: ignore[call-arg]
    assert Settings(code_shard_group_namespaces='{"heavy": ["code-a"]}')  # type: ignore[call-arg]
