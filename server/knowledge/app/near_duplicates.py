"""The near-duplicate rule of the document check: which sections of a namespace's
different documents hold near-identical stored embeddings or the same text.

No model is called: the rule reads the chunks' stored embeddings under the server's
embedding model and the parse records' section hashes. Each section's vector is the sum
of its live chunks' embeddings, projected to `PROJ_DIMS` dimensions page by page; the
nearest sections of other documents in that space are candidates, and the exact cosine
of their full vectors, at or above the embedder's calibrated duplicate threshold, decides
(`server.knowledge.domain.near_duplicates`). The numpy steps run in threads; the
chunks' spans, their pages of vectors and the same texts are read side by side, a read
that fails stopping the others, and a page is projected while the next one is read. The
default report compares up to `SECTIONS_INLINE` sections and skips the rule above that,
naming the finding mode, which compares up to `SECTIONS_MAX`.
"""

from __future__ import annotations

import asyncio
import json
import threading
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch_params import FIELD_BYTES
from server.embedding import get_embedder
from server.knowledge.domain import near_duplicates as nd
from server.knowledge.domain.near_duplicates import Group, Node
from server.knowledge.domain.section_split import SEPARATOR
from server.knowledge.domain.sections import DocSection, SectionLookup, from_record
from server.knowledge.store import document_parses
from server.knowledge.store import near_duplicates as store
from server.knowledge.store.near_duplicates import SectionCount, SectionSpan
from server.memory.app import embedder_calibration

INLINE_SKIPPED = (
    f"more than {nd.SECTIONS_INLINE} sections to compare; ask for this finding alone "
    f"(finding: near_duplicate_sections), which compares up to {nd.SECTIONS_MAX}"
)
VERIFY_CUT = (
    f"candidates past {nd.VERIFY_SECTIONS_MAX} sections were not verified; the count is a floor"
)
SAME_TEXT_CUT = (
    f"more than {document_parses.IDENTICAL_BODIES_MAX} section texts are each in several "
    "documents; sections holding the others were not grouped by their text"
)


class Skipped(Exception):
    """The rule did not run, for the reason it says: never a clean report."""


@dataclass(frozen=True)
class NearDuplicates:
    """The groups found, how each of their sections is named, and what the rule says of
    its own bounds."""

    groups: list[Group] = field(default_factory=list)
    # node -> the section's address in its document ('' the document level)
    addresses: dict[Node, str] = field(default_factory=dict)
    # documents past SECTIONS_MAX, candidates past VERIFY_SECTIONS_MAX or texts past
    # IDENTICAL_BODIES_MAX were left: the count is a floor
    partial: bool = False
    notes: list[str] = field(default_factory=list)  # each a `skipped` line of the rule


async def find(org: str, namespace: str, *, source_uri: str, full: bool) -> NearDuplicates:
    """The near-duplicate groups of the namespace's live documents, or, with
    `source_uri`, those holding a section of that document. `full` (and a report of one
    document) compares up to SECTIONS_MAX sections; otherwise more than SECTIONS_INLINE
    skips the rule (`Skipped`)."""
    model = str(get_embedder().model_name)
    if not model:
        raise Skipped("the embedder could not be built")
    calibrated = asyncio.ensure_future(
        embedder_calibration.effective_duplicate_threshold_for_ns(
            nd.UNCALIBRATED_THRESHOLD, org, namespace
        )
    )
    counted = asyncio.ensure_future(store.section_counts(org, namespace, model=model))
    others = asyncio.ensure_future(store.other_model_documents(org, namespace, model=model))
    await gather_or_cancel(calibrated, counted, others)
    threshold, counts, other = calibrated.result(), counted.result(), others.result()
    bound = nd.SECTIONS_MAX if full or source_uri else nd.SECTIONS_INLINE
    _, docs, partial = nd.compared_range([(c["source_uri"], c["sections"]) for c in counts], bound)
    if partial and not (full or source_uri):
        raise Skipped(INLINE_SKIPPED)
    compared = counts[:docs]
    if source_uri:  # a report of one document compares it wherever it lies
        compared += [c for c in counts[docs:] if c["source_uri"] == source_uri]
    notes: list[str] = []
    if len(compared) < len(counts):
        notes.append(
            f"compared the first {docs} documents ({nd.SECTIONS_MAX} sections); "
            f"{len(counts) - len(compared)} documents were not compared"
        )
    verifying = asyncio.ensure_future(
        _verified(org, namespace, model, compared, threshold, source_uri)
    )
    same_texts = asyncio.ensure_future(
        document_parses.identical_bodies(
            org, namespace, min_chars=nd.MIN_SECTION_CHARS, source_uri=source_uri
        )
    )
    await gather_or_cancel(verifying, same_texts)
    (verified, cut), (same, more) = verifying.result(), same_texts.result()
    if cut:
        notes.append(VERIFY_CUT)
    if more:
        notes.append(SAME_TEXT_CUT)
    if other:
        notes.append(
            f"{other} documents have chunks under another embedding model, which were not compared"
        )
    found, addresses = await _grouped(org, namespace, verified, same)
    return NearDuplicates(
        groups=found,
        addresses=addresses,
        partial=len(compared) < len(counts) or cut or more,
        notes=notes,
    )


