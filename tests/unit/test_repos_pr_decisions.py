"""`code.repos` rows carry a repository's PR decision switches (`pr_decisions`) only for
a caller who maintains its trunk (the gate `code.repo.set_pr_decisions` takes), with the
switches as the trunk's state holds them, why read-back cannot take effect, one cost cap
read per trunk, and one grouped count of the undecided decisions read back from merged
PRs."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import CodeReposInput
from server.code.api.models_status import CodeIndexStatusOutput
from server.code.app import index_status, pr_decisions_state
from server.code.app import repos as repos_mod
from server.code.domain import pr_decisions as pd
from server.memory.app import code_plane_reads
from server.observability import degradations
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

ORG = "acme"


def _cfg(ns: str, repo: str, branch: str = "main") -> Any:
    return repo_config(
        org=ORG,
        namespace=ns,
        repo=repo,
        git_remote=f"https://github.com/{repo}.git",
        git_branch=branch,
        classification="standard",
        org_readable=True,
    )


class World:
    def __init__(self) -> None:
        self.admin_of: set[str] = set()
        self.state: dict[str, dict[str, Any]] = {}  # namespace -> its state rows
        self.counted: list[list[tuple[str, str]]] = []
        self.counts: dict[tuple[str, str], int] | None = {}
        self.caps_read: list[str] = []  # the trunks whose cost cap was read


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    import server.code.domain.index.repos as repos

    w = World()
    entries = [
        _cfg("code-shop", "acme/shop"),
        _cfg("code-shop-1-2", "acme/shop", "1.2"),
        _cfg("code-site", "acme/site"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _refresh() -> None:
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)

    async def _status(cfg: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state=w.state.get(cfg.namespace, {}),
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=0.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()

    async def _gate(
        auth: Any, role: Any, org: Any = None, namespace: Any = None, **kw: Any
    ) -> None:
        if role is Role.ADMIN and namespace not in w.admin_of:
            raise PermissionError("admin required")

    monkeypatch.setattr(authz, "check_authorized", _gate)

    async def _directory(auth: Any) -> Any:
        return repos_mod._DirectoryState({}, {}, {}, {}, set())

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _directory)

    async def _count(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        w.counted.append(list(pairs))
        if w.counts is None:
            raise RuntimeError("timeout")
        return w.counts

    monkeypatch.setattr(code_plane_reads, "undecided_pr_decisions", _count)

    async def _budget(org: str, ns: str, **kw: Any) -> Any:
        w.caps_read.append(ns)
        return SimpleNamespace(cap_source="namespace")

    monkeypatch.setattr(pr_decisions_state, "budget_snapshot", _budget)
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: True)
    nc.reset()
    set_current_auth(
        AuthInfo(
            subject="m@acme",
            org=ORG,
            namespaces=("m",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    yield w
    nc.reset()
    set_current_auth(None)


async def test_only_maintainers_get_pr_decisions(world: World) -> None:
    """Fails when a caller who does not maintain a repository's trunk sees its switches,
    a branch row of a maintained trunk lacks them, the switch or its time is not the
    trunk's stored one, or the count is read per repository."""
    world.admin_of = {"code-shop"}
    world.state["code-shop"] = {
        pr_decisions_state.STATE_KEY: {
            "value": "off",
            "detail": pd.detail_of(pd.PrDecisionsState(offers=False, set_at=datetime(2026, 3, 1))),
        }
    }
    world.counts = {(ORG, "code-shop"): 3}
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    rows = {r.namespace: r for r in out.repos}
    assert rows["code-site"].pr_decisions is None
    for ns in ("code-shop", "code-shop-1-2"):
        got = rows[ns].pr_decisions
        assert got is not None, ns
        assert (got.namespace, got.offers, got.undecided) == ("code-shop", False, 3)
        assert got.set_at == "2026-03-01T00:00:00.000Z"
        assert got.effects.offers == pd.offers_sentence("acme/shop", "github")
    assert world.counted == [[(ORG, "code-shop")]]

    # nobody maintains anything: no switches, and no count read
    world.admin_of = set()
    world.counted.clear()
    index_status.reset_repo_status_cache()
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert all(r.pr_decisions is None for r in out.repos)
    assert world.counted == []


