"""The JSON paths a version 2 mapping reads a result with: a fixed subset that holds no
expression. A path is `$` followed by segments, each `.name`, `['name']`, `[n]` or `[*]`.
Filters, recursion, slices, unions and scripts are refused, so reading a path costs one
step a segment and evaluates nothing the upstream wrote."""

from __future__ import annotations

import functools
import re
from typing import Any, Final

MAX_SEGMENTS: Final = 16  # not a setting: the mapping's complexity budget bounds a path
_TOKEN: Final = re.compile(
    r"\.(?P<name>[A-Za-z_][A-Za-z0-9_-]{0,127})"
    r"|\['(?P<quoted>[^'\\]{1,128})'\]"
    r"|\[(?P<index>0|[1-9][0-9]{0,8})\]"
    r"|\[(?P<star>\*)\]"
)


class Star:
    """The `[*]` segment: every member of an array."""


Segment = str | int | type[Star]


@functools.lru_cache(maxsize=256)
def parse(path: str) -> tuple[Segment, ...]:
    """The segments of `path`, consumed whole. ValueError('expressions') for anything
    else: a filter `[?(`, recursion `..`, a slice `[a:b]`, a union `[a,b]`, a script
    `(@`, or more than MAX_SEGMENTS segments."""
    if not path.startswith("$"):
        raise ValueError("expressions")
    segments: list[Segment] = []
    at = 1
    while at < len(path):
        token = _TOKEN.match(path, at)
        if token is None or len(segments) == MAX_SEGMENTS:
            raise ValueError("expressions")
        name, quoted, index, _star = token.groups()
        if index is not None:
            segments.append(int(index))
        else:
            segments.append(name or quoted or Star)
        at = token.end()
    return tuple(segments)


def select(value: Any, segments: tuple[Segment, ...]) -> list[Any]:
    """Every value the path reaches, in document order. A key or index that is absent,
    and a null on the way, reach nothing. A key into anything but an object, or an index
    or `[*]` into anything but an array, raises TypeError: the value has another shape
    than the mapping reads."""
    reached = [value]
    for segment in segments:
        found: list[Any] = []
        for one in reached:
            if one is None:
                continue
            if isinstance(segment, str):
                if not isinstance(one, dict):
                    raise TypeError("a key into a value that is no object")
                if segment in one:
                    found.append(one[segment])
            elif not isinstance(one, list):
                raise TypeError("an index into a value that is no array")
            elif isinstance(segment, int):
                found.extend(one[segment : segment + 1])
            else:
                found.extend(one)
        reached = found
    return reached


def one(value: Any, segments: tuple[Segment, ...]) -> Any | None:
    """The single value a path without `[*]` reaches, or None for none or a null."""
    reached = select(value, segments)
    return reached[0] if reached else None
