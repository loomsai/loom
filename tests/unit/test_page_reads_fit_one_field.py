"""The reads of a page of documents and the take-up visits read bind their list a form
field's worth at a time: `knowledge.covering` hands the page reads up to 2,000
addresses, and a take-up read every namespace of the knowledge fan-out. Each statement's
list fits `ch_params.FIELD_BYTES`, and together they name every value once."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from server.core import ch_params
from server.identity.store import namespace_visits
from server.knowledge.store import document_anchors, document_marks, document_parses, documents
from tests.unit.ch_fake import RecordingCH

# about 140 KB rendered: past the 128 KiB a ClickHouse form field carries
_ADDRESSES = [(f"team-{i % 7}", f"repo-doc:0123456789:docs/{i:04d}/guide.md") for i in range(2000)]
_NAMESPACES = [f"col-platform-services-{i:05d}-handbook" for i in range(3000)]

_Read = Callable[[Any], Awaitable[object]]


@pytest.mark.parametrize(
    ("read", "key", "values"),
    [
        pytest.param(
            lambda ch: documents.page_documents("o", _ADDRESSES, ch=ch),
            "addresses",
            _ADDRESSES,
            marks=pytest.mark.page_documents,
            id="page_documents",
        ),
        pytest.param(
            lambda ch: document_marks.open_reads("o", _ADDRESSES, ch=ch),
            "docs",
            _ADDRESSES,
            id="open_reads",
        ),
        pytest.param(
            lambda ch: document_parses.section_index("o", _ADDRESSES, ch=ch),
            "docs",
            _ADDRESSES,
            id="section_index",
        ),
        pytest.param(
            lambda ch: document_anchors.tracking_of("o", ["code-w"], _ADDRESSES, ch=ch),
            "docs",
            _ADDRESSES,
            id="tracking_of",
        ),
        pytest.param(
            lambda ch: namespace_visits.visited("o", ["user:ada"], _NAMESPACES, ch=ch),
            "namespaces",
            _NAMESPACES,
            id="visited",
        ),
    ],
)
async def test_each_statement_binds_one_field_and_every_value_is_read(
    read: _Read, key: str, values: Sequence[object]
) -> None:
    """Fails when a read binds the whole list in one parameter (ClickHouse refuses a field
    past its limit), or a slice drops or repeats a value."""
    assert not ch_params.fits(values)
    ch = RecordingCH(strict=False)
    await read(ch)
    bound = [s.params[key] for s in ch.calls]
    assert len(bound) > 1 and all(ch_params.fits(part) for part in bound)
    assert [v for part in bound for v in part] == sorted(set(values))
