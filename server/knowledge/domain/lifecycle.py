"""What an archived source or namespace does to a search (docs/features/knowledge.md,
Archived sources): its hits are labelled with the archive date and the replacements the
reader reaches, and the request's `lifecycle` option keeps their rank (`include`), ranks
them lower by a factor (`down_rank`) or leaves them out (`exclude_archived`). Archiving
stops no sync. Pure: the caller reads the cards, the namespace rows and the reader's reach.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Any, Literal, Protocol

from server.core.numbers import float32_shown
from server.core.read_envelope import Applied
from server.knowledge.domain.catalog_card import AUTHORITY_DEFAULT, SourceAuthority
from server.knowledge.domain.sources import SOURCE_ID_TAG_PREFIX, SOURCE_TAG_PREFIX
from server.settings import settings

PREFERRED_MAX = 8  # not a setting: the wire bound of a replacement list
LifecycleOption = Literal["include", "down_rank", "exclude_archived"]
DocumentStatus = Literal["current", "archived", "superseded"]
# The namespace column that overrides `search_archived_down_rank_factor`, the setting a
# down-rank's factor comes from otherwise.
NAMESPACE_FACTOR = "archived_down_rank_factor"
_EMPTY: Mapping[Any, Any] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class LifecycleView:
    """A document's lifecycle as a reader is told it."""

    status: DocumentStatus
    archived_on: date | None = None
    # 'namespace/name' of a source, 'namespace' of a namespace: only those the reader reaches.
    preferred: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Archive:
    """An archived source or namespace as one reader's search applies it."""

    archived_on: date
    preferred: tuple[str, ...]  # what replaces it, only what the reader reaches
    factor: float  # the factor a down-rank of its hits multiplies by
    # Whether the namespace sets the factor (NAMESPACE_FACTOR), else the setting does.
    own_factor: bool = False

    def joined(self, other: Archive) -> Archive:
        """A hit both a source's and its namespace's archive hold: the earlier date and
        both replacement lists, this one's first. One namespace's archives share its
        factor."""
        return Archive(
            archived_on=min(self.archived_on, other.archived_on),
            preferred=tuple(dict.fromkeys((*self.preferred, *other.preferred))),
            factor=self.factor,
            own_factor=self.own_factor,
        )


@dataclass(frozen=True, slots=True)
class LifecycleMap:
    """The archives and authority grades one search read for its namespaces."""

    # (namespace, source name) of a hit's `source:<name>` tag.
    sources: Mapping[tuple[str, str], Archive] = field(default_factory=lambda: _EMPTY)
    # The source id of a mirrored copy.
    source_ids: Mapping[str, Archive] = field(default_factory=lambda: _EMPTY)
    namespaces: Mapping[str, Archive] = field(default_factory=lambda: _EMPTY)
    # (namespace, source name) -> the grade of every card read, archived or not.
    authorities: Mapping[tuple[str, str], SourceAuthority] = field(default_factory=lambda: _EMPTY)

    def archive_of(self, namespace: str, tags: Sequence[str]) -> Archive | None:
        """The archive a hit in `namespace` carrying `tags` falls under: its source's,
        named by `source:<name>` in the namespace or by a mirrored copy's
        `source-id:<id>`, joined with its namespace's when both hold; None for neither."""
        own: Archive | None = None
        for tag in tags:
            if tag.startswith(SOURCE_TAG_PREFIX):
                own = self.sources.get((namespace, tag.removeprefix(SOURCE_TAG_PREFIX)))
            elif tag.startswith(SOURCE_ID_TAG_PREFIX):
                own = self.source_ids.get(tag.removeprefix(SOURCE_ID_TAG_PREFIX))
            if own is not None:
                break
        held = self.namespaces.get(namespace)
        if own is not None and held is not None:
            return own.joined(held)
        return own or held

    def authority(self, namespace: str, source: str) -> SourceAuthority:
        """The admin's grade of source `source` (its name, the card's key) in `namespace`,
        where a mirrored copy is served; `unrated` for a source with no card."""
        return self.authorities.get((namespace, source), AUTHORITY_DEFAULT)