async def test_a_trunk_with_no_switch_row_reads_offers_on(world: World) -> None:
    world.admin_of = {"code-site"}
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="acme/site"))
    (row,) = out.repos
    assert row.pr_decisions is not None
    assert (row.pr_decisions.offers, row.pr_decisions.undecided, row.pr_decisions.set_at) == (
        True,
        0,
        "",
    )


async def test_count_failure_leaves_undecided_null(world: World) -> None:
    """Fails when a count that could not be read shows as zero (no Review line), or stops
    the listing."""
    world.admin_of = {"code-shop", "code-site"}
    world.counts = None
    with degradations.scoped():
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
        notes = degradations.current()
    assert len(out.repos) == 3
    for row in out.repos:
        assert row.pr_decisions is not None and row.pr_decisions.undecided is None
    assert world.counted == [[(ORG, "code-shop"), (ORG, "code-site")]]
    assert any("pr_decisions_undecided_unread" in n for n in notes), notes


async def test_a_published_status_keeps_the_switch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the slim status one process publishes for the others drops the switch
    row: a listing another process serves from it would show offers on."""
    row = {
        "value": "off",
        "detail": pd.detail_of(pd.PrDecisionsState(offers=False)),
        "updated_at": "2026-09-19 00:00:00",
    }
    st = CodeIndexStatusOutput(
        org=ORG,
        namespace="code-site",
        repo="acme/site",
        branch="main",
        state={
            pr_decisions_state.STATE_KEY: row,
            "coverage": {"value": "{}", "detail": "", "updated_at": ""},
        },
    )
    raw = index_status.slim_status_snapshot_json(st)
    published = index_status.published_status_snapshot(
        {index_status.STATUS_SNAPSHOT_KEY: {"value": raw, "updated_at": datetime.now(UTC)}}
    )
    assert published is not None
    assert published.state == {pr_decisions_state.STATE_KEY: row}

    async def _published(cfg: Any) -> CodeIndexStatusOutput:
        return published

    monkeypatch.setattr(index_status, "_repo_status", _published)
    world.admin_of = {"code-site"}
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="acme/site"))
    (listed,) = out.repos
    assert listed.pr_decisions is not None and listed.pr_decisions.offers is False


async def test_read_back_fields_come_from_the_trunk_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read-back switch, its sentence or its causes are not the trunk's, a
    branch row reads the cost cap again, or the causes are left out while read-back is
    off."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    since = datetime(2026, 3, 1, 12)
    world.admin_of = {"code-shop"}
    world.state["code-shop"] = {
        pr_decisions_state.STATE_KEY: {
            "value": "on",
            "detail": pd.detail_of(pd.PrDecisionsState(read_back=True, read_back_since=since)),
        },
        "git_head": {"value": "a" * 40},
    }
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="acme/shop"))
    for row in out.repos:
        got = row.pr_decisions
        assert got is not None
        assert (got.read_back, got.read_back_since) == (True, "2026-03-01T12:00:00.000Z")
        assert got.effects.read_back == pd.read_back_sentence("acme/shop", per_day=200, capped=True)
        assert got.inactive_because == [] and got.inactive_lines == []
    assert world.caps_read == ["code-shop"]

    # no first index yet, read-back off: the cause still shows, for the confirm
    del world.state["code-shop"]["git_head"]
    world.state["code-shop"][pr_decisions_state.STATE_KEY] = {"value": "on", "detail": ""}
    index_status.reset_repo_status_cache()
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="acme/shop"))
    got = out.repos[0].pr_decisions
    assert got is not None and got.read_back is False
    assert got.inactive_because == ["awaiting_first_index"]
    assert got.inactive_lines == ["Not reading: its first index has not finished."]


async def test_an_unread_cost_cap_leaves_out_the_cap_clause(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cost cap that could not be read fails the listing, keeps a cap clause
    in the read-back sentence, or leaves no degradation note."""

    async def unread(org: str, ns: str, **kw: Any) -> Any:
        raise RuntimeError("budget read timed out")

    monkeypatch.setattr(pr_decisions_state, "budget_snapshot", unread)
    world.admin_of = {"code-shop"}
    with degradations.scoped():
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
        notes = degradations.current()
    assert len(out.repos) == 3
    for ns in ("code-shop", "code-shop-1-2"):
        got = next(r for r in out.repos if r.namespace == ns).pr_decisions
        assert got is not None, ns
        assert got.effects.read_back == pd.read_back_sentence("acme/shop", per_day=200, capped=None)
    assert any("pr_decisions_cap_unread" in n for n in notes), notes
