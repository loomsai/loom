"""One page of `knowledge.catalog` (docs/features/knowledge.md, Catalogue): the entries an
answer's cards, summary lines and pushed sets make (`catalog_fill`), what each adds to a
reply as the transport measures it, and the page the entries one fill kept make.

A kept card goes in `sources`, or in `repository_sets` for a repository's document set,
with no item yet; each kept item and waiting channel goes in its card's `items` or
`pending_notice`. An entry whose card the page does not serve brings the card's header
(`header`: the fields that name the card, every other left at its default), marked
`continued`, placed where its first entry is, so a client merges pages by card at the
cost of a few hundred characters, not a whole card's. A card's or an item's fields that
its card row holds are each entry's version (`catalog_fill.Entry.version`): a card
edited between two pages of one chain makes the later page answer `set_changed`. What a
read judges (a lifecycle's status against today, the replacements the caller reaches)
is in no version.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, overload

from pydantic import BaseModel

from server.code.domain import units
from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.knowledge.api.models_catalog import CatalogCard, PushedSet
from server.knowledge.domain.catalog_fill import (
    TYPE_RANK,
    CardId,
    Entry,
    Measure,
    Phase,
    card_sort_key,
    entry_cost,
    item_sort_key,
    pending_sort_key,
    pushed_sort_key,
    resumable,
    summary_sort_key,
)

_MS = timedelta(milliseconds=1)
# The fields of a card that its card row holds as they are served: what a card edit
# changes, its lifecycle aside (`_version`).
_CARD_FIELDS: Final = {"description", "tags", "authority", "examples"}


@overload
def epoch_ms(at: datetime) -> int: ...
@overload
def epoch_ms(at: None) -> None: ...
def epoch_ms(at: datetime | None) -> int | None:
    """`at` in whole milliseconds since the epoch, the stats table's precision."""
    return None if at is None else (as_aware_utc(at) - UNIX_EPOCH) // _MS


def at_ms(ms: int) -> datetime:
    return UNIX_EPOCH + ms * _MS


@dataclass(frozen=True, slots=True)
class Line:
    """A source's summary line: its items counted, not listed one by one."""

    namespace: str
    source: str
    text: str


def _bare(card: CatalogCard) -> CatalogCard:
    """`card` with no item and no waiting channel, the lists its entries fill."""
    return card.model_copy(update={"items": [], "pending_notice": []})


def _version(card: CatalogCard) -> dict[str, Any]:
    """What a card edit changes of `card`: the fields its card row holds, and of its
    lifecycle the archive date and every replacement the row names."""
    held = card.model_dump(mode="json", include=_CARD_FIELDS)
    if (life := card.lifecycle) is not None:
        archive = life.model_dump(mode="json", include={"archived_on"})
        held["lifecycle"] = {**archive, "preferred": list(life.named)}
    return held


def header(card: CatalogCard) -> CatalogCard:
    """What a page that does not serve `card` carries of it for its entries: the fields
    that name it and those every card holds, marked `continued`."""
    return CatalogCard(
        type=card.type,
        name=card.name,
        namespace=card.namespace,
        kind=card.kind,
        engine=card.engine,
        owner=card.owner,
        state=card.state,
        continued=True,
    )


def entries(
    cards: Sequence[CatalogCard],
    lines: Sequence[Line],
    pushed: Sequence[PushedSet],
    ranks: Mapping[str, int],
) -> list[Entry]:
    """Every entry of an answer: each card bare, its waiting channels and its items, then
    the summary lines and the pushed sets, each one a cursor can name (`resumable`).
    `ranks` orders the namespaces read; a card of another namespace is none of the
    answer's."""
    out: list[Entry] = []
    for card in cards:
        if (rank := ranks.get(card.namespace)) is None:
            continue
        kind = TYPE_RANK[card.type]
        cid: CardId = (card.namespace, card.type, card.name)
        key = card_sort_key(rank, card.type, card.name)
        out.append(Entry("cards", key, _bare(card), cid, _version(card)))
        for waiting in card.pending_notice:
            since = epoch_ms(waiting.pending_since)
            key = pending_sort_key(since, rank, kind, card.name, waiting.item_key)
            out.append(Entry("pending", key, waiting, cid))
        for item in card.items:
            phase: Phase = "described" if item.description else "undescribed"
            key = item_sort_key(item.documents or 0, rank, kind, card.name, item.key)
            out.append(Entry(phase, key, item, cid, (item.description, item.tags)))
    for line in lines:
        key = summary_sort_key(ranks[line.namespace], line.source)
        out.append(Entry("summary", key, line.text))
    for pushed_set in pushed:
        newest = epoch_ms(pushed_set.newest_at)
        key = pushed_sort_key(
            ranks[pushed_set.namespace], pushed_set.documents, newest, pushed_set.tag
        )
        out.append(Entry("pushed", key, pushed_set))
    return [e for e in out if resumable(e)]


def _measured(shown: Callable[[Entry], str | BaseModel]) -> Measure:
    """The characters what `shown` makes of an entry adds to a reply, as
    `units.reply_chars` measures the MCP text block. A fill asks once for each entry and
    each card's header at most, so nothing is kept."""

    def chars(entry: Entry) -> int:
        value = shown(entry)
        dumped = value if isinstance(value, str) else value.model_dump(mode="json")
        return entry_cost(units.reply_chars(dumped))

    return chars


def measure() -> Measure:
    """The characters an entry adds to a reply."""
    return _measured(lambda e: e.value)


def measure_header() -> Measure:
    """The characters a card entry's `header` adds to a reply."""
    return _measured(lambda e: header(e.value))


@dataclass(slots=True)
class Page:
    sources: list[CatalogCard] = field(default_factory=list)
    repository_sets: list[CatalogCard] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    pushed_sets: list[PushedSet] = field(default_factory=list)

    def place(self, card: CatalogCard) -> None:
        (self.repository_sets if card.type == "repository_set" else self.sources).append(card)


def page_of(kept: Sequence[Entry], every: Sequence[Entry]) -> Page:
    """The page of the entries `kept`, in their order; `every` holds their cards."""
    bare: dict[CardId, CatalogCard] = {
        e.card: e.value for e in every if e.phase == "cards" and e.card is not None
    }
    page = Page()
    placed: dict[CardId, CatalogCard] = {}

    def add(cid: CardId) -> CatalogCard:
        if (card := placed.get(cid)) is None:
            card = placed[cid] = header(bare[cid])
            page.place(card)
        return card

    for e in kept:
        if e.phase == "cards" and e.card is not None:
            placed[e.card] = card = _bare(e.value)
            page.place(card)
        elif e.phase == "summary":
            page.summary.append(e.value)
        elif e.phase == "pushed":
            page.pushed_sets.append(e.value)
        elif e.card is not None:
            held = add(e.card)
            (held.pending_notice if e.phase == "pending" else held.items).append(e.value)
    return page
