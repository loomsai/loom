"""The near-duplicate rule's pure steps (`server.knowledge.domain.near_duplicates`) and the
app's run of them (`find`, over a fake store): the comparison's bound, the candidates and
their floor, the verification budget, the pages of vectors, the RowBinary decode, the
groups and how their sections are named, and what each cut says. CH-free; the statements
run in test_near_duplicates_decode.py and the integration suite."""

from __future__ import annotations

import asyncio
import hashlib
import struct
import threading
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core.ch_params import chunks_multi
from server.knowledge.app import near_duplicates as app
from server.knowledge.domain import near_duplicates as nd
from server.knowledge.domain.section_split import SEPARATOR
from server.knowledge.domain.sections import DocSection
from server.knowledge.store import document_parses
from server.knowledge.store.near_duplicates import SectionCount, SectionSpan, page_widths


def test_the_comparison_takes_whole_documents_within_its_bound() -> None:
    counts = [("a.md", 3), ("b.md", 4), ("c.md", 2)]
    assert nd.compared_range(counts, 7) == ("b.md", 2, True)
    assert nd.compared_range(counts, 9) == ("c.md", 3, False)
    assert nd.compared_range(counts, 2) == ("", 0, True)
    assert nd.compared_range([], 5) == ("", 0, False)


def test_a_zero_or_broken_vector_is_dropped_before_comparing() -> None:
    x, kept = nd.unit_rows([[3.0, 4.0], [0.0, 0.0], [np.nan, 1.0], [0.0, 2.0]])
    assert kept.tolist() == [0, 3]
    assert np.allclose(x, [[0.6, 0.8], [0.0, 1.0]])
    empty, none = nd.unit_rows(np.zeros((0, 4)))
    assert empty.shape == (0, 4) and none.size == 0


def test_nearest_pairs_are_of_other_documents_above_the_floor() -> None:
    x, _ = nd.unit_rows([[1.0, 0.0], [0.99, 0.14], [1.0, 0.01], [0.0, 1.0]])
    doc = np.array([0, 1, 0, 2])
    pairs = nd.nearest_pairs(x, doc, rows=None, k=2, floor=0.9)
    # rows 0 and 2 are one document: never a pair, however close
    assert set(pairs) == {(0, 1), (1, 2)}
    assert all(score >= 0.9 for score in pairs.values())
    only = nd.nearest_pairs(x, doc, rows=np.array([1]), k=1, floor=0.9)
    assert list(only) == [(1, 2)]  # row 1's nearest of another document: row 2
    assert nd.nearest_pairs(x[:1], doc[:1], rows=None, k=5, floor=0.0) == {}


def test_nearest_pairs_are_the_same_in_blocks_of_any_size() -> None:
    rng = np.random.default_rng(7)
    x, _ = nd.unit_rows(rng.normal(size=(300, 16)))
    doc = np.arange(300) // 3
    whole = nd.nearest_pairs(x, doc, rows=None, k=5, floor=0.3, block=1024)
    assert whole and nd.nearest_pairs(x, doc, rows=None, k=5, floor=0.3, block=7) == whole


def test_a_row_with_more_than_k_candidates_keeps_its_k_best() -> None:
    rng = np.random.default_rng(11)
    shared = rng.normal(size=8)
    near = [shared + rng.normal(scale=0.03, size=8) for _ in range(5)]
    x, _ = nd.unit_rows(np.vstack([shared, *near, rng.normal(size=(30, 8))]))
    doc = np.arange(len(x))
    s = x[:6] @ x[:6].T
    np.fill_diagonal(s, -2.0)
    best = {tuple(sorted((i, int(j)))) for i in range(6) for j in np.argsort(-s[i])[:3]}
    # six rows each above the floor with five others: few scores in a block of all rows,
    # most scores in blocks of one row; each row keeps its three best either way
    assert set(nd.nearest_pairs(x, doc, rows=None, k=3, floor=0.9)) == best
    assert set(nd.nearest_pairs(x, doc, rows=None, k=3, floor=0.9, block=1)) == best


def test_the_verification_budget_keeps_the_best_pairs_that_fit() -> None:
    cands = {(0, 1): 0.99, (2, 3): 0.98, (1, 2): 0.97, (4, 5): 0.96}
    kept, cut = nd.verify_budget(cands, max_sections=4)
    assert kept == [(0, 1), (2, 3), (1, 2)] and cut
    assert nd.verify_budget(cands, max_sections=6) == ([(0, 1), (2, 3), (1, 2), (4, 5)], False)


