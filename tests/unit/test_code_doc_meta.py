"""The `loom_code_doc` metadata of a document drafted from code: written and read back
whole, and a malformed copy (a person's edit that broke it) reads as absent, so the text is
then treated as one people wrote."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain.code_doc_meta import (
    META_KEY,
    PURPOSE_LINE_CHARS_MAX,
    CodeDocMeta,
    meta_json,
    meta_of,
)

META = CodeDocMeta(
    digest="a" * 64,
    commit="4be1c2d0a9f3",
    drafted_sha256="b" * 64,
    paths=("services/upload",),
    tree_root="services",
    purpose="Stores uploads.",
)


def test_meta_round_trips() -> None:
    written = meta_json(META)
    assert written[META_KEY]["paths"] == ["services/upload"]
    assert meta_of({"other": 1, **written}) == META


def test_a_long_purpose_is_cut_and_missing_text_fields_read_empty() -> None:
    raw = meta_json(META)[META_KEY] | {"purpose": "x" * 500}
    del raw["tree_root"]
    read = meta_of({META_KEY: raw})
    assert read is not None
    assert (len(read.purpose), read.tree_root) == (PURPOSE_LINE_CHARS_MAX, "")


@pytest.mark.parametrize(
    "change",
    [
        {"digest": "a" * 63},
        {"digest": "A" * 64},
        {"commit": "4BE1C2D0A9F3"},
        {"commit": "4be1c2d0a9f"},
        {"drafted_sha256": 7},
        {"paths": []},
        {"paths": [1]},
        {"paths": "services/upload"},
    ],
)
def test_a_malformed_meta_reads_as_absent(change: dict[str, Any]) -> None:
    assert meta_of({META_KEY: meta_json(META)[META_KEY] | change}) is None


@pytest.mark.parametrize("metadata", [None, "{}", [], {}, {META_KEY: "x"}])
def test_metadata_without_the_object_reads_as_absent(metadata: Any) -> None:
    assert meta_of(metadata) is None
