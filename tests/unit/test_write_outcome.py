"""`write_outcome`'s check order for a guarded knowledge write: `unchanged` from the exact
fields the write sends, then `expected_revision` against the live revision."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.domain import write_outcome
from server.knowledge.domain.write_outcome import NOTHING_LIVE, Proposed
from server.knowledge.store.documents import DocumentRow

WRITTEN_AT = datetime(2026, 12, 12, 10, 4)


def _row(**over: Any) -> DocumentRow:
    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "source_uri": "docs/a.md",
        "doc_id": "d-7",
        "title": "Title",
        "description": "About it",
        "content": "line one\n    indented\n",
        "tags": ["b", "a"],
        "metadata": json.dumps({"k": 1}, sort_keys=True),
        "version": 70,
        "ingested_at": WRITTEN_AT,
        "content_sha256": "sha-7",
        "blob_path": "f" * 64,
        "blob_content_type": "application/pdf",
        "original_filename": "a.pdf",
        "actor": "human:dana",
        "revision": 7,
    }
    return DocumentRow(**{**fields, **over})


def _proposed(**over: Any) -> Proposed:
    fields: dict[str, Any] = {
        "title": "Title",
        "content": "line one\n    indented\n",
        "description": "About it",
        "tags": ("b", "a"),
        "metadata": {"k": 1},
    }
    return Proposed(**{**fields, **over})


# The live row's own original, content type and file name sent again.
SAME_ORIGINAL = _proposed(
    sends_original=True,
    original_sha256="f" * 64,
    blob_content_type="application/pdf",
    original_filename="a.pdf",
)
LIVE = write_outcome.live_of(_row())
CURRENT = write_outcome.DocumentCurrent(
    revision=7, content_sha256="sha-7", actor="human:dana", written_at=WRITTEN_AT
)


@pytest.mark.parametrize(
    ("expected", "live", "current"),
    [
        (None, LIVE, None),
        (None, NOTHING_LIVE, None),
        (0, NOTHING_LIVE, None),
        (0, LIVE, CURRENT),
        (7, LIVE, None),
        (6, LIVE, CURRENT),
        (8, LIVE, CURRENT),
        (
            7,
            NOTHING_LIVE,
            write_outcome.DocumentCurrent(revision=0, content_sha256="", actor="", written_at=None),
        ),
    ],
    ids=[
        "unguarded",
        "unguarded-nothing-live",
        "create-only",
        "create-only-live",
        "named",
        "older",
        "newer",
        "nothing-live",
    ],
)
def test_guard_table(
    expected: int | None,
    live: write_outcome.Live,
    current: write_outcome.DocumentCurrent | None,
) -> None:
    assert write_outcome.guard(expected, live) == current


def test_a_live_revision_0_is_not_create_only() -> None:
    """A live row no write numbered answers revision 0; `0` still means nothing is live."""
    assert write_outcome.guard(0, write_outcome.live_of(_row(revision=0))) is not None


def test_a_tombstone_is_not_live() -> None:
    tombstone = _row(superseded_at=datetime(2026, 12, 12, 11))
    assert write_outcome.live_of(tombstone) == NOTHING_LIVE
    assert write_outcome.guard(0, write_outcome.live_of(tombstone)) is None


@pytest.mark.parametrize(
    "content",
    [
        "line one\n\tindented\n",  # re-indented: the content hash folds whitespace
        "line one\n    indented",  # the last newline dropped
        "line one\n    ｉndented\n",  # a compatibility form NFKC folds
    ],
    ids=["whitespace", "trailing-newline", "nfkc"],
)
def test_is_unchanged_requires_exact_text(content: str) -> None:
    """Fails when an edit the content hash cannot see is answered `unchanged`: the
    agent's re-indented code block would be dropped without a word."""
    assert write_outcome.is_unchanged(_row(), _proposed()) is True
    assert write_outcome.is_unchanged(_row(), _proposed(content=content)) is False


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Other"},
        {"description": ""},
        {"tags": ("a", "b")},
        {"metadata": {"k": 2}},
        {"metadata": {}},
        {"sends_original": True, "original_sha256": "e" * 64},
        {"sends_original": True, "original_sha256": ""},
        {"blob_content_type": "text/plain"},
        {"original_filename": "b.pdf"},
        {"sends_original": True, "original_sha256": "f" * 64, "original_filename": "a.pdf"},
        {"sends_original": True, "original_sha256": "f" * 64, "blob_content_type": "x/y"},
    ],
    ids=[
        "title",
        "description",
        "tag-order",
        "metadata",
        "metadata-cleared",
        "another-original",
        "unreadable-original",
        "content-type",
        "file-name",
        "same-bytes-no-content-type",
        "same-bytes-no-file-name",
    ],
)
def test_is_unchanged_compares_every_field(change: dict[str, Any]) -> None:
    """Fails when a guarded write that would change a stored field answers `unchanged`:
    fresh bytes store the content type and file name as sent, '' included."""
    assert write_outcome.is_unchanged(_row(), _proposed(**change)) is False


