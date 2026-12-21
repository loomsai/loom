"""The near-duplicate rule's statements, run as real SQL on clickhouse-local: which
documents and sections are compared (never a chunk of a passage the original hid, nor its
characters), and the chunk vectors read as RowBinary rows that decode with one read into
what was stored, a page of at most its rows at a time and summed per section; every list
a statement binds fits one form field, however many documents are compared."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from server.core.ch_params import FIELD_BYTES
from server.knowledge.domain import near_duplicates as nd
from server.knowledge.store import near_duplicates as store
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

DIM = 3072  # the width the chunks' codec declares
MODEL = "m-1"


SETUP = (
    "SET enable_quantized_codec = 1",
    *(ddl(t) for t in ("chunks", "chunk_supersessions", "documents", "document_parses")),
)


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, *SETUP)


async def _chunk(
    ch: KeptCH,
    uri: str,
    idx: int,
    head: list[float],
    *,
    section: int = 0,
    path: list[str] | None = None,
    start: int = 0,
    chars: int = 500,
    version: int = 1,
    model: str = MODEL,
    gone: bool = False,
    hidden: bool = False,
    headed: bool = True,
) -> None:
    """One embedded chunk: `head` its first values, the rest 0; `headed=False` for a chunk
    of a document with no headings, whose metadata holds no section keys."""
    sectioned = {"section_idx": section, "section_path": path or ["Guide"]} if headed else {}
    meta = json.dumps({**sectioned, "char_start": start})
    await ch.execute(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,"
        " chunk_metadata, doc_superseded_at, embedding_model, embedding_dim, embedding,"
        " doc_version, hidden) SELECT 'acme', 'docs', {uri:String}, {idx:UInt32},"
        " repeat('x', {chars:UInt32}), [], {meta:String},"
        f" {'now()' if gone else 'NULL'}, {{model:String}}, {DIM},"
        f" arrayMap(i -> if(i <= {len(head)}, {{head:Array(Float32)}}[i], 0),"
        f" range(1, {DIM + 1})), {{version:UInt64}}, {int(hidden)}",
        {
            "uri": uri,
            "idx": idx,
            "chars": chars,
            "meta": meta,
            "model": model,
            "head": head,
            "version": version,
        },
    )


async def _world(ch: KeptCH) -> None:
    await _chunk(ch, "a.md", 0, [1.0, 0.0], section=0, path=["Guide", "Setup"])
    await _chunk(ch, "a.md", 1, [0.5, 0.5], section=0, path=["Guide", "Setup"], start=450)
    await _chunk(ch, "a.md", 2, [0.0, 2.0], section=1, path=["Guide", "Use"], start=900)
    await _chunk(ch, "a.md", 3, [9.0, 9.0], section=2, start=1400, chars=100)  # too short
    # a passage the original hid, in a compared section, alone in a document, and under
    # another model
    await _chunk(ch, "a.md", 4, [5.0, 5.0], path=["Guide", "Setup"], start=1500, hidden=True)
    await _chunk(ch, "f.md", 0, [1.0, 1.0], hidden=True)
    await _chunk(ch, "g.md", 0, [1.0, 1.0], model="m-2", hidden=True)
    await _chunk(ch, "b.md", 0, [3.0, 1.0], version=5)
    await _chunk(ch, "b.md", 0, [7.0, 7.0], version=4, gone=True)  # an older version
    await _chunk(ch, "c.md", 0, [1.0, 1.0], model="m-2")  # another model
    await _chunk(ch, "d.md", 0, [1.0, 1.0])
    await _chunk(ch, "e.md", 0, [1.0, 1.0])
    # kept out of the content checks: d.md by its switch, e.md by its frontmatter
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " check_off) VALUES ('acme', 'docs', 'd.md', 't', [], 1, 1)"
    )
    await ch.execute(
        "INSERT INTO loom.document_parses (org, namespace, source_uri, fm_check, version)"
        " VALUES ('acme', 'docs', 'e.md', 0, 1)"
    )


async def test_the_counts_name_the_compared_documents(ch: KeptCH) -> None:
    await _world(ch)
    counts = await store.section_counts("acme", "docs", model=MODEL, ch=ch)
    assert [(c["source_uri"], c["doc_version"], c["sections"], c["idx_end"]) for c in counts] == [
        ("a.md", 1, 3, 4),
        ("b.md", 5, 1, 1),
    ]
    assert {c["dim"] for c in counts} == {DIM}
    assert await store.other_model_documents("acme", "docs", model=MODEL, ch=ch) == 1


async def test_the_spans_are_the_long_sections_of_the_versions_compared(ch: KeptCH) -> None:
    await _world(ch)
    # two sections, each with a hidden passage between its visible chunks: 600 visible
    # characters, then 300
    for idx, section, start, chars, hidden in (
        (0, 0, 0, 300, False),
        (1, 0, 300, 1000, True),
        (2, 0, 1300, 300, False),
        (3, 1, 1700, 150, False),
        (4, 1, 1850, 1000, True),
        (5, 1, 2850, 150, False),
    ):
        await _chunk(
            ch, "h.md", idx, [1.0], section=section, start=start, chars=chars, hidden=hidden
        )
    spans = await store.section_spans(
        "acme",
        "docs",
        model=MODEL,
        versions=[("a.md", 1), ("b.md", 5), ("h.md", 1)],
        min_chars=400,
        limit=10,
        ch=ch,
    )
    assert [(s["source_uri"], s["section_idx"], s["char_start"], s["chars"]) for s in spans] == [
        ("a.md", 0, 0, 950),
        ("a.md", 1, 900, 500),
        ("b.md", 0, 0, 500),
        ("h.md", 0, 0, 600),
    ]
    assert json.loads(spans[0]["path_raw"]) == ["Guide", "Setup"]


async def test_a_headingless_document_s_section_is_the_text_its_chunks_cover(
    ch: KeptCH,
) -> None:
    """Fails when the chunks of a document with no headings count as the longest of them
    alone: each records where it starts, so the one section is all the text they cover."""
    for idx, start in enumerate((0, 250)):
        await _chunk(ch, "n.md", idx, [1.0], start=start, chars=300, headed=False)
    spans = await store.section_spans(
        "acme", "docs", model=MODEL, versions=[("n.md", 1)], min_chars=400, limit=10, ch=ch
    )
    assert [(s["source_uri"], s["path_raw"], s["char_start"], s["chars"]) for s in spans] == [
        ("n.md", "", 0, 550)
    ]


async def test_a_page_of_vectors_decodes_into_what_was_stored(ch: KeptCH) -> None:
    await _world(ch)
    docs = [("a.md", 1, 4), ("b.md", 5, 1)]
    for rows_per_page in (2, 8):  # ranges of one document, then whole documents
        acc: dict[tuple[int, int], nd.Floats] = {}
        seen = []
        pages = nd.vector_pages(
            docs, rows_per_page, widths=store.page_widths, field_bytes=FIELD_BYTES
        )
        for page in pages:
            data = await store.section_vectors_page(
                "acme", "docs", model=MODEL, dim=DIM, page=page, ch=ch
            )
            d, s, v = nd.decode_vectors(data, DIM)
            ords = np.asarray(page.doc_ords)[d]
            seen += [
                (int(o), int(x), v[i, :2].tolist())
                for i, (o, x) in enumerate(zip(ords, s, strict=True))
            ]
            nd.add_projections(acc, nd.page_projections(ords, s, v, DIM))
        assert seen == [
            (0, 0, [1.0, 0.0]),
            (0, 0, [0.5, 0.5]),
            (0, 1, [0.0, 2.0]),
            (0, 2, [9.0, 9.0]),
            (1, 0, [3.0, 1.0]),
        ]
        m = nd.projection_matrix(DIM)
        assert np.allclose(acc[(0, 0)], 1.5 * m[:, 0] + 0.5 * m[:, 1])


async def test_a_page_reads_at_most_its_rows_wherever_hidden_chunks_fall(ch: KeptCH) -> None:
    # hidden chunks first, then every other one: 5 visible chunks over 15 chunk_idx values
    for idx in range(16):
        await _chunk(ch, "h.md", idx, [float(idx), 1.0], hidden=idx < 6 or idx % 2 == 1)
    (count,) = await store.section_counts("acme", "docs", model=MODEL, ch=ch)
    assert count["idx_end"] == 15
    pages = nd.vector_pages(
        [(count["source_uri"], count["doc_version"], count["idx_end"])],
        2,
        widths=store.page_widths,
        field_bytes=FIELD_BYTES,
    )
    read = []
    for page in pages:
        data = await store.section_vectors_page(
            "acme", "docs", model=MODEL, dim=DIM, page=page, ch=ch
        )
        _, _, v = nd.decode_vectors(data, DIM)
        assert len(v) <= 2
        read += v[:, 0].tolist()
    assert read == [6.0, 8.0, 10.0, 12.0, 14.0]


async def test_the_full_vectors_are_each_sections_sum(ch: KeptCH) -> None:
    await _world(ch)
    sections = [("b.md", 0, '["Guide"]'), ("a.md", 0, '["Guide","Setup"]'), ("a.md", 7, "[]")]
    data = await store.section_vectors(
        "acme",
        "docs",
        model=MODEL,
        dim=DIM,
        sections=sections,
        versions={"a.md": 1, "b.md": 5},
        ch=ch,
    )
    o, v = nd.decode_section_vectors(data, DIM)
    found = {int(i): v[n, :2].tolist() for n, i in enumerate(o)}
    # a section with no live chunk has no row
    assert found == {0: [3.0, 1.0], 1: [1.5, 0.5]}


MANY = 1_400  # single-chunk documents of 117-character addresses: about 180 KB of versions


async def test_every_list_a_statement_binds_fits_a_form_field(tmp_path: Path) -> None:
    ch = FieldBoundCH(tmp_path, *SETUP)
    uri = "concat('guides/', leftPad(toString(number), 6, '0'), '/', repeat('x', 100), '.md')"
    meta = '{"section_idx": 0, "section_path": ["Guide"], "char_start": 0}'
    await ch.execute(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,"
        " chunk_metadata, embedding_model, embedding_dim, embedding, doc_version)"
        f" SELECT 'acme', 'docs', {uri}, 0, repeat('x', 500), [], '{meta}', '{MODEL}', {DIM},"
        f" arrayMap(i -> if(i = number % {DIM} + 1, 1, 0), range(1, {DIM + 1})), 1"
        f" FROM numbers({MANY})"
    )
    counts = await store.section_counts("acme", "docs", model=MODEL, ch=ch)
    versions = [(c["source_uri"], c["doc_version"]) for c in counts]
    assert len(versions) == MANY
    spans = await store.section_spans(
        "acme", "docs", model=MODEL, versions=versions, min_chars=400, limit=MANY, ch=ch
    )
    assert [s["source_uri"] for s in spans] == [u for u, _ in versions]
    pages = nd.vector_pages(
        [(u, v, 1) for u, v in versions],
        nd.page_rows(DIM),
        widths=store.page_widths,
        field_bytes=FIELD_BYTES,
    )
    assert len(pages) > 1 and sum(len(p.uris) for p in pages) == MANY
    hot = []
    for page in pages:
        data = await store.section_vectors_page(
            "acme", "docs", model=MODEL, dim=DIM, page=page, ch=ch
        )
        d, _, v = nd.decode_vectors(data, DIM)
        assert np.asarray(page.doc_ords)[d].tolist() == list(page.doc_ords)
        hot += np.argmax(v, axis=1).tolist()
    assert hot == list(range(MANY))
    data = await store.section_vectors(
        "acme",
        "docs",
        model=MODEL,
        dim=DIM,
        sections=[(s["source_uri"], s["section_idx"], s["path_raw"]) for s in spans],
        versions=dict(versions),
        ch=ch,
    )
    o, v = nd.decode_section_vectors(data, DIM)
    # several statements, each section's ordinal into the whole list
    assert o.tolist() == list(range(MANY)) and np.argmax(v, axis=1).tolist() == list(range(MANY))
    assert ch.statements > 2 + len(pages) + 1
