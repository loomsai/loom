"""A write held to the head its caller resolved.

memory.apply resolves its rows, then writes them one at a time. Each write lands only over
the version the call resolved: a write built from that head and laid over a newer one
would put the old value back, and a delete would remove a row nobody looked at. A head
that moved, or a key that holds no live row any more, is refused with one message,
whichever write noticed it.

A write held to the content its caller read (`if_match_sha256`) is refused with one answer
too, whichever op compared the hash (`stale_hash_refusal`).
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from server.core.errors import PreconditionFailedError

ROW_CHANGED = "the row changed during the call"
# The refusal as a row's `detail` shows it (`errors.caller_text` of the 409).
ROW_CHANGED_DETAIL = f"{PreconditionFailedError.code}: {ROW_CHANGED}"
# A row of memory.apply's `target.rows` whose head carries another version than the
# one the caller named.
ROW_CHANGED_SINCE_PREVIEW_DETAIL = (
    f"{PreconditionFailedError.code}: the row changed since the preview"
)
# A row of `target.rows` whose key holds no live head under the call's identity: one
# text for a key never written, erased, tombstoned or held by another identity.
NO_LIVE_HEAD_DETAIL = "NOT_FOUND: no live memory of this key under this identity"


def assert_head_at(head: Any, version: int) -> None:
    """Raise the 409 unless `head`, the key's live head as a write read it, is `version`."""
    if head is None or head.version != version:
        raise PreconditionFailedError(ROW_CHANGED)


def stale_hash_refusal(head: Any, current_sha256: str) -> HTTPException:
    """The 409 of a write whose `if_match_sha256` names other content than `head` holds.

    `head` is the key's live head as the write read it, None when the caller's read scope
    holds no live row of the key; `current_sha256` is the hash the write compared against.
    A refusal leaves no audit row, so it carries no hash of a head graded `high`: that
    hash comes with the value, from a read by key.
    """
    if head is not None and head.sensitivity == "high":
        current_sha256 = ""
        message = (
            "if_match_sha256 does not match current row; the row is graded high: "
            "read it with memory.get or memory.get_by_id for its content hash"
        )
    else:
        message = f"if_match_sha256 does not match current row (current_sha256={current_sha256!r})"
    return HTTPException(
        status_code=409,
        detail={
            "code": "PRECONDITION_FAILED",
            "message": message,
            "current_sha256": current_sha256,
        },
    )