@dataclass(frozen=True)
class _Row:
    """A compared section: its span and its document's ordinal."""

    span: SectionSpan
    doc: int


async def _verified(
    org: str,
    namespace: str,
    model: str,
    compared: list[SectionCount],
    threshold: float,
    source_uri: str,
) -> tuple[list[tuple[_Row, _Row, float]], bool]:
    """The pairs of sections of different documents whose full vectors' cosine reaches
    `threshold`, among the candidates the projection found (with `source_uri`, those of
    a section of that document), and whether candidates were left for want of room."""
    # with source_uri its sections are the queries: none when it has no chunk under the model
    if not any(not source_uri or c["source_uri"] == source_uri for c in compared):
        return [], False
    dim = max(c["dim"] for c in compared)
    versions = [(c["source_uri"], c["doc_version"]) for c in compared]
    ordinal = {uri: i for i, (uri, _) in enumerate(versions)}
    pages = nd.vector_pages(
        [(c["source_uri"], c["doc_version"], c["idx_end"]) for c in compared],
        nd.page_rows(dim),
        widths=store.page_widths,
        field_bytes=FIELD_BYTES,
    )
    spanned = asyncio.ensure_future(
        store.section_spans(
            org,
            namespace,
            model=model,
            versions=versions,
            min_chars=nd.MIN_SECTION_CHARS,
            limit=sum(c["sections"] for c in compared),
        )
    )
    projected = asyncio.ensure_future(_projected(org, namespace, model, dim, pages))
    await gather_or_cancel(spanned, projected)
    spans, sums = spanned.result(), projected.result()
    rows = [
        _Row(sp, ordinal[sp["source_uri"]])
        for sp in spans
        if (ordinal[sp["source_uri"]], sp["section_idx"]) in sums
    ]
    if len(rows) < 2:
        return [], False
    x, kept = nd.unit_rows(np.stack([sums[(r.doc, r.span["section_idx"])] for r in rows]))
    rows = [rows[i] for i in kept]
    doc = np.array([r.doc for r in rows], np.int64)
    queries = (
        np.array([i for i, r in enumerate(rows) if r.span["source_uri"] == source_uri], np.int64)
        if source_uri
        else None
    )
    cands = await asyncio.to_thread(
        nd.nearest_pairs, x, doc, rows=queries, k=nd.K, floor=nd.candidate_floor(threshold)
    )
    pairs, cut = nd.verify_budget(cands, max_sections=nd.VERIFY_SECTIONS_MAX)
    if not pairs:
        return [], cut
    need = sorted({i for pair in pairs for i in pair})
    data = await store.section_vectors(
        org,
        namespace,
        model=model,
        dim=dim,
        sections=[_section(rows[i].span) for i in need],
        versions=dict(versions[rows[i].doc] for i in need),
    )
    o, v = nd.decode_section_vectors(data, dim)
    full = np.zeros((len(need), dim), np.float32)
    full[o] = v  # a section with no live chunk left stays 0, so it matches nothing
    pos = {r: i for i, r in enumerate(need)}
    ia = np.array([pos[a] for a, _ in pairs], np.int64)
    ib = np.array([pos[b] for _, b in pairs], np.int64)
    cosines = await asyncio.to_thread(nd.pair_cosines, full, ia, ib)
    verified = [
        (rows[a], rows[b], float(c))
        for (a, b), c in zip(pairs, cosines, strict=True)
        if c >= threshold
    ]
    return verified, cut


