"""The one `preview_sha256` of a `namespace.register` or `collection.settings_set` call
that changes a previewed setting: the dry run answers it, and the call that sends it back
confirms every previewed change of the call at once. Pure."""

from __future__ import annotations

from server.core.hashing import sha256_value


def sha256(*, attribution: str = "", labels: str = "") -> str:
    """The call's `preview_sha256` over the hash of each previewed part ('' for a part the
    call does not change)."""
    return sha256_value({"attribution": attribution, "labels": labels})


__all__ = ["sha256"]
