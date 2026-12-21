"""`code.repo.set_pr_decisions`: a maintainer turns a repository's decision offers or
read-back on or off on its trunk code namespace (`server.code.app.repo_admin`).

The registry is two entries of one repository, its trunk and a branch, and the state rows
are a dict behind a stand-in for the store's three calls the op makes. Each save's claim is
granted at once unless a test holds it. The trunk's first index finished, PR history is on,
a model is configured, and the trunk has no daily cost cap."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_repos import CodeRepoSetPrDecisionsInput
from server.code.app import pr_decisions_state, repo_admin
from server.code.app.index import repo_registry
from server.code.domain import pr_decisions as pd
from server.code.domain.index import repos
from server.core import leases
from server.core.errors import OverloadedError, ValidationError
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
        self.claims: list[tuple[str, dict[str, Any]]] = []  # each save's claim, by name
        self.claim_held_elsewhere = False
        self.claimed = False  # a save holds the claim now
        self.reads_claimed: list[bool] = []  # whether each switch row read ran under it

    async def state_entries(
        self, pairs: list[tuple[str, str]], key: str
    ) -> dict[tuple[str, str], dict[str, str]]:
        self.reads_claimed.append(self.claimed)
        return {(o, n): row for (o, n, k), row in self.rows.items() if k == key and (o, n) in pairs}

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        assert self.claimed, "a save writes the switch row under its claim"
        self.writes.append((org, ns, key, value, detail))
        self.rows[(org, ns, key)] = {"value": value, "detail": detail}

    async def get_state_or_none(self, org: str, ns: str, key: str) -> str | None:
        row = self.rows.get((org, ns, key))
        return row["value"] if row else None


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> _States:
    got = _States()

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    got.rows[(ORG, TRUNK, "git_head")] = {"value": "a" * 40, "detail": ""}
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(
        repos, "configured_repos", lambda: [_entry(TRUNK, "main"), _entry(BRANCH, "1.2")]
    )
    monkeypatch.setattr(pr_decisions_state, "CodeRepo", lambda: got)
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: True)

    async def uncapped(org: str, ns: str, **kw: Any) -> Any:
        return SimpleNamespace(cap_source="uncapped")

    monkeypatch.setattr(pr_decisions_state, "budget_snapshot", uncapped)

    @contextlib.asynccontextmanager
    async def holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        got.claims.append((name, kw))
        got.claimed = not got.claim_held_elsewhere
        try:
            yield got.claimed
        finally:
            got.claimed = False

    monkeypatch.setattr(leases, "holding", holding)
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
    del states.rows[(ORG, TRUNK, pr_decisions_state.STATE_KEY)]
    out = await _ask(offers=True)
    assert states.writes == [] and out.previous_offers is True and out.set_at == ""


async def test_a_save_takes_the_trunks_claim(states: _States) -> None:
    """Fails when a save reads or writes the switch row outside the trunk's claim (two saves
    of different switches that overlap would keep only the later's), a claim that may
    end before an unanswered insert lands, or a claim held elsewhere is not a retryable
    refusal with nothing written."""
    await _ask(offers=False)
    assert states.reads_claimed == [True]
    assert states.claims == [
        (f"pr_decisions:{ORG}:{TRUNK}", {"ttl_s": 60, "wait_s": 5.0, "settle_writes": True})
    ]
    states.claim_held_elsewhere = True
    with pytest.raises(OverloadedError, match="another save of acme/shop's PR decisions"):
        await _ask(read_back=True)
    assert len(states.writes) == 1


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


async def test_nothing_to_set_needs_both_omitted(states: _States) -> None:
    """Fails when read-back sent alone is refused as naming no switch."""
    out = await _ask(read_back=False)
    assert (out.read_back, out.previous_read_back, out.read_back_since) == (False, False, "")
    assert states.writes == []  # read-back was already off


async def test_read_back_alone_keeps_offers(states: _States) -> None:
    """Fails when turning read-back on touches the stored offers switch, or the answer
    misstates when read-back was turned on."""
    await _ask(offers=False)
    out = await _ask(read_back=True)
    assert (out.offers, out.previous_offers) == (False, False)
    assert (out.read_back, out.previous_read_back) == (True, False)
    stored = await pr_decisions_state.read_state(ORG, TRUNK)
    assert stored.offers is False and stored.read_back is True
    assert stored.read_back_since is not None and out.read_back_since == out.set_at
    assert out.effects.read_back == pd.read_back_sentence("acme/shop", per_day=200, capped=False)
    assert out.inactive_because == [] and out.inactive_lines == []
    # the same switch again keeps the time it was turned on
    again = await _ask(read_back=True)
    assert again.read_back_since == out.read_back_since and len(states.writes) == 2


async def test_turn_on_answers_causes(states: _States, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when read-back turned on where it cannot take effect is refused, or the answer
    leaves out why; or when the causes are answered while it is off."""
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    out = await _ask(read_back=True)
    assert out.read_back is True
    assert out.inactive_because == ["pr_history_off"]
    assert out.inactive_lines == [pd.cause_line("pr_history_off", "github.com")]
    del states.rows[(ORG, TRUNK, "git_head")]
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: False)
    again = await _ask(read_back=True)
    assert again.inactive_because == ["pr_history_off", "awaiting_first_index", "no_model"]
    off = await _ask(read_back=False)
    assert (off.read_back, off.read_back_since, off.inactive_because) == (False, "", [])
