"""What the catalogue leg records of each card owner, in one `loom.code_index_state` row
keyed `catalog_tags:<source id>` or `catalog_tags:repo:<repository>`: the digest of the
wanted tags it brought the owner's copies to, the card's version then, when a scan last
ended, where an unfinished one stopped and whether one more is owed after it
(docs/architecture/source-governance.md, Card tags). Pure."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain.card_tags import Wanted

STATE_PREFIX = "catalog_tags:"


def source_state_key(source_id: str) -> str:
    return STATE_PREFIX + source_id


def repository_state_key(repo_id: str) -> str:
    return f"{STATE_PREFIX}repo:{repo_id}"


@dataclass(frozen=True, slots=True)
class Cursor:
    namespace: str
    uri: str  # the last address a scan reached


@dataclass(frozen=True, slots=True)
class OwnerState:
    """The digest the leg brought the copies to (or is bringing them to while `pending`),
    the card's version then, when a scan last ended, where an unfinished one stopped and
    whether a full scan is owed once it ends (`rescan`: an unfenced owner's first scan
    since its card moved, `catalog_tags.retag`)."""

    digest: str = ""
    card_version: int = 0
    checked_at: datetime | None = None
    pending: bool = False
    cursor: Cursor | None = None
    rescan: bool = False

    @classmethod
    def parse(cls, detail: Mapping[str, Any]) -> OwnerState:
        raw = detail.get("cursor")
        cursor = (
            Cursor(str(raw.get("namespace") or ""), str(raw.get("uri") or ""))
            if isinstance(raw, Mapping)
            else None
        )
        version = detail.get("card_version")
        return cls(
            digest=str(detail.get("digest") or ""),
            card_version=version if type(version) is int else 0,
            checked_at=parse_iso_aware(detail.get("checked_at")),
            pending=detail.get("pending") is True,
            cursor=cursor,
            rescan=detail.get("rescan") is True,
        )

    def detail(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "card_version": self.card_version,
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
            "pending": self.pending,
            "cursor": (
                {"namespace": self.cursor.namespace, "uri": self.cursor.uri}
                if self.cursor
                else None
            ),
            "rescan": self.rescan,
        }


def moved(state: OwnerState, w: Wanted) -> bool:
    """Whether the card moved since the leg's scans of the owner: another digest or
    another card version. An edit that changes no tag counts too: a write may have
    stamped a copy from a version cached between the two, as when an edit is undone
    within the cache window (`catalog_tags.cards_settled`)."""
    return (state.digest, state.card_version) != (w.digest, w.card_version)


def tags_pending(state: OwnerState | None, card_version: int) -> bool:
    """Whether some copies may not carry the card's tags yet: the last scan did not
    finish, or the card changed since the leg last scanned the owner's copies; with no
    record, whether there is a card (version 0 is none). A list reads no item tags, so
    a card edit that changes no tag counts until the leg has scanned them again."""
    if state is None:
        return card_version > 0
    return state.pending or state.card_version != card_version
