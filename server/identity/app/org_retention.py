"""org.set_retention / org.retention handlers.

An org's default applies to every namespace of the org whose own `retention_days` is 0,
on the tables where a namespace's retention applies. Rows stamp it at write
(`org_retention_days`); a change of it is restamped as one value per org and, when it
lengthens, held in each table's clause as one org entry until then.
"""

from __future__ import annotations

import time
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC
from typing import Any

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.core.retention_stamps import EPOCH, read_time
from server.identity.api.models_org_retention import (
    OrgRetentionInput,
    OrgRetentionOutput,
    OrgSetRetentionInput,
)
from server.identity.app import retention_stamp
from server.identity.app.org_admin import caller, one_org
from server.identity.store import retention as repo
from server.settings import settings


async def handle_org_set_retention(input: OrgSetRetentionInput) -> OrgRetentionOutput:
    """Set the org's default retention. Refused (409) on a ClickHouse-only deployment,
    and while a process of an older build is live: its TTL ignores an org default.
    A lengthening a full hold list cannot take answers 503 with a Retry-After."""
    from server.auth.grant_claims import org_retention_change, retention_clauses_change
    from server.storage import retention_admission
    from server.storage.retention_overrides import org_lengthens_retention, org_lowers_retention

    one_org(input.org)
    by, _ = caller()
    ch = get_client()
    try:
        await _refuse_unsupported(ch)
        async with org_retention_change(input.org):
            current = await repo.org_row(input.org, ch=ch) or {}
            old = int(current.get("retention_days") or 0)
            new = input.retention_days
            if new == old:
                return _output(input.org, current)
            lowers = org_lowers_retention(settings, old, new)
            lengthens = org_lengthens_retention(settings, old, new)
            # A lengthening is checked against the hold lists and written in one claim.
            admitted: AbstractAsyncContextManager[None] = (
                retention_clauses_change() if lengthens else nullcontext()
            )
            async with admitted:
                if lengthens:
                    await retention_admission.admit(ch, input.org, None)
                now = naive_utc_now()
                row: dict[str, Any] = {
                    "org": input.org,
                    "retention_days": new,
                    "retention_changed_at": now,
                    "retention_lowered_at": (
                        now if lowers else read_time(current.get("retention_lowered_at"))
                    ),
                    "retention_lengthened_at": (
                        now if lengthens else read_time(current.get("retention_lengthened_at"))
                    ),
                    "updated_by": by,
                    "updated_at": now,
                    "version": time.time_ns(),
                }
                await repo.insert_org_row(row, ch=ch)
    except (ClickHouseError, OSError) as e:
        raise BackendUnavailableError("the org's retention could not be read or written") from e
    retention_stamp.forget_org(input.org)
    out = _output(input.org, row)
    try:
        out.retention_applies_by = await retention_admission.applies_by(
            ch, input.org, lowers=lowers, lengthens=lengthens
        )
    except (ClickHouseError, OSError):
        out.retention_applies_by = None  # the change is written; only the estimate is missing
    return out


async def _refuse_unsupported(ch: Any) -> None:
    from server.storage import retention_state

    if not retention_state.stamped_clauses():
        raise PreconditionFailedError(
            "an org default needs the Postgres memory authority: on a ClickHouse-only "
            "deployment each table's TTL names its namespaces; set each namespace's "
            "retention_days instead"
        )
    # An older build's lease holder installs a clause without the org defaults. A table
    # that still names each namespace (its backfill running, or a hold list past its
    # cap) carries them in N's clause, so it needs no refusal.
    if await retention_state.older_build_live(ch):
        raise PreconditionFailedError(
            "an org default needs every live process at this release; a process of an "
            "older build is live"
        )


async def handle_org_retention(input: OrgRetentionInput) -> OrgRetentionOutput:
    """The org's default retention; 0 when it was never set."""
    from server.core.ch import own_write_reads

    one_org(input.org)
    try:
        with own_write_reads():  # an admin reads right after setting it, on any replica
            row = await repo.org_row(input.org)
    except (ClickHouseError, OSError) as e:
        raise BackendUnavailableError("the org's retention could not be read") from e
    return _output(input.org, row or {})


def _output(org: str, row: dict[str, Any]) -> OrgRetentionOutput:
    changed = read_time(row.get("retention_changed_at"))
    return OrgRetentionOutput(
        org=org,
        retention_days=int(row.get("retention_days") or 0),
        updated_by=str(row.get("updated_by") or ""),
        retention_changed_at=changed.replace(tzinfo=UTC) if changed > EPOCH else None,
    )
