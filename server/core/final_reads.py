"""Latest-version reads by columns a table's sort-key prefix does not reach."""

from __future__ import annotations


def keyed_by_index(table: str, key_columns: str, filters: str) -> str:
    """The filter clause of a FINAL read of `table` by columns the sort key's prefix does
    not reach: `filters`, and the keys that match them.

    Under FINAL, ClickHouse widens a skip index's granules to every granule of every part
    whose sort-key range overlaps them, most of the table. The keys of every version that
    matches come from the index alone, then FINAL reads only those keys and judges each
    by its newest version."""
    keys = f"SELECT {key_columns} FROM {table} WHERE {filters}"
    return f" AND {filters} AND ({key_columns}) IN ({keys})"
