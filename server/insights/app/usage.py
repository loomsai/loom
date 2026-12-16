"""`usage.month`: each org's metered month on this cell, and its share of each line of the
cell's bill (docs/operations/billing.md, "Cost per org").

One read of the month's meters (`server.insights.store.usage.month`). Under the Postgres
authority the store lines are metered by the hourly rollup and the daily gauges, and each
org's share of every line is its weight over all orgs' (`usage_cost.shares`), so what no
org's meter names is split in proportion and every line adds up to the bill a caller
gives. ClickHouse-only runs no rollup: the answer holds the request and spend meters.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime

from server.auth import authz
from server.core import pg
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.insights.api.models_usage import (
    UsageLaw,
    UsageLines,
    UsageMonthInput,
    UsageMonthOutput,
    UsageOrg,
)
from server.insights.domain import usage_cost
from server.insights.store import usage
from server.observability import usage_meter
from server.settings import settings

CH_ONLY_NOTE = (
    "store shares are not metered under ClickHouse-only: the answer holds the request and "
    "model spend meters"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _meter(name: str) -> str:
    """The meter a month's total is answered under: the hourly `pub.rows.<HH>` as one."""
    return usage_meter.PUB_ROWS if name.startswith(f"{usage_meter.PUB_ROWS}.") else name


async def handle_usage_month(inp: UsageMonthInput) -> UsageMonthOutput:
    """Each org's metered month on this cell and its share of each line of the cell's
    bill: a platform admin's billing read."""
    authz.require_platform_admin(
        "usage.month needs a token that wields platform_admin, on a server with auth on"
    )
    try:
        first, after = usage_cost.month_bounds(inp.month)
    except ValueError:
        raise ValidationError(f"month {inp.month!r} is not a UTC month, YYYY-MM") from None
    named = sorted({o for o in inp.orgs if o not in usage_cost.NO_ORG})
    rows = await usage.month(get_client(), first, after, named)
    by_org: defaultdict[str, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))
    for org in named:
        by_org[org] = defaultdict(int)
    rolled: set[uuid.UUID] = set()
    for r in rows:
        rolled.update(uuid.UUID(str(p)) for p in r["rolled"])
        by_org[str(r["org"])][_meter(str(r["meter"]))] += int(r["value"])
    whole: dict[str, int] = by_org.pop("", {})
    none: dict[str, int] = by_org.pop(usage_cost.UNATTRIBUTED, {})
    if not pg.enabled():
        return UsageMonthOutput(
            month=inp.month,
            cell=settings.cell,
            store_shares=False,
            note=CH_ONLY_NOTE,
            unattributed_cpu_fraction=0.0,
            partial_hours=[],
            unproven=[],
            orgs=[_org(org, meters, {}, None) for org, meters in sorted(by_org.items())],
        )
    law = usage_cost.Law(
        read_statement_us=settings.usage_cost_ch_read_statement_us,
        read_mib_us=settings.usage_cost_ch_read_mib_us,
        insert_us=settings.usage_cost_ch_insert_us,
    )
    orgs = [
        _org(org, meters, usage_cost.shares(meters, whole, none, law), inp.bill)
        for org, meters in sorted(by_org.items())
    ]
    return UsageMonthOutput(
        month=inp.month,
        cell=settings.cell,
        store_shares=True,
        law=UsageLaw(
            read_statement_us=law.read_statement_us,
            read_mib_us=law.read_mib_us,
            insert_us=law.insert_us,
        ),
        unattributed_cpu_fraction=usage_cost.unattributed_fraction(whole, none, law),
        fallback_lines=usage_cost.fallback_lines(whole, none, law),
        partial_hours=usage_cost.missing_hours(first, after, _now(), rolled),
        unproven=list(usage_cost.UNPROVEN),
        orgs=orgs,
    )


def _org(
    org: str, meters: dict[str, int], shares: dict[str, float], bill: UsageLines | None
) -> UsageOrg:
    """One org's answer: its dollars when a bill is given and its shares are metered."""
    spend = meters.get(usage_meter.COST, 0) / 1e9
    dollars: UsageLines | None = None
    total: float | None = None
    if bill is not None and shares:
        dollars = UsageLines(**{line: s * getattr(bill, line) for line, s in shares.items()})
        total = sum(dollars.model_dump().values()) + spend
    return UsageOrg(
        org=org,
        meters=dict(meters),
        model_spend_usd=spend,
        shares=shares,
        dollars=dollars,
        total_usd=total,
    )
