"""The JSON paths a version 2 mapping reads with: the subset `parse` admits, and what
`select` reaches."""

from __future__ import annotations

from typing import Any

import pytest
from loom_source_worker.jsonpath import MAX_SEGMENTS, Star, one, parse, select

_ACCEPTED = {
    "$": (),
    "$.id": ("id",),
    "$.page.title": ("page", "title"),
    "$['last edited']": ("last edited",),
    "$.items[0].id": ("items", 0, "id"),
    "$.labels[*].name": ("labels", Star, "name"),
    "$[*]": (Star,),
    "$.a-b._c": ("a-b", "_c"),
    "$" + ".k" * MAX_SEGMENTS: ("k",) * MAX_SEGMENTS,
}
_REFUSED = [
    "",
    "id",
    "$.",
    "$..id",
    "$.items[?(@.open)]",
    "$.a[0:2]",
    "$.a[0,1]",
    "$['a','b']",
    "$.a[-1]",
    "$.a[01]",
    "$.a[(@.length-1)]",
    "$.a.*",
    "$.1a",
    "$['it\\'s']",
    "$['']",
    "$ .id",
    "$" + ".k" * (MAX_SEGMENTS + 1),
]


@pytest.mark.parametrize(("path", "segments"), list(_ACCEPTED.items()))
def test_a_path_of_the_subset_parses_to_its_segments(path: str, segments: tuple[Any, ...]) -> None:
    assert parse(path) == segments


@pytest.mark.parametrize("path", _REFUSED)
def test_a_path_outside_the_subset_is_refused(path: str) -> None:
    """Fails when a filter, recursion, a slice, a union, a script or a path of more than
    16 segments parses."""
    with pytest.raises(ValueError, match="expressions"):
        parse(path)


_DOC = {
    "id": "d1",
    "page": {"title": "Runbook", "owner": None},
    "labels": [{"name": "ops"}, {"name": "db"}, {"other": 1}],
    "items": [[1, 2], [3]],
}


def test_select_reaches_each_value_in_document_order() -> None:
    assert select(_DOC, parse("$.labels[*].name")) == ["ops", "db"]
    assert select(_DOC, parse("$.items[*][0]")) == [1, 3]
    assert select(_DOC, parse("$.labels[1].name")) == ["db"]
    assert select(_DOC, parse("$")) == [_DOC]
    assert one(_DOC, parse("$.page.title")) == "Runbook"


def test_an_absent_member_or_a_null_reaches_nothing() -> None:
    assert select(_DOC, parse("$.missing.deeper")) == []
    assert select(_DOC, parse("$.page.owner.name")) == []
    assert select(_DOC, parse("$.labels[7]")) == []
    assert one(_DOC, parse("$.page.owner")) is None


@pytest.mark.parametrize("path", ["$.id.name", "$.page[0]", "$.page[*]", "$.labels.name"])
def test_a_member_of_another_shape_raises(path: str) -> None:
    """Fails when a key into a non-object, or an index or `[*]` into a non-array, reads
    a value rather than raising: no value is guessed."""
    with pytest.raises(TypeError):
        select(_DOC, parse(path))
