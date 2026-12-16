"""The marks a write answers (FR-28): those it settled, with the anchors it closed, and
those still open after it, with their open anchors, in text order."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.domain.marks import (
    Mark,
    Part,
    closed_parts,
    open_parts,
    section_address,
    text_order,
)
from server.knowledge.domain.sections import DocSection, SectionLookup

Change = tuple[Mark | None, Mark]  # (the open version read, None for a new episode; after)


def ref(mark: Mark, parts: Iterable[Part], lookup: SectionLookup | None) -> MarkRef:
    """`mark` as an answer names it, with `parts` as declared."""
    return MarkRef(
        mark_id=mark.mark_id,
        section=section_address(mark.section_key, mark.section_path, lookup),
        cause=mark.cause,
        parts=[p["declared"] or p["key"] for p in parts],
    )


def settled(
    open_before: Sequence[Mark], changes: Iterable[Change], sections: Sequence[DocSection]
) -> tuple[list[MarkRef], list[MarkRef]]:
    """(the marks `changes` closed parts of, each with those parts; the document's marks
    open after them, each with its open parts). `open_before` is the document's open
    marks the write read, which a change of the same `mark_id` replaces; `sections` the
    document's sections after the write, which name each mark's section."""
    lookup = SectionLookup(sections)
    order = {s.key: i for i, s in enumerate(sections)}
    after = {m.mark_id: m for m in open_before}
    cleared: list[tuple[Mark, list[Part]]] = []
    for before, m in changes:
        if closed := closed_parts(before, m):
            cleared.append((m, closed))
        after[m.mark_id] = m
    cleared.sort(key=lambda c: text_order(order, c[0]))
    still = sorted((m for m in after.values() if m.open), key=lambda m: text_order(order, m))
    return (
        [ref(m, parts, lookup) for m, parts in cleared],
        [ref(m, open_parts(m), lookup) for m in still],
    )