def test_pair_cosines_are_exact_and_a_zero_row_matches_nothing() -> None:
    x = np.array([[1.0, 0.0], [1.0, 1.0], [0.0, 0.0]], np.float32)
    out = nd.pair_cosines(x, np.array([0, 0, 2]), np.array([1, 0, 1]), block=2)
    assert np.allclose(out, [np.sqrt(0.5), 1.0, 0.0])


def test_the_candidate_floor_sits_below_the_threshold() -> None:
    assert nd.candidate_floor(0.95) == pytest.approx(0.95 - 5 * (1 - 0.95**2) / np.sqrt(128))
    assert nd.candidate_floor(0.999) == pytest.approx(0.979)  # never closer than 0.02
    assert nd.candidate_floor(0.9, dims=128) < nd.candidate_floor(0.95, dims=128)


def test_the_projection_is_fixed_and_read_only() -> None:
    m = nd.projection_matrix(48)
    assert m.shape == (nd.PROJ_DIMS, 48) and m.dtype == np.float32
    assert set(np.unique(m).tolist()) == {-1.0, 1.0}
    assert nd.projection_matrix(48) is m
    assert not np.array_equal(nd.projection_matrix(48, seed=nd.PROJ_SEED + 1), m)
    with pytest.raises(ValueError):
        m[0, 0] = 0.0
    # the bits of SHAKE-256 over "<seed>:<dim>", the same on every host
    first = hashlib.shake_256(f"{nd.PROJ_SEED}:48".encode()).digest(1)
    bits = np.unpackbits(np.frombuffer(first, np.uint8))
    assert m[0, :8].tolist() == (bits.astype(np.float32) * 2 - 1).tolist()


def test_page_rows_hold_about_the_page_bytes() -> None:
    assert nd.page_rows(1024) == nd.PROJ_PAGE_BYTES // (4 * 1024 + 8)
    assert nd.page_rows(8) == 8_192 and nd.page_rows(10**6) == 256


def _widths(uri: str, version: int) -> tuple[int, int]:
    return len(uri) + 4, len(f"{uri}{version}") + 8


def test_vector_pages_hold_whole_documents_or_ranges_of_one() -> None:
    docs = [("a.md", 1, 3), ("b.md", 2, 4), ("c.md", 3, 9), ("d.md", 4, 2)]
    pages = nd.vector_pages(docs, 5, widths=_widths, field_bytes=1_000)
    assert [(p.uris, p.doc_ords, p.rows, p.from_idx, p.to_idx) for p in pages] == [
        (("a.md",), (0,), 3, 0, nd.IDX_END),
        (("b.md",), (1,), 4, 0, nd.IDX_END),
        # a document past a page reads in ranges of chunk_idx, each at most a page
        (("c.md",), (2,), 5, 0, 5),
        (("c.md",), (2,), 5, 5, 10),
        (("d.md",), (3,), 2, 0, nd.IDX_END),
    ]
    two = nd.vector_pages([("a.md", 1, 1), ("b.md", 2, 1)], 5, widths=_widths, field_bytes=1_000)
    assert two[0].versions == (1, 2)
    assert nd.vector_pages([], 5, widths=_widths, field_bytes=1_000) == []


def test_a_page_closes_before_a_list_it_binds_passes_a_form_field() -> None:
    docs = [(f"d{i}.md", 1, 1) for i in range(5)]
    # the versions list: brackets 2, then 14 bytes a document: two fit in 30, not three
    pages = nd.vector_pages(docs, 100, widths=_widths, field_bytes=30)
    assert [p.uris for p in pages] == [
        ("d0.md", "d1.md"),
        ("d2.md", "d3.md"),
        ("d4.md",),
    ]
    assert [p.doc_ords for p in pages] == [(0, 1), (2, 3), (4,)]


def test_vector_pages_cut_the_lists_they_bind_as_chunks_multi_does() -> None:
    docs = [(f"{'d' * (i % 9)}{i}.md", i, 1) for i in range(60)]
    docs[30] = ("w" * 300 + ".md", 30, 1)  # wider than the field: alone in either
    pages = nd.vector_pages(docs, 10**6, widths=page_widths, field_bytes=200)
    cut = chunks_multi(docs, widths=lambda d: page_widths(d[0], d[1]), limit=200)
    lists = [[uri for uri, _, _ in c] for c in cut]
    assert [list(p.uris) for p in pages] == lists
    assert len(lists) > 3 and [docs[30][0]] in lists


