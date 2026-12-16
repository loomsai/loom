"""`knowledge.inspect`'s `hidden_text` section: the two reads mapped onto the report, the
samples through the bound every name passes, and a failed read named in `skipped`.

A defect these fail on: a labelled slide counted as left out, a sample past the limit or
of a withheld copy, the extractor routes that do not detect hidden text not named, or a
failed read that zeroes the counts instead of leaving them null. The two statements run
on clickhouse-local against the real table."""

from __future__ import annotations

import pytest

from server.knowledge.app import extractors
from server.knowledge.app import inspect as ki
from server.knowledge.domain import hidden_text
from server.knowledge.store import inspect as inspect_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_knowledge_inspect import HIDDEN_HEALTH, Stubs, _inp, stubs  # noqa: F401
from tests.unit.withheld_copies import withhold


@pytest.mark.asyncio
async def test_the_reads_are_mapped_and_samples_are_cut_and_named(
    stubs: Stubs,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extractors, "hidden_text_missing", lambda: ("LOOM_EXTRACTOR_URL (pdf)",))
    uri = withhold("o", "ns")
    stubs.answers["hidden_text_by_reason"] = [
        {"reason": "low_contrast", "documents": 3, "samples": [uri, "docs/c.docx", "docs/d.html"]},
        {"reason": "hidden_slide", "documents": 1, "samples": ["docs/e.pptx"]},
    ]

    out = (await ki.handle_knowledge_inspect(_inp(sample_limit=1))).hidden_text

    assert (out.checkable, out.holding, out.not_checked) == (4, 2, 2)
    assert (out.not_checked_no_original, out.new_since_review) == (1, 1)
    assert (out.not_checked_listed, out.no_original_listed) == (["docs/a.docx"], ["docs/b.pdf"])
    assert [r.model_dump() for r in out.by_reason] == [
        {
            "reason": "low_contrast",
            "label": "[hidden in the original: white text]",
            "excluded": True,
            "documents": 3,  # the totals count what is stored, the withheld copy too
            "samples": ["docs/c.docx"],
        },
        {
            "reason": "hidden_slide",
            "label": "[hidden in the original: hidden slide]",
            "excluded": False,
            "documents": 1,
            "samples": ["docs/e.pptx"],
        },
    ]
    assert out.extractors_without == ["LOOM_EXTRACTOR_URL (pdf)"]


@pytest.mark.asyncio
async def test_a_failed_read_leaves_its_counts_null_and_is_skipped(
    stubs: Stubs,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extractors, "hidden_text_missing", lambda: None)  # not read yet
    stubs.answers["hidden_text_health"] = RuntimeError("down")

    out = await ki.handle_knowledge_inspect(_inp())

    assert "hidden_text: RuntimeError" in out.skipped
    totals = out.hidden_text
    assert (totals.checkable, totals.holding, totals.not_checked) == (None, None, None)
    assert totals.not_checked_listed == [] and totals.extractors_without == []
    assert [r.reason for r in totals.by_reason] == ["low_contrast", "hidden_slide"]

    stubs.answers["hidden_text_health"] = HIDDEN_HEALTH
    stubs.answers["hidden_text_by_reason"] = RuntimeError("down")
    out = await ki.handle_knowledge_inspect(_inp())
    assert "hidden_text.by_reason: RuntimeError" in out.skipped
    assert out.hidden_text.by_reason == [] and out.hidden_text.holding == 2


def _doc(uri: str, fmt: str, checked: int, hidden_json: str = "", **kw: str) -> str:
    cols = {
        "org": "'o'",
        "namespace": "'ns'",
        "source_uri": f"'{uri}'",
        "content": "'t'",
        "version": "1",
        "format": f"'{fmt}'",
        "hidden_checked": str(checked),
        "hidden_json": f"'{hidden_json}'",
        "blob_path": "'b'",
        **kw,
    }
    return f"INSERT INTO loom.documents ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


def _spans(*reasons: str) -> str:
    spans = [
        hidden_text.HiddenSpan(hidden_text.passage_sha256(r), r, "line 1", 2 * i, 2 * i + 1)
        for i, r in enumerate(reasons)
    ]
    return hidden_text.spans_json(spans, checked=True)


A = hidden_text.passage_sha256("low_contrast")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_statements_count_the_live_documents_on_the_real_table() -> None:
    ch = LocalCH(
        ddl("documents"),
        _doc("white.docx", "docx", 1, _spans("low_contrast", "hidden_slide")),
        _doc(
            "reviewed.docx",
            "docx",
            1,
            _spans("low_contrast"),
            hidden_visible_by="'human:d'",
            hidden_reviewed=f"['{A}']",
        ),
        _doc(
            "new.html",
            "html",
            1,
            _spans("low_contrast", "vanish"),
            hidden_visible_by="'human:d'",
            hidden_reviewed=f"['{A}']",
        ),
        _doc("old.pdf", "pdf", 0),
        _doc("lost.pdf", "pdf", 0, blob_path="''"),
        _doc("synced", "", 0, metadata='\'{"ingested_format": "docx"}\''),
        _doc("slides.pptx", "pptx", 1, _spans("hidden_slide")),
        _doc("gone.docx", "docx", 0, superseded_at="now64(3)"),
        _doc("notes.md", "markdown", 0),
    )

    health = await inspect_store.hidden_text_health("o", "ns", ch=ch)  # type: ignore[arg-type]
    reasons = await inspect_store.hidden_text_by_reason("o", "ns", ch=ch)  # type: ignore[arg-type]

    assert health is not None
    assert {k: health[k] for k in ("checkable", "holding", "not_checked")} == {
        "checkable": 6,
        "holding": 3,
        "not_checked": 3,
    }
    assert (health["not_checked_no_original"], health["new_since_review"]) == (1, 1)
    assert sorted(health["not_checked_uris"]) == ["lost.pdf", "old.pdf", "synced"]
    assert health["no_original_uris"] == ["lost.pdf"]
    assert [(r["reason"], r["documents"], sorted(r["samples"])) for r in reasons] == [
        ("low_contrast", 3, ["new.html", "reviewed.docx", "white.docx"]),
        ("hidden_slide", 2, ["slides.pptx", "white.docx"]),
        ("vanish", 1, ["new.html"]),
    ]
