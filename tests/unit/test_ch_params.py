"""A list parameter is cut to what one ClickHouse form field carries: every chunk,
rendered as the driver sends it, fits the bound, and the chunks keep every value
in order. A parameter is sent only when UTF-8 can encode every string it holds."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core.ch_params import (
    FIELD_BYTES,
    chunks,
    encodes,
    fits,
    fitting,
    has_one_of,
    none_of,
    one_of,
    text,
)
from tests.unit import clickhouse_local

_binary = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


def _cell_key(i: int) -> tuple[str, ...]:
    """A stub key the size a cell's are: uuid-shaped org, namespace and user."""
    return (
        str(uuid.UUID(int=7)),
        f"cell-{uuid.UUID(int=i)}-{uuid.UUID(int=i + 1)}",
        f"agent-{uuid.UUID(int=i + 2)}",
        str(uuid.UUID(int=i + 3)),
        str(uuid.UUID(int=i + 4)),
        "private",
        "text-embedding-3-small",
        f"user_preference_{i:06d}_" + "x" * 24,
    )


def _bytes(value: object) -> int:
    """The parameter's size as the server measures its field: bytes of UTF-8."""
    return len(format_bind_value(value).encode())


def test_cell_shaped_keys_are_cut_into_parameters_that_fit() -> None:
    keys = [_cell_key(i) for i in range(1600)]
    assert _bytes(keys) > 2 * 128 * 1024  # whole, far over the server's field
    parts = list(chunks(keys))
    assert [k for part in parts for k in part] == keys  # every key, in order
    assert len(parts) > 1
    assert all(_bytes(part) <= FIELD_BYTES for part in parts)


def test_a_multi_byte_key_is_measured_in_bytes_not_characters() -> None:
    # 300 CJK characters a key: three bytes each, so characters would undercount 3x
    keys = [(f"ns-{i}", "記憶" * 150) for i in range(400)]
    parts = list(chunks(keys))
    assert [k for part in parts for k in part] == keys
    assert all(_bytes(part) <= FIELD_BYTES for part in parts)
    assert len(format_bind_value(parts[0])) < FIELD_BYTES // 2  # characters: far under


def test_fitting_takes_the_leading_values_one_parameter_carries() -> None:
    keys = [_cell_key(i) for i in range(1600)]
    head = fitting(keys)
    assert head == keys[: len(head)] and 0 < len(head) < len(keys)
    assert _bytes(head) <= FIELD_BYTES
    assert fitting(keys[:3]) == keys[:3]
    assert fitting([]) == []


def test_a_value_longer_than_the_bound_goes_alone() -> None:
    big, small = "x" * (FIELD_BYTES + 10), "y"
    assert list(chunks([small, big, small])) == [[small], [big], [small]]