def _rows(dim: int, rows: list[tuple[int, int, list[float]]]) -> bytes:
    """RowBinary as ClickHouse writes (UInt16, UInt32, Array(BFloat16)) rows: each value
    the upper 16 bits of its float32."""
    out = b""
    for d, s, v in rows:
        n = dim
        varint = b""
        while True:
            varint += bytes([(n & 0x7F) | (0x80 if n > 0x7F else 0)])
            n >>= 7
            if not n:
                break
        bits = (np.array(v, np.float32).view(np.uint32) >> 16).astype("<u2")
        out += struct.pack("<HI", d, s) + varint + bits.tobytes()
    return out


@pytest.mark.parametrize("dim", [3, 200])
def test_rowbinary_rows_decode_with_one_read(dim: int) -> None:
    vs = [[(i - j) / 4 for j in range(dim)] for i in range(3)]  # exact in BFloat16
    d, s, v = nd.decode_vectors(_rows(dim, [(0, 5, vs[0]), (1, 6, vs[1]), (65535, 7, vs[2])]), dim)
    assert d.tolist() == [0, 1, 65535] and s.tolist() == [5, 6, 7]
    assert v.dtype == np.float32 and v.flags.c_contiguous
    assert np.array_equal(v, np.array(vs, np.float32))
    assert nd.decode_vectors(b"", dim)[2].shape == (0, dim)


def test_rows_of_another_width_are_refused() -> None:
    data = _rows(4, [(0, 1, [1.0, 2.0, 3.0, 4.0])])
    with pytest.raises(ValueError):
        nd.decode_vectors(data[:-1], 4)
    with pytest.raises(ValueError):
        nd.decode_vectors(_rows(3, [(0, 1, [1.0, 2.0, 3.0])]) + b"\0" * 4, 4)


def test_projections_sum_each_section_across_pages() -> None:
    dim = 8
    rng = np.random.default_rng(3)
    v = rng.normal(size=(5, dim)).astype(np.float32)
    acc: dict[tuple[int, int], nd.Floats] = {}
    nd.add_projections(
        acc, nd.page_projections(np.array([0, 0, 1]), np.array([2, 2, 0]), v[:3], dim)
    )
    nd.add_projections(acc, nd.page_projections(np.array([0, 1]), np.array([2, 1]), v[3:], dim))
    m = nd.projection_matrix(dim)
    assert sorted(acc) == [(0, 2), (1, 0), (1, 1)]
    assert np.allclose(acc[(0, 2)], (v[0] + v[1] + v[3]) @ m.T, atol=1e-4)
    assert np.allclose(acc[(1, 1)], v[4] @ m.T, atol=1e-4)
    empty = np.array([], np.int64)
    assert nd.page_projections(empty, empty, v[:0], dim) == {}


def test_a_page_is_projected_outside_the_lock_and_summed_inside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adding = threading.Lock()
    held: list[tuple[str, bool]] = []
    project, add = nd.page_projections, nd.add_projections

    def projecting(*args: Any) -> dict[tuple[int, int], nd.Floats]:
        held.append(("project", adding.locked()))
        return project(*args)

    def summing(*args: Any) -> None:
        held.append(("add", adding.locked()))
        add(*args)

    monkeypatch.setattr(nd, "page_projections", projecting)
    monkeypatch.setattr(nd, "add_projections", summing)
    sums: dict[tuple[int, int], nd.Floats] = {}
    page = nd.VectorPage(("a.md",), (1,), (4,), 1)
    app._add_page(sums, adding, page, _rows(DIM, [(0, 2, E1.tolist())]), DIM)
    assert held == [("project", False), ("add", True)] and sorted(sums) == [(4, 2)]


def test_groups_are_connected_sets_numbered_by_their_smallest_section() -> None:
    a, b, c = ("a.md", "k1"), ("b.md", "k1"), ("c.md", "k9")
    x, y = ("x.md", "k"), ("y.md", "k")
    found = nd.groups([(y, x, 0.97), (c, b, None), (a, b, 0.99)])
    assert [(g.number, g.nodes, g.documents, g.boilerplate) for g in found] == [
        (1, (a, b, c), 3, False),
        (2, (x, y), 2, False),
    ]
    assert found[0].pairs == ((a, b, 0.99), (b, c, None))


