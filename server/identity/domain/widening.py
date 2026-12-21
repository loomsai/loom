"""The `preview_sha256` of a change that widens who reads something: its dry run answers
it, and the call that sends it back applies the change only while the hash still holds.
Pure.

The hash covers the decision, what the change does and who then reads, and never a count
that ingestion moves between the dry run and the confirm, which would refuse every
confirm. A refused confirm is `PreconditionFailedError` with `reason` `preview_required`
or `preview_changed` (`server/core/errors.py`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from server.core.hashing import sha256_value


def decision_hash(
    change: Mapping[str, Any],
    *,
    grants: Iterable[tuple[str, str]],
    audience_grants: Iterable[str] = (),
    labels: Mapping[str, Any] | None = None,
    removals: Iterable[tuple[str, str]] = (),
) -> str:
    """SHA-256 hex over the canonical JSON of the change, the (subject, role) of each live
    grant that then reads (subjects lower-cased; order and repeats do not count), and the
    audience grants, labels and removals a change of another kind names. Every value is
    JSON-native, a UUID or a time passed as its text: any other raises TypeError, since a
    coerced value would hash as whatever its text happens to be."""
    return sha256_value(
        {
            "change": dict(change),
            "grants": sorted({(subject.lower(), role) for subject, role in grants}),
            "audience_grants": sorted(set(audience_grants)),
            "labels": dict(labels or {}),
            "removals": sorted(set(removals)),
        }
    )


__all__ = ["decision_hash"]
