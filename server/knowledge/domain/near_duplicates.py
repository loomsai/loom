"""Near-duplicate sections of the document check: which sections of different documents
hold near-identical stored embeddings, and how they group.

Each section's vector is the sum of its live chunks' stored embeddings (the cosine of two
sums is the cosine of the two means). The candidates come from a fixed, seeded random ±1
projection of those sums to `PROJ_DIMS` dimensions, which keeps cosine for any embedder,
not only for one trained to keep it in a prefix of its dimensions; each section's `K`
nearest sections of other documents above `candidate_floor` are kept, and the exact
cosine of the full vectors decides. The projection can therefore only lose a pair, never
add one, and the floor keeps that loss negligible. Groups are the connected sets of the
verified pairs and of sections with the same text; a group in `BOILERPLATE_DOCUMENTS` or
more documents is shared boilerplate, listed once and never counted.

The vectors arrive as fixed-width RowBinary rows (`decode_rows`), read with one
`np.frombuffer`: a page's chunk vectors as BFloat16, the column's own type, widened to
float32 here (exact), and the candidates' full vectors as Float32 sums. The projection
is one matrix product per page (`page_projections`). Deterministic for one input order.
Pure: no I/O.
"""

from __future__ import annotations

import functools
import hashlib
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

K = 5  # each section's nearest sections of other documents kept as candidates
MIN_SECTION_CHARS = 400  # a shorter section is not compared
BOILERPLATE_DOCUMENTS = 5  # a group in this many documents is shared boilerplate
SECTIONS_MAX = 20_000  # not a setting: the sections one comparison holds
SECTIONS_INLINE = 5_000  # not a setting: the default inspect report's bound
PROJ_DIMS = 128  # not a setting: dimensions of the seeded random projection
PROJ_SEED = 0x6C6F6F6D  # not a setting: fixes the ±1 matrix, so reports are deterministic
PROJ_PAGE_BYTES = 16 << 20  # not a setting: float32 bytes of one page's vectors, widened
PAGES_IN_FLIGHT = 2  # not a setting: pages of vectors read side by side
PROJ_SIGMAS = 5.0  # not a setting: the floor sits this many deviations below the threshold
VERIFY_SECTIONS_MAX = 2_000  # not a setting: sections whose full vectors one report reads
# not a setting: the duplicate threshold of an embedder not calibrated
UNCALIBRATED_THRESHOLD = 0.95
BOILERPLATE_LISTED = 10  # not a setting: places a boilerplate group lists
# not a setting: scores one similarity block holds, 128 rows at SECTIONS_MAX (10 MB)
BLOCK_SCORES = 128 * SECTIONS_MAX

# A section: (source_uri, its parse record's section key), or "#<section_idx>:<path>" for
# a section of a document without a record that names it.
Node = tuple[str, str]
Floats = npt.NDArray[np.float32]
Ints = npt.NDArray[np.int64]


def compared_range(counts: Sequence[tuple[str, int]], bound: int) -> tuple[str, int, bool]:
    """(last source_uri compared, documents compared, partial) over `counts`, each
    document's section count in source_uri order: the documents while their running count
    stays within `bound`; partial when one was left."""
    total, last = 0, ""
    for i, (uri, n) in enumerate(counts):
        if total + n > bound:
            return last, i, True
        total, last = total + n, uri
    return last, len(counts), False


def unit_rows(vectors: npt.ArrayLike) -> tuple[Floats, Ints]:
    """(float32 matrix of the rows of `vectors` scaled to unit length, indexes of the rows
    kept): a zero row or one with a value that is not finite is dropped."""
    m = np.asarray(vectors, dtype=np.float32)
    if m.size == 0:
        return np.zeros((0, m.shape[-1] if m.ndim == 2 else 0), np.float32), np.zeros(0, np.int64)
    with np.errstate(over="ignore", invalid="ignore"):
        norms = np.linalg.norm(m, axis=1)
    kept = np.flatnonzero(np.isfinite(norms) & (norms > 0))
    return (m[kept] / norms[kept, None]).astype(np.float32, copy=False), kept


