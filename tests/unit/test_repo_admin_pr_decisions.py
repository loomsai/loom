"""`code.repo.set_pr_decisions`: a maintainer turns a repository's decision offers on or
off on its trunk code namespace (`server.code.app.repo_admin`).

The registry is two entries of one repository, its trunk and a branch, and the state rows
are a dict behind a stand-in for the store's two calls the op makes."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.code.api.models_repos import CodeRepoSetPrDecisionsInput
from server.code.app import pr_decisions_state, repo_admin
from server.code.app.index import repo_registry
from server.code.domain import pr_decisions as pd
from server.code.domain.index import repos
from server.core.errors import ValidationError
from server.operations.base import Role
from server.settings import settings

pytestmark = pytest.mark.asyncio

ORG = "acme"
TRUNK = "code-shop"
BRANCH = "code-shop-1-2"


def _entry(namespace: str, branch: str) -> repos.RepoConfig:
    return repos.RepoConfig(
        org=ORG,
        namespace=namespace,
        repo="acme/shop",
        git_dir="/srv/mirrors/shop.git",
        git_remote="https://github.com/acme/shop.git",
        git_branch=branch,
        path_prefixes=("",),
        github_token="",
    )


class _States:
    """The `code_index_state` rows by (org, namespace, key), and each write."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, str]] = {}
        self.writes: list[tuple[str, str, str, str, str]] = []

    async def state_entries(
        self, pairs: list[tuple[str, str]], key: str
    ) -> dict[tuple[str, str], dict[str, str]]:
        return {(o, n): row for (o, n, k), row in self.rows.items() if k == key and (o, n) in pairs}

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes.append((org, ns, key, value, detail))
        self.rows[(org, ns, key)] = {"value": value, "detail": detail}


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> _States:
    got = _States()

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(
        repos, "configured_repos", lambda: [_entry(TRUNK, "main"), _entry(BRANCH, "1.2")]
    )
    monkeypatch.setattr(pr_decisions_state, "CodeRepo", lambda: got)
    return got


def _ask(namespace: str = TRUNK, **kw: Any) -> Any:
    return repo_admin.handle_code_repo_set_pr_decisions(
        CodeRepoSetPrDecisionsInput(org=ORG, namespace=namespace, **kw)
    )


async def test_the_op_is_audited_and_needs_the_admin_role() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["code.repo.set_pr_decisions"]
    assert op.required_role == Role.ADMIN and op.audit and op.idempotent and not op.read_only
    assert op.maturity == "experimental" and op.input_model is CodeRepoSetPrDecisionsInput


async def test_nothing_to_set_is_422(states: _States) -> None:
    """Fails when a call that names no switch writes, or answers as if it set one."""
    with pytest.raises(ValidationError) as e:
        await _ask()
    assert e.value.to_detail()["code"] == "NOTHING_TO_SET"
    assert states.writes == []


async def test_branch_namespace_is_422_naming_the_trunk(states: _States) -> None:
    """Fails when a branch index takes the switch, or the refusal does not name the
    namespace that does."""
    with pytest.raises(ValidationError, match=f"trunk code namespace, {TRUNK}"):
        await _ask(BRANCH, offers=False)
    with pytest.raises(ValidationError) as e:
        await _ask("code-nope", offers=False)
    assert e.value.to_detail()["code"] == "NOT_A_REPO"
    assert states.writes == []


async def test_same_switch_writes_nothing(states: _States) -> None:
    """Fails when the same switch sent again writes a row, or the answer misstates what
    was stored before or when."""
    stored = pd.detail_of(pd.switched(pd.DEFAULT, True, None, now=datetime(2026, 3, 1, 12)))
    states.rows[(ORG, TRUNK, pr_decisions_state.STATE_KEY)] = {"value": "on", "detail": stored}
    out = await _ask(offers=True)
    assert states.writes == []
    assert (out.offers, out.previous_offers, out.namespace) == (True, True, TRUNK)
    assert out.set_at == "2026-03-01T12:00:00.000Z"
    # no row at all reads as on: turning it on writes nothing either
    states.rows.clear()
    out = await _ask(offers=True)
    assert states.writes == [] and out.previous_offers is True and out.set_at == ""


async def test_offers_off_keeps_read_back_off(states: _States) -> None:
    """Fails when turning offers off writes another row than the trunk's `pr_decisions`,
    turns read-back on, or answers without the effect sentence or the time it stored."""
    out = await _ask(offers=False)
    assert (out.offers, out.previous_offers) == (False, True)
    assert out.effects.offers == pd.offers_sentence("acme/shop", "github")
    [(org, ns, key, value, detail)] = states.writes
    assert (org, ns, key, value) == (ORG, TRUNK, "pr_decisions", "off")
    written = json.loads(detail)
    assert (written["offers"], written["read_back"], written["read_back_since"]) == (
        False,
        False,
        None,
    )
    assert written["set_at"] and written["set_at"] == out.set_at
    # read back as stored, then on again
    assert (await pr_decisions_state.read_state(ORG, TRUNK)).offers is False
    out = await _ask(offers=True)
    assert (out.offers, out.previous_offers) == (True, False)
    assert [w[3] for w in states.writes] == ["off", "on"]
