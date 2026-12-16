"""The built-from half of a confirm (FR-12c, FR-35): a page's source parts closed after
their reader read the change behind them.

`marks_confirm.plan_confirm` hands over the entries that name a source (`seen_source`)
or the page's built-from mark (`mark_id`), under the page's claim, with its open source
mark. A `seen_source` names a source the caller must read, checked before any part is
looked up, so the answer never says whether the page was built from a document they
cannot read. Its revision must be the source's live one (its last, with `deleted`, once
the source is deleted): any other is a conflict, and nothing of the call is written. A
`mark_id` closes the parts that name no source any more, once every part that still
names one is closed by a `seen_source` of the same call.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from server.core.ch import sequential_reads
from server.core.errors import AuthInsufficientError, ValidationError
from server.knowledge.api.models_anchors import SeenSource
from server.knowledge.app import link_targets
from server.knowledge.app.link_targets import Address
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.mark_notes import refusal_text
from server.knowledge.domain.marks import Close, Mark
from server.knowledge.store import document_links
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.documents import DocumentRow


@dataclass(frozen=True)
class SourceEntry:
    """One confirm entry that names a source or the page's built-from mark."""

    index: int
    section: str
    seen: SeenSource | None
    mark_id: str


@dataclass(frozen=True)
class SourceResult:
    index: int
    mark_id: str
    result: Literal["cleared", "conflict", "not_open"]
    state: str = ""  # the mark's worst state
    revision_now: int = 0  # a conflict: the source's revision now, or its last one
    deleted: bool = False


@dataclass(frozen=True)
class SourceConfirm:
    """What the built-from entries write: the source mark's new version and the edges
    whose source was read at its live revision; nothing once an entry conflicts."""

    results: list[SourceResult]
    edges: Mapping[str, LinkRow]  # edge id -> the page's live edge, as read
    change: tuple[Mark, Mark] | None = None
    reread: list[LinkRow] = field(default_factory=list)
    moved_on: dict[int, str] = field(default_factory=dict)  # index -> the conflict's sentence


def _refuse_sections(entries: Sequence[SourceEntry]) -> None:
    for e in entries:
        if e.section:
            text = refusal_text("confirm_source_section", index=e.index)
            raise ValidationError(text, reason="section_not_document", index=e.index)


async def _readable_sources(doc: DocumentRow, entries: Sequence[SourceEntry]) -> dict[int, Address]:
    """index -> the source each `seen_source` names; 403 `cannot_read_change`, naming
    nothing, unless the caller reads every one of them, and 503 when a grant could not be
    read."""
    named: dict[int, Address | None] = {}
    for e in entries:
        if e.seen is not None:
            try:
                at = link_targets.address(
                    doc.org, doc.namespace, e.seen.namespace, e.seen.source_uri
                )
            except ValueError:
                at = None
            named[e.index] = at
    known = {a for a in named.values() if a is not None}
    readable = await link_targets.readable(doc.org, known, verified=True) if known else set()
    if any(a not in readable for a in named.values()):
        raise AuthInsufficientError(refusal_text("cannot_read_change"), reason="cannot_read_change")
    return {i: a for i, a in named.items() if a is not None}


def _moved_on(seen: SeenSource, head: TargetHead | None) -> str:
    if head is None or head.deleted:
        last = head.revision if head is not None else 0
        return refusal_text("confirm_source_deleted", uri=seen.source_uri, revision=last)
    return refusal_text("confirm_source_moved_on", uri=seen.source_uri, revision=head.revision)


def _reread(edge: LinkRow, head: TargetHead, actor: str) -> LinkRow | None:
    """A confirmed edge of a live source takes the revision read as the one it was built
    from; an edge of a deleted source stays as it is."""
    if head.deleted:
        return None
    return document_links.link_row(
        edge,
        actor=actor,
        target_revision=head.revision,
        target_sha256=head.content_sha256,
        target_revision_now=head.revision,
        target_user_id=head.user_id,
        state="live",
    )


@dataclass
class _Check:
    """One call's built-from entries as they are checked against the page's source mark."""

    mark: Mark | None
    edges: Mapping[str, LinkRow]
    heads: Mapping[Address, TargetHead]
    actor: str
    results: list[SourceResult] = field(default_factory=list)
    closing: set[str] = field(default_factory=set)
    reread: list[LinkRow] = field(default_factory=list)
    moved_on: dict[int, str] = field(default_factory=dict)

    def open_keys(self) -> set[str]:
        m = self.mark
        return {p["key"] for p in marks.open_parts(m)} if m is not None else set()

    def named_keys(self) -> set[str]:
        """The open parts whose edge still names its source."""
        return {k for k in self.open_keys() if k in self.edges and self.edges[k]["target_key"]}

    def _answer(
        self, e: SourceEntry, result: Literal["cleared", "conflict"], now: tuple[int, bool]
    ) -> None:
        """`now`: on a conflict, the source's revision now and whether it was deleted."""
        assert self.mark is not None
        mark_id, state = self.mark.mark_id, marks.worst_state(self.mark)
        self.results.append(SourceResult(e.index, mark_id, result, state, *now))

    def seen(self, e: SourceEntry, source: Address) -> None:
        assert e.seen is not None
        key = next(
            (
                k
                for k in self.named_keys()
                if (self.edges[k]["target_namespace"], self.edges[k]["target_uri"]) == source
            ),
            None,
        )
        if key is None:
            self.results.append(SourceResult(e.index, "", "not_open"))
            return
        head = self.heads.get(source)
        now = (head.revision, head.deleted) if head is not None else (0, True)
        if (e.seen.revision, e.seen.deleted) != now:
            self._answer(e, "conflict", now)
            self.moved_on[e.index] = _moved_on(e.seen, head)
            return
        self._answer(e, "cleared", (0, False))
        self.closing.add(key)
        if head is not None and (row := _reread(self.edges[key], head, self.actor)) is not None:
            self.reread.append(row)

    def by_mark(self, e: SourceEntry) -> None:
        if self.mark is None or self.mark.mark_id != e.mark_id:
            self.results.append(SourceResult(e.index, "", "not_open"))
            return
        if self.named_keys() - self.closing:
            text = refusal_text("confirm_mark_names_sources", index=e.index)
            raise ValidationError(text, reason="mark_names_sources", index=e.index)
        self._answer(e, "cleared", (0, False))
        self.closing |= self.open_keys()


async def confirm_sources(
    doc: DocumentRow, entries: Sequence[SourceEntry], mark: Mark | None, *, close: Close
) -> SourceConfirm:
    """What the built-from `entries` of a confirm of the live `doc` write, `mark` being its
    open source mark as read under its claim; raises before anything is written (module
    doc). `mark_id` entries are checked after every `seen_source` entry of the call."""
    _refuse_sections(entries)
    sources = await _readable_sources(doc, entries)
    with sequential_reads():
        rows = await document_links.of_documents(doc.org, [(doc.namespace, doc.source_uri)])
        heads = await link_targets.heads(doc.org, set(sources.values())) if sources else {}
    edges = {r["edge_id"]: r for r in rows}
    check = _Check(mark, edges, heads, close.by)
    for e in entries:
        if e.seen is not None:
            check.seen(e, sources[e.index])
    for e in entries:
        if e.seen is None:
            check.by_mark(e)
    results = sorted(check.results, key=lambda r: r.index)
    if check.moved_on:
        return SourceConfirm(results, edges, moved_on=check.moved_on)
    after = marks.close_parts(mark, check.closing, close) if mark is not None else None
    change = (mark, after) if mark is not None and after is not None else None
    return SourceConfirm(results, edges, change, check.reread)
