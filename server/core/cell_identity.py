"""A cell's identity bounds, importable without loading server configuration."""

from __future__ import annotations

import re
from typing import Any, TypeGuard

# A cell's name: compared exactly, unique in the directory, and the middle field
# of the cell's SCIM tokens, so it holds no `_`.
NAME = re.compile(r"[a-z0-9-]{1,32}")
# The most UTF-8 bytes in a bot's name and in a cell's deployment id (a uuid4 from the
# stores' authority row; registration refuses one past this bound).
IDENTITY_BYTES = 64
# A bot key's public thumbprint: the unpadded base64url SHA-256 of its JWK (RFC 7638).
THUMBPRINT = re.compile(r"[A-Za-z0-9_-]{43}")


def is_text(
    value: Any, maximum: int, *, empty: bool = False, controls: bool = False
) -> TypeGuard[str]:
    """Whether `value` is UTF-8 text of at most `maximum` bytes, not empty unless
    `empty`, with no NUL and, unless `controls`, no other control character."""
    if type(value) is not str:
        return False
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return False
    if (not empty and not value) or size > maximum or "\0" in value:
        return False
    return controls or not any(ord(char) < 32 or ord(char) == 127 for char in value)


def is_cell_name(value: Any) -> TypeGuard[str]:
    return type(value) is str and NAME.fullmatch(value) is not None


def is_identity(value: Any) -> TypeGuard[str]:
    """Whether `value` is a cell's deployment id or a bot's name, bounded as the cell
    bounds it."""
    return is_text(value, IDENTITY_BYTES)


def is_thumbprint(value: Any) -> TypeGuard[str]:
    return type(value) is str and THUMBPRINT.fullmatch(value) is not None
