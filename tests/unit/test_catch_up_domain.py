"""code.catch_up's pure parts: the position cursor, the forms of `since` and `until`, the
key a position is kept under, and the module a pull request is listed under."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.code.domain import catch_up as cu
from server.code.domain.time_window import iso_z
from server.core.errors import ValidationError

AT = datetime(2026, 12, 3, 10, 15)


def test_a_cursor_sorts_as_the_pair_and_decodes_to_it() -> None:
    first, second, later = (
        cu.encode_cursor(AT, 843),
        cu.encode_cursor(AT, 844),
        cu.encode_cursor(AT + timedelta(seconds=1), 1),
    )
    assert first < second < later
    assert cu.decode_cursor(second) == (AT, 844)
    # an aware time is the same position as its naive UTC
    assert cu.encode_cursor(AT.replace(tzinfo=UTC), 843) == first


def test_a_cursor_fits_the_receipts_version_column_until_2106() -> None:
    assert cu.encode_cursor(datetime(2106, 2, 7), cu.AFTER_SECOND) < 2**64


def test_a_commit_position_starts_after_every_pr_merged_in_its_second() -> None:
    assert cu.encode_cursor(AT, cu.AFTER_SECOND) > cu.encode_cursor(AT, 4_000_000)
    assert cu.encode_cursor(AT, cu.AFTER_SECOND) < cu.encode_cursor(AT + timedelta(seconds=1), 0)


def test_the_next_since_token_reads_back_as_the_position_after_its_pr() -> None:
    token = cu.cursor_token(AT, 843)
    assert token == "2026-12-03T10:15:00Z#843"
    assert cu.parse_since(token) == cu.Bound("cursor", AT, 843)


@pytest.mark.parametrize("text", ["", "last", "  last "])
def test_last_or_nothing_is_the_callers_position(text: str) -> None:
    assert cu.parse_since(text) == cu.Bound("last")


@pytest.mark.parametrize(
    ("text", "at"),
    [
        ("2026-12-01", datetime(2026, 12, 1)),
        ("2026-12-01T08:30", datetime(2026, 12, 1, 8, 30)),
        ("2026-12-01T08:30:15Z", datetime(2026, 12, 1, 8, 30, 15)),
        ("2026-12-01T10:30:00+02:00", datetime(2026, 12, 1, 8, 30)),
    ],
)
def test_since_a_date_starts_at_its_first_second_in_utc(text: str, at: datetime) -> None:
    assert cu.parse_since(text) == cu.Bound("date", at)


@pytest.mark.parametrize("text", ["abc1234", "ABCDEF0123", "20241203", "a" * 40])
def test_since_hex_without_dashes_is_a_commit(text: str) -> None:
    assert cu.parse_since(text) == cu.Bound("commit", sha=text.lower())


@pytest.mark.parametrize(
    "text",
    [
        "yesterday",
        "abc12",
        "a" * 41,
        "2026-13-01",
        "2026-12-01#x",
        "2026-12-01#99999999999",
        "#5",
        # A digit `str.isdigit` admits and `int` refuses.
        "2026-12-01#²",
    ],
)
def test_since_in_any_other_form_is_refused(text: str) -> None:
    with pytest.raises(ValidationError, match="^code.catch_up: "):
        cu.parse_since(text)


def test_until_a_date_runs_through_its_last_second() -> None:
    assert cu.parse_until("") == cu.Bound("head")
    assert cu.parse_until("2026-12-01") == cu.Bound("date", datetime(2026, 12, 1, 23, 59, 59))
    assert cu.parse_until("2026-12-01T08:00") == cu.Bound("date", datetime(2026, 12, 1, 8))
    assert cu.parse_until("abc1234") == cu.Bound("commit", sha="abc1234")


@pytest.mark.parametrize("text", ["last", "2026-12-01T00:00:00Z#5", "soon"])
def test_until_names_no_position(text: str) -> None:
    with pytest.raises(ValidationError, match="^code.catch_up: "):
        cu.parse_until(text)


@pytest.mark.parametrize("text", ["0001-01-01T00:00+01:00", "9999-12-31T23:59-01:00"])
def test_an_offset_past_the_first_or_last_year_is_refused(text: str) -> None:
    for parse in (cu.parse_since, cu.parse_until):
        with pytest.raises(ValidationError, match="^code.catch_up: "):
            parse(text)


def test_the_default_window_is_thirty_days_to_the_second() -> None:
    now = datetime(2026, 12, 15, 9, 0, 0, 512_000)
    assert cu.default_since(now) == datetime(2026, 11, 15, 9, 0, 0)


def test_an_answer_time_is_utc_to_the_second() -> None:
    assert iso_z(datetime(2026, 12, 3, 10, 15, 0, 999)) == "2026-12-03T10:15:00Z"
    plus_two = timezone(timedelta(hours=2))
    assert iso_z(datetime(2026, 12, 3, 12, 15, tzinfo=plus_two)) == "2026-12-03T10:15:00Z"
    assert iso_z(None) == ""


@pytest.mark.parametrize(
    ("kind", "value", "scope"),
    [
        ("path", "./src/a.py", "src/a.py"),
        ("path", "/src/a.py", "src/a.py"),
        ("path", "src\\a.py", "src/a.py"),
        ("path", ".github/ci.yml", ".github/ci.yml"),
        ("prefix", "src", "src/"),
        ("prefix", "./src/billing//", "src/billing/"),
        ("prefix", "/", "/"),
        ("prefix", ".", "/"),
        ("prefix", "", "/"),
        ("symbol", " Invoice.total ", "Invoice.total"),
    ],
)
def test_a_scope_is_kept_under_one_spelling(kind: cu.ScopeKind, value: str, scope: str) -> None:
    assert cu.normal_scope(kind, value) == scope


def test_the_key_names_the_kind_and_the_scope() -> None:
    assert cu.scope_key("path", "src/a.py") == "path:src/a.py"
    assert cu.scope_key("prefix", "/") == "prefix:/"
    assert cu.scope_key("symbol", "Invoice.total") == "symbol:Invoice.total"


def test_a_file_is_listed_under_its_folder() -> None:
    assert cu.module_of("path", "src/billing/a.py", ["src/billing/a.py"]) == "src/billing/"
    assert cu.module_of("path", "README.md", ["README.md"]) == "/"


def test_a_folder_lists_a_pr_under_the_folder_below_it_holding_most_of_its_files() -> None:
    files = ["src/api/a.py", "src/api/b.py", "src/db/c.py"]
    assert cu.module_of("prefix", "src/", files) == "src/api/"
    # a tie goes to the first by name
    assert cu.module_of("prefix", "src/", ["src/db/c.py", "src/api/a.py"]) == "src/api/"
    # files directly in the folder count for the folder itself
    assert cu.module_of("prefix", "src/", ["src/a.py", "src/b.py", "src/db/c.py"]) == "src/"
    assert cu.module_of("prefix", "/", ["README.md", "src/a.py", "src/b.py"]) == "src/"
    assert cu.module_of("prefix", "/", ["README.md"]) == "/"
    assert cu.module_of("prefix", "src/", []) == "src/"


def test_a_symbol_lists_a_pr_under_its_first_definition_files_folder() -> None:
    assert cu.module_of("symbol", "Invoice.total", ["src/billing/invoice.py"]) == "src/billing/"
    assert cu.module_of("symbol", "Invoice.total", []) == "/"


def test_groups_go_by_module_name_and_their_prs_oldest_first() -> None:
    prs = [
        {"pr_number": 9, "merged_at": "2026-12-02T00:00:00Z"},
        {"pr_number": 8, "merged_at": "2026-12-02T00:00:00Z"},
        {"pr_number": 3, "merged_at": "2026-12-01T00:00:00Z"},
    ]
    grouped = cu.group(prs, {9: "src/db/", 8: "src/api/", 3: "src/db/"})
    assert [(m, [p["pr_number"] for p in rows]) for m, rows in grouped] == [
        ("src/api/", [8]),
        ("src/db/", [3, 9]),
    ]
