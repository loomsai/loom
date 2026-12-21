"""cost.budget_status for one namespace: the cap comes from the same rule the
worker budget guard applies (the namespace's own cap, else the server
default, else uncapped), with the 24 h spend read either way. Ops in the window
that called a model with no price leave part of the spend out: `partial`, with
their count in `unpriced_ops`, marked requests counted for a platform admin only."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError
from server.core.ttl_cache import clear_all
from server.insights.api.models_cost import BudgetStatusInput
from server.insights.app import cost
from server.operations.base import Role
from tests.unit.budget_fake import spend_rows

OPERATOR = AuthInfo(
    subject="operator",
    org="o",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=False,
)


class _CH:
    """The namespace's cap and spend (`spend_rows`), the org's spend, and `unpriced` ops;
    `unpriced_reads` keeps each unpriced count's statement and parameters."""

    def __init__(self, cap: float | None, spent: float, unpriced: int = 0) -> None:
        self.cap, self.spent, self.unpriced = cap, spent, unpriced
        self.unpriced_reads: list[tuple[str, dict[str, Any]]] = []
        self.down = False

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["pairs"] == [("o", "n")]
        policy = None if self.cap is None else {"daily_cost_cap_usd": self.cap}
        return spend_rows(("o", "n"), params, policy=policy, ops={"": self.spent})

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        if "unpriced_calls > 0" not in sql:
            return {"spent": self.spent, "ns_count": 1}  # the org-wide spend
        self.unpriced_reads.append((" ".join(sql.split()), params))
        if self.down:
            raise BackendUnavailableError("the ledger could not be read")
        return {"unpriced_ops": self.unpriced}


def _status(monkeypatch: pytest.MonkeyPatch, ch: _CH, default_cap: float = 1.0, **kw: Any) -> Any:
    from server.settings import settings

    monkeypatch.setattr(cost, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", default_cap)
    clear_all()  # each status reads as a new process does
    return asyncio.run(cost.handle_budget_status(BudgetStatusInput(org="o", **kw)))


def test_the_namespace_cap_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _status(monkeypatch, _CH(cap=2.0, spent=3.0), namespace="n")
    assert (out.cap_source, out.cap_usd, out.spent_24h_usd) == ("namespace", 2.0, 3.0)
    assert out.over_cap is True and out.pct_of_cap == 1.0 and out.namespace == "n"


def test_no_namespace_cap_takes_the_server_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for cap in (None, 0.0):
        out = _status(monkeypatch, _CH(cap=cap, spent=0.25), namespace="n")
        assert (out.cap_source, out.cap_usd) == ("global", 1.0)
        assert out.over_cap is False and out.pct_of_cap == 0.25


def test_zero_on_both_tiers_is_uncapped_and_still_reports_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _status(monkeypatch, _CH(cap=0.0, spent=7.5), default_cap=0.0, namespace="n")
    assert (out.cap_source, out.cap_usd, out.spent_24h_usd) == ("uncapped", 0.0, 7.5)
    assert out.over_cap is False and out.pct_of_cap is None


def test_an_unpriced_op_in_the_caps_window_makes_the_spend_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(cap=2.0, spent=0.5, unpriced=1)
    out = _status(monkeypatch, ch, namespace="n")
    assert (out.partial, out.unpriced_ops, out.spent_24h_usd) == (True, 1, 0.5)
    ((sql, params),) = ch.unpriced_reads
    # The cap's own window, the current hour and the 24 before it; marked requests left out.
    assert (
        "WHERE org = {org:String} AND ts >= toStartOfHour(now() - INTERVAL 1 DAY) "
        "AND unpriced_calls > 0 AND mirror_marked = 0 AND namespace = {ns:String}"
    ) in sql
    assert sql.endswith("AND namespace = {ns:String}") and params == {"org": "o", "ns": "n"}
    priced = _status(monkeypatch, _CH(cap=2.0, spent=0.5), namespace="n")
    assert (priced.partial, priced.unpriced_ops) == (False, 0)


@pytest.mark.parametrize("namespace", ["n", None])
def test_a_platform_admin_counts_marked_requests_too(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """A marked request's model goes to a platform admin alone, and so does its count."""

    async def resolve(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(accessible=True, where="", params={})

    monkeypatch.setattr("server.auth.context.current_auth", lambda: OPERATOR)
    monkeypatch.setattr("server.auth.context.resolve_org_scope", resolve)
    ch = _CH(cap=2.0, spent=0.5, unpriced=3)
    out = _status(monkeypatch, ch, namespace=namespace)
    assert (out.partial, out.unpriced_ops) == (True, 3)
    ((sql, _),) = ch.unpriced_reads
    assert "unpriced_calls > 0" in sql and "mirror_marked = 0" not in sql


def test_a_withheld_user_spend_withholds_the_count_but_says_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("server.auth.context.current_auth", lambda: None)
    ch = _CH(cap=2.0, spent=0.5, unpriced=4)
    out = _status(monkeypatch, ch, namespace="n", user_id="alice")
    assert (out.partial, out.unpriced_ops, out.spent_24h_usd) == (True, None, None)
    ((sql, params),) = ch.unpriced_reads
    assert "AND mirror_marked = 0" in sql
    assert sql.endswith("AND namespace = {ns:String} AND user_id = {uid:String}")
    assert params == {"org": "o", "ns": "n", "uid": "alice"}


def test_the_org_wide_form_counts_over_the_callers_scope_in_the_last_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["n", "m"]},
    )

    async def resolve(org: str) -> OrgScopeFilter:
        return scope

    monkeypatch.setattr("server.auth.context.resolve_org_scope", resolve)
    ch = _CH(cap=None, spent=0.75, unpriced=2)
    out = _status(monkeypatch, ch)
    assert (out.cap_source, out.spent_24h_usd, out.partial, out.unpriced_ops) == (
        "org",
        0.75,
        True,
        2,
    )
    # The org-wide spend's window, the last day; marked requests left out.
    ((sql, params),) = ch.unpriced_reads
    assert (
        "WHERE org = {org:String} AND ts > now() - INTERVAL 1 DAY "
        "AND unpriced_calls > 0 AND mirror_marked = 0 AND namespace IN {ns_list:Array(String)}"
    ) in sql
    assert sql.endswith("AND namespace IN {ns_list:Array(String)}")
    assert params == {"org": "o", "ns_list": ["n", "m"]}


def test_no_readable_namespace_is_not_partial_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(accessible=False, where="", params={})

    monkeypatch.setattr("server.auth.context.resolve_org_scope", resolve)
    ch = _CH(cap=None, spent=0.0, unpriced=5)
    out = _status(monkeypatch, ch)
    assert (out.partial, out.unpriced_ops) == (False, 0) and ch.unpriced_reads == []


@pytest.mark.parametrize("namespace", ["n", None])
def test_a_failed_unpriced_read_fails_the_status(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Never `partial: false` without having read."""
    ch = _CH(cap=2.0, spent=0.5)
    ch.down = True
    with pytest.raises(BackendUnavailableError):
        _status(monkeypatch, ch, namespace=namespace)
