"""Tag predicates: the any-case matches memory.list and knowledge.list share, and the exact
match memory.search's legs use."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

# folded_any: one of the tags in any case; folded_all: every tag in any case; exact_any: one
# tag as written, as every memory.search leg matches.
TagMatch = Literal["folded_any", "folded_all", "exact_any"]


@dataclass(frozen=True)
class TagFilter:
    """The tags a read keeps and how a row's tags must match them."""

    tags: tuple[str, ...]
    match: TagMatch

    def __post_init__(self) -> None:
        # An absent filter is None; an empty tuple would match no row (any) or every row (all).
        if not self.tags:
            raise ValueError("a TagFilter needs at least one tag")


def tag_predicate(alias: str = "e") -> str:
    """`hasAny(<alias>.tags, {tags:Array(String)})`: the exact tag predicate every memory.search
    leg carries. `alias=""` renders the bare column."""
    col = f"{alias}.tags" if alias else "tags"
    return f"hasAny({col}, {{tags:Array(String)}})"


def list_tag_filter(tags: Sequence[str], *, every: bool) -> TagFilter | None:
    """A list op's filter: every tag when `tags_every` is set, otherwise any one, in any case."""
    kept = tuple(t for t in tags if t)
    if not kept:
        return None
    return TagFilter(kept, "folded_all" if every else "folded_any")


def tag_where(tag_filter: TagFilter, params: dict[str, Any], column: str = "tags") -> str:
    """The predicate for rows carrying the filter's tags under its match; binds `tags`.
    `column` is the expression that holds a row's tags, for an any-case match."""
    params["tags"] = list(tag_filter.tags)
    if tag_filter.match == "exact_any":
        return tag_predicate("")
    fn = "hasAll" if tag_filter.match == "folded_all" else "hasAny"
    row = f"arrayMap(t -> lowerUTF8(t), {column})"
    asked = "arrayMap(t -> lowerUTF8(t), {tags:Array(String)})"
    return f"{fn}({row}, {asked})"


def tags_match(tag_filter: TagFilter, tags: Sequence[str]) -> bool:
    """`tag_where` for a row already read."""
    if tag_filter.match == "exact_any":
        return bool(set(tag_filter.tags) & set(tags))
    held = {t.lower() for t in tags}
    asked = {t.lower() for t in tag_filter.tags}
    return asked <= held if tag_filter.match == "folded_all" else bool(asked & held)
