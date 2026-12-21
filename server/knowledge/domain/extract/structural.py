"""Chunks from an artifact's blocks, on the source's own structure.

Consecutive blocks under the same parent (a heading's section, a TOML table
with its header) pack into one chunk while the chunk, its context included, fits the
window budget in the embedder's tokens; a SQL statement is a chunk of its own, so a hit
cites one statement. A block that does not fit alone is cut into windows
(`chunking.window_plan`) and every window keeps the block's section, so no window is
embedded without its context. Heading text is
not repeated in a chunk: the section path travels beside it and goes into the
embedding input. A heading with no text under it and no subsection (a last
heading, a document of headings alone) is a chunk of its own, so its words
stay searchable.

A block the original hid (`attrs.hidden_text`) is a chunk of its own, so a chunk
is hidden or not as a whole; the blocks of a hidden slide or sheet, which are
served labelled, pack together.

Each chunk names the blocks it was cut from, the merged locator of their span
and the union of their exact keys.

Pure and I/O-free.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace

from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunking import (
    WindowSpec,
    chunk_context,
    embedding_text,
    fit_header,
    window_plan,
)
from server.knowledge.domain.extract.artifact import Artifact, Block, Lines, Locator
from server.knowledge.domain.section_split import SEPARATOR

# Block types cited one at a time: never packed with a neighbour.
_ALONE = {"sql_statement"}


@dataclass(frozen=True)
class StructuralChunk:
    idx: int
    text: str
    block_ids: tuple[str, ...]
    block_type: str  # its blocks' type, `mixed` when they differ
    section_path: tuple[str, ...]
    locator: Locator
    keys: tuple[str, ...] = ()
    # The context embedded before the text (`chunk_context` of its section, cut to fit),
    # the tokens of both by the embedder's count, and the document's content class.
    context: str = ""
    tokens: int = 0
    content_class: str = ""

    @property
    def breadcrumb(self) -> str:
        return SEPARATOR.join(self.section_path)

    @property
    def meta(self) -> dict[str, object]:
        """What a chunk row stores in `chunk_metadata`: the section the outline
        reads, the blocks and locator a citation reads, and its window's tokens and
        content class."""
        out: dict[str, object] = {
            "block_ids": list(self.block_ids),
            "block_type": self.block_type,
            "locator": self.locator.to_dict(),
        }
        if self.content_class:
            out |= {"content_class": self.content_class, "tokens": self.tokens}
        if self.section_path:
            out["section_path"] = list(self.section_path)
            out["section_depth"] = len(self.section_path)
        return out


def _merge(locs: list[Locator]) -> Locator:
    """The span covering `locs`; a field kept only when every part agrees
    (one key path, one sheet) or it is a range (lines, chars, pages, rows)."""
    lines = [x for x in locs if x.line_start]
    chars = [x for x in locs if x.char_start >= 0]
    pages = [x for x in locs if x.page_start]
    rows = [x for x in locs if x.row_start]
    paths = {x.key_path for x in locs}
    sheets = {x.sheet for x in locs}
    return Locator(
        line_start=min((x.line_start for x in lines), default=0),
        line_end=max((x.line_end for x in lines), default=0),
        char_start=min((x.char_start for x in chars), default=-1),
        char_end=max((x.char_end for x in chars), default=-1),
        key_path=paths.pop() if len(paths) == 1 else "",
        page_start=min((x.page_start for x in pages), default=0),
        page_end=max((x.page_end for x in pages), default=0),
        sheet=sheets.pop() if len(sheets) == 1 else "",
        row_start=min((x.row_start for x in rows), default=0),
        row_end=max((x.row_end for x in rows), default=0),
    )


def _windows(
    b: Block, spec: WindowSpec, header: str, max_windows: int
) -> list[tuple[str, Locator, str, int]]:
    """`b` cut into windows counted with `header`, as (text, locator, context, tokens), at
    most one past `max_windows`; each window's locator is its own line and char span when
    the block's text is its source slice (it has char offsets and is not a heading, whose
    text is its cleaned title), the block's otherwise."""
    out: list[tuple[str, Locator, str, int]] = []
    lines = Lines(b.text)
    for w in window_plan(
        b.text,
        spec.content_class,
        spec.counter,
        budget_tokens=spec.budget_tokens,
        stride_share=spec.stride_share,
        header=header,
        max_windows=max_windows,
    ):
        loc = b.locator
        if loc.char_start >= 0 and loc.line_start and b.type != "heading":
            loc = replace(
                loc,
                line_start=loc.line_start + lines.of(w.start) - 1,
                line_end=loc.line_start + lines.of(max(w.start, w.end - 1)) - 1,
                char_start=loc.char_start + w.start,
                char_end=loc.char_start + w.end,
            )
        out.append((b.text[w.start : w.end], loc, w.header, w.tokens))
    return out


def _owner(b: Block) -> str:
    """What a block packs under: a TOML table packs with its own keys."""
    return b.id if b.type == "toml_table" else b.parent


def _apart(fmt: str, b: Block) -> tuple[str, str]:
    """What a block packs apart by: ('', '') visible, (reason, '') a hidden slide's or
    sheet's (they pack together), (reason, block id) a block the original hid (alone)."""
    mark = hidden_text.block_mark(fmt, b.attrs, b.locator)
    if mark is None:
        return "", ""
    return mark[0], "" if mark[0] in hidden_text.LABELLED_ONLY else b.id


