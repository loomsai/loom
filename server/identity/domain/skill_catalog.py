"""The catalog's page rules: which rows a query keeps, and where a page starts.

`skill.list` assembles its rows, keeps the ones `matches` accepts, and answers one page
of them. The cursor is the key of the last row a page answered, so a page starts after
that row's place in the order whatever was added before it. Pure, no I/O.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Sequence
from typing import Any

from server.core.errors import ValidationError

# A row's place in the catalog's order: its kind, its namespace, its name.
Key = tuple[str, str, str]


def matches(query: str, name: str, description: str) -> bool:
    """Whether `query` is a substring of the name or the description, in any case. An
    empty query matches every row."""
    needle = query.casefold()
    return needle in name.casefold() or needle in description.casefold()


def encode_cursor(key: Key) -> str:
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode("ascii")


def decode_cursor(cursor: str) -> Key:
    """The key `encode_cursor` wrote. A cursor this module did not issue is the caller's
    error: `ValidationError` (422)."""
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except ValueError:
        key = None
    if isinstance(key, list) and len(key) == 3 and all(isinstance(part, str) for part in key):
        return (key[0], key[1], key[2])
    raise ValidationError("cursor is not one this op issued")


def page[T](
    rows: Sequence[T],
    key: Callable[[T], Key],
    *,
    cursor: str,
    limit: int,
    order: Callable[[Key], Any],
) -> tuple[list[T], str]:
    """The `limit` rows after `cursor`, and the cursor of the page after them: empty
    when no row follows. The rows are answered by `order` of their keys, which gives
    every key, a cursor's included, one place."""
    ordered = sorted(rows, key=lambda row: order(key(row)))
    if cursor:
        after = order(decode_cursor(cursor))
        ordered = [row for row in ordered if order(key(row)) > after]
    answered = ordered[:limit]
    more = len(ordered) > limit
    return answered, encode_cursor(key(answered[-1])) if more else ""
