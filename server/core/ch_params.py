"""A list parameter cut to what one ClickHouse form field carries.

Each bound parameter is one HTTP field, and ClickHouse refuses a field longer than its
`http_max_field_value_size`, 128 KiB by default: "Field value too long". A read's
parameters move into the request's body once they pass 4 KiB in all (clickhouse-connect
does it); an `execute` keeps them in the URL, which holds 1 MiB at most
(`http_max_uri_size`), unless it passes `form_params` with a statement under 128 KiB. A
statement that binds a list whole (keys to read, groups to order last) takes it in chunks
that each fit, measured as the driver renders them. A list one statement must carry whole
(the names a listing leaves out before its `LIMIT`) is bound in as many parameters as it
needs, one term each (`none_of`, `one_of`, `has_one_of`), and so is a string longer than one
field (`text`).

A parameter is sent only when UTF-8 can encode every string it holds (`encodes`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from typing import Any

from clickhouse_connect.driver.binding import format_bind_value

from server.core.hashing import valid_unicode

# Half the server's default field limit: room for the driver's quoting and for a
# server configured lower.
FIELD_BYTES = 64 * 1024  # not a setting: follows ClickHouse's default field limit


def rendered_width(value: object) -> int:
    """The bytes `value` adds to a bound list parameter: its rendering, and the `, `
    that separates it from its neighbour. Bytes, as the field is measured: a CJK
    character is three of them."""
    return len(format_bind_value(value, top_level=False).encode()) + 2


def chunks_multi[T](
    values: Sequence[T], *, widths: Callable[[T], Sequence[int]], limit: int = FIELD_BYTES
) -> Iterator[list[T]]:
    """`values` in order, in lists where the rendering of EVERY parameter they feed is
    at most `limit` bytes. `widths(value)` gives, in the order the statement binds its
    parameters, the bytes the value adds to each (see `rendered_width`); the brackets
    count once a list is opened. A value wider than `limit` on one parameter is a chunk
    alone — no cut of the list makes it fit — so it meets the bound's error itself
    instead of taking a neighbour with it."""
    chunk: list[T] = []
    sizes: list[int] = []
    for value in values:
        added = list(widths(value))
        if sizes and any(s + a > limit for s, a in zip(sizes, added, strict=True)):
            yield chunk
            chunk, sizes = [], []
        if not sizes:
            sizes = [2] * len(added)  # the brackets
        chunk.append(value)
        sizes = [s + a for s, a in zip(sizes, added, strict=True)]
    if chunk:
        yield chunk


def pair_widths(pair: tuple[object, object]) -> tuple[int, int]:
    """The `widths` of a pair whose two halves feed two list parameters, such as a key
    and its version."""
    return rendered_width(pair[0]), rendered_width(pair[1])


def chunks[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> Iterator[list[T]]:
    """`values` in order, in lists whose rendered parameter (`[v1, v2, ...]`) is at
    most `limit` bytes of UTF-8; a value longer than `limit` on its own is a chunk
    alone."""
    return chunks_multi(values, widths=lambda value: (rendered_width(value),), limit=limit)


def bound_rows(
    params: dict[str, Any],
    param: str,
    columns: Sequence[str],
    types: Sequence[str],
    rows: Sequence[tuple[Any, ...]],
) -> str:
    """`rows` as a table a statement reads: a SELECT of `columns`, of the ClickHouse
    `types`, per chunk that fits one form field (`chunks`), joined by UNION ALL, chunk `n`
    bound in `params` as `{param}{n}`. No rows bind one empty chunk."""
    tuple_type = ", ".join(types)
    picks = ", ".join(f"tupleElement(p, {i}) AS {c}" for i, c in enumerate(columns, 1))
    parts = []
    for n, some in enumerate(list(chunks(rows)) or [[]]):
        params[f"{param}{n}"] = some
        bound = f"{{{param}{n}:Array(Tuple({tuple_type}))}}"
        parts.append(f"SELECT {picks} FROM (SELECT arrayJoin({bound}) AS p)")
    return " UNION ALL ".join(parts)


def fitting[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> list[T]:
    """The leading values of `values` that one parameter of at most `limit` bytes
    carries (all of them when they fit)."""
    return next(chunks(values, limit=limit), [])


def fits[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> bool:
    """Whether one parameter of at most `limit` bytes carries all of `values`."""
    return len(format_bind_value(list(values)).encode()) <= limit


def _terms[T](
    values: Sequence[T], name: str, of: str, before: str, after: str = ""
) -> tuple[list[str], dict[str, list[T]]]:
    """`{before}{parameter}{after}` for each parameter's worth of `values`, and the
    parameters: `name`, then `name_1`, `name_2`, ... A list that fits one parameter
    (`fits`) is bound whole, the empty list included; a longer one is cut by `chunks`. One
    list is bound the same way on every call."""
    parts = [list(values)] if fits(values) else list(chunks(values))
    names = [name, *(f"{name}_{i}" for i in range(1, len(parts)))]
    terms = [f"{before}{{{n}:Array({of})}}{after}" for n in names]
    return terms, dict(zip(names, parts, strict=True))


def _joined(terms: list[str], word: str) -> str:
    """One term as it is; more inside parentheses, joined with `word`."""
    return terms[0] if len(terms) == 1 else f"({f' {word} '.join(terms)})"


def none_of[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where `column` is none of `values`, and its parameters, for a list
    one statement carries whole.

    A list that fits one form field is one term, `column NOT IN {name:Array(of)}`; an
    empty list binds one empty parameter, which keeps every row. A longer list is one
    term a parameter (`name`, `name_1`, ...) joined with `AND` inside parentheses: the
    parameters hold the list in its order, each value once. ClickHouse bounds the form
    fields of a request, and a statement past the bound is refused, so the call fails
    and shows nothing."""
    terms, params = _terms(values, name, of, f"{column} NOT IN ")
    return _joined(terms, "AND"), params


