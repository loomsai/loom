"""The `expire_reason` prefix a blacklist sweep stamps on its tombstones, and the value
and `redaction_reason` prefix the expiry sweep stamps on an anonymized row.

The write fence (server/memory/app/write_fence.py) tells a sweep's tombstone from a delete's
by the blacklist prefix, so that prefix lives only on the sweep's tombstone: a caller may
not send it, and every other version drops it when it carries a row's reason forward (the
row builder `server.memory.store.rows.build_memory_version_row`, memory.set's and
memory.bulk_set's own rows). The sweep and namespace.rollback, which writes a swept version
back as it was, pass it to the builder as an override.
"""

from __future__ import annotations

from server.core.hashing import sha256_value

SWEEP_REASON_PREFIX = "blacklist.sweep:"
# The `redaction_reason` prefix the expiry sweep stamps on the shell an `anonymize` expiry
# leaves; a new value clears it.
ANONYMIZED_REASON = "expired:anonymize"
# The value an `anonymize` expiry writes in place of the row's text, and its content hash.
ANONYMIZED_VALUE = "[EXPIRED]"
ANONYMIZED_SHA = sha256_value(ANONYMIZED_VALUE)


def is_anonymized(content_sha256: str, redaction_reason: str) -> bool:
    """A version the sweep anonymized: its marker value and the sweep's redaction reason (a
    write of the marker text has no reason)."""
    return content_sha256 == ANONYMIZED_SHA and redaction_reason.startswith(ANONYMIZED_REASON)


def caller_reason(reason: str, field: str = "expire_reason") -> str:
    """`reason` when a caller may store it as an `expire_reason`; raises otherwise."""
    if reason.startswith(SWEEP_REASON_PREFIX):
        raise ValueError(f"`{field}` may not start with {SWEEP_REASON_PREFIX!r}")
    return reason


def carried_reason(reason: str | None) -> str:
    """A row's `expire_reason` as a new version of the row carries it: a sweep's marker
    stays on the sweep's tombstone."""
    reason = reason or ""
    return "" if reason.startswith(SWEEP_REASON_PREFIX) else reason
