"""A caller's save of the text of a row graded `cited` drops its citation.

`memory.update_by_id` and `memory.update` share one write. A revision that names a
value, changed or not, on a `cited` row writes no grade, no stored citations and no
source on the new version: the person who saves the text stands behind it without the
old source. A revision that names only tags keeps them, and so does a pipeline's
revision, which nobody asked for. A row of another grade keeps its evidence.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.hashing import served_content_sha256
from server.knowledge.domain import citation_pointer
from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryUpdateInput
from server.memory.app import update as update_mod
from tests.unit.test_memory_update_by_key import _ID_A, _cand, _row
from tests.unit.test_memory_update_by_key import wired as wired  # the write path's fakes

TEXT = "Deploys happen on Tuesday"
DOC = "handbook/deploys"
REFERENCE = {
    "kind": "document",
    "namespace": "personal",
    "key": DOC,
    "version": 3,
    "sha256": "a" * 64,
    "doc_sha256": "b" * 64,
    "recheck": [f"0:24:{'c' * 64}"],
    "missed": 0,
}
CITATIONS = citation_pointer.wrap([REFERENCE])
CITED = {"grounding": "cited", "evidence": CITATIONS, "source_resource_id": DOC}
SUPPORT = ("grounding", "evidence", "source_resource_id")


def _written(ch: Any, table: str = "loom.memory") -> dict[str, Any]:
    """The one row the revision inserted into `table`."""
    (row,) = [r for name, rows in ch.inserts if name == table for r in rows]
    return row


async def _save(op: str, **fields: Any) -> Any:
    if op == "memory.update":
        return await update_mod.handle_memory_update(
            MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", **fields)
        )
    return await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, **fields)
    )


@pytest.mark.parametrize("op", ["memory.update_by_id", "memory.update"])
@pytest.mark.parametrize("value", ["Deploys happen on Thursday", TEXT])
async def test_a_callers_text_save_of_a_cited_row_drops_its_citation(
    wired: Any, op: str, value: str
) -> None:
    """Fails when a save that names the value, changed or unchanged, leaves the new
    version graded `cited`, with its stored citations or with the source they name, on
    the row or on its search document."""
    ch = wired([_cand(_ID_A)], _row(value=TEXT, **CITED))
    assert citation_pointer.parse("cited", CITATIONS, "personal") == [REFERENCE]

    out = await _save(op, value=value)

    assert out.updated
    row = _written(ch)
    assert json.loads(row["value"]) == value
    assert [row[column] for column in SUPPORT] == ["", "", ""]
    assert _written(ch, "loom.memory_embeddings")["source_resource_id"] == ""


async def test_a_tag_save_and_a_pipeline_revision_keep_it(wired: Any) -> None:
    """Fails when a revision that names only tags, or one nobody asked for, drops the
    citation: the fact would leave the stale list by a write that saved no text."""
    for op in ("memory.update_by_id", "memory.update"):
        ch = wired([_cand(_ID_A)], _row(value=TEXT, **CITED))
        assert (await _save(op, tags=["reviewed"])).updated
        row = _written(ch)
        assert row["tags"] == ["reviewed"]
        assert {column: row[column] for column in SUPPORT} == CITED

    ch = wired([_cand(_ID_A)], _row(value=TEXT, **CITED))
    revised = await update_mod.revise_as_pipeline(
        "test",
        "personal",
        _ID_A,
        "Deploys happen on Tuesdays",
        if_match_sha256=served_content_sha256(TEXT),
        if_match_files=[],
    )
    assert revised.updated
    row = _written(ch)
    assert json.loads(row["value"]) == "Deploys happen on Tuesdays"
    assert {column: row[column] for column in SUPPORT} == CITED
    assert _written(ch, "loom.memory_embeddings")["source_resource_id"] == DOC


async def test_a_row_of_another_grade_keeps_its_evidence(wired: Any) -> None:
    """Fails when the reset reaches a row that is not `cited`: a quoted fact keeps its
    quote and its source through a text save."""
    kept = {
        "grounding": "verbatim",
        "evidence": "Deploys go out on Tuesday",
        "source_resource_id": DOC,
    }
    ch = wired([_cand(_ID_A)], _row(value=TEXT, **kept))
    assert (await _save("memory.update_by_id", value="Deploys happen on Thursday")).updated
    row = _written(ch)
    assert {column: row[column] for column in SUPPORT} == kept
    assert _written(ch, "loom.memory_embeddings")["source_resource_id"] == DOC
