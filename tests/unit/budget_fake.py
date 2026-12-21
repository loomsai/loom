"""The rows the cost caps' one statement (`server.observability.budget.spend_sql`) returns
for a namespace, for the unit fakes that answer it, and the age of a process's entry."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from server.observability import budget


def age_entry(pair: tuple[str, str], seconds: float) -> None:
    """Make this process's budget entry of `pair` as old as `seconds`."""
    entry = budget._entries.get(pair)
    assert entry is not None
    budget._entries.put(pair, replace(entry, read_at=entry.read_at - seconds))


def spend_rows(
    pair: tuple[str, str],
    params: dict[str, Any],
    *,
    policy: dict[str, Any] | None = None,
    ops: dict[str, float] | None = None,
    users: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """`pair`'s rows: its `loom.namespaces` row `policy` (None: no row), its spend by
    operation `ops` and by named user `users`, the users only where the statement reads
    them (`{users:Bool}`, or the namespace's own positive user cap)."""
    org, namespace = pair
    base = {"org": org, "namespace": namespace, "cap": 0.0, "user_cap": 0.0, "inbox": ""}
    rows = []
    user_cap = float((policy or {}).get("daily_user_cost_cap_usd") or 0.0)
    users_read = "users" in params and (params["users"] or user_cap > 0)
    if policy is not None:
        rows.append(
            base
            | {
                "scope": "p",
                "operation": "",
                "user_id": "",
                "spent": 0.0,
                "cap": float(policy.get("daily_cost_cap_usd") or 0.0),
                "user_cap": user_cap,
                "inbox": str(policy.get("budget_alert_inbox") or ""),
                "users_read": users_read,
            }
        )
    for op, spent in (ops or {}).items():
        rows.append(base | {"scope": "n", "operation": op, "user_id": "", "spent": spent})
    if users_read:
        for uid, spent in (users or {}).items():
            rows.append(base | {"scope": "u", "operation": "", "user_id": uid, "spent": spent})
    return rows