def test_fits_measures_the_whole_parameter_as_rendered() -> None:
    assert fits([]) and fits(["a", "b"])
    # A value alone is measured too, where `chunks` yields it whatever its size.
    assert not fits(["x" * (FIELD_BYTES + 1)])
    # `[`, two quotes and `]` are four of the bytes.
    assert fits(["x" * (FIELD_BYTES - 4)]) and not fits(["x" * (FIELD_BYTES - 3)])
    # A quote is escaped: two bytes rendered for one character sent.
    quotes = ["'" * (FIELD_BYTES // 2)]
    assert len(quotes[0]) < FIELD_BYTES < _bytes(quotes) and not fits(quotes)
    keys = [_cell_key(i) for i in range(1600)]
    assert not fits(keys) and fits(fitting(keys))


def test_a_short_text_is_one_parameter() -> None:
    assert text("plan", "p") == ("{p:String}", {"p": "plan"})
    assert text("", "p") == ("{p:String}", {"p": ""})


@pytest.mark.parametrize(
    "piece",
    ["plain words ", "quotes ' and \\ backslashes\n\t", "記憶 and \U0001f600 "],
    ids=["ascii", "escaped", "multi-byte"],
)
def test_a_long_text_is_bound_in_parts_that_each_fit_and_join_to_it(piece: str) -> None:
    """Fails when a part renders past the bound, the parts lose or reorder a character,
    or the SQL is not one concat over every part in order."""
    value = piece * (3 * FIELD_BYTES // len(piece))
    sql, params = text(value, "p")
    assert len(params) > 2 and "".join(params.values()) == value
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in params.values())
    assert sql == f"concat({', '.join(f'{{p_{i}:String}}' for i in range(len(params)))})"
    assert list(params) == [f"p_{i}" for i in range(len(params))]


@pytest.mark.parametrize(
    "value",
    [
        "k\ud800",
        ["a", "k\udfff"],
        [("n", "k\ud800")],
        {"k\ud800": "v"},
        {"k": "v\ud800"},
    ],
    ids=["scalar", "list item", "tuple member", "map key", "map value"],
)
def test_a_parameter_holding_a_lone_surrogate_does_not_encode(value: object) -> None:
    """Fails when a string UTF-8 cannot encode passes at any depth the driver renders."""
    assert not encodes(value)


@pytest.mark.parametrize(
    "value",
    ["clé", "中文", "\U0001f600", "a\x00b", b"\xed\xa0\x80", [1, 2.5, None], []],
    ids=["accent", "cjk", "whole emoji", "nul", "bytes", "numbers and null", "empty list"],
)
def test_a_parameter_utf8_can_carry_encodes(value: object) -> None:
    """Fails when the check refuses text that encodes, bytes, or a value with no string."""
    assert encodes(value)


# 1,100 names of 64 characters: 74,800 bytes rendered, more than one field carries.
_LONG = [f"{i:04d}".ljust(64, "n") for i in range(1100)]


def test_a_list_that_fits_one_field_is_one_term_under_the_name_given() -> None:
    """Fails when a short list, or an empty one, is bound under another name or in
    another text than the one term a statement had."""
    assert none_of("namespace", ["a", "b"], "ns_hidden") == (
        "namespace NOT IN {ns_hidden:Array(String)}",
        {"ns_hidden": ["a", "b"]},
    )
    assert none_of("namespace", [], "ns_hidden") == (
        "namespace NOT IN {ns_hidden:Array(String)}",
        {"ns_hidden": []},
    )
    assert one_of("scope_value", ["a"], "hidden") == (
        "scope_value IN {hidden:Array(String)}",
        {"hidden": ["a"]},
    )
    assert one_of("scope_value", [], "hidden") == (
        "scope_value IN {hidden:Array(String)}",
        {"hidden": []},
    )


def test_a_longer_list_is_bound_in_parameters_that_each_fit_and_hold_it_whole() -> None:
    """Fails when a parameter is longer than a field, when the cut drops, repeats or
    reorders a name, or when the terms are not one parenthesized conjunction."""
    sql, params = none_of("namespace", _LONG, "ns_hidden")
    assert not fits(_LONG)
    assert list(params) == ["ns_hidden", "ns_hidden_1"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _LONG
    assert sql == (
        "(namespace NOT IN {ns_hidden:Array(String)}"
        " AND namespace NOT IN {ns_hidden_1:Array(String)})"
    )


def test_the_positive_form_of_a_longer_list_is_a_disjunction_over_the_same_parameters() -> None:
    """Fails when a value in a later parameter is not matched, or when the two forms
    cut one list differently, so a statement that names both binds two lists."""
    sql, params = one_of("scope_value", _LONG, "hidden")
    assert sql == (
        "(scope_value IN {hidden:Array(String)} OR scope_value IN {hidden_1:Array(String)})"
    )
    assert params == none_of("x", _LONG, "hidden")[1]


def test_the_array_form_is_one_hasany_term_or_a_disjunction_over_the_same_parameters() -> None:
    """Fails when a list that fits is bound in another text than the one `hasAny` term a
    statement had, or when a longer list is cut differently from the other two forms."""
    assert has_one_of("names", ["a"], "sp_hidden") == (
        "hasAny(names, {sp_hidden:Array(String)})",
        {"sp_hidden": ["a"]},
    )
    assert has_one_of("names", [], "sp_hidden") == (
        "hasAny(names, {sp_hidden:Array(String)})",
        {"sp_hidden": []},
    )
    sql, params = has_one_of("names", _LONG, "hidden")
    assert sql == (
        "(hasAny(names, {hidden:Array(String)}) OR hasAny(names, {hidden_1:Array(String)}))"
    )
    assert params == one_of("x", _LONG, "hidden")[1]


def test_pairs_are_bound_as_tuples_in_parameters_that_each_fit() -> None:
    """Fails when a pair list is measured as strings, or bound under a string type."""
    pairs = [("org-" + "o" * 5, name) for name in _LONG]
    sql, params = none_of("(org, namespace)", pairs, "ns_hidden", of="Tuple(String, String)")
    assert len(params) > 1 and all(fits(part) for part in params.values())
    assert [pair for part in params.values() for pair in part] == pairs
    assert sql.startswith("((org, namespace) NOT IN {ns_hidden:Array(Tuple(String, String))} AND ")
    one = none_of("(org, namespace)", pairs[:2], "ns_hidden", of="Tuple(String, String)")
    assert one == (
        "(org, namespace) NOT IN {ns_hidden:Array(Tuple(String, String))}",
        {"ns_hidden": pairs[:2]},
    )


# The three forms: the helper, one term's text for the parameter `{}`, the connective.
_Form = tuple[Callable[..., tuple[str, dict[str, list[Any]]]], str, str]
_FORMS: list[_Form] = [
    (none_of, "c NOT IN {{{}:Array(String)}}", "AND"),
    (one_of, "c IN {{{}:Array(String)}}", "OR"),
    (has_one_of, "hasAny(c, {{{}:Array(String)}})", "OR"),
]
_FORM_IDS = ["none_of", "one_of", "has_one_of"]

# A list renders as an opening bracket and, for each name, its characters, two quotes
# and the `, ` or the closing bracket that follows it: 963 names of 64 characters and
# one of 48 are a whole field, to the byte.
_WHOLE_FIELD = [f"{i:04d}".ljust(64, "n") for i in range(963)] + ["z" * 48]


@pytest.mark.parametrize("form", _FORMS, ids=_FORM_IDS)
def test_a_list_that_fills_one_field_to_its_last_byte_is_one_term(form: _Form) -> None:
    """Fails when a list one parameter carries is bound in two, or under another text
    than the bare term, and when a list one byte longer is bound in one."""
    helper, term, word = form
    assert _bytes(_WHOLE_FIELD) == FIELD_BYTES and fits(_WHOLE_FIELD)
    assert helper("c", _WHOLE_FIELD, "p") == (term.format("p"), {"p": _WHOLE_FIELD})
    longer = [*_WHOLE_FIELD[:-1], "z" * 49]
    assert _bytes(longer) == FIELD_BYTES + 1
    sql, params = helper("c", longer, "p")
    assert list(params) == ["p", "p_1"] and all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == longer
    assert sql == f"({term.format('p')} {word} {term.format('p_1')})"


# 2,200 names of 64 characters: three parameters.
_THREE_FIELDS = [f"{i:04d}".ljust(64, "m") for i in range(2200)]


@pytest.mark.parametrize("form", _FORMS, ids=_FORM_IDS)
def test_a_list_of_three_parameters_is_one_term_for_each_inside_one_pair_of_parentheses(
    form: _Form,
) -> None:
    """Fails when a parameter past the second gets no name or no term, when the cut
    drops, repeats or reorders a name, or when the terms are joined another way."""
    helper, term, word = form
    sql, params = helper("c", _THREE_FIELDS, "p")
    assert list(params) == ["p", "p_1", "p_2"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _THREE_FIELDS
    assert sql == "(" + f" {word} ".join(term.format(name) for name in params) + ")"


def _answers(names: list[str], probes: list[str]) -> dict[str, tuple[bool, bool, bool]]:
    """For each probe, on the `clickhouse` binary: whether `none_of`, `one_of` and
    `has_one_of` over `names` hold for it."""
    none, params = none_of("name", names, "p")
    one, same = one_of("name", names, "p")
    has, also = has_one_of("[name]", names, "p")
    assert params == same == also
    rows = clickhouse_local.run(
        [],
        f"SELECT name, {none} AS none, {one} AS one, {has} AS has "
        "FROM (SELECT arrayJoin({probes:Array(String)}) AS name)",
        {**params, "probes": probes},
    )
    return {r["name"]: (bool(r["none"]), bool(r["one"]), bool(r["has"])) for r in rows}


@_binary
def test_a_name_of_the_first_the_middle_and_the_last_parameter_is_left_out() -> None:
    """Fails when a statement tests a name against some of the parameters only: a name
    of each parameter is left out by `none_of` and kept by `one_of` and `has_one_of`,
    and a name of none of them the other way round."""
    first, middle, last = (part[len(part) // 2] for part in chunks(_THREE_FIELDS))
    answers = _answers(_THREE_FIELDS, [first, middle, last, "readable"])
    assert answers == {
        first: (False, True, True),
        middle: (False, True, True),
        last: (False, True, True),
        "readable": (True, False, False),
    }


# Names the driver escapes: 30 quotes and 30 backslashes each, two bytes rendered for
# every one of them, so the list is two parameters where its characters are one.
_ESCAPED = [f"{i:04d}".ljust(34, "'").ljust(64, "\\") for i in range(600)]


def test_names_the_driver_escapes_are_cut_as_rendered() -> None:
    """Fails when the cut measures a name's characters and not its escaped rendering, or
    drops or repeats a name that holds a quote or a backslash."""
    assert fits([name.replace("'", "q").replace("\\", "b") for name in _ESCAPED])
    sql, params = none_of("namespace", _ESCAPED, "ns_hidden")
    assert list(params) == ["ns_hidden", "ns_hidden_1"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _ESCAPED
    assert sql == (
        "(namespace NOT IN {ns_hidden:Array(String)}"
        " AND namespace NOT IN {ns_hidden_1:Array(String)})"
    )


@_binary
def test_a_statement_leaves_out_exactly_the_names_that_hold_a_quote_or_a_backslash() -> None:
    """Fails when a name that holds a quote or a backslash reaches the statement as
    another string: the names bound are left out, and a name that differs from one of
    them by a quote or a backslash is kept."""
    first, last = _ESCAPED[0], _ESCAPED[-1]
    near = [first[:-1], last[:-1], first.replace("'", "''", 1), last.replace("\\", "/"), "plain"]
    answers = _answers(_ESCAPED, [first, last, *near])
    assert {name for name, (kept, _, _) in answers.items() if kept} == set(near)
    assert {name for name, (_, one, has) in answers.items() if one and has} == {first, last}