def test_each_section_pairs_best_first_the_same_text_before_any_cosine() -> None:
    a, b, c, d = ("a.md", "k"), ("b.md", "k"), ("c.md", "k"), ("d.md", "k")
    (group,) = nd.groups([(a, b, 0.96), (a, c, 0.99), (d, a, None), (b, c, 0.97)])
    best = nd.partners(group)
    assert best[a] == [(d, None), (c, 0.99), (b, 0.96)]
    assert best[b] == [(c, 0.97), (a, 0.96)]
    assert best[d] == [(a, None)]


def test_a_text_in_five_documents_is_boilerplate() -> None:
    nodes = [(f"d{i}.md", "k") for i in range(5)]
    (group,) = nd.groups([(nodes[0], n, None) for n in nodes[1:]])
    assert group.documents == 5 and group.boilerplate
    # a text the listed places name in two documents, held by six
    (hinted,) = nd.groups([(nodes[0], nodes[1], None)], shared={nodes[0]: 6})
    assert hinted.documents == 6 and hinted.boilerplate


def test_same_text_pairs_give_each_place_one_of_another_document() -> None:
    a1, a2, b, c = ("a.md", "k1"), ("a.md", "k2"), ("b.md", "k"), ("c.md", "k")
    pairs = app._same_text_pairs([a1, a2, b, c])
    assert pairs == [(b, a2, None), (a1, b, None), (a1, c, None)]
    assert app._same_text_pairs([a1, a2]) == []


def _span(idx: int, start: int, path: str = '["Guide", "Setup"]') -> SectionSpan:
    return SectionSpan(
        source_uri="a.md", section_idx=idx, path_raw=path, char_start=start, chars=500
    )


def test_a_section_is_named_by_its_record_when_the_heading_paths_agree() -> None:
    record = app.Record(
        [
            DocSection("k-guide", ("Guide",), 0, 1, 0, 40, "h"),
            DocSection("k-setup", ("Guide", "Setup"), 0, 2, 40, 900, "h"),
        ]
    )
    node, address = app.node_of(_span(1, 120), record)
    assert node == ("a.md", "k-setup") and address == "Setup"
    # the record's section there has another path: a node of its own, named by its path
    node, address = app.node_of(_span(1, 10), record)
    assert node == ("a.md", '#1:["Guide", "Setup"]') and address == f"Guide{SEPARATOR}Setup"
    node, address = app.node_of(_span(0, 0, ""), app.Record([]))
    assert node == ("a.md", "#0:") and address == ""


DIM = 8
E1, E2, E3 = (np.eye(DIM, dtype=np.float32)[i] for i in range(3))


def _section_rows(rows: list[tuple[int, nd.Floats]]) -> bytes:
    """RowBinary as ClickHouse writes (UInt16, Array(Float32)) rows."""
    return b"".join(
        struct.pack("<H", o) + bytes([DIM]) + v.astype("<f4").tobytes() for o, v in rows
    )