def test_a_class_the_write_decides_is_compared_and_none_keeps_the_live_one() -> None:
    """Fails when a write that sends `derived_from` with the text a document of another
    class holds answers `unchanged` (its rows and chunks would keep the old class), or when
    a write that decides no class compares one."""
    derived = _row(source_class="derived")
    assert write_outcome.is_unchanged(derived, _proposed(source_class="derived")) is True
    assert write_outcome.is_unchanged(derived, _proposed(source_class="asserted")) is False
    assert write_outcome.is_unchanged(derived, _proposed()) is True


def test_is_unchanged_without_an_original_compares_as_sent() -> None:
    """Without bytes or an original to carry, the write stores the content type and file
    name sent."""
    assert write_outcome.is_unchanged(_row(blob_path=""), _proposed()) is False
    bare = _row(blob_path="", blob_content_type="", original_filename="")
    assert write_outcome.is_unchanged(bare, _proposed()) is True


@pytest.mark.parametrize("proposed", [_proposed(), SAME_ORIGINAL], ids=["no-bytes", "same-bytes"])
def test_is_unchanged_is_false_over_an_erased_original(proposed: Proposed) -> None:
    """Fails when a guarded write over an erased original answers `unchanged`: the write
    stores no erasure stamp, so the same bytes sent again would be downloadable again."""
    erased = _row(blob_erased_at=datetime(2026, 12, 12, 11))
    assert write_outcome.is_unchanged(erased, proposed) is False


def test_is_unchanged_keeps_what_the_write_leaves_alone() -> None:
    """The same original with its content type and file name, or no bytes and a content
    type or file name not sent (the original carries), leave the document as it is."""
    assert write_outcome.is_unchanged(_row(), SAME_ORIGINAL) is True
    assert write_outcome.is_unchanged(_row(), _proposed(blob_content_type="")) is True


def test_nothing_live_is_never_unchanged() -> None:
    assert write_outcome.is_unchanged(None, _proposed()) is False
    tombstone = _row(superseded_at=datetime(2026, 12, 12, 11))
    assert write_outcome.is_unchanged(tombstone, _proposed()) is False


def test_settle_order() -> None:
    """Fails when a retry of a stored guarded write, whose revision moved past the one it
    named, answers `conflict`: `unchanged` comes first."""
    assert write_outcome.settle(6, LIVE, unchanged=True) == write_outcome.Settled(
        "unchanged", LIVE, None
    )
    assert write_outcome.settle(6, LIVE, unchanged=False) == write_outcome.Settled(
        "conflict", LIVE, CURRENT
    )
    assert write_outcome.settle(7, LIVE, unchanged=False) is None
    assert write_outcome.settle(None, LIVE, unchanged=False) is None
