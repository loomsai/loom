"""How the mapped reader reads a result through a mapping: its paths, its dates, the
revision that carries a listed link, and what of a mapping this build's reader runs.

A path is a version 1 list of object keys or a version 2 JSON path (`jsonpath`). A key
list keeps the reader's rules of version 1. A JSON path reaches nothing through an
absent member or a null, and a member of another type where the path goes on refuses
with `protocol`: no value is guessed.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from . import jsonpath
from ._syntax import folded_revision, utf8_size
from .jsonpath import Star
from .mapping import DateFormat, HttpCall, Mapping, PathSpec
from .sync_types import ReaderError

EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_DIGITS: Final = re.compile(r"[0-9]{1,20}")


def size(text: str) -> int:
    """The text's bytes; a string that is not UTF-8 text is refused."""
    if (found := utf8_size(text)) is None:
        raise ReaderError("protocol")
    return found


def utc(value: str) -> datetime:
    """A time written with its offset, in UTC."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ReaderError("protocol") from None


def _reached(value: Any, path: str) -> list[Any]:
    """What a JSON path without `[*]` reaches: one value, or none."""
    segments = jsonpath.parse(path)
    try:
        if Star in segments:
            raise TypeError("a path to many values where one is read")
        return jsonpath.select(value, segments)
    except TypeError:
        raise ReaderError("protocol") from None


def at(value: Any, path: PathSpec) -> Any:
    """The value a result must hold at `path`; `protocol` when it holds none."""
    if isinstance(path, str):
        reached = _reached(value, path)
        if not reached or reached[0] is None:
            raise ReaderError("protocol")
        return reached[0]
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ReaderError("protocol")
        value = value[key]
    return value


def found(value: Any, path: PathSpec | None) -> Any:
    """The value at a path that may be absent: None when the path is unmapped, or its
    value absent or null. Each member above a key list's last key must be there."""
    if path is None:
        return None
    if isinstance(path, str):
        reached = _reached(value, path)
        return reached[0] if reached else None
    parent = at(value, path[:-1])
    if not isinstance(parent, dict):
        raise ReaderError("protocol")
    return parent.get(path[-1])


def optional(value: Any, path: PathSpec | None) -> str:
    """The string at a path that may be absent: empty when `found` finds none. A value
    of another type, or one that is not UTF-8 text, refuses."""
    text = found(value, path)
    if text is None:
        return ""
    if not isinstance(text, str):
        raise ReaderError("protocol")
    size(text)
    return text


def next_cursor(value: Any, path: PathSpec | None) -> str:
    """The next page's cursor: as `optional`, and empty too when a member above a key
    list's last key is absent or null. A server may leave out the whole member that
    holds its cursor on a listing's last page."""
    if isinstance(path, str):
        return optional(value, path)
    for key in (path or ())[:-1]:
        if not isinstance(value, dict):
            raise ReaderError("protocol")
        value = value.get(key)
        if value is None:
            return ""
    return optional(value, path and path[-1:])


def _members(value: Any, path: PathSpec) -> list[Any] | None:
    """The members of the list a path names: the list it reaches, or the values a JSON
    path reaches through its `[*]`. None when that list is absent or null; `protocol`
    when the value there is no list."""
    if isinstance(path, tuple):
        listed = at(value, path)
        if not isinstance(listed, list):
            raise ReaderError("protocol")
        return listed
    segments = jsonpath.parse(path)
    head = segments.index(Star) if Star in segments else len(segments)
    try:
        listed = jsonpath.one(value, segments[:head])
        if listed is None:
            return None
        if not isinstance(listed, list):
            raise TypeError("no list")
        return listed if head == len(segments) else jsonpath.select(listed, segments[head:])
    except TypeError:
        raise ReaderError("protocol") from None


def every(value: Any, path: PathSpec | None) -> tuple[str, ...]:
    """The tags at an optional path: none when the path is unmapped or reaches no list
    of UTF-8 strings. No value there refuses the document."""
    if path is None:
        return ()
    try:
        if isinstance(path, str):
            value = _members(value, path)
        else:
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
        if not isinstance(value, list):
            return ()
        for tag in value:
            if not isinstance(tag, str):
                return ()
            size(tag)
    except ReaderError:
        return ()
    return tuple(value)


