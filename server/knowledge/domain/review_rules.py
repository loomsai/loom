"""The review half of a namespace's document rules, as `loom.document_rules` stores it:
its protected prefixes, each with the person who set it and when, and whether Agent drafts
holds there. Pure: the rules module of the app reads and writes the row."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from server.knowledge.domain.document_review import ProtectedPrefix, ReviewRules


class StoredPrefix(TypedDict):
    """One element of `protected_prefixes`, as ClickHouse reads a named tuple."""

    prefix: str
    set_by: str
    set_at: datetime


def review_rules_of(stored: Iterable[StoredPrefix], document_review: str = "off") -> ReviewRules:
    """The review rules a rules row's `protected_prefixes` and `document_review` hold."""
    return ReviewRules(
        document_review=document_review,
        protected_prefixes=tuple(
            ProtectedPrefix(p["prefix"], p["set_by"], p["set_at"]) for p in stored
        ),
    )


@dataclass(frozen=True)
class PrefixesChange:
    """What a call sending `protected_prefixes` does to the stored ones."""

    stored: tuple[StoredPrefix, ...]  # the column to write
    added: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed)


def prefixes_change(
    stored: Sequence[StoredPrefix], sent: Sequence[str], *, actor: str, at: datetime
) -> PrefixesChange:
    """The prefixes `sent` (normalized) replacing `stored`: a kept prefix keeps who set it
    and when, an added one is stamped `actor` at `at`."""
    kept = {p["prefix"]: p for p in stored}
    return PrefixesChange(
        stored=tuple(kept.get(p) or StoredPrefix(prefix=p, set_by=actor, set_at=at) for p in sent),
        added=tuple(p for p in sent if p not in kept),
        removed=tuple(p for p in kept if p not in sent),
    )
