"""Whether a source's feature columns hold data, decided from a bounded sample of rows.

A feature column the source has meets the contract's shape and may still hold nothing:
an `embedding` of empty or all-zero vectors on every row. The check reads, per table of
each feature whose columns are present, how many of the first `n` rows hold each column
at all and how many hold real data (non-empty, non-zero). A feature is advertised only
when its columns are present on every table and the sample of at least one table holds
real data; `ContractReport.feature_samples` keeps each table's verdict. Pure: the read
itself is the app's (`server/tracker/app/contract.py`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.tracker.domain.contract import FEATURES, ContractReport

REAL = "real"
ZERO = "zero"  # rows hold the column, none with real data (all-zero vectors)
EMPTY = "empty"  # no row holds the column
NO_ROWS = "no_rows"
# weakest first: a table's verdict is its weakest column's
_RANK = (EMPTY, ZERO, REAL)


def present_predicate(family: str, col: str) -> str:
    """A row holds `col` at all: a non-empty array or string, a non-NULL value."""
    if family.startswith("Array(") or family == "String":
        return f"notEmpty({col})"
    return f"isNotNull({col})"


def real_predicate(family: str, col: str) -> str:
    """A row holds real data in `col`: a vector with a non-zero element, a non-empty
    array or string, a time after the epoch, a non-zero number."""
    if family == "Array(Float)":
        return f"notEmpty({col}) AND arrayExists(x -> x != 0, {col})"
    if family.startswith("Array(") or family == "String":
        return f"notEmpty({col})"
    if family == "DateTime":
        return f"{col} > toDateTime64(0, 3)"
    return f"{col} != 0"


def sample_sql(database: str, table: str, cols: Mapping[str, str]) -> str:
    """One statement over the first `{n:UInt32}` rows of `table`: how many were read,
    and per column (in `cols`' order) how many hold it and how many hold real data. The
    inner read selects each column's predicates, not the column: a string's or a string
    array's are answered from its size subcolumn, so the text is never read. The aliases
    are positional (`p_0`, `present_0`), so none shadows a column's name."""
    preds = ", ".join(
        f"{present_predicate(fam, col)} AS p_{i}, {real_predicate(fam, col)} AS r_{i}"
        for i, (col, fam) in enumerate(cols.items())
    )
    counts = ", ".join(
        f"countIf(p_{i}) AS present_{i}, countIf(r_{i}) AS real_{i}" for i in range(len(cols))
    )
    return (
        f"SELECT count() AS sampled, {counts} "
        f"FROM (SELECT {preds} FROM {database}.{table} LIMIT {{n:UInt32}})"
    )


def verdict(row: Mapping[str, Any], cols: Sequence[str]) -> str:
    """The sample's verdict on one table from its `sample_sql` row: `no_rows` when it
    read none, else its weakest column's: `real`, `zero` (held, never real) or `empty`."""
    if not int(row.get("sampled") or 0):
        return NO_ROWS
    ranks = [
        2 if int(row.get(f"real_{i}") or 0) else 1 if int(row.get(f"present_{i}") or 0) else 0
        for i in range(len(cols))
    ]
    return _RANK[min(ranks, default=0)]


def planned(rep: ContractReport) -> list[tuple[str, str, dict[str, str]]]:
    """(feature, table, columns) for each table of a feature whose columns are present."""
    return [
        (name, table, dict(cols))
        for name, tables in FEATURES.items()
        if rep.features.get(name)
        for table, cols in tables.items()
    ]


def advertise(rep: ContractReport, samples: Mapping[str, Mapping[str, str]]) -> None:
    """Record the samples on `rep` and keep a feature only where one of its tables'
    samples held real data."""
    rep.feature_samples = {f: dict(t) for f, t in samples.items()}
    for name, present in rep.features.items():
        rep.features[name] = present and REAL in rep.feature_samples.get(name, {}).values()


__all__ = [
    "EMPTY",
    "NO_ROWS",
    "REAL",
    "ZERO",
    "advertise",
    "planned",
    "present_predicate",
    "real_predicate",
    "sample_sql",
    "verdict",
]
