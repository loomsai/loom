"""How `cost.summary` places its measures on its rows and prices them: storage and index
memory are per namespace, so they go on rows grouped by namespace alone or on the
ungrouped total; compute goes on every row by its dimension tuple. Prices are the
deployment's estimates, and both sizes are priced per GiB-month (2^30 bytes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

GIB = 2**30
_MONTH_DAYS = 30  # not a setting: the unit prices' month, as the docs state it


@dataclass(frozen=True)
class Prices:
    """USD per GiB-month of storage and of index memory, and per CPU second; None: unset."""

    storage_gib_month: float | None
    index_memory_gib_month: float | None
    cpu_s: float | None


def prices_from(settings: Any) -> Prices:
    return Prices(
        storage_gib_month=settings.cost_unit_price_storage_gib_month,
        index_memory_gib_month=settings.cost_unit_price_index_memory_gib_month,
        cpu_s=settings.cost_unit_price_cpu_s,
    )


def estimated_cost(
    *,
    storage_bytes: int | None,
    index_bytes: int | None,
    cpu_s: float | None,
    days: int,
    prices: Prices,
) -> float | None:
    """The cost of the measures given (None: not on the row) at `prices`, rounded to 6
    places; None when none of them has a price. The sizes are today's, held over the
    window's `days`; a measure without a price adds nothing."""
    gib_months = days / _MONTH_DAYS / GIB
    priced = [
        amount * price * unit
        for amount, price, unit in (
            (storage_bytes, prices.storage_gib_month, gib_months),
            (index_bytes, prices.index_memory_gib_month, gib_months),
            (cpu_s, prices.cpu_s, 1.0),
        )
        if amount is not None and price is not None
    ]
    return round(sum(priced), 6) if priced else None


def _zero_row(dims: Sequence[str], namespace: str | None) -> dict[str, Any]:
    """A summary row of no ledger rows: a namespace that holds storage or an index."""
    row: dict[str, Any] = {d: None for d in dims}
    if namespace is not None:
        row["namespace"] = namespace
    return row | {
        "ops": 0,
        "errors": 0,
        "tokens": 0,
        "embed_tokens": 0,
        "cost_usd": 0.0,
        "lat_q": [],
        "unpriced_ops": 0,
    }


def merge_measures(
    rows: list[dict[str, Any]],
    dims: Sequence[str],
    *,
    storage: Mapping[str, int] | None,
    index: Mapping[str, int] | None,
    compute: Sequence[dict[str, Any]] | None,
    limit: int,
) -> list[dict[str, Any]]:
    """`rows` with `storage_bytes`, `index_memory_bytes` and `compute_cpu_s` set where each
    measure was read (None: not read). Storage and index memory go on rows whose dims are
    exactly `namespace`, or on the single row of no dims as the scope's sum. A namespace
    that holds either but has no ledger row gains a row of zero ops, the largest first,
    while the answer stays within `limit` rows; `rows` cut at `limit` gain none, since a
    namespace past the cut may have made calls. Compute goes on every row, matched by its
    dimension tuple (0 for a row with none)."""
    sized = storage is not None or index is not None
    by_namespace = tuple(dims) == ("namespace",)
    out = [dict(r) for r in rows]
    if sized and by_namespace and len(out) < limit:
        held = {r["namespace"] for r in out}
        on_disk, loaded = storage or {}, index or {}
        sizes = {ns: on_disk.get(ns, 0) + loaded.get(ns, 0) for ns in {*on_disk, *loaded} - held}
        idle = sorted(sizes, key=lambda ns: (-sizes[ns], ns))
        out += [_zero_row(dims, ns) for ns in idle[: limit - len(out)]]
    elif sized and not dims and not out:
        out.append(_zero_row(dims, None))
    cpu = None
    if compute is not None:
        cpu = {tuple(c[d] for d in dims): round(float(c["compute_cpu_s"]), 6) for c in compute}
    for r in out:
        if by_namespace:
            ns = r["namespace"]
            r["storage_bytes"] = None if storage is None else int(storage.get(ns, 0))
            r["index_memory_bytes"] = None if index is None else int(index.get(ns, 0))
        elif not dims:
            r["storage_bytes"] = None if storage is None else sum(storage.values())
            r["index_memory_bytes"] = None if index is None else sum(index.values())
        if cpu is not None:
            r["compute_cpu_s"] = cpu.get(tuple(r[d] for d in dims), 0.0)
    return out
