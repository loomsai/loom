"""The wire limits of the link fields: at most 50 sources a write, a revision from 1, an
address within the document address bounds; a confirm's seen revision from 0; at most 10
documents a write replaces, each a non-empty address.

A defect these fail on: a write that names thousands of sources (one write fanning out to
every page of a namespace on each change); revision 0, which no document has, accepted
and refused later with a text that looks like a missing source."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.knowledge.api.models_anchors import ConfirmIn, DerivedFromIn, SeenSource
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpdateMetadataInput,
)
from server.knowledge.domain.document_links import DERIVED_FROM_MAX, REPLACES_MAX


def _sources(n: int) -> list[dict[str, Any]]:
    return [{"source_uri": f"kb/{i}.md", "revision": 1} for i in range(n)]


def _add(derived_from: Any) -> KnowledgeAddInput:
    return KnowledgeAddInput(
        org="o", namespace="n", source_uri="kb/page.md", content="x", derived_from=derived_from
    )


def _bulk(derived_from: Any) -> KnowledgeBulkAddInput:
    entry = {"source_uri": "kb/page.md", "content": "x", "derived_from": derived_from}
    return KnowledgeBulkAddInput(org="o", namespace="n", entries=[entry])


@pytest.mark.parametrize("build", [_add, _bulk])
def test_a_write_names_at_most_50_sources(build: Any) -> None:
    assert DERIVED_FROM_MAX == 50
    build(_sources(DERIVED_FROM_MAX))
    with pytest.raises(ValidationError):
        build(_sources(DERIVED_FROM_MAX + 1))


def test_omitted_and_empty_differ() -> None:
    assert _add(None).derived_from is None
    assert _add([]).derived_from == []


def test_a_source_names_a_revision_from_1_and_an_address() -> None:
    assert DerivedFromIn(source_uri="kb/a.md", revision=1).namespace is None
    for bad in (
        {"source_uri": "kb/a.md", "revision": 0},
        {"source_uri": "", "revision": 1},
        {"source_uri": "x" * 2049, "revision": 1},
    ):
        with pytest.raises(ValidationError):
            DerivedFromIn(**bad)


def test_a_confirm_names_a_seen_revision_from_0() -> None:
    entry = ConfirmIn(section="", seen_source={"source_uri": "kb/a.md", "revision": 0})  # type: ignore[arg-type]
    assert entry.seen_source == SeenSource(source_uri="kb/a.md", revision=0)
    with pytest.raises(ValidationError):
        SeenSource(source_uri="kb/a.md", revision=-1)


def _replacing(build: str, replaces: Any) -> Any:
    if build == "add":
        return KnowledgeAddInput(
            org="o", namespace="n", source_uri="kb/page.md", content="x", replaces=replaces
        )
    if build == "metadata":
        return KnowledgeUpdateMetadataInput(
            org="o", namespace="n", source_uri="kb/page.md", replaces=replaces
        )
    entry = {"source_uri": "kb/page.md", "content": "x", "replaces": replaces}
    return KnowledgeBulkAddInput(org="o", namespace="n", entries=[entry]).entries[0]


@pytest.mark.parametrize("build", ["add", "bulk", "metadata"])
def test_a_write_replaces_at_most_10_documents_each_named(build: str) -> None:
    assert REPLACES_MAX == 10
    names = [f"kb/{i}.md" for i in range(REPLACES_MAX)]
    assert _replacing(build, names).replaces == names
    assert _replacing(build, None).replaces is None
    for bad in ([*names, "kb/x.md"], [""], ["x" * 2049]):
        with pytest.raises(ValidationError):
            _replacing(build, bad)
