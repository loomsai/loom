"""The archives a read applies (docs/features/knowledge.md, Archived sources): each source
card's archive date and replacements, each namespace's, and every card's authority
grade, read per request with no cache, so an admin's change, or an archive date reached,
shows on the next read. An archive holds from its date (UTC) on. A replacement is served
only where the caller reaches its namespace, checked per call.

A card counts only where it was written for the live source of its name: a card a
removed source left, or one an older build carried forward, names no hit. Which source
is live under a name comes from the listing a search's coverage reads and keeps
(`coverage_sources.live_sources`), so the search reads its sources once. A read that
finds more cards or sources than it may return fails, and the search serves its hits
unlabelled (`read`)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from server.core.datetimes import utc_now
from server.identity.app import namespace_lifecycle
from server.identity.app.namespace_lifecycle import Reach, reached, served_of
from server.knowledge.api.models_catalog import CardLifecycle
from server.knowledge.app import coverage_sources
from server.knowledge.domain import lifecycle as domain
from server.knowledge.domain.catalog_card import AUTHORITIES, AUTHORITY_DEFAULT, SourceAuthority
from server.knowledge.domain.sources import source_id_tag
from server.knowledge.store import catalog as catalog_store
from server.memory.domain.use_guidance import with_lifecycle
from server.observability import degradations

if TYPE_CHECKING:
    from server.knowledge.api.models_knowledge import _SearchHit


# Source cards one read returns; a read that finds more is a failed read.
CARD_READ_ROWS = 10_000  # not a setting: a bound on one statement


class CardsOverBound(RuntimeError):
    """One read found more source cards than it may return."""

    def __init__(self) -> None:
        super().__init__("source cards over the read's bound")


def _grade(value: Any) -> SourceAuthority:
    """A stored grade; `unrated` for one a later build wrote."""
    return value if value in AUTHORITIES else AUTHORITY_DEFAULT


async def lifecycles(org: str, namespaces: Sequence[str], reach: Reach) -> domain.LifecycleMap:
    """The archives and grades of `namespaces`' live sources and the archives of the
    namespaces themselves that hold today, from the live sources, their cards and the
    namespace rows read at once; each replacement kept only where `reach` admits its
    namespace, every namespace named asked once and all at once. Raises `CardsOverBound`
    past CARD_READ_ROWS cards, and what the source listing raised."""
    names = sorted(set(namespaces))
    if not names:
        return domain.LifecycleMap()
    live, cards, rows = await asyncio.gather(
        coverage_sources.live_sources(org, names),
        catalog_store.card_lifecycles(org, names, limit=CARD_READ_ROWS + 1),
        namespace_lifecycle.lifecycle_rows(org, names),
    )
    if len(cards) > CARD_READ_ROWS:
        raise CardsOverBound()
    today = utc_now().date()
    authorities: dict[tuple[str, str], SourceAuthority] = {}
    # ((namespace, name), its card, its replacements) of each source archived today
    archived_sources: list[tuple[tuple[str, str], Mapping[str, Any], list[str]]] = []
    for row in cards:
        key = (str(row["namespace"]), str(row["card_key"]))
        if live.get(key) != str(row["source_id"]):
            continue
        authorities[key] = _grade(row.get("authority"))
        if domain.in_force(row.get("archived_on"), today):
            refs = domain.preferred_refs(key[0], row.get("preferred_sources") or [])
            archived_sources.append((key, row, refs))
    archived_namespaces = [
        (ns, row, list(dict.fromkeys(row.get("preferred_namespaces") or [])))
        for ns, row in rows.items()
        if domain.in_force(row.get("archived_on"), today)
    ]
    every = [ref for *_, refs in archived_sources for ref in refs]
    every += [ref for *_, refs in archived_namespaces for ref in refs]
    reachable = await reached(every, reach)
    factors = {ns: domain.factor_for(rows.get(ns)) for ns in names}

    def archive(namespace: str, row: Mapping[str, Any], refs: list[str]) -> domain.Archive:
        served = tuple(served_of(refs, reachable))
        return domain.Archive(row["archived_on"], served, *factors[namespace])

    sources: dict[tuple[str, str], domain.Archive] = {}
    source_ids: dict[str, domain.Archive] = {}
    for key, row, refs in archived_sources:
        held = archive(key[0], row, refs)
        sources[key] = held
        source_ids[live[key]] = held
    namespaces_archived = {ns: archive(ns, row, refs) for ns, row, refs in archived_namespaces}
    return domain.LifecycleMap(sources, source_ids, namespaces_archived, authorities)


async def read(org: str, hits: Sequence[_SearchHit], reach: Reach) -> domain.LifecycleMap | None:
    """`lifecycles` of the namespaces `hits` are in; None when the read failed, noted, so
    the hits are served unlabelled and an option other than `include` is served as
    `include` (`domain.unread`)."""
    try:
        return await lifecycles(org, [hit.namespace for hit in hits], reach)
    except Exception as e:  # noqa: BLE001 — a failed lifecycle read serves the page unlabelled
        degradations.partial("knowledge.search", "lifecycle_unread", e)
        return None


def archive_for(hit: _SearchHit, lmap: domain.LifecycleMap) -> domain.Archive | None:
    """The archive `hit` falls under: a mirrored copy's source by the id its stored
    address ends in, any other by its `source:<name>` tag, and its namespace's."""
    tags = list(hit.tags)
    if hit._stored_at is not None:
        address, sep, source_id = hit._stored_at[1].rpartition("#")
        if sep and address:
            tags.append(source_id_tag(source_id))
    return lmap.archive_of(hit.namespace, tags)


def label(hits: Sequence[_SearchHit], lmap: domain.LifecycleMap) -> None:
    """Each hit's `use_guidance` with its document's lifecycle: `superseded` where a live
    document replaces it, `archived` with the date and the reached replacements under an
    archive, else `current`."""
    for hit in hits:
        if hit.use_guidance is None:
            continue
        replaced = "document_replaced" in hit.use_guidance.reasons
        view = domain.view_of(archive_for(hit, lmap), replaced=replaced)
        hit.use_guidance = with_lifecycle(
            hit.use_guidance, view.status, view.archived_on, list(view.preferred)
        )


async def card_lifecycles(
    namespace: str, rows: Sequence[Mapping[str, Any] | None], reach: Reach
) -> list[CardLifecycle | None]:
    """The archive of each source of `namespace` whose card is in `rows`, its replacements
    as the caller reaches them, each namespace asked once: `archived` from its date on and
    `current` before it, with the date either way; None where no date is set."""
    refs = [
        domain.preferred_refs(namespace, row.get("preferred_sources") or [])
        if row is not None and row.get("archived_on") is not None
        else []
        for row in rows
    ]
    reachable = await reached((ref for held in refs for ref in held), reach)
    today = utc_now().date()
    out: list[CardLifecycle | None] = []
    for row, held in zip(rows, refs, strict=True):
        if row is None or row.get("archived_on") is None:
            out.append(None)
            continue
        out.append(
            CardLifecycle.of_card(
                status="archived" if domain.in_force(row["archived_on"], today) else "current",
                archived_on=row["archived_on"],
                preferred=served_of(held, reachable),
                named=held,
            )
        )
    return out


async def card_lifecycle(
    namespace: str, row: Mapping[str, Any] | None, reach: Reach
) -> CardLifecycle | None:
    """`card_lifecycles` of one card."""
    (held,) = await card_lifecycles(namespace, [row], reach)
    return held
