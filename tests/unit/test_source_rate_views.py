"""A source's upstream budget on `knowledge.source.list` and `.inspect`: a namespace
admin reads it, with the declared rate on inspect; a viewer reads null and costs no budget
read; a budget store that does not answer leaves the rate null with a note and the answer
served."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.auth.authz import Role
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import sources as app
from server.knowledge.app import sync_health
from server.observability import degradations
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

NAME = "design-decks"


def _seeded(fake: _Store, budgets: FakeBudgets) -> float:
    """A source declared at 2 requests a second whose budget is paused for two minutes:
    the pause's end, on the store's clock."""
    asyncio.run(app.handle_knowledge_source_add(_add(rate_budget={"declared_rps": 2.0})))
    src = fake.rows[(ORG, NS, NAME)]
    key = BudgetKey(ORG, f"source:{src.source_id}", src.kind, "default")
    until = budgets.now + 120
    budgets.rows[key] = dataclasses.replace(gcra.EMPTY, declared_rps=2.0, paused_until=until)
    return until


def _viewer(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The caller reads the namespace and administers nothing; each budget read is kept."""

    async def held(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return role != Role.ADMIN

    asked: list[Any] = []

    async def states_for(org: str, budgets: Any) -> Any:
        asked.append(budgets)
        return {}

    monkeypatch.setattr(app.authz, "row_in_scope", held)
    monkeypatch.setattr(upstream_budget, "states_for", states_for)
    return asked


def _list() -> Any:
    return asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )


def _inspect() -> Any:
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
    return asyncio.run(app.handle_knowledge_source_inspect(body))


def test_an_admin_reads_the_budget_and_its_pause_on_the_list_and_inspect(
    fake: _Store, upstream_budgets: FakeBudgets
) -> None:
    until = _seeded(fake, upstream_budgets)
    [entry] = _list().sources
    assert entry.rate is not None
    assert (entry.rate.state, entry.rate.declared_rps) == ("paused", 2.0)
    expected = sync_health.paused_text(upstream_budget._at(until))
    assert entry.rate.paused_until == expected
    seen = _inspect()
    assert seen.rate == entry.rate
    assert seen.rate_budget is not None and seen.rate_budget.declared_rps == 2.0


def test_a_viewer_reads_no_budget_and_costs_no_read(
    fake: _Store, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seeded(fake, upstream_budgets)
    asked = _viewer(monkeypatch)
    [entry] = _list().sources
    seen = _inspect()
    assert entry.rate is None and seen.rate is None and seen.rate_budget is None
    assert asked == []
    # Left out of the answer, not sent as null.
    assert "rate" not in entry.model_dump() and "rate_budget" not in seen.model_dump()


def test_a_store_that_does_not_answer_leaves_the_rate_null_and_the_list_served(
    fake: _Store, upstream_budgets: FakeBudgets
) -> None:
    _seeded(fake, upstream_budgets)
    upstream_budgets.down = True

    async def listed() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        return out, degradations.current()

    out, noted = asyncio.run(listed())
    [entry] = out.sources
    assert entry.name == NAME and entry.rate is None
    assert "knowledge.source.list: rate_unread (Unavailable)" in noted


def test_a_page_reads_its_budgets_at_once(
    fake: _Store, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("design-decks", "handbook", "specs"):
        asyncio.run(app.handle_knowledge_source_add(_add(name=name)))
    asked: list[Any] = []
    states_for = upstream_budget.states_for

    async def counted(org: str, budgets: Any) -> Any:
        asked.append(budgets)
        return await states_for(org, budgets)

    monkeypatch.setattr(upstream_budget, "states_for", counted)
    listed = _list().sources
    assert len(listed) == 3 and len(asked) == 1 and len(asked[0]) == 3
    assert all(e.rate is not None and e.rate.state == "unknown" for e in listed)


def _connected(fake: _Store, budgets: FakeBudgets) -> None:
    """The seeded source as another person's connected source: its budget is the account
    connection's, paused for two minutes."""
    src = fake.rows[(ORG, NS, NAME)]
    connected = dataclasses.replace(
        src, credential_mode="connected", owner_subject="someone-else", connection_id="conn-1"
    )
    fake.rows[(ORG, NS, NAME)] = connected
    key = BudgetKey(ORG, "connection:conn-1", src.kind, "default")
    budgets.rows[key] = dataclasses.replace(gcra.EMPTY, paused_until=budgets.now + 120)


def test_an_admin_reads_no_budget_of_another_persons_connected_source(
    fake: _Store, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection's budget counts its owner's work in every namespace: an admin who
    is not its owner is shown neither the budget nor the declared rate, which the owner
    alone sets, and the list and inspect read none."""
    _seeded(fake, upstream_budgets)
    _connected(fake, upstream_budgets)
    asked: list[Any] = []
    states_for = upstream_budget.states_for

    async def counted(org: str, budgets: Any) -> Any:
        asked.append(budgets)
        return await states_for(org, budgets)

    monkeypatch.setattr(upstream_budget, "states_for", counted)
    [entry] = _list().sources
    seen = _inspect()
    assert entry.rate is None and seen.rate is None and asked == []
    assert seen.rate_budget is None


def test_the_owner_of_a_connected_source_reads_its_budget(
    fake: _Store, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seeded(fake, upstream_budgets)
    _connected(fake, upstream_budgets)

    async def owner(src: Any, caller: Any) -> tuple[bool, bool]:
        return True, True

    monkeypatch.setattr(app, "_source_access", owner)
    [entry] = _list().sources
    assert entry.rate is not None and entry.rate.state == "paused"
    seen = _inspect()
    assert seen.rate == entry.rate
    assert seen.rate_budget is not None and seen.rate_budget.declared_rps == 2.0
