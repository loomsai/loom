"""The wire limits of the link fields: at most DERIVED_FROM_CEILING sources a write, a
revision from 1, an address within the document address bounds; a confirm's seen revision
from 0; at most REPLACES_CEILING documents a write replaces, each a non-empty address. The
settings that bound both lists by default (50 and 10) move between 1 and the ceiling.

A defect these fail on: a write that names thousands of sources (one write fanning out to
every page of a namespace on each change); revision 0, which no document has, accepted
and refused later with a text that looks like a missing source; a wire bound below its
setting's ceiling, which a raised setting could never reach; a setting past its ceiling,
which the wire bound would refuse first."""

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
from server.settings.catalog import DERIVED_FROM_CEILING, REPLACES_CEILING, KnowledgeSettings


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
def test_the_wire_takes_sources_up_to_the_ceiling(build: Any) -> None:
    build(_sources(DERIVED_FROM_CEILING))
    with pytest.raises(ValidationError):
        build(_sources(DERIVED_FROM_CEILING + 1))


@pytest.mark.parametrize(
    ("name", "default", "ceiling"),
    [
        ("knowledge_derived_from_max", 50, DERIVED_FROM_CEILING),
        ("knowledge_replaces_max", 10, REPLACES_CEILING),
    ],
)
def test_each_list_setting_defaults_and_moves_between_1_and_its_ceiling(
    name: str, default: int, ceiling: int
) -> None:
    assert KnowledgeSettings.model_fields[name].default == default
    for ok in (1, ceiling):
        assert getattr(KnowledgeSettings(**{name: ok}), name) == ok
    for bad in (0, ceiling + 1):
        with pytest.raises(ValidationError):
            KnowledgeSettings(**{name: bad})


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
def test_the_wire_takes_replaced_documents_up_to_the_ceiling_each_named(build: str) -> None:
    names = [f"kb/{i}.md" for i in range(REPLACES_CEILING)]
    assert _replacing(build, names).replaces == names
    assert _replacing(build, None).replaces is None
    for bad in ([*names, "kb/x.md"], [""], ["x" * 2049]):
        with pytest.raises(ValidationError):
            _replacing(build, bad)