def factor_for(namespace_row: Mapping[str, Any] | None) -> tuple[float, bool]:
    """The down-rank factor of a namespace's archived hits and whether the namespace sets
    it: the row's `archived_down_rank_factor`, else the deployment's setting."""
    own = float32_shown((namespace_row or {}).get(NAMESPACE_FACTOR))
    if own is None:
        return float(settings.search_archived_down_rank_factor), False
    return own, True


def _named(option: LifecycleOption, factor: float, own: bool) -> Applied:
    """The `applied` entry of a down-rank by `factor`, naming where it came from: the
    namespace's own factor, else the deployment's setting."""
    if own:
        return Applied(field="lifecycle", requested=option, served=factor, setting=NAMESPACE_FACTOR)
    return Applied(
        field="lifecycle",
        requested=option,
        served=factor,
        setting="search_archived_down_rank_factor",
    )


def in_force(archived_on: date | None, today: date) -> bool:
    """Whether an archive dated `archived_on` holds on `today`: from that day on, so a
    later date archives nothing until it comes."""
    return archived_on is not None and archived_on <= today


def preferred_refs(namespace: str, entries: Sequence[str]) -> list[str]:
    """Each stored replacement of a source of `namespace` as `namespace/name`, in order
    and once each: a bare name is a source of `namespace`."""
    return list(dict.fromkeys(e if "/" in e else f"{namespace}/{e}" for e in entries))


def view_of(archive: Archive | None, *, replaced: bool) -> LifecycleView:
    """A document's lifecycle: `superseded` when a live document replaces it, `archived`
    under an archive, else `current`."""
    if replaced:
        return LifecycleView("superseded")
    if archive is not None:
        return LifecycleView("archived", archive.archived_on, archive.preferred)
    return LifecycleView("current")


class Ranked(Protocol):
    score: float
    similarity: float


def unread(option: LifecycleOption) -> Applied:
    """What a search whose lifecycle read failed names: the option served as `include`."""
    return Applied(field="lifecycle", requested=option, served="include", reason="lifecycle_unread")


def apply[H: Ranked](
    hits: list[H],
    option: LifecycleOption,
    archive_of: Callable[[H], Archive | None],
    *,
    ranked: bool = True,
    reranked: bool = False,
) -> tuple[list[H], int, list[Applied]]:
    """`hits` in their served order under `option`, how many archived hits it left out,
    and the `applied` entries it names. `include` changes nothing. `exclude_archived`
    drops every archived hit and counts it. `down_rank` multiplies each archived hit's
    served score by its factor and sorts again, stably, by served score then similarity:
    the served score is the hit's score, or after a rerank the score of the place the
    reranker put it in, so a reranker cannot lift an archived hit again; an archived hit's
    `score` becomes its own times the factor. It names each factor used, or the
    deployment's when no hit was archived. On a read in date order (`ranked` false) it is
    served as `include`, and named so."""
    if option == "include":
        return hits, 0, []
    if option == "exclude_archived":
        kept = [h for h in hits if archive_of(h) is None]
        return kept, len(hits) - len(kept), []
    if not ranked:
        recent = Applied(
            field="lifecycle", requested=option, served="include", reason="order_recent"
        )
        return hits, 0, [recent]
    places = sorted((h.score for h in hits), reverse=True) if reranked else None
    served: list[tuple[float, float, H]] = []
    used: dict[tuple[float, bool], None] = {}
    for i, hit in enumerate(hits):
        score = places[i] if places is not None else hit.score
        archive = archive_of(hit)
        if archive is not None:
            score *= archive.factor
            hit.score *= archive.factor
            used[(archive.factor, archive.own_factor)] = None
        served.append((score, hit.similarity, hit))
    served.sort(key=lambda s: (s[0], s[1]), reverse=True)
    if not used:
        used[(float(settings.search_archived_down_rank_factor), False)] = None
    applied = [_named(option, factor, own) for factor, own in used]
    return [h for _, _, h in served], 0, applied
