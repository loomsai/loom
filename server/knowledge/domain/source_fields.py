"""A document's source link and source date: the address a document came from and the
time its source last changed, kept in the document's `metadata` under `source_link` and
`source_modified_at` (the `source_link` and `dated_at` columns read them there). Pure:
no I/O. The link is stored and never fetched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from server.core.errors import ValidationError

LINK_KEY = "source_link"
DATE_KEY = "source_modified_at"
MAX_LINK_CHARS = 2048  # not a setting: the wire's bound on a document's source link
MAX_DATE_CHARS = 40  # not a setting: the wire's bound on an ISO 8601 time with an offset
# The times the `dated_at` column reads as a source date; any other falls back to the
# write time there, so a write refuses it.
_FIRST = datetime(1970, 1, 1, tzinfo=UTC)
_END = datetime(2100, 1, 1, tzinfo=UTC)


def display_link(uri: str | None) -> str | None:
    """`uri` when it is a link a reader may be shown: https, a host, no user name, and
    no backslash, space or control character; else None."""
    if not uri or "\\" in uri or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return None
    try:
        parsed = urlsplit(uri)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None:
            return uri
    except ValueError:
        pass
    return None


def stored_link(link: str) -> str | None:
    """`link` when a document may store it: one `display_link` accepts, at most
    `MAX_LINK_CHARS` characters; else None."""
    return display_link(link) if len(link) <= MAX_LINK_CHARS else None


def stored_date(value: str) -> str | None:
    """`value` as a document stores it, ISO 8601 in UTC, when it is a time with an
    offset from 1970 up to 2100; else None."""
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            return None
        at = at.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return at.isoformat() if _FIRST <= at < _END else None


def dated_at(date: object, written: datetime) -> datetime:
    """A document's date from what its `metadata` holds under `DATE_KEY` and the time it
    was written: the source date when `stored_date` accepts it, else `written`. For a
    row read where the `dated_at` column does not exist: the head of a mirrored copy,
    whose date a sync stores through `stored_date`, so this is what the column holds
    for it. The column reads more: a text `stored_date` refuses and ClickHouse can
    parse, such as a time without an offset (read as UTC), which a `metadata` written
    whole may hold."""
    stored = stored_date(date) if isinstance(date, str) and date else None
    return datetime.fromisoformat(stored) if stored else written


def served(link: object, date: object) -> tuple[str | None, str | None]:
    """A document's link and date as a read serves them, from what its `metadata` holds
    under `LINK_KEY` and `DATE_KEY`: the link when `display_link` accepts it and the
    date when `stored_date` does, else None each. A stored value is never trusted on
    the way out: a build that predates the write check, or a `metadata` written whole,
    may hold any text there."""
    return (
        display_link(link) if isinstance(link, str) else None,
        stored_date(date) if isinstance(date, str) and date else None,
    )


def fold(
    metadata: dict[str, Any], *, source_link: str | None, source_modified_at: str | None
) -> dict[str, Any]:
    """`metadata` with each given field under its key. A field that is not given (None
    or '') adds no key and leaves one `metadata` names as it is. Invalid input for a link
    `stored_link` refuses, a date `stored_date` refuses, or a `metadata` that names a
    field's key with another value than the field. No message echoes a value."""
    folded = dict(metadata)
    if source_link:
        link = stored_link(source_link)
        if link is None:
            raise ValidationError(
                f"{LINK_KEY}: an https link with a host and no user name, at most "
                f"{MAX_LINK_CHARS:,} characters"
            )
        _set(folded, LINK_KEY, source_link, link)
    if source_modified_at:
        date = stored_date(source_modified_at)
        if date is None:
            raise ValidationError(
                f"{DATE_KEY}: an ISO 8601 time with an offset, from 1970-01-01 up to 2100-01-01"
            )
        _set(folded, DATE_KEY, source_modified_at, date)
    return folded


def _set(metadata: dict[str, Any], key: str, given: str, stored: str) -> None:
    if key in metadata and metadata[key] not in (given, stored):
        raise ValidationError(f"metadata.{key} names another value than the {key} field")
    metadata[key] = stored


__all__ = [
    "DATE_KEY",
    "LINK_KEY",
    "MAX_DATE_CHARS",
    "MAX_LINK_CHARS",
    "dated_at",
    "display_link",
    "fold",
    "served",
    "stored_date",
    "stored_link",
]