def one_of[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where `column` is one of `values`, and its parameters: `none_of`
    with `IN` terms joined with `OR`, over the same parameters. An empty list binds one
    empty parameter, which keeps no row."""
    terms, params = _terms(values, name, of, f"{column} IN ")
    return _joined(terms, "OR"), params


def has_one_of[T](
    array: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where the array `array` holds one of `values`, and its parameters:
    `one_of` with `hasAny(array, {name:Array(of)})` terms, over the same parameters."""
    terms, params = _terms(values, name, of, f"hasAny({array}, ", ")")
    return _joined(terms, "OR"), params


def text(value: str, name: str, *, limit: int = FIELD_BYTES) -> tuple[str, dict[str, str]]:
    """SQL for the string `value`, and its parameters: `{name:String}` when it fits one
    form field, else `concat({name_0:String}, {name_1:String}, ...)` over parts that each
    render within `limit` bytes. A part ends between two characters, and concat joins the
    parts back byte for byte."""
    if len(format_bind_value(value).encode()) <= limit:
        return f"{{{name}:String}}", {name: value}
    parts: list[str] = []
    start = 0
    while start < len(value):
        end = min(len(value), start + limit)
        while end > start + 1 and len(format_bind_value(value[start:end]).encode()) > limit:
            end = start + (end - start) // 2
        parts.append(value[start:end])
        start = end
    params = {f"{name}_{i}": part for i, part in enumerate(parts)}
    return f"concat({', '.join(f'{{{n}:String}}' for n in params)})", params


def encodes(value: object) -> bool:
    """Whether UTF-8 can encode every string a bound parameter holds: the value itself,
    the items of a list or tuple, the keys and values of a map, at any depth. Bytes,
    numbers, dates and None hold none.

    A lone surrogate (half of a UTF-16 pair, which JSON can carry) is the string it
    cannot. The driver fails to plan a read that binds one, an internal error for what is
    a client's input, and sends a command's parameters in the URL, where the surrogate is
    dropped and the statement carries another string."""
    if isinstance(value, str):
        return value.isascii() or valid_unicode(value)
    if isinstance(value, (list, tuple)):
        # A loop with the string case inline: a key list is thousands of strings, and a
        # call for each costs more than the check.
        for item in value:
            if isinstance(item, str):
                if not (item.isascii() or valid_unicode(item)):
                    return False
            elif not encodes(item):
                return False
        return True
    if isinstance(value, dict):
        return all(encodes(key) and encodes(item) for key, item in value.items())
    return True
