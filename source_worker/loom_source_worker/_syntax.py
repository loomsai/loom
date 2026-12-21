"""Exact spelling checks and JSON reading shared by the worker's configuration, its
backends and its mappings."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterator
from typing import Any

import httpx

# Tokens are visible ASCII, so this is also their length in bytes.
MAX_TOKEN_CHARS = 8192
# Bytes of one resource identity and of each metadata string returned with a document.
MAX_METADATA_BYTES = 2048
# Bytes of one paging cursor, sent or returned.
MAX_CURSOR_BYTES = 2048
# Unicode category Cc: the C0 controls, DEL and the C1 controls.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# A control, or half of a surrogate pair (category Cs), which UTF-8 cannot write.
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
# A key a key path writes after a dot; any other is written in brackets.
_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# The objects of the field profile that a mapping and a table profile hold at their root,
# innermost first. A key inside one is a path of the upstream record, which may hold a
# token pasted by mistake, so a refusal names the object and never the key.
_FIELD_PROFILE = ("fields.keep", "fields.redact", "fields")


def has_cc_control(value: str) -> bool:
    """Whether value holds a character of Unicode category Cc: C0, DEL or C1."""
    return _CONTROL.search(value) is not None


def escaped_for_terminal(value: str) -> str:
    """`value` with each character of Unicode category Cc written as `\\xNN` and each
    half of a surrogate pair as `\\uNNNN`, so a terminal shows it as text, runs no
    escape sequence it holds, and is never sent a string UTF-8 cannot write."""

    def escaped(found: re.Match[str]) -> str:
        code = ord(found.group())
        return f"\\u{code:04x}" if code > 0xFF else f"\\x{code:02x}"

    return _UNPRINTABLE.sub(escaped, value)


def utf8_size(text: str) -> int | None:
    """The bytes of `text` in UTF-8; None for text UTF-8 cannot write, which holds half
    of a surrogate pair."""
    try:
        return len(text.encode())
    except UnicodeEncodeError:
        return None


def folded_revision(base: str, tail: str) -> str:
    """`base` with `tail` appended, `base` first replaced by its own SHA-256 when the
    result would pass the bound on a revision, so a long revision keeps its tail."""
    if len(base.encode()) + len(tail.encode()) > MAX_METADATA_BYTES:
        base = hashlib.sha256(base.encode()).hexdigest()
    return base + tail


def visible_ascii(value: str, maximum: int) -> bool:
    return 0 < len(value) <= maximum and all(33 <= ord(char) <= 126 for char in value)


def _origin(value: str, scheme: str) -> httpx.URL | None:
    """`value` as a URL when it is written exactly as a `scheme://host[:port]` origin."""
    if not visible_ascii(value, 2048) or any(char in value for char in "%\\?#@"):
        return None
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return None
    written = (
        url.scheme == scheme
        and bool(url.host)
        and (url.port is None or 1 <= url.port <= 65_535)
        and url.raw_path == b"/"
        and str(url).removesuffix("/") == value
    )
    return url if written else None


def https_origin(value: str) -> bool:
    """Whether value is written exactly as an `https://host[:port]` origin."""
    return _origin(value, "https") is not None


def link_origin(value: str) -> str | None:
    """The origin of a document link, `https://host[:port]`; None for a link that is not
    https, names no host or carries a user name."""
    if not visible_ascii(value, MAX_METADATA_BYTES):
        return None
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return None
    if url.scheme != "https" or not url.host or url.userinfo:
        return None
    return str(url.copy_with(path="/", query=None, fragment=None)).removesuffix("/")


def loopback_http_origin(value: str) -> bool:
    """Whether value is written exactly as an `http://address[:port]` origin whose
    address is a loopback literal: plain text that never leaves this machine."""
    url = _origin(value, "http")
    try:
        return url is not None and ipaddress.ip_address(url.host).is_loopback
    except ValueError:
        return False


def canonical(value: Any) -> bytes:
    """The one JSON spelling of a value: sorted keys, no spaces, UTF-8."""
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


class WrittenTwice(ValueError):
    """A JSON object that writes a key twice: `where` is the key path of the key, or of
    the field profile's object that holds it (`_named`), never a value."""

    def __init__(self, where: str) -> None:
        super().__init__(f"a key written twice at {where}")
        self.where = where


class _Twice(dict[str, Any]):
    """A JSON object that writes `key` twice."""

    def __init__(self, pairs: list[tuple[str, Any]], key: str) -> None:
        super().__init__(pairs)
        self.key = key


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's pairs as a dict, marked with the first key it writes twice. The
    pairs are searched only when the dict holds fewer keys than they do."""
    obj = dict(pairs)
    if len(obj) == len(pairs):
        return obj
    seen: set[str] = set()
    for name, _ in pairs:
        if name in seen:
            return _Twice(pairs, name)
        seen.add(name)
    return obj


def key_path(where: str, key: str) -> str:
    """The key path of `key` inside `where`, which is empty at the root: `where.key`,
    or `where['key']` for a key that is no plain name, so a key that holds a dot or a
    space reads as one key."""
    if not _PLAIN_KEY.fullmatch(key):
        return f"{where}[{key!r}]"
    return f"{where}.{key}" if where else key


def walk(value: Any, where: str) -> Iterator[tuple[str, Any]]:
    """Every value inside `value`, with its key path; `where` is empty at the root."""
    yield where, value
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from walk(inner, key_path(where, key))
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            yield from walk(inner, f"{where}[{n}]")


def _named(where: str) -> str:
    """The key path a refusal names for the key at `where`: under the field profile at
    the root, `fields.keep`, `fields.redact` or `fields`, the object that holds it."""
    for named in _FIELD_PROFILE:
        if where == named or where.startswith((f"{named}.", f"{named}[")):
            return named
    return where


def loads_once(raw: bytes | str) -> Any:
    """The JSON document `raw` holds, each of its keys written once: a key written twice
    raises `WrittenTwice` at its key path, cut back to its object under the field profile
    at the root, so no reader acts on one copy while another reads the other. Otherwise
    it raises as `json.loads` does: `ValueError` for text that is no JSON,
    `RecursionError` for a document nested too deep."""
    twice = False

    def marked(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal twice
        obj = _object(pairs)
        twice = twice or isinstance(obj, _Twice)
        return obj

    document = json.loads(raw, object_pairs_hook=marked)
    if twice:
        # Walked only to name the key: a document that writes each key once is not.
        for where, value in walk(document, ""):
            if isinstance(value, _Twice):
                raise WrittenTwice(_named(key_path(where, value.key)))
    return document
