"""A document's source link and source date: the address a document came from and the
time its source last changed, kept in the document's `metadata` under `source_link` and
`source_modified_at` (the `source_link` and `dated_at` columns read them there). Pure:
no I/O. The link is stored and never fetched.

A native source's write also stamps what the upstream says of the item itself
(`stamped`): when it was created (`source_created_at`), who created it
(`source_author`, a display name, never an email) and its item type
(`source_item_type`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from server.core.errors import ValidationError

LINK_KEY = "source_link"
DATE_KEY = "source_modified_at"
MAX_LINK_CHARS = 2048  # not a setting: the wire's bound on a document's source link
MAX_DATE_CHARS = 40  # not a setting: the wire's bound on an ISO 8601 time with an offset
# The upstream's own facts of an item, stamped by a native write (`stamped`).
CREATED_KEY = "source_created_at"
AUTHOR_KEY = "source_author"
ITEM_TYPE_KEY = "source_item_type"
# What a native write may also stamp of an item (`stamped`).
STATUS_KEY = "source_status"  # `current` or `archived`
TERMS_KEY = "source_terms"  # the terms a copy was kept under
IMPORTED_FROM_KEY = "source_imported_from"  # the archive an imported copy came from
# The card's admin and item tags a write stamped on a copy and its writer did not give it
# itself (`card_tags.stamp`), never a facet tag: a tag that leaves the card is found by it.
CATALOG_TAGS_KEY = "source_catalog_tags"
MAX_AUTHOR_CHARS = 256  # not a setting: wire contract of a stored author name
# The origin kinds a copy names (`origin_kind`) that are no source's own kind.
MCP_COPY_KIND = "mcp_mapped"
REPO_FILE_KIND = "repo_file"
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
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


def stored_created(value: str) -> str | None:
    """`stored_date(value)` unless it is the epoch instant: an upstream that sends 0 for an
    unknown creation time never dates an item 1970-01-01T00:00:00Z."""
    stored = stored_date(value)
    return None if stored is None or datetime.fromisoformat(stored) == _FIRST else stored


def stored_author(value: str) -> str:
    """A display name as a document stores it: one line, each run of whitespace and control
    characters one space, cut to `MAX_AUTHOR_CHARS`; '' for an empty name and for one
    holding an email address anywhere, which is dropped, never masked."""
    name = " ".join(_CONTROL_RE.sub(" ", value).split())
    return "" if _EMAIL_RE.search(name) else name[:MAX_AUTHOR_CHARS].rstrip()


def stamped(
    created_at: datetime | str | None,
    author: str,
    *,
    status: str = "",
    item_type: str = "",
    terms: str = "",
    imported_from: str = "",
) -> dict[str, str]:
    """The metadata keys a native write adds, each only when its value is known and valid:
    never an epoch or out-of-range creation time and never an author holding an email."""
    when = created_at.isoformat() if isinstance(created_at, datetime) else created_at or ""
    values = {
        CREATED_KEY: stored_created(when) or "",
        AUTHOR_KEY: stored_author(author),
        STATUS_KEY: status,
        ITEM_TYPE_KEY: item_type,
        TERMS_KEY: terms,
        IMPORTED_FROM_KEY: imported_from,
    }
    return {key: value for key, value in values.items() if value}


def origin_kind(
    metadata: Mapping[str, Any], *, worker_copy: bool = False, mcp_copy: bool = False
) -> str:
    """The kind of origin a sync's copy came from, by its row's `metadata`: `mcp_mapped`
    for an MCP worker source's copy, the reader an assigned source's worker ran
    (`source_reader`) for its upload (`worker_copy`), else the source kind the sync
    recorded (`source_kind`); '' when it names none. A repository's file, which no sync
    writes, is `REPO_FILE_KIND`."""
    if mcp_copy:
        return MCP_COPY_KIND
    reader = metadata.get("source_reader") if worker_copy else None
    kind = reader if isinstance(reader, str) and reader else metadata.get("source_kind")
    return kind if isinstance(kind, str) else ""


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
    "AUTHOR_KEY",
    "CREATED_KEY",
    "DATE_KEY",
    "IMPORTED_FROM_KEY",
    "ITEM_TYPE_KEY",
    "LINK_KEY",
    "MAX_AUTHOR_CHARS",
    "MAX_DATE_CHARS",
    "MAX_LINK_CHARS",
    "MCP_COPY_KIND",
    "REPO_FILE_KIND",
    "STATUS_KEY",
    "TERMS_KEY",
    "dated_at",
    "display_link",
    "fold",
    "origin_kind",
    "served",
    "stamped",
    "stored_author",
    "stored_created",
    "stored_date",
    "stored_link",
]
