"""The hash a consolidation preview answers a cluster: it changes with every part an
apply acts on, it is keyed, and the order of the members does not change it."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from server.memory.domain.consolidate_hash import cluster_hash

_KEY = b"k" * 32
_MEMBERS = [
    ("11111111-1111-1111-1111-111111111111", "dog_name", "a" * 64),
    ("22222222-2222-2222-2222-222222222222", "dog_food", "b" * 64),
]
_BASE: dict[str, Any] = {
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "u",
    "members": _MEMBERS,
    "canonical_key": "dog",
    "canonical_value": "Bowie eats Acana.",
}


def _member(index: int, value: str) -> list[tuple[str, str, str]]:
    first = list(_MEMBERS[0])
    first[index] = value
    return [(first[0], first[1], first[2]), _MEMBERS[1]]


@pytest.mark.parametrize(
    "change",
    [
        {"org": "other"},
        {"namespace": "other"},
        {"agent": "other"},
        {"user_id": "other"},
        {"members": _member(0, "33333333-3333-3333-3333-333333333333")},
        {"members": _member(1, "cat_name")},
        {"members": _member(2, "c" * 64)},
        {"members": _MEMBERS[:1]},
        {"canonical_key": "pets"},
        {"canonical_value": "Bowie eats Orijen."},
    ],
    ids=lambda change: next(iter(change)),
)
def test_the_hash_changes_with_any_member_the_key_or_the_text(change: dict[str, Any]) -> None:
    # A hash blind to one of these would apply a cluster that differs there from the
    # one a person read.
    assert cluster_hash(_KEY, **{**_BASE, **change}) != cluster_hash(_KEY, **_BASE)


def test_the_hash_is_keyed() -> None:
    # A plain digest could be computed by a caller for a text of its own.
    digest = cluster_hash(_KEY, **_BASE)
    payload = json.dumps(
        [
            "loom.consolidate-cluster",
            "o",
            "n",
            "a",
            "u",
            sorted(list(m) for m in _MEMBERS),
            "dog",
            "Bowie eats Acana.",
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(digest) == 64 and digest == digest.lower()
    assert digest != hashlib.sha256(payload).hexdigest()
    assert digest != cluster_hash(b"j" * 32, **_BASE)


def test_member_order_does_not_change_the_hash() -> None:
    assert cluster_hash(_KEY, **{**_BASE, "members": _MEMBERS[::-1]}) == cluster_hash(_KEY, **_BASE)
