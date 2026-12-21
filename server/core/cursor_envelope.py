"""The envelope of a paged read's cursor that is bound to its request's filters
(`knowledge.search` by date, `knowledge.catalog`, `code.agent_sessions`,
`code.session_timeline`): URL-safe base64 of JSON
`{"v": 1, <the read's own fields>, "f": <the filters digest>}`. Pure: no I/O.

A cursor holds a position and a digest, never a scope: each read works out what a page
may read from the token on every page, so a forged position reads nothing its caller
could not. It carries no secret and no signature for the same reason. Each refusal has
its own code and says the fix first.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorVersionUnknownError,
)

VERSION = 1
_RESTART = "Start again without a cursor."
# Whether a field's JSON value is one the read takes.
Check = Callable[[object], bool]


def filters_digest(filters: Mapping[str, Any]) -> str:
    """The SHA-256 of `filters` in a canonical form: sorted keys, each list as a sorted
    set (every list filter is a set to the statement), each time in UTC. A relative
    filter (`since_seconds`) is digested as sent, not as a time, so a later page of the
    same request matches."""

    def canon(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
        if isinstance(value, list | tuple | set | frozenset):
            return sorted({json.dumps(canon(item), sort_keys=True) for item in value})
        if isinstance(value, Mapping):
            return {str(key): canon(item) for key, item in value.items()}
        return value

    text = json.dumps(canon(filters), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def whole_to(last: int) -> Check:
    """The check of an integer from 0 to `last`; a JSON boolean is none."""

    def check(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= last

    return check


def is_text(value: object) -> bool:
    return isinstance(value, str)


def pack(fields: Mapping[str, Any], digest: str) -> str:
    """The cursor of `fields` for a request whose filters digest to `digest`."""
    body = {**fields, "v": VERSION, "f": digest}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def unpack(
    cursor: str, checks: Mapping[str, Check], digest: str, max_chars: int, *, position: str
) -> dict[str, Any]:
    """The fields of `cursor` besides `v` and `f`, once it is a text of at most
    `max_chars` that `pack` made, of this version, holding exactly the fields `checks`
    names, each value passing its check, for a request whose filters digest to `digest`.
    A cursor that names no position is refused before its digest is compared; `position`
    names its fields in that refusal."""
    if not cursor or len(cursor) > max_chars:
        raise CursorInvalidError(f"{_RESTART} The cursor is empty or too long to be one.")
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        fields = json.loads(raw.decode())
    except (binascii.Error, ValueError):  # not base64, not UTF-8 or not JSON
        raise CursorInvalidError(f"{_RESTART} The cursor cannot be decoded.") from None
    if not isinstance(fields, dict):
        raise CursorInvalidError(f"{_RESTART} The cursor cannot be decoded.")
    version, made_for = fields.pop("v", None), fields.pop("f", None)
    numbered = isinstance(version, int) and not isinstance(version, bool)
    if numbered and version != VERSION:
        raise CursorVersionUnknownError(
            f"{_RESTART} The cursor is of version {version}, which this server does not read."
        )
    if (
        not numbered
        or fields.keys() != checks.keys()
        or not isinstance(made_for, str)
        or not all(check(fields[name]) for name, check in checks.items())
    ):
        raise CursorInvalidError(f"{_RESTART} The cursor does not name a position: {position}.")
    if made_for != digest:
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it. The "
            "cursor names a position in the result of another query or other filters."
        )
    return fields
