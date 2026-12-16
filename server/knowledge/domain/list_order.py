"""The order of a `knowledge.list`: the keys a list sorts and pages by, and a document's
position in it. Pure: no I/O.

A list holds one row per document address: `loom.documents` is read with `FINAL` on its
sort key `(org, namespace, source_uri)`, and a mirrored copy is listed under the one
address it is served at and only when no stored document holds that address. So a time,
the namespace and the address name one row of a list, and a page continues after the
last one it served. The time is the one key an order chooses: when Loom wrote the
document (`ingested`), or the document's date (`recent`), which is its source's date or
its write time when it has none.

A folder listing (`delimiter`) orders by `(namespace, source_uri)` alone, in byte order,
and continues from a `PathBound`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from server.core.datetimes import to_naive_utc_second

# What each order sorts by, largest first: columns of `loom.documents`, and the fields of
# a list row under the same names.
_KEYS: dict[str, tuple[str, str, str]] = {
    "ingested": ("ingested_at", "namespace", "source_uri"),
    "recent": ("dated_at", "namespace", "source_uri"),
}

# A document's place in a list: its time in the list's order (naive UTC, a whole second,
# as its `DateTime` column holds it), the namespace and the address it is served at.
Position = tuple[datetime, str, str]

# Where a path-ordered read continues: (namespace, address, inclusive). `inclusive` is True
# when the address itself may be read again (a folder listing after a prefix entry).
PathBound = tuple[str, str, bool]

# The character after '/', so every address under a prefix entry `P…/` sorts below `P…0`.
_AFTER_SLASH = "0"


def keys(order: str) -> tuple[str, str, str]:
    """The three keys a list in `order` sorts by, each descending, and compares as one
    tuple to continue after a position."""
    return _KEYS[order]


def position(order: str, document: Mapping[str, Any], namespace: str, source_uri: str) -> Position:
    """The place in a list in `order` of the `document` served at `namespace` and
    `source_uri`: the largest is listed first. The statement over stored documents, the
    selection of mirrored copies and the merge of the two all order by it."""
    return (to_naive_utc_second(document[keys(order)[0]]), namespace, source_uri)


def after_path_entry(namespace: str, entry: str, is_prefix: bool) -> PathBound:
    """Where a folder listing continues after `entry`: past every address under a prefix
    entry (its last '/' raised to '0', an address the next page may start at), or past a
    document's address. No character lies between '/' and '0', so no other address falls
    between a prefix entry's subtree and that bound."""
    if is_prefix:
        return (namespace, entry[:-1] + _AFTER_SLASH, True)
    return (namespace, entry, False)


__all__ = ["PathBound", "Position", "after_path_entry", "keys", "position"]
