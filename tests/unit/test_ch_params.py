"""A list parameter is cut to what one ClickHouse form field carries: every chunk,
rendered as the driver sends it, fits the bound, and the chunks keep every value
in order. A parameter is sent only when UTF-8 can encode every string it holds."""

from __future__ import annotations

import uuid

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core.ch_params import FIELD_BYTES, chunks, encodes, fits, fitting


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
