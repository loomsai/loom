"""`server.knowledge.app.source_draw`: the scope each entry point of a source opens, whom it
draws as, how long it waits for the budget, and the budget an add's probes draw on before
the source exists, which its turns draw on. The budgets live in the unit suite's in-memory
store (`upstream_budgets`)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.clients import upstream_draw
from server.clients.upstream_draw import BudgetDenied
from server.core import gcra
from server.core.upstream_budget import BudgetKey, Declared
from server.knowledge.app import source_draw
from server.knowledge.domain.sources import KnowledgeSource
from server.operations.base import Role
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, NS = "acme", "eng"
SRC = KnowledgeSource(ORG, NS, "wiki", "notion", "s-1")
KEY = BudgetKey(ORG, "source:s-1", "notion", "default")


def _pause(budgets: FakeBudgets, key: BudgetKey, seconds: float) -> None:
    budgets.rows[key] = replace(gcra.EMPTY, paused_until=budgets.now + seconds)


async def test_a_live_scope_draws_as_the_caller_else_as_the_one_anonymous_caller(
    upstream_budgets: FakeBudgets,
) -> None:
    with source_draw.live_scope(SRC) as s:
        await upstream_draw.draw()
    assert (s.cls, s.principal) == ("live", source_draw.ANONYMOUS)
    caller = AuthInfo(
        subject="alice", org=ORG, namespaces=(NS,), roles=(Role.VIEWER,), is_service_account=False
    )
    bound = current_auth_var.set(caller)
    try:
        with source_draw.live_scope(SRC):
            await upstream_draw.draw()
    finally:
        current_auth_var.reset(bound)
    assert upstream_budgets.share(KEY, "alice").cls == "live"
    with source_draw.sync_scope(SRC, deadline=upstream_draw._monotonic() + 60):
        await upstream_draw.draw()
    assert upstream_budgets.share(KEY, "sync").cls == "sync"


async def test_a_live_call_waits_out_a_short_refusal_and_never_one_past_its_deadline(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, upstream_draw.LIVE_WAIT_S - 1)
    with source_draw.live_scope(SRC):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, upstream_draw.LIVE_WAIT_S + 1)
    with source_draw.live_scope(SRC), pytest.raises(BudgetDenied):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, 2)
    with (
        source_draw.live_scope(SRC, deadline=upstream_draw._monotonic() + 1),
        pytest.raises(BudgetDenied),
    ):
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(upstream_draw.LIVE_WAIT_S - 1)]


async def test_an_add_s_probes_draw_on_the_budget_of_the_source_it_adds(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    one_at_a_time = Declared(1.0, burst=1)
    with (
        source_draw.adding_scope(
            ORG, NS, SRC.name, SRC.kind, source_id=SRC.source_id, dry_run=False, budget={}
        ),
        upstream_draw.step(batch=5),
    ):
        for _ in range(5):
            await upstream_draw.draw(documented=one_at_a_time)
    assert budget_waits == [] and list(upstream_budgets.rows) == [KEY]
    # The source's first turn waits until the rate has paid the probes' calls back.
    with source_draw.sync_scope(SRC, deadline=upstream_draw._monotonic() + 60):
        await upstream_draw.draw(documented=one_at_a_time)
    assert budget_waits == [pytest.approx(5)]


async def test_an_add_s_probes_draw_at_the_rate_it_declares(
    upstream_budgets: FakeBudgets,
) -> None:
    """The probes run at the declared rate the add stores, so the budget its turns draw
    on holds that rate from the first call, never the documented one."""
    with source_draw.adding_scope(
        ORG,
        NS,
        SRC.name,
        SRC.kind,
        source_id=SRC.source_id,
        dry_run=False,
        budget={"declared_rps": 0.5},
    ):
        await upstream_draw.draw(documented=Declared(3.0))
    assert upstream_budgets.state(KEY).declared_rps == 0.5


async def test_the_dry_runs_of_one_name_share_one_budget_no_source_draws_on(
    upstream_budgets: FakeBudgets,
) -> None:
    for source_id, name in (("s-2", "wiki"), ("s-3", "wiki"), ("s-4", "team-wiki")):
        with source_draw.adding_scope(
            ORG, NS, name, "notion", source_id=source_id, dry_run=True, budget={}
        ):
            await upstream_draw.draw()
    credentials = [k.credential_id for k in upstream_budgets.rows]
    assert len(credentials) == 2 and all(c.startswith("checking:") for c in credentials)
