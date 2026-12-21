"""Operator capacity readings with explicit units, freshness and scope."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from server.core import cell, pg
from server.core.ch import query_tag
from server.core.ch_errors import error_code, is_shared_memory_limit
from server.core.ratelimit import Slot, admit_route
from server.core.repo_base import _CHClient
from server.identity.domain.read_scope import ReadFilters
from server.memory.store import capacity as store
from server.settings import settings

_reading = False
# The diagnostic's own ClickHouse budgets: 159 TIMEOUT_EXCEEDED, 241 MEMORY_LIMIT_EXCEEDED
# (its max_memory_usage), 307 TOO_MANY_BYTES (its max_bytes_to_read).
_BUDGET_CODES = (159, 241, 307)


def model() -> dict[str, object]:
    """Historical decimal-byte baselines, never a current disk measurement."""
    return {
        "source": "historical storage observation (docs/benchmarks/results.md#memory-at-scale)",
        "unit": "bytes_per_key",
        "clickhouse": 13_600,
        "postgres": 6_800,
        "scope_observation_threshold_rows": settings.capacity_scope_max_rows,
        "caveat": (
            "Approximate baseline for its measured vector dimensions and revision shape. "
            "History, other vector tables, objects, replicas, indexes, pending work and "
            "different dimensions change the footprint; N keys times this baseline is "
            "an estimate, not measured disk usage or a writes-per-second ceiling."
        ),
    }


def selection_valid(org: str | None, namespace: str | None) -> bool:
    """A paired explicit selector, never a wildcard or enumeration request."""
    if org is None and namespace is None:
        return True
    return cell.named_org(org) is not None and all(
        isinstance(value, str)
        and value
        and value not in cell.ORG_FREE
        and value == value.strip()
        and "*" not in value
        and not pg.unstorable(value)
        and not any(ord(char) < 32 for char in value)
        and len(value.encode("utf-8")) <= 255
        for value in (org, namespace)
    )


def _unknown(source: str, reason: str = "unavailable") -> dict[str, object]:
    return {"status": "unknown", "value": None, "source": source, "reason": reason}


def _date(value: Any) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("missing observation time")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# The memory writes one request can apply to many rows: their rate is reported apart.
BULK_WRITES = frozenset(
    {
        "memory.bulk_set",
        "memory.append_batch",
        "memory.apply",
        "memory.consolidate",
        "memory.consolidate_apply",
        "memory.copy_rule.run",
        "memory.dedup_collapse",
        "memory.import",
        "memory.import_curated",
        "memory.import_evidence",
        "memory.resolve_orphan_duplicates",
        "memory.set_from_messages",
        "memory.touch",
    }
)


def write_operations() -> tuple[list[str], list[str]]:
    """Every `memory.*` operation the SLI rollup classes `write` (`sli.slo_class`, the
    rule each request's row is filed under), split into single and bulk writes; read
    from the registry so a new write operation is counted without a list to edit.
    Admin-class operations, writes or reads, are not counted."""
    from server.observability import sli
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    writes = sorted(
        name
        for name, op in OPERATIONS_BY_NAME.items()
        if name.startswith("memory.")
        and sli.slo_class(name, writes=not op.read_only, admin=op.required_role >= Role.ADMIN)
        == "write"
    )
    return [n for n in writes if n not in BULK_WRITES], [n for n in writes if n in BULK_WRITES]


async def _rates(ch: _CHClient | None) -> dict[str, object]:
    source = "loom_telemetry.sli_minute"
    single_ops, bulk_ops = write_operations()
    try:
        async with asyncio.timeout(settings.capacity_observation_timeout_s):
            row = await store.write_requests(single_ops, bulk_ops, ch=ch)
        if row is None or row["ingested_hwm"] is None:
            return _unknown(source, "rollup unavailable or disabled")
        mark, observed = _date(row["ingested_hwm"]), _date(row["observed_at"])
        start, end = _date(row["window_start"]), _date(row["window_end"])
        lag = (observed - mark).total_seconds()
        if not 0 <= lag <= settings.capacity_rollup_max_lag_s:
            return {
                **_unknown(source, "stale rollup"),
                "ingested_hwm": mark.isoformat(),
                "observed_at": observed.isoformat(),
                "lag_s": lag,
            }
        single, bulk = row["single_requests"], row["bulk_requests"]
        if any(type(n) is not int or n < 0 for n in (single, bulk)):
            raise ValueError("invalid request count")
        window_s = (end - start).total_seconds()  # the window the statement chose
        return {
            "status": "known",
            "source": source,
            "unit": "successful_requests_per_second",
            "single": single / window_s,
            "bulk": bulk / window_s,
            "single_requests": single,
            "bulk_requests": bulk,
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "ingested_hwm": mark.isoformat(),
            "observed_at": observed.isoformat(),
            "lag_s": lag,
            "scope": "all serving processes writing this cell's SLI store",
            "operations": "every memory.* operation the SLI rollup classes as a write",
            "bulk_operations": bulk_ops,
            "committed_rows_per_second": None,
            "caveat": (
                "Request telemetry can lag or lose events; a bulk request can write many "
                "rows, and a dry run (memory.apply's default) counts while writing none."
            ),
        }
    except Exception:  # noqa: BLE001 — unavailable telemetry is unknown, never zero
        return _unknown(source)


async def _count(read: Awaitable[dict[str, Any] | None], source: str) -> dict[str, object]:
    started = time.monotonic()
    try:
        async with asyncio.timeout(settings.capacity_observation_timeout_s):
            row = await read
        if (
            row is None
            or type(row["n"]) is not int
            or not 0 <= row["n"] <= settings.capacity_scope_max_rows + 1
        ):
            raise ValueError("invalid count")
        value = row["n"]
        return {
            "status": "at_least" if value > settings.capacity_scope_max_rows else "exact",
            "value": value,
            "source": source,
            "observed_at": _date(row["observed_at"]).isoformat(),
            "read_s": round(time.monotonic() - started, 6),
            "at_or_above_threshold": value >= settings.capacity_scope_max_rows,
        }
    except Exception as e:  # noqa: BLE001 — a bounded diagnostic never fabricates a count
        if isinstance(e, store.StatementDeadline) or (
            error_code(e) in _BUDGET_CODES and not is_shared_memory_limit(e)
        ):
            reason = "scan_limit_hit"
        elif isinstance(e, TimeoutError):  # the outer deadline: a stall outside the statement
            reason = "timeout"
        else:
            reason = "unavailable"
        return {
            **_unknown(source, reason),
            "read_s": round(time.monotonic() - started, 6),
            "at_or_above_threshold": None,
        }


async def _scope_counts(
    org: str,
    namespace: str,
    scope: ReadFilters,
    ch: _CHClient | None,
) -> dict[str, object]:
    """Separate bounded observations; neither count substitutes for the other."""
    return {
        "org": org,
        "namespace": namespace,
        "read_scope": scope.scope,
        "live_heads": await _count(
            store.live_heads(org, namespace, scope=scope, ch=ch),
            "postgres.memory_current" if pg.enabled() else "clickhouse.memory FINAL",
        ),
        "vector_physical_rows": await _count(
            store.vector_rows(org, namespace, scope=scope, ch=ch), "clickhouse.memory_embeddings"
        ),
        "caveat": (
            "Separate point-in-time reads, not a commit admission count. Live heads use "
            "inventory's served status and tombstone predicates; expiry waits for its sweep. "
            "Vector rows count memory_embeddings only, including tombstones and versions "
            "merges have not folded yet; other vector tables are not counted. FINAL may scan "
            "more versions than its output. "
            "Native limits can overshoot by blocks; a limited read is unknown."
        ),
    }


async def observe(
    org: str | None = None,
    namespace: str | None = None,
    *,
    ch: _CHClient | None = None,
    authorize: Callable[[], Awaitable[ReadFilters]] | None = None,
) -> dict[str, object]:
    """Trusted adapters supply the authorization callback before any scope count."""
    global _reading
    out: dict[str, object] = {"model": model(), "scope": {"status": "not_requested"}}
    if _reading:
        out["write_requests"] = _unknown("loom_telemetry.sli_minute", "observation in progress")
        if org is not None or namespace is not None:
            out["scope"] = _unknown("selected namespace", "observation in progress")
        return out
    _reading = True
    try:
        # One fixed diagnostic slot, rather than one entry per supplied selector: it
        # names no caller and no org, and draws no org's bucket.
        admit_route("insights.query", Slot("capacity"), org="", actor=None, label="capacity")
        with query_tag("capacity.observe"):
            out["write_requests"] = await _rates(ch)
            if org and namespace and authorize is not None:
                try:
                    async with asyncio.timeout(settings.capacity_observation_timeout_s):
                        scope = await authorize()
                except Exception:  # noqa: BLE001 — no scope count follows an authorization failure
                    out["scope"] = _unknown("selected namespace", "scope unavailable")
                    return out
                out["scope"] = await _scope_counts(org, namespace, scope, ch)
            elif org is not None or namespace is not None:
                out["scope"] = _unknown("selected namespace", "scope unavailable")
        return out
    except Exception:  # noqa: BLE001 — pacing refusal is diagnostic unavailability
        out["write_requests"] = _unknown("loom_telemetry.sli_minute", "observation refused")
        if org is not None or namespace is not None:
            out["scope"] = _unknown("selected namespace", "observation refused")
        return out
    finally:
        _reading = False