class FakeStore:
    """The statements `app.find` sends, over documents held in memory: each document's
    sections in order, one chunk a section, each with its vector."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.docs: dict[str, list[nd.Floats]] = {}
        self.same: list[document_parses.IdenticalBody] = []
        self.more = False
        self.other = 0
        self.calibrated: float | None = None
        self.calls: dict[str, list[dict[str, object]]] = {}
        self.floors: list[float] = []
        p = monkeypatch.setattr
        p(app, "get_embedder", lambda: SimpleNamespace(model_name="m-1"))
        p(app.embedder_calibration, "effective_duplicate_threshold_for_ns", self.threshold)
        p(app.store, "section_counts", self.section_counts)
        p(app.store, "other_model_documents", self.other_model_documents)
        p(app.store, "section_spans", self.section_spans)
        p(app.store, "section_vectors_page", self.section_vectors_page)
        p(app.store, "section_vectors", self.section_vectors)
        p(app.document_parses, "identical_bodies", self.identical_bodies)
        p(app.document_parses, "sections_of_many", self.sections_of_many)
        floor = nd.candidate_floor
        p(nd, "candidate_floor", lambda t: self.floors.append(t) or floor(t))

    def _call(self, name: str, **kw: object) -> None:
        self.calls.setdefault(name, []).append(kw)

    async def threshold(self, default: float, org: str, namespace: str) -> float:
        self._call("threshold", default=default)
        return default if self.calibrated is None else self.calibrated

    async def section_counts(self, org: str, namespace: str, *, model: str) -> list[SectionCount]:
        assert model == "m-1"
        return [
            SectionCount(source_uri=uri, doc_version=1, sections=len(v), idx_end=len(v), dim=DIM)
            for uri, v in sorted(self.docs.items())
        ]

    async def other_model_documents(self, org: str, namespace: str, *, model: str) -> int:
        return self.other

    async def section_spans(
        self, org: str, namespace: str, *, model: str, versions: list[tuple[str, int]], **kw: int
    ) -> list[SectionSpan]:
        self._call("section_spans", versions=list(versions))
        return [
            SectionSpan(
                source_uri=uri, section_idx=i, path_raw=f'["S{i}"]', char_start=i * 600, chars=500
            )
            for uri, _ in versions
            for i in range(len(self.docs[uri]))
        ]

    async def section_vectors_page(
        self, org: str, namespace: str, *, model: str, dim: int, page: nd.VectorPage
    ) -> bytes:
        rows = [
            (d, i, v.tolist())
            for d, uri in enumerate(page.uris)
            for i, v in enumerate(self.docs[uri])
        ]
        return _rows(dim, rows)

    async def section_vectors(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        sections: list[tuple[str, int, str]],
        versions: dict[str, int],
    ) -> bytes:
        self._call("section_vectors", sections=list(sections))
        return _section_rows([(o, self.docs[uri][i]) for o, (uri, i, _) in enumerate(sections)])

    async def identical_bodies(
        self, org: str, namespace: str, *, min_chars: int, source_uri: str
    ) -> tuple[list[document_parses.IdenticalBody], bool]:
        self._call("identical_bodies", source_uri=source_uri)
        return self.same, self.more

    async def sections_of_many(
        self, org: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], list[object]]:
        return {}  # no record: each section is named by its heading path


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    return FakeStore(monkeypatch)


def _found(out: app.NearDuplicates) -> list[list[tuple[str, str]]]:
    return [list(g.nodes) for g in out.groups]


def _twin(uri: str, *others: str) -> document_parses.IdenticalBody:
    places = [(u, "k") for u in (uri, *others)]
    return document_parses.IdenticalBody(body_sha256="h", documents=len(places), places=places)


async def _find(source_uri: str = "", *, full: bool = False) -> app.NearDuplicates:
    return await app.find("acme", "docs", source_uri=source_uri, full=full)


@pytest.mark.asyncio
async def test_an_empty_namespace_is_a_clean_comparison(fake: FakeStore) -> None:
    out = await _find()
    assert out == app.NearDuplicates()
    assert "section_spans" not in fake.calls and fake.calls["identical_bodies"]


@pytest.mark.asyncio
async def test_a_first_document_past_the_bound_is_counted_and_same_texts_still_group(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nd, "SECTIONS_MAX", 2)
    fake.docs = {"a.md": [E1, E2, E3], "b.md": [E1]}
    fake.same = [_twin("a.md", "b.md")]
    out = await _find(full=True)
    assert _found(out) == [[("a.md", "k"), ("b.md", "k")]]
    assert out.partial and out.notes == [
        "compared the first 0 documents (2 sections); 2 documents were not compared"
    ]
    assert "section_spans" not in fake.calls


@pytest.mark.asyncio
async def test_a_document_with_no_chunk_under_the_model_keeps_its_same_text_twin(
    fake: FakeStore,
) -> None:
    fake.docs = {"a.md": [E1], "b.md": [E1]}
    fake.same = [_twin("x.md", "y.md")]
    out = await _find("x.md")
    assert _found(out) == [[("x.md", "k"), ("y.md", "k")]]
    assert fake.calls["identical_bodies"] == [{"source_uri": "x.md"}]
    assert "section_spans" not in fake.calls  # no vector of its own: none read
    assert not out.partial and out.notes == []


@pytest.mark.asyncio
async def test_the_inline_bound_skips_the_rule_and_names_finding_mode(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nd, "SECTIONS_INLINE", 2)
    fake.docs = {"a.md": [E1, E2], "b.md": [E1]}
    with pytest.raises(app.Skipped) as raised:
        await _find()
    assert str(raised.value) == app.INLINE_SKIPPED
    assert "finding: near_duplicate_sections" in app.INLINE_SKIPPED
    assert "section_spans" not in fake.calls and "identical_bodies" not in fake.calls
    out = await _find(full=True)
    assert _found(out) == [[("a.md", '#0:["S0"]'), ("b.md", '#0:["S0"]')]]


@pytest.mark.asyncio
async def test_past_twenty_thousand_sections_the_finding_is_partial(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nd, "SECTIONS_MAX", 3)
    fake.docs = {"a.md": [E1], "b.md": [E1, E2], "c.md": [E1]}
    out = await _find(full=True)
    assert fake.calls["section_spans"] == [{"versions": [("a.md", 1), ("b.md", 1)]}]
    assert _found(out) == [[("a.md", '#0:["S0"]'), ("b.md", '#0:["S0"]')]]
    assert out.partial and out.notes == [
        "compared the first 2 documents (3 sections); 1 documents were not compared"
    ]


@pytest.mark.asyncio
async def test_a_report_of_one_document_past_the_bound_compares_it(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nd, "SECTIONS_MAX", 2)
    fake.docs = {"a.md": [E1, E2], "b.md": [E1], "c.md": [E1], "d.md": [E3]}
    out = await _find("c.md")
    assert fake.calls["section_spans"] == [{"versions": [("a.md", 1), ("c.md", 1)]}]
    assert _found(out) == [[("a.md", '#0:["S0"]'), ("c.md", '#0:["S0"]')]]
    # b.md and d.md were left; c.md, past the bound, was compared
    assert out.partial and out.notes == [
        "compared the first 1 documents (2 sections); 2 documents were not compared"
    ]


@pytest.mark.asyncio
async def test_a_report_of_one_document_keeps_its_groups_only(fake: FakeStore) -> None:
    fake.docs = {"a.md": [E1, E2], "b.md": [E1], "c.md": [E3], "d.md": [E3]}
    fake.same = [_twin("a.md", "e.md")]
    out = await _find("a.md")
    assert _found(out) == [
        [("a.md", '#0:["S0"]'), ("b.md", '#0:["S0"]')],
        [("a.md", "k"), ("e.md", "k")],
    ]
    # c.md and d.md repeat each other, not a.md: never verified
    assert {s[0] for s in fake.calls["section_vectors"][0]["sections"]} == {"a.md", "b.md"}
    assert fake.calls["identical_bodies"] == [{"source_uri": "a.md"}]


@pytest.mark.asyncio
async def test_candidates_past_the_verification_budget_make_the_finding_partial(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nd, "VERIFY_SECTIONS_MAX", 2)
    fake.docs = {"a.md": [E1], "b.md": [E1], "c.md": [E3], "d.md": [E3]}
    out = await _find()
    assert len(out.groups) == 1 and out.partial and out.notes == [app.VERIFY_CUT]


@pytest.mark.asyncio
async def test_texts_past_the_same_text_bound_make_the_finding_partial(fake: FakeStore) -> None:
    fake.same, fake.more = [_twin("a.md", "b.md")], True
    out = await _find()
    assert len(out.groups) == 1 and out.partial and out.notes == [app.SAME_TEXT_CUT]


@pytest.mark.asyncio
async def test_other_model_documents_are_counted_in_skipped(fake: FakeStore) -> None:
    fake.other = 2
    out = await _find()
    assert not out.partial and out.notes == [
        "2 documents have chunks under another embedding model, which were not compared"
    ]


@pytest.mark.asyncio
async def test_the_threshold_is_the_calibrations_or_0_95(fake: FakeStore) -> None:
    near = (E1 * 0.92 + E2 * np.sqrt(1 - 0.92**2)).astype(np.float32)  # cosine 0.92 with E1
    fake.docs = {"a.md": [E1], "b.md": [near]}
    assert (await _find()).groups == []
    assert fake.calls["threshold"] == [{"default": nd.UNCALIBRATED_THRESHOLD}]
    assert nd.UNCALIBRATED_THRESHOLD == 0.95 and fake.floors == [0.95]
    fake.calibrated = 0.9
    (group,) = (await _find()).groups
    assert fake.floors[-1] == 0.9
    assert group.pairs[0][2] == pytest.approx(0.92, abs=1e-6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hung", "failing"),
    [
        ("embedder_calibration.effective_duplicate_threshold_for_ns", "store.section_counts"),
        ("store.section_vectors_page", "store.section_spans"),
        ("store.section_vectors_page", "document_parses.identical_bodies"),
    ],
)
async def test_a_failed_read_stops_the_reads_beside_it(
    fake: FakeStore, monkeypatch: pytest.MonkeyPatch, hung: str, failing: str
) -> None:
    fake.docs = {"a.md": [E1], "b.md": [E1]}
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hang(*args: object, **kw: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def fail(*args: object, **kw: object) -> None:
        await started.wait()
        raise RuntimeError("the store is down")

    for name, read in ((hung, hang), (failing, fail)):
        module, attr = name.split(".")
        monkeypatch.setattr(getattr(app, module), attr, read)
    with pytest.raises(RuntimeError):
        await _find()
    assert stopped.is_set()  # the hung read was cancelled before the error escaped
