"""Spreading a capped list over files, so a cap leaves no file out while another has two."""

from __future__ import annotations

from collections.abc import Callable, Sequence


def round_robin_by_file[T](items: Sequence[T], path_of: Callable[[T], str]) -> list[T]:
    """`items` in rounds of one per file (`path_of(item)`), each file's items in input
    order, and the files in the order of their first item."""
    seen: dict[str, int] = {}  # items of each file so far
    first: dict[str, int] = {}  # each file's place by its first item
    keys: list[tuple[int, int]] = []
    for item in items:
        p = path_of(item)
        first.setdefault(p, len(first))
        keys.append((seen.get(p, 0), first[p]))
        seen[p] = seen.get(p, 0) + 1
    return [item for _, item in sorted(zip(keys, items, strict=True), key=lambda k: k[0])]
