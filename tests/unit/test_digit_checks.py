"""Check digits (server/core/digit_checks.py): each scheme accepts its valid values and
refuses a changed digit or a value of the wrong shape. Pure."""

from __future__ import annotations

import pytest

from server.core.digit_checks import luhn, mod11, mod97


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("4539578763621486", True),
        ("79927398713", True),
        ("4539578763621487", False),
        ("0", False),  # too short
        ("4539 5787 6362 1486", False),  # not digits alone
        ("٤٥٣٩٥٧٨٧٦٣٦٢١٤٨٦", False),  # digits outside ASCII
    ],
)
def test_luhn(value: str, ok: bool) -> None:
    assert luhn(value) is ok


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("GB82WEST12345698765432", True),
        ("gb82west12345698765432", True),  # letters map to 10-35 in either case
        ("DE89370400440532013000", True),
        ("GB82WEST12345698765431", False),
        ("GB82", False),  # too short
        ("GB82 WEST 1234 5698 7654 32", False),  # not letters and digits alone
    ],
)
def test_mod97(value: str, ok: bool) -> None:
    assert mod97(value) is ok


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("0306406152", True),
        ("080442957X", True),
        ("080442957x", True),
        ("0306406153", False),
        ("08044295X7", False),  # `X` only in the last place
        ("5", False),  # too short
    ],
)
def test_mod11(value: str, ok: bool) -> None:
    assert mod11(value) is ok