async def _projected(
    org: str, namespace: str, model: str, dim: int, pages: list[nd.VectorPage]
) -> dict[tuple[int, int], nd.Floats]:
    """Each section's projected sum by (document ordinal, section_idx). PAGES_IN_FLIGHT
    pages are read or projected at once, so one page's projection overlaps the next
    page's read; a page's bytes go once it is projected."""
    sums: dict[tuple[int, int], nd.Floats] = {}
    adding = threading.Lock()  # a section split across pages is summed by one page at a time

    async def project(page: nd.VectorPage) -> None:
        raw = await store.section_vectors_page(org, namespace, model=model, dim=dim, page=page)
        await asyncio.to_thread(_add_page, sums, adding, page, raw, dim)

    await bounded_gather(nd.PAGES_IN_FLIGHT, (project(p) for p in pages))
    return sums


def _add_page(
    sums: dict[tuple[int, int], nd.Floats],
    adding: threading.Lock,
    page: nd.VectorPage,
    raw: bytes,
    dim: int,
) -> None:
    d, s, v = nd.decode_vectors(raw, dim)
    projected = nd.page_projections(np.asarray(page.doc_ords, np.int64)[d], s, v, dim)
    with adding:  # only the shared sums: two pages' matrix products run side by side
        nd.add_projections(sums, projected)


def _section(span: SectionSpan) -> tuple[str, int, str]:
    return span["source_uri"], span["section_idx"], span["path_raw"]


def _path(span: SectionSpan) -> tuple[str, ...]:
    """The heading path the chunks hold, as JSON text; () for none or for text that is
    not a list of strings."""
    try:
        found = json.loads(span["path_raw"]) if span["path_raw"] else []
    except ValueError:
        return ()
    return tuple(str(p) for p in found) if isinstance(found, list) else ()


class Record:
    """One document's parse record sections, read once, and how each is named."""

    def __init__(self, sections: Sequence[DocSection]) -> None:
        self.sections = list(sections)
        self.starts = [s.start for s in self.sections]
        self.lookup = SectionLookup(self.sections)


_NO_RECORD = Record([])


def node_of(span: SectionSpan, record: Record) -> tuple[Node, str]:
    """The node of a compared section and its address: the parse record's section that
    starts last at or before the chunks' first offset, when its heading path is the
    chunks'; else a node of its own, named by its heading path."""
    path = _path(span)
    i = bisect_right(record.starts, span["char_start"]) - 1
    found = record.sections[i] if i >= 0 else None
    if found is not None and found.path == path:
        return (span["source_uri"], found.key), record.lookup.address(found.key)
    own = (span["source_uri"], f"#{span['section_idx']}:{span['path_raw']}")
    return own, SEPARATOR.join(path)


async def _grouped(
    org: str,
    namespace: str,
    verified: list[tuple[_Row, _Row, float]],
    same: list[document_parses.IdenticalBody],
) -> tuple[list[Group], dict[Node, str]]:
    """The groups of the verified pairs and the same texts, and the address of each of
    their nodes. In a report of one document every pair and every text holds a section of
    it, so every group does."""
    uris = {r.span["source_uri"] for pair in verified for r in pair[:2]}
    uris |= {uri for b in same for uri, _ in b["places"]}
    read = await document_parses.sections_of_many(org, [(namespace, u) for u in sorted(uris)])
    records = {uri: Record(from_record(cols)) for (_, uri), cols in read.items()}
    addresses: dict[Node, str] = {}
    pairs: list[tuple[Node, Node, float | None]] = []
    for a, b, cosine in verified:
        na, addr_a = node_of(a.span, records.get(a.span["source_uri"], _NO_RECORD))
        nb, addr_b = node_of(b.span, records.get(b.span["source_uri"], _NO_RECORD))
        addresses[na], addresses[nb] = addr_a, addr_b
        pairs.append((na, nb, cosine))
    shared: dict[Node, int] = {}
    for body in same:
        nodes = [(uri, key) for uri, key in body["places"]]
        for n in nodes:
            shared[n] = max(shared.get(n, 0), body["documents"])
            if n not in addresses:
                addresses[n] = records.get(n[0], _NO_RECORD).lookup.address(n[1])
        pairs += _same_text_pairs(nodes)
    return nd.groups(pairs, shared=shared), addresses


def _same_text_pairs(nodes: Sequence[Node]) -> list[tuple[Node, Node, None]]:
    """Pairs that join the places of one text, each with a place of another document:
    the first place with every place of other documents, and the first place of another
    document with the first place's document's others."""
    first = nodes[0]
    other = next((n for n in nodes if n[0] != first[0]), None)
    if other is None:
        return []  # its places past the listed ones are in the other documents
    return [(first if n[0] != first[0] else other, n, None) for n in nodes[1:]]
