"""The two renderers of an artifact (`render_text` for an ingested file,
`artifact_markdown` for a synced one) give the text they gave before hidden text was
marked, and a span over exactly each block the original hid."""

from __future__ import annotations

import dataclasses

import pytest

from loom_extractor import extract
from server.core.paths import REPO_ROOT
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain import frontmatter, hidden_text
from server.knowledge.domain.convert import _FENCED, _fence, artifact_markdown
from server.knowledge.domain.extract import Artifact, parse_artifact

FIXTURES = REPO_ROOT / "tests/unit/fixtures/knowledge"
PAGE = (
    b"<html><body><h1>Guide</h1><p>Visible one.</p>"
    b'<p style="color:#fff;background:#fff">White words.</p>'
    b"<p hidden>An attribute hid this.</p><p>Visible two.</p></body></html>"
)


def _artifact(data: bytes, name: str) -> Artifact:
    a = extract(data, name)
    return parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)


def _text_before(a: Artifact) -> str:
    parts = [
        f"{'#' * max(1, min(b.depth, 6))} {b.text}" if b.type == "heading" else b.text
        for b in a.blocks
    ]
    return "\n\n".join(p for p in parts if p.strip())


def _markdown_before(a: Artifact) -> str:
    parts = []
    for block in a.blocks:
        text = block.text.strip("\n")
        if not text.strip():
            continue
        if block.type == "heading":
            parts.append("#" * min(6, max(1, block.depth)) + " " + text.strip())
        elif block.type in _FENCED:
            parts.append(_fence(text, _FENCED[block.type]))
        else:
            parts.append(text.strip())
    return "\n\n".join(parts)


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.iterdir()))
def test_renderers_unchanged_without_marks(name: str) -> None:
    a = _artifact((FIXTURES / name).read_bytes(), name)
    text, markdown = render_text(a), artifact_markdown(a)
    assert text.content == _text_before(a)
    assert markdown.content == _markdown_before(a)
    if not any("hidden_text" in b.attrs for b in a.blocks):
        assert text.spans == markdown.spans == ()


def test_an_uploaded_markdown_frontmatter_names_no_decision() -> None:
    """Fails when an uploaded file's frontmatter reaches the stored text as frontmatter:
    its `decisions:` list would then link decisions from bytes no writer typed as text."""
    spec = (
        b"---\ndecisions:\n  - decision:3f9a0c2e7b1d4a55\n"
        b"  - code-shop/decision:77c2d1e09a4b6f18\n---\n\n# Spec\n\nBody.\n"
    )
    a = _artifact(spec, "spec.md")
    assert a.format == "markdown"
    assert a.blocks[0].type == "paragraph" and a.blocks[0].attrs.get("front_matter") is True
    text = render_text(a).content
    assert "---" not in text.splitlines()
    fm = frontmatter.read_frontmatter(text)
    assert fm.decisions == ()
    assert "decisions" not in fm.properties


@pytest.mark.parametrize("render", [render_text, artifact_markdown])
def test_spans_cover_each_hidden_block_exactly(render: object) -> None:
    a = _artifact(PAGE, "page.html")
    r = render(a)  # type: ignore[operator]
    hidden = {b.id: b for b in a.blocks if "hidden_text" in b.attrs}
    assert [r.content[s.start : s.end] for s in r.spans] == [b.text for b in hidden.values()]
    assert [s.reason for s in r.spans] == [
        b.attrs["hidden_text"]["reason"] for b in hidden.values()
    ]
    assert set(r.marks) == set(hidden)
    # Without the passages the text is the visible blocks alone, as rendered before.
    visible = dataclasses.replace(a, blocks=tuple(b for b in a.blocks if b.id not in hidden))
    before = _text_before if render is render_text else _markdown_before
    served = hidden_text.served(r.content, hidden_text.spans_json(r.spans, checked=True))
    assert served.text == before(visible) == "# Guide\n\nVisible one.\n\nVisible two."
