"""Exact spelling checks shared by the worker's configuration and backends."""

from __future__ import annotations

import ipaddress
import re

import httpx

# Tokens are visible ASCII, so this is also their length in bytes.
MAX_TOKEN_CHARS = 8192
# Bytes of one resource identity and of each metadata string returned with a document.
MAX_METADATA_BYTES = 2048
# Bytes of one paging cursor, sent or returned.
MAX_CURSOR_BYTES = 2048
# Unicode category Cc: the C0 controls, DEL and the C1 controls.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def has_cc_control(value: str) -> bool:
    """Whether value holds a character of Unicode category Cc: C0, DEL or C1."""
    return _CONTROL.search(value) is not None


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


def loopback_http_origin(value: str) -> bool:
    """Whether value is written exactly as an `http://address[:port]` origin whose
    address is a loopback literal: plain text that never leaves this machine."""
    url = _origin(value, "http")
    try:
        return url is not None and ipaddress.ip_address(url.host).is_loopback
    except ValueError:
        return False
