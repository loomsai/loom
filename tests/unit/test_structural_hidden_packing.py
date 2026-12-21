"""The structural packer cuts a block the original hid into chunks of its own, so a
chunk is hidden or visible as a whole; the blocks of a hidden slide pack together, and
the windows of a long hidden block each name it."""

from __future__ import annotations

from loom_extractor import extract
from server.knowledge.domain.extract import Artifact, parse_artifact
from server.knowledge.domain.extract.structural import chunk_artifact
from tests.fixtures.office_files import pptx, slide, sp
from tests.unit.embedder_tokens import window_spec


def _artifact(data: bytes, name: str) -> Artifact:
    a = extract(data, name)
    return parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)


def test_a_hidden_block_never_packs_with_a_visible_neighbour() -> None:
    a = _artifact(
        b"<html><body><h1>Guide</h1><p>Visible one.</p>"
        b'<p style="display:none">Hidden words.</p><p>Visible two.</p></body></html>',
        "page.html",
    )
    hidden = {b.id for b in a.blocks if "hidden_text" in b.attrs}
    chunks = chunk_artifact(a, spec=window_spec(300, 0.83))
    for c in chunks:
        assert set(c.block_ids) <= hidden or not set(c.block_ids) & hidden, c.block_ids
    assert [c.text for c in chunks if set(c.block_ids) & hidden] == ["Hidden words."]
    # The visible blocks either side still pack (each with its own neighbours).
    assert any("Visible one." in c.text for c in chunks)


def test_a_hidden_slides_blocks_pack_together() -> None:
    deck = pptx(
        [
            slide(sp("Shown", "title") + sp("body")),
            slide(sp("Kept", "title") + sp("aside one") + sp("aside two"), ' show="0"'),
        ]
    )
    a = _artifact(deck, "deck.pptx")
    hidden = [b.id for b in a.blocks if b.attrs.get("hidden") is True and b.type != "heading"]
    chunks = chunk_artifact(a, spec=window_spec(300, 0.83))
    assert any(set(hidden) <= set(c.block_ids) for c in chunks)


def test_windows_of_a_long_hidden_block_keep_its_mark() -> None:
    words = b"secret " * 300
    a = _artifact(
        b'<html><body><p>Visible.</p><p style="display:none">' + words + b"</p></body></html>",
        "page.html",
    )
    (hidden,) = [b.id for b in a.blocks if "hidden_text" in b.attrs]
    chunks = chunk_artifact(a, spec=window_spec(100, 0.75))
    windows = [c for c in chunks if hidden in c.block_ids]
    assert len(windows) > 1
    assert all(c.block_ids == (hidden,) for c in windows)
