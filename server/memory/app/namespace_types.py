"""Per-memory_type config lookup against loom.namespace_types, a Postgres table under the
Postgres authority (`server.core.pg_namespace_types`).

Empty values everywhere mean the caller falls back to namespace-level defaults,
so a missing row and a missing service both degrade to the same path.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from server.core import pg, pg_namespace_types
from server.observability import degradations

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TypeConfig:
    """One row from loom.namespace_types."""

    retention_days: int  # 0 ⇒ no per-type override
    dedup_threshold: float | None
    hot_quota: int
    conflict_policy: str  # "" ⇒ inherit namespace default


_EMPTY = TypeConfig(retention_days=0, dedup_threshold=None, hot_quota=0, conflict_policy="")


class DeclaredType(Protocol):
    """A type as a register's `NamespaceTypeConfig` or a snapshot's type declares it."""

    @property
    def memory_type(self) -> str: ...
    @property
    def retention_days(self) -> int: ...
    @property
    def dedup_threshold(self) -> float | None: ...
    @property
    def hot_quota(self) -> int: ...
    @property
    def conflict_policy(self) -> str | None: ...


def declared_row(org: str, namespace: str, cfg: DeclaredType, now: datetime) -> dict[str, Any]:
    """The table's row for one declared type `cfg`, written at `now`."""
    return {
        "org": org,
        "namespace": namespace,
        "memory_type": cfg.memory_type,
        "retention_days": cfg.retention_days,
        "dedup_threshold": cfg.dedup_threshold,
        "hot_quota": cfg.hot_quota,
        "conflict_policy": cfg.conflict_policy or "",
        "created_at": now,
        "updated_at": now,
    }


async def _type_row(org: str, namespace: str, memory_type: str) -> dict[str, Any] | None:
    if pg.enabled():
        return await pg_namespace_types.row(org, namespace, memory_type)
    from server.core.ch import get_client

    row: dict[str, Any] | None = await get_client().query_one(
        """
        SELECT
            retention_days,
            dedup_threshold,
            hot_quota,
            conflict_policy
        FROM loom.namespace_types FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND memory_type = {mt:String}
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "mt": memory_type},
    )
    return row


async def get_type_config(
    org: str,
    namespace: str,
    memory_type: str,
    *,
    strict: bool = False,
) -> TypeConfig:
    """Return the config row for (org, namespace, memory_type), or empty when none. A
    failed read answers empty too, unless `strict`: then its error propagates. Under
    Postgres the expiry path reads strictly (`conflicts.type_config_for`), since the type's
    retention_days sets a new row's expiry."""
    if not memory_type:
        return _EMPTY
    try:
        row = await _type_row(org, namespace, memory_type)
    except Exception as e:  # a failed type read falls back to namespace defaults unless strict
        if strict:
            raise
        log.warning("namespace_types lookup failed (%s); falling back to namespace defaults", e)
        return _EMPTY
    if not row:
        return _EMPTY
    return TypeConfig(
        retention_days=int(row.get("retention_days") or 0),
        dedup_threshold=(
            float(row["dedup_threshold"]) if row.get("dedup_threshold") is not None else None
        ),
        hot_quota=int(row.get("hot_quota") or 0),
        conflict_policy=str(row.get("conflict_policy") or ""),
    )


async def _type_rows(org: str, namespace: str) -> list[dict[str, Any]]:
    if pg.enabled():
        return await pg_namespace_types.listed(org, namespace)
    from server.core.ch import get_client

    rows: list[dict[str, Any]] = await get_client().query_all(
        """
        SELECT
            memory_type,
            retention_days,
            dedup_threshold,
            hot_quota,
            conflict_policy
        FROM loom.namespace_types FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        ORDER BY memory_type
        """,
        params={"org": org, "ns": namespace},
    )
    return rows


async def list_type_configs(
    org: str,
    namespace: str,
) -> list[dict[str, Any]]:
    """Return all rows for one namespace. Used by `namespace.get`."""
    try:
        rows = await _type_rows(org, namespace)
    except Exception as e:  # noqa: BLE001 — a failed type list reads as no types
        degradations.partial("namespace", "type_registry_unread", e)
        log.warning("namespace_types list failed: %s", e)
        return []
    return [
        {
            "memory_type": r["memory_type"],
            "retention_days": int(r.get("retention_days") or 0),
            "dedup_threshold": (
                float(r["dedup_threshold"]) if r.get("dedup_threshold") is not None else None
            ),
            "hot_quota": int(r.get("hot_quota") or 0),
            "conflict_policy": str(r.get("conflict_policy") or ""),
        }
        for r in rows
    ]
