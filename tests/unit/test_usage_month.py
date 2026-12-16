"""`usage.month`: a platform admin's read of each org's metered month and its share of
each line of the cell's bill, in both storage modes (docs/operations/billing.md)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import mint_token, verify_token
from server.core import pg
from server.core.errors import AuthInsufficientError, ValidationError
from server.insights.api.models_usage import UsageLines, UsageMonthInput
from server.insights.api.ops_usage import usage_month
from server.insights.app import usage as handler
from server.insights.domain import usage_cost as uc
from server.insights.store import usage
from server.operations.base import Role
from server.settings import settings

H0 = uc.hour_key(datetime(2026, 3, 1, 0, tzinfo=UTC))

ROWS = [
    {"org": "", "meter": uc.CPU, "value": 8000, "rolled": [str(H0)]},
    {"org": "", "meter": uc.HELD_PG, "value": 40, "rolled": []},
    {"org": "", "meter": "requests.read", "value": 4, "rolled": []},
    {"org": "", "meter": "provider.cost_nano_usd", "value": 3_000_000_000, "rolled": []},
    {"org": "-", "meter": uc.CPU, "value": 4000, "rolled": [str(H0)]},
    {"org": "a", "meter": uc.CPU, "value": 3000, "rolled": []},
    {"org": "a", "meter": uc.HELD_PG, "value": 10, "rolled": []},
    {"org": "a", "meter": "requests.read", "value": 3, "rolled": []},
    {"org": "a", "meter": "provider.cost_nano_usd", "value": 2_500_000_000, "rolled": []},
    {"org": "a", "meter": "pub.rows.00", "value": 5, "rolled": []},
    {"org": "a", "meter": "pub.rows.13", "value": 2, "rolled": []},
    {"org": "b", "meter": uc.CPU, "value": 1000, "rolled": []},
    {"org": "b", "meter": uc.HELD_PG, "value": 30, "rolled": []},
    {"org": "b", "meter": "requests.read", "value": 1, "rolled": []},
    {"org": "b", "meter": "provider.cost_nano_usd", "value": 500_000_000, "rolled": []},
]


def _auth(roles: list[str]) -> Any:
    return verify_token(
        mint_token(subject="p@x", org="acme", namespaces=["n"], roles=roles, ttl_seconds=60)
    )


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[tuple[date, date, list[str]]]:
    asked: list[tuple[date, date, list[str]]] = []

    async def _month(ch: Any, first: date, after: date, orgs: list[str]) -> list[dict[str, Any]]:
        asked.append((first, after, list(orgs)))
        return [r for r in ROWS if not orgs or r["org"] in ("", "-", *orgs)]

    monkeypatch.setattr(usage, "month", _month)
    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(handler, "_now", lambda: datetime(2026, 3, 1, 3, 30, tzinfo=UTC))
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(_auth(["platform_admin"]))
    yield asked
    set_current_auth(None)


def test_the_op_is_a_platform_admins_and_keeps_no_replay() -> None:
    assert usage_month.required_role == Role.PLATFORM_ADMIN
    assert usage_month.skip_namespace_authz and usage_month.idempotent
    assert not usage_month.replays and not usage_month.audit


@pytest.mark.parametrize("roles", [["org_admin"], ["admin"], []])
async def test_anyone_but_a_platform_admin_is_refused(read: list[Any], roles: list[str]) -> None:
    set_current_auth(_auth(roles))
    with pytest.raises(AuthInsufficientError):
        await handler.handle_usage_month(UsageMonthInput(month="2026-03"))
    assert read == []


async def test_auth_off_is_refused(read: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    with pytest.raises(AuthInsufficientError):
        await handler.handle_usage_month(UsageMonthInput(month="2026-03"))


async def test_a_month_that_is_not_one_is_refused(read: list[Any]) -> None:
    with pytest.raises(ValidationError):
        await handler.handle_usage_month(UsageMonthInput(month="2026-3"))
    assert read == []


async def test_postgres_mode_answers_each_orgs_shares_and_dollars(
    read: list[Any], monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    settings_override(
        usage_cost_ch_read_statement_us=0.0,
        usage_cost_ch_read_mib_us=0.0,
        usage_cost_ch_insert_us=0.0,
    )
    bill = UsageLines(clickhouse_compute=100.0, postgres=40.0, loom_web=8.0, bucket=4.0)
    out = await handler.handle_usage_month(UsageMonthInput(month="2026-03", bill=bill))
    assert read == [(date(2026, 3, 1), date(2026, 4, 1), [])]
    assert out.store_shares and not out.note
    assert out.law is not None and out.law.read_mib_us == 0.0
    assert [o.org for o in out.orgs] == ["a", "b"]
    a, b = out.orgs
    assert a.shares["clickhouse_compute"] == pytest.approx(0.75)
    assert a.shares["postgres"] == pytest.approx(0.25)
    assert a.shares["loom_web"] == pytest.approx(0.75)
    assert a.model_spend_usd == pytest.approx(2.5)
    assert a.dollars is not None and b.dollars is not None
    assert a.dollars.clickhouse_compute == pytest.approx(75.0)
    assert a.dollars.postgres == pytest.approx(10.0)
    # no gauge of the bucket: it goes by ClickHouse compute
    assert out.fallback_lines == ["clickhouse_storage", "loom_workers", "bucket"]
    assert a.dollars.bucket == pytest.approx(3.0)
    assert a.total_usd == pytest.approx(75.0 + 10.0 + 6.0 + 3.0 + 2.5)
    # every line adds up to the bill
    for line in uc.LINES:
        assert getattr(a.dollars, line) + getattr(b.dollars, line) == pytest.approx(
            getattr(bill, line)
        )
    # the hourly published revisions answer as one meter
    assert a.meters["pub.rows"] == 7 and "pub.rows.00" not in a.meters
    assert out.unattributed_cpu_fraction == pytest.approx(0.5)
    # 00:00 was rolled up; 01:00 and 02:00 are due and missing; 03:00 is not yet due
    assert out.partial_hours == ["2026-03-01T01:00:00Z", "2026-03-01T02:00:00Z"]
    assert out.unproven == list(uc.UNPROVEN)


async def test_named_orgs_answer_alone_with_shares_of_the_whole_cell(
    read: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await handler.handle_usage_month(
        UsageMonthInput(month="2026-03", orgs=["b", "-", "idle"])
    )
    assert read[0][2] == ["b", "idle"]
    assert [o.org for o in out.orgs] == ["b", "idle"]
    assert out.orgs[0].shares["postgres"] == pytest.approx(0.75)
    assert out.orgs[1].meters == {} and out.orgs[1].shares["postgres"] == 0.0


async def test_clickhouse_only_answers_the_request_and_spend_meters(
    read: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    bill = UsageLines(clickhouse_compute=100.0)
    out = await handler.handle_usage_month(UsageMonthInput(month="2026-03", bill=bill))
    assert not out.store_shares and out.note == handler.CH_ONLY_NOTE
    assert out.partial_hours == [] and out.unproven == [] and out.fallback_lines == []
    assert out.unattributed_cpu_fraction == 0.0 and out.law is None
    a = out.orgs[0]
    assert a.meters["requests.read"] == 3 and a.model_spend_usd == pytest.approx(2.5)
    assert a.shares == {}
    assert a.dollars is None and a.total_usd is None


async def test_no_bill_answers_no_dollars(read: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await handler.handle_usage_month(UsageMonthInput(month="2026-03"))
    assert all(o.dollars is None and o.total_usd is None for o in out.orgs)
