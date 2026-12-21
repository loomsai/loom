"""Tag predicates: the any-case matches memory.list and knowledge.list share, and the exact
matches the legs of memory.search and knowledge.search use."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import AfterValidator

# folded_any / folded_all: one tag / every tag in any case (memory.list, knowledge.list);
# exact_any / exact_all: one tag / every tag as written (memory.search, knowledge.search).
TagMatch = Literal["folded_any", "folded_all", "exact_any", "exact_all"]


@dataclass(frozen=True)
class TagFilter:
    """The tags a read keeps, how a row's tags must match them, and the tags a row it keeps
    carries none of (matched the same way, exact or in any case)."""

    tags: tuple[str, ...]
    match: TagMatch
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # An absent filter is None; one with neither list would keep every row.
        if not self.tags and not self.exclude:
            raise ValueError("a TagFilter needs at least one tag")

    @property
    def folded(self) -> bool:
        return self.match.startswith("folded_")


def _tags_of(column: str, folded: bool) -> str:
    return f"arrayMap(t -> lowerUTF8(t), {column})" if folded else column


def _asked(param: str, folded: bool) -> str:
    return _tags_of(f"{{{param}:Array(String)}}", folded)


def excluded_where(tag_filter: TagFilter, params: dict[str, Any], column: str = "tags") -> str:
    """The predicate for rows carrying any of the filter's excluded tags; binds
    `exclude_tags`. `column` is the expression that holds a row's tags."""
    params["exclude_tags"] = list(tag_filter.exclude)
    folded = tag_filter.folded
    return f"hasAny({_tags_of(column, folded)}, {_asked('exclude_tags', folded)})"


def required_where(tag_filter: TagFilter, params: dict[str, Any], column: str = "tags") -> str:
    """The predicate for rows carrying the filter's tags under its match, any one or every
    one; binds `tags`. The filter must name tags to require. `column` is the expression that
    holds a row's tags."""
    params["tags"] = list(tag_filter.tags)
    fn = "hasAll" if tag_filter.match.endswith("_all") else "hasAny"
    folded = tag_filter.folded
    return f"{fn}({_tags_of(column, folded)}, {_asked('tags', folded)})"


def tag_where(tag_filter: TagFilter, params: dict[str, Any], column: str = "tags") -> str:
    """The predicate for rows carrying the filter's tags under its match and none of its
    excluded ones; binds `tags` and `exclude_tags` for the lists it has. `column` is the
    expression that holds a row's tags."""
    parts = []
    if tag_filter.tags:
        parts.append(required_where(tag_filter, params, column))
    if tag_filter.exclude:
        parts.append(f"NOT {excluded_where(tag_filter, params, column)}")
    return parts[0] if len(parts) == 1 else f"({' AND '.join(parts)})"


def list_tag_filter(tags: Sequence[str], *, every: bool) -> TagFilter | None:
    """A list op's filter: every tag when `tags_every` is set, otherwise any one, in any case."""
    kept = tuple(without_blank_tags(tags))
    if not kept:
        return None
    return TagFilter(kept, "folded_all" if every else "folded_any")


def without_blank_tags(tags: Sequence[str]) -> list[str]:
    """`tags` less its blank entries, which no filter applies: a search request drops
    them where it is read, so what narrows it is what its statements filter by."""
    return [t for t in tags if t]


# A search request's tag list, read without its blank entries.
BlankFreeTags = Annotated[list[str], AfterValidator(without_blank_tags)]


def exact_tag_filter(
    tags: Sequence[str] | None, *, every: bool, exclude: Sequence[str] | None
) -> TagFilter | None:
    """A search's filter, matched as written: any one of `tags` (every one when `every`
    is set) and none of `exclude`. Blank tags are dropped; None when neither list names
    one."""
    kept = tuple(without_blank_tags(tags or ()))
    left_out = tuple(without_blank_tags(exclude or ()))
    if not kept and not left_out:
        return None
    return TagFilter(kept, "exact_all" if every else "exact_any", left_out)


def tags_match(tag_filter: TagFilter, tags: Sequence[str]) -> bool:
    """`tag_where` for a row already read."""

    def fold(tag: str) -> str:
        return tag.lower() if tag_filter.folded else tag

    held = {fold(t) for t in tags}
    if held & {fold(t) for t in tag_filter.exclude}:
        return False
    if not tag_filter.tags:
        return True
    asked = {fold(t) for t in tag_filter.tags}
    return asked <= held if tag_filter.match.endswith("_all") else bool(asked & held)