class _Packer:
    """The chunks of one artifact, packed block by block within `spec`'s budget.

    Blocks pack while a running estimate fits: the context's tokens plus each block's and
    two for its separator, which counts each block's special tokens again and so stays
    above the joined text's count. The joined text's exact count decides at the flush: a
    group over the budget hands its last block to the next group until it fits. A long
    block's windows stop at the first chunk past `max_chunks` in all (`full`)."""

    def __init__(self, fmt: str, spec: WindowSpec, max_chunks: int) -> None:
        self.fmt, self.spec, self.max_chunks = fmt, spec, max_chunks
        self.count, self.budget = spec.counter.count_tokens, spec.budget_tokens
        self.chunks: list[StructuralChunk] = []
        self.group: list[Block] = []
        self.used = 0  # the group's estimated tokens
        self._headers: dict[tuple[str, ...], tuple[str, int]] = {}

    @property
    def full(self) -> bool:
        """More chunks than `max_chunks`: a caller that refuses such an artifact packs no
        more of it."""
        return len(self.chunks) > self.max_chunks

    def header_of(self, b: Block) -> tuple[str, int]:
        """The context of `b`'s section, cut to fit, and its tokens."""
        if (got := self._headers.get(b.section_path)) is None:
            spec = self.spec
            header = fit_header(
                chunk_context(spec.title, spec.description, SEPARATOR.join(b.section_path)),
                spec.counter,
                self.budget,
            )
            got = self._headers[b.section_path] = (header, self.count(header) if header else 0)
        return got

    def alone(self, b: Block) -> int:
        """`b`'s estimated tokens as a chunk of its own."""
        return self.header_of(b)[1] + self.count(b.text) + 2

    def emit(self, blocks: list[Block], text: str, loc: Locator, header: str, tokens: int) -> None:
        # One block's keys are shared, not copied: each window of a long block is a
        # chunk, and a copy per window would cost windows x keys.
        if len(blocks) == 1:
            keys = blocks[0].keys
        else:
            keys = tuple(dict.fromkeys(k for b in blocks for k in b.keys))
        self.chunks.append(
            StructuralChunk(
                idx=len(self.chunks),
                text=text,
                block_ids=tuple(b.id for b in blocks),
                block_type=blocks[0].type if len({b.type for b in blocks}) == 1 else "mixed",
                section_path=blocks[0].section_path,
                locator=loc,
                keys=keys,
                context=header,
                tokens=tokens,
                content_class=self.spec.content_class,
            )
        )

    def windows(self, b: Block) -> None:
        """`b` as chunks of its windows."""
        most = self.max_chunks - len(self.chunks)
        for text, loc, header, tokens in _windows(b, self.spec, self.header_of(b)[0], most):
            self.emit([b], text, loc, header, tokens)

    def flush(self) -> None:
        """The group as chunks: as many blocks to a chunk as fit by the exact count."""
        group, self.used = self.group, 0
        while group:
            header = self.header_of(group[0])[0]
            k = len(group)
            while True:
                text = "\n\n".join(b.text for b in group[:k])
                tokens = self.count(embedding_text(header, text))
                if tokens <= self.budget or k == 1:
                    break
                k -= 1
            if tokens > self.budget:  # one block, over the budget by its exact count
                self.windows(group[0])
            else:
                self.emit(group[:k], text, _merge([b.locator for b in group[:k]]), header, tokens)
            del group[:k]

    def single(self, b: Block) -> None:
        """`b` as a chunk of its own."""
        self.flush()
        self.group.append(b)
        self.flush()

    def add(self, b: Block) -> None:
        """Text block `b`: windowed when it is over the budget alone, a chunk of its own
        when its type stands alone, else packed with the group when it fits there."""
        if (tokens := self.alone(b)) > self.budget:
            self.flush()
            self.windows(b)
            return
        if b.type in _ALONE:
            self.single(b)
            return
        head, group = self.header_of(b)[1], self.group
        if group and (
            _owner(group[0]) != _owner(b)
            or _apart(self.fmt, group[0]) != _apart(self.fmt, b)
            or self.used + tokens - head > self.budget
        ):
            self.flush()
        if not self.group:
            self.used = head
        self.group.append(b)
        self.used += tokens - head


def chunk_artifact(
    artifact: Artifact, *, spec: WindowSpec, max_chunks: int = sys.maxsize
) -> list[StructuralChunk]:
    """Dense, ordered chunks of `artifact`, each within `spec`'s budget by its counter,
    its context included (`_Packer`). An artifact with no text blocks is no chunks; the
    caller decides whether that is a failure. Packing stops once there are more chunks
    than `max_chunks`, which a caller that refuses such an artifact passes so as not to
    pack the rest of it."""
    packer = _Packer(artifact.format, spec, max_chunks)
    # A heading whose section has no text of its own (a last heading, a heading
    # only document) is its own chunk, so its words stay searchable.
    bare: Block | None = None
    for b in artifact.blocks:
        if packer.full:
            return packer.chunks
        if b.type == "heading":
            packer.flush()
            if bare is not None and b.depth <= bare.depth:
                packer.single(bare)
            bare = b
            if packer.alone(b) > packer.budget:  # a paragraph over `---` can be a long heading
                packer.windows(b)
                bare = None
            continue
        if b.text.strip():
            bare = None
            packer.add(b)
    packer.flush()
    if bare is not None:
        packer.single(bare)
    return packer.chunks