def nearest_pairs(
    x: Floats,
    doc: npt.NDArray[np.integer],
    *,
    rows: npt.NDArray[np.integer] | None,
    k: int,
    floor: float,
    block: int | None = None,
) -> dict[tuple[int, int], float]:
    """For each query row of the unit matrix `x` (every row, or `rows`), its `k` nearest
    rows of other documents (`doc` numbers each row's document) by cosine, kept at or
    above `floor`: pairs as (smaller, larger) index -> best score. One block of `block`
    query rows by every row, and its index, is held at a time: by default as many rows as
    BLOCK_SCORES allows, so a small comparison takes few products (the BLAS threads of
    each one wait for the slowest)."""
    n = x.shape[0]
    if n < 2:
        return {}
    block = block or max(1, BLOCK_SCORES // n)
    q = np.arange(n) if rows is None else np.asarray(rows, dtype=np.int64)
    kk = min(k, n - 1)
    out: dict[tuple[int, int], float] = {}
    for start in range(0, len(q), block):
        idx = q[start : start + block]
        s = x[idx] @ x.T
        s[doc[idx][:, None] == doc[None, :]] = -2.0  # the same document, the row itself too
        hit = s >= floor
        if np.count_nonzero(hit) <= len(idx) * kk:
            # the usual block, few scores above the floor: each row's kk best of its own
            r, c = np.divmod(np.flatnonzero(hit), n)
            order = np.lexsort((c, -s[r, c], r))
            r, c = r[order], c[order]
            best = np.arange(len(r)) - np.searchsorted(r, r) < kk
            r, c = r[best], c[best]
        else:
            # rows of a text many documents repeat: each row's kk best (argpartition leaves
            # them unordered), then the floor
            top = np.argpartition(s, n - kk, axis=1)[:, -kk:]
            r, t = np.nonzero(np.take_along_axis(s, top, axis=1) >= floor)
            c = top[r, t]
        for i, j, score in zip(idx[r].tolist(), c.tolist(), s[r, c].tolist(), strict=True):
            pair = (i, j) if i < j else (j, i)
            if score > out.get(pair, -3.0):
                out[pair] = score
    return out


def verify_budget(
    cands: Mapping[tuple[int, int], float], *, max_sections: int
) -> tuple[list[tuple[int, int]], bool]:
    """The candidate pairs, best score first, whose rows stay within `max_sections`
    distinct rows; True when a pair was left for want of room."""
    rows: set[int] = set()
    kept: list[tuple[int, int]] = []
    cut = False
    for pair, _ in sorted(cands.items(), key=lambda kv: (-kv[1], kv[0])):
        new = set(pair) - rows
        if len(rows) + len(new) > max_sections:
            cut = True
            continue
        rows |= new
        kept.append(pair)
    return kept, cut


def pair_cosines(x: Floats, ia: Ints, ib: Ints, *, block: int = 1024) -> Floats:
    """The exact cosine of each pair (x[ia[i]], x[ib[i]]) of the float32 matrix `x`, its
    rows scaled to unit length first (a zero row, or one with a value that is not finite,
    gives 0.0), computed in blocks of `block` pairs, one vectorized step each."""
    with np.errstate(over="ignore", invalid="ignore"):
        norms = np.linalg.norm(x, axis=1)
    ok = np.isfinite(norms) & (norms > 0)
    unit = np.zeros(x.shape, np.float32)
    unit[ok] = x[ok] / norms[ok, None]
    out = np.empty(len(ia), np.float32)
    for s in range(0, len(ia), block):
        out[s : s + block] = np.einsum("ij,ij->i", unit[ia[s : s + block]], unit[ib[s : s + block]])
    return out


def candidate_floor(threshold: float, *, dims: int = PROJ_DIMS) -> float:
    """The projected cosine a candidate reaches: the projected cosine of two unit vectors
    with cosine c has a standard deviation of about (1 - c**2) / sqrt(dims) near c, so a
    true pair at `threshold` (the embedder's calibrated duplicate threshold) falls under
    this floor with a probability below 1e-6."""
    return threshold - max(0.02, PROJ_SIGMAS * (1 - threshold**2) / math.sqrt(dims))


@functools.lru_cache(maxsize=8)
def projection_matrix(dim: int, *, seed: int = PROJ_SEED) -> Floats:
    """The (PROJ_DIMS, dim) ±1 float32 matrix of the bits of SHAKE-256 over
    "<seed>:<dim>": the same on every host and numpy version (no random stream), built once
    per (seed, dim). The array is shared by every report of the process, so it is
    read-only: an in-place change raises instead of changing later reports."""
    n = PROJ_DIMS * dim
    digest = hashlib.shake_256(f"{seed}:{dim}".encode()).digest(n // 8 + 1)
    bits = np.unpackbits(np.frombuffer(digest, dtype=np.uint8))[:n]
    m = (bits.astype(np.float32) * 2 - 1).reshape(PROJ_DIMS, dim)
    m.flags.writeable = False
    return m


def page_rows(dim: int) -> int:
    """Chunks one page of vectors holds: about PROJ_PAGE_BYTES of them, 256 to 8,192."""
    return max(256, min(8_192, PROJ_PAGE_BYTES // (4 * dim + 8)))


IDX_END = 2**32 - 1  # the chunk_idx bound of a page that reads a document to its end


@dataclass(frozen=True)
class VectorPage:
    """One read of chunk vectors: consecutive documents whose chunk_idx values fit
    `page_rows`, or one document's chunks in a range of chunk_idx when it alone does not
    fit."""

    uris: tuple[str, ...]
    versions: tuple[int, ...]  # the newest live doc_version of each of `uris`
    doc_ords: tuple[int, ...]  # each of `uris`'s ordinal among the documents compared
    rows: int  # at most this many chunks
    from_idx: int = 0
    to_idx: int = IDX_END


def vector_pages(
    docs: Sequence[tuple[str, int, int]],
    rows_per_page: int,
    *,
    widths: Callable[[str, int], Sequence[int]],
    field_bytes: int,
) -> list[VectorPage]:
    """The pages that read `docs`, each a (source_uri, doc_version, idx_end) in order, their
    ordinal their position. A page spans at most `rows_per_page` chunk_idx values, so it
    reads at most that many chunks however many hidden chunks the read leaves out: whole
    documents whose `idx_end`s fit, or one document's range of chunk_idx. A page of whole
    documents holds at most `field_bytes` in each list it binds: `widths(uri, version)`
    gives the bytes one document adds to each. The lists are measured as
    `server.core.ch_params.chunks_multi` measures them (a list's brackets count once),
    which a unit test holds them to."""
    out: list[VectorPage] = []
    held: list[int] = []
    rows = 0
    sizes: list[int] = []

    def close() -> None:
        nonlocal held, rows, sizes
        if held:
            out.append(
                VectorPage(
                    tuple(docs[i][0] for i in held),
                    tuple(docs[i][1] for i in held),
                    tuple(held),
                    rows,
                )
            )
        held, rows, sizes = [], 0, []

    for i, (uri, version, idx_end) in enumerate(docs):
        if idx_end > rows_per_page:
            close()
            out += [
                VectorPage((uri,), (version,), (i,), rows_per_page, start, start + rows_per_page)
                for start in range(0, idx_end, rows_per_page)
            ]
            continue
        added = widths(uri, version)
        if held and (
            rows + idx_end > rows_per_page
            or any(s + a > field_bytes for s, a in zip(sizes, added, strict=True))
        ):
            close()
        sizes = [s + a for s, a in zip(sizes or [2] * len(added), added, strict=True)]
        held.append(i)
        rows += idx_end
    close()
    return out


def _varint(n: int) -> list[int]:
    out = []
    while True:
        out.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return out


def decode_rows(
    data: bytes, dim: int, head: Sequence[tuple[str, str]], *, value: str = "<f4"
) -> np.ndarray:
    """Fixed-width RowBinary rows (the `head` fields, then an array of `dim` values of
    the dtype `value`) as one structured array, read with one np.frombuffer: field "v"
    holds the vectors. ValueError when `data` is not whole rows of that width, or a row's
    array is not of `dim` values."""
    length = _varint(dim)
    row = np.dtype([*head, ("n", "u1", (len(length),)), ("v", value, (dim,))])
    if len(data) % row.itemsize:
        raise ValueError(f"{len(data)} bytes are not rows of {row.itemsize} bytes")
    rows = np.frombuffer(data, dtype=row)
    if len(rows) and not np.all(rows["n"] == np.array(length, np.uint8)):
        raise ValueError(f"a row's vector does not have {dim} values")
    return rows


def decode_vectors(data: bytes, dim: int) -> tuple[np.ndarray, np.ndarray, Floats]:
    """The rows of one page of chunk vectors, each an Array(BFloat16): (page-local
    document ordinal uint16[n], section_idx uint32[n], vectors float32[n, dim])."""
    rows = decode_rows(data, dim, [("d", "<u2"), ("s", "<u4")], value="<u2")
    return rows["d"], rows["s"], widen_bfloat16(rows["v"])


def widen_bfloat16(bits: npt.NDArray[np.uint16]) -> Floats:
    """BFloat16 values, each the upper 16 bits of a float32, as a contiguous float32
    array of the same values."""
    wide = bits.astype(np.uint32)
    wide <<= 16
    return wide.view(np.float32)


def decode_section_vectors(data: bytes, dim: int) -> tuple[np.ndarray, Floats]:
    """The rows of the sections' full vectors: (ordinal into the sections asked for
    uint16[n], vectors float32[n, dim])."""
    rows = decode_rows(data, dim, [("o", "<u2")])
    return rows["o"], rows["v"]


def page_projections(
    doc_ord: npt.NDArray[np.integer],
    section_idx: npt.NDArray[np.integer],
    vectors: Floats,
    dim: int,
) -> dict[tuple[int, int], Floats]:
    """One page's chunk projections summed by (document ordinal, section_idx): one matrix
    product for the page, then one add per chunk into its section's row."""
    if not len(vectors):
        return {}
    projected = np.ascontiguousarray(vectors, dtype=np.float32) @ projection_matrix(dim).T
    keys = np.stack([doc_ord.astype(np.int64), section_idx.astype(np.int64)], axis=1)
    uniq, inverse = np.unique(keys, axis=0, return_inverse=True)
    sums = np.zeros((len(uniq), PROJ_DIMS), np.float32)
    np.add.at(sums, inverse.ravel(), projected)
    return {(d, s): row for (d, s), row in zip(uniq.tolist(), sums, strict=True)}


def add_projections(
    acc: dict[tuple[int, int], Floats], page: Mapping[tuple[int, int], Floats]
) -> None:
    """Add one page's section sums (`page_projections`) to each section's sum in `acc`:
    a section split across pages is summed across them."""
    for key, row in page.items():
        held = acc.get(key)
        if held is None:
            acc[key] = row
        else:
            held += row


@dataclass(frozen=True)
class Group:
    """One connected set of near-identical sections."""

    number: int  # 1.. in the order of each group's smallest node
    nodes: tuple[Node, ...]  # sorted
    documents: int
    boilerplate: bool  # in BOILERPLATE_DOCUMENTS or more documents: listed once, not counted
    # Its pairs: the cosine of a verified one, None for the same text.
    pairs: tuple[tuple[Node, Node, float | None], ...]


def partners(group: Group) -> dict[Node, list[tuple[Node, float | None]]]:
    """Each node of `group` and the sections it pairs with, best first: the same text
    (None), then the highest cosine. Every pair joins two documents."""
    found: dict[Node, list[tuple[bool, float, Node]]] = {}
    for a, b, cosine in group.pairs:
        rank = (cosine is not None, -(cosine or 0.0))
        found.setdefault(a, []).append((*rank, b))
        found.setdefault(b, []).append((*rank, a))
    return {
        node: [(other, -minus if by_cosine else None) for by_cosine, minus, other in sorted(c)]
        for node, c in found.items()
    }


def groups(
    pairs: Iterable[tuple[Node, Node, float | None]],
    *,
    shared: Mapping[Node, int] | None = None,
) -> list[Group]:
    """One group per connected set of `pairs`, numbered in the order of their smallest
    node. `shared` gives, for a node whose text is the same in documents a pair list may
    not all name, how many documents hold that text: a group's documents are at least
    that many."""
    parent: dict[Node, Node] = {}

    def root(a: Node) -> Node:
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    kept: list[tuple[Node, Node, float | None]] = []
    for a, b, score in pairs:
        if a == b:
            continue
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
        kept.append((min(a, b), max(a, b), score))
    members: dict[Node, list[Node]] = {}
    for node in list(parent):
        members.setdefault(root(node), []).append(node)
    of_root: dict[Node, list[tuple[Node, Node, float | None]]] = {}
    for p in kept:
        of_root.setdefault(root(p[0]), []).append(p)
    by_root = {r: tuple(sorted(ns)) for r, ns in members.items()}
    out: list[Group] = []
    for r, nodes in sorted(by_root.items(), key=lambda kv: kv[1][0]):
        documents = max(
            len({uri for uri, _ in nodes}),
            max(((shared or {}).get(n, 0) for n in nodes), default=0),
        )
        # by pair; within a pair, the same text first, then the highest cosine
        own = sorted(
            of_root.get(r, []), key=lambda p: (p[0], p[1], p[2] is not None, -(p[2] or 0.0))
        )
        out.append(
            Group(
                number=len(out) + 1,
                nodes=nodes,
                documents=documents,
                boilerplate=documents >= BOILERPLATE_DOCUMENTS,
                pairs=tuple(own),
            )
        )
    return out