def strings(value: Any, path: PathSpec | None) -> tuple[str, ...]:
    """The list of strings at an access path; none when the path is unmapped. A list
    missing there, or one that is not of UTF-8 strings, refuses the document."""
    if path is None:
        return ()
    listed = _members(value, path)
    if listed is None or not all(isinstance(one, str) for one in listed):
        raise ReaderError("protocol")
    for one in listed:
        size(one)
    return tuple(listed)


def date_of(raw: Any, fmt: DateFormat) -> str:
    """A date as the mapping writes it, as a document carries it: '' when it is absent,
    null, empty, 0 or the epoch instant. `iso8601`: the string as sent, when it has an
    offset. `epoch_s`, `epoch_ms`: a whole number, or a string of digits, as ISO 8601 in
    UTC with `Z`. Anything else refuses with `protocol`."""
    if raw is None or raw == "" or (type(raw) is int and raw == 0):
        return ""
    if fmt == "iso8601":
        if not isinstance(raw, str):
            raise ReaderError("protocol")
        return "" if utc(raw) == EPOCH else raw
    if isinstance(raw, str) and _DIGITS.fullmatch(raw):
        raw = int(raw)
    if type(raw) is not int or raw < 0:
        raise ReaderError("protocol")
    seconds, milliseconds = divmod(raw, 1000) if fmt == "epoch_ms" else (raw, 0)
    try:
        when = EPOCH + timedelta(seconds=seconds, milliseconds=milliseconds)
    except OverflowError:
        raise ReaderError("protocol") from None
    if when == EPOCH:
        return ""
    spec = "milliseconds" if milliseconds else "seconds"
    return when.isoformat(timespec=spec).replace("+00:00", "Z")


def date_at(value: Any, path: PathSpec | None, fmt: DateFormat) -> str:
    """The date at a path that may be absent, as `date_of` reads it."""
    return date_of(found(value, path), fmt)


def written(stamp: str, fmt: DateFormat) -> str | int:
    """A UTC time with its offset, as a mapping in `fmt` writes a date: as it is for
    `iso8601`, else its epoch seconds or milliseconds as a JSON number, the type a
    tool's input schema declares for an epoch filter."""
    if fmt == "iso8601":
        return stamp
    seconds = int(utc(stamp).timestamp())
    return seconds * 1000 if fmt == "epoch_ms" else seconds


def effective_revision(base: str, link: str) -> str:
    """`base` with the listed link folded in, so a document whose link moved has another
    revision: `base~<16 hex of the link's SHA-256>`. `base` alone when either is empty;
    `base` is replaced by its own SHA-256 when the result would pass the bound on a
    revision."""
    if not base or not link:
        return base
    return folded_revision(base, "~" + hashlib.sha256(link.encode()).hexdigest()[:16])


def fields_profile(m: Mapping) -> frozenset[str]:
    """The fields of a document the mapping fills from its upstream, of `title`, `link`,
    `modified_at`, `created_at`, `author`, `tags` and `access`."""
    fetch = m.fetch
    listed = m.listing or fetch  # without a listing, the fetch reads every field
    mapped = {
        "title": (fetch.title_path, fetch.title_regex, listed.title_path),
        "link": (fetch.link_path, fetch.link_template, listed.link_path),
        "modified_at": (fetch.modified_path, listed.modified_path),
        "created_at": (fetch.created_path, listed.created_path),
        "author": (fetch.author_path, listed.author_path),
        "tags": (fetch.tags_path,),
        "access": fetch.access_paths(),
    }
    return frozenset(name for name, paths in mapped.items() if any(p is not None for p in paths))


def unsupported(m: Mapping) -> tuple[str, ...]:
    """The version 2 features of `m` the mapped reader of this build does not run, in a
    fixed order. A worker leaves out a mapping that names any: a half-run feature would
    write a partial document."""
    fetch, listing = m.fetch, m.listing
    tombstones = (fetch.tombstone, listing.tombstone if listing else None)
    calls = (fetch.http, listing.http if listing else None, *(op.call for op in m.live_ops))
    features = {
        "http": any(isinstance(call, HttpCall) for call in calls),
        "follow_ups": bool(fetch.follow_ups),
        "levels": listing is not None and bool(listing.levels),
        "pagination": listing is not None and listing.pagination is not None,
        "tombstone": any(one is not None for one in tombstones),
        "error_states": bool(m.error_states),
        "expired_cursor": listing is not None and listing.expired_cursor is not None,
        "pacing": m.pacing is not None,
        "text/html": fetch.media_type == "text/html",
    }
    return tuple(name for name, used in features.items() if used)
