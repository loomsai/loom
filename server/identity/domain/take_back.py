"""A name an add takes back from its soft-deleted directory row: what the row says it
keeps. Pure: the caller reads the row."""

from __future__ import annotations

from typing import Any, TypeGuard


def soft_deleted(row: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """Whether a directory row is soft-deleted: an add that registers its name takes it
    back (`registration.namespace_claimable`)."""
    return row is not None and row.get("active") is False


def kept_join_rule(row: dict[str, Any] | None) -> str:
    """The join rule a name taken back from its soft-deleted `row` keeps with the
    restriction, `closed` or `approval`; '' when `row` is no soft-deleted restricted row.
    The data and grants under the name stay with it, so a take-back never widens it."""
    if not soft_deleted(row) or str(row.get("classification")) != "restricted":
        return ""
    return "closed" if str(row.get("join_policy")) == "closed" else "approval"


# What a first row written over a soft-deleted one carries forward, so a take-back never
# loosens what the name was held to: the retention of the data it keeps (the overrides
# read soft-deleted rows too), its review rule (only a person turns it off,
# `namespace.admit_review_policy_change`), its cost caps and its capture choice.
_KEPT_COLUMNS = (
    "retention_days",
    "warm_days",
    "retention_changed_at",
    "retention_lowered_at",
    "retention_lengthened_at",
    "review_policy",
    "daily_cost_cap_usd",
    "daily_user_cost_cap_usd",
    "capture_generation_io",
)


def kept_policy(replaces: dict[str, Any] | None) -> dict[str, Any]:
    """The policy columns of the soft-deleted row a first row `replaces`."""
    return {c: replaces[c] for c in _KEPT_COLUMNS if replaces and c in replaces}
