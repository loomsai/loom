"""The words every surface prints for why a document was or will be deleted, by cause.

The SDK's `loom.cli_holds` and the dashboard's `frontend/src/lib/legalHolds.ts` keep their
own copies, which add the by-clause; `tests/unit/test_hold_cause_words.py` keeps the three
equal. A phrase may carry `{store}`, so every caller goes through `cause_words`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

# Noun phrases: counts, parentheticals, timelines.
CAUSE_WORDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "retention": "retention passed",
        "store_deleted": "deleted at {store}",
        "rule": "matched an exclusion rule",
        "channel_change": "channel changed",
        "optout": "opted out",
        "erasure": "erased",
        "attribution_opt_out": "attribution opt-out",
        "held_purge": "held value purged",
        "credential_revoked": "credential revoked",
        "source_removed": "source removed",
        "source_retired": "source retired",
        "store_retired": "gone from {store}",
        "copy_expired": "copy expired",
    }
)
STORE_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "recording": "Zoom",
        "slack": "Slack",
        "gdrive": "Google Drive",
        "notion": "Notion",
        "linear": "Linear",
    }
)
# The causes whose released documents stay restorable for 89 days.
RESTORE_WINDOW_CAUSES: Final = ("source_retired", "store_retired")


def cause_words(cause: str, kind: str = "") -> str:
    """The noun phrase of `cause`; an unknown cause reads as itself. `{store}` is the
    store of the source kind `kind`, else "the source"."""
    return CAUSE_WORDS.get(cause, cause).replace("{store}", STORE_NAMES.get(kind, "the source"))
