"""A document's source link and source date are checked once, on the way into its
metadata: the link by the rule a worker's upload applies, the date as a time with an
offset inside the range the `dated_at` column reads. What a native write stamps of an
item (its creation time, author and item type) is checked the same way."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain.source_fields import (
    MAX_AUTHOR_CHARS,
    MAX_LINK_CHARS,
    fold,
    stamped,
    stored_author,
    stored_created,
    stored_date,
    stored_link,
)

LINK = "https://pages.example.com/page-1?tab=2#intro"


def test_the_fields_are_stored_under_their_metadata_keys() -> None:
    given = {"team": "db"}
    folded = fold(given, source_link=LINK, source_modified_at="2024-05-01T12:00:00+02:00")
    assert folded == {
        "team": "db",
        "source_link": LINK,
        "source_modified_at": "2024-05-01T10:00:00+00:00",
    }
    assert given == {"team": "db"}  # the caller's metadata is left as it was


@pytest.mark.parametrize("absent", [None, ""])
def test_a_field_that_is_not_given_stores_no_key(absent: Any) -> None:
    """Fails when a write without the fields gains a key, or loses one its metadata
    names: a rewrite built from a stored document carries both in `metadata` alone."""
    assert fold({"team": "db"}, source_link=absent, source_modified_at=absent) == {"team": "db"}
    carried = {"source_link": LINK, "source_modified_at": "2024-05-01T10:00:00+00:00"}
    assert fold(carried, source_link=absent, source_modified_at=absent) == carried


@pytest.mark.parametrize(
    "link",
    [
        "http://pages.example.com/page-1",
        "javascript:alert(1)",
        "ftp://pages.example.com/page-1",
        "pages.example.com/page-1",
        "https://",
        "https://reader@pages.example.com/page-1",
        "https://pages.example.com/a b",
        "https://pages.example.com/a\\b",
        "https://pages.example.com/a\nb",
        "https://pages.example.com/" + "a" * MAX_LINK_CHARS,
    ],
)
def test_a_link_that_is_not_https_is_refused(link: str) -> None:
    """Fails when a link that is not https with a host and no user name, holds a
    backslash, a space or a control character, or is over the length bound is stored."""
    assert stored_link(link) is None
    with pytest.raises(ValidationError, match="source_link") as e:
        fold({}, source_link=link, source_modified_at=None)
    assert e.value.status_code == 422 and link not in str(e.value.to_detail())


def test_a_link_at_the_length_bound_is_stored() -> None:
    link = "https://pages.example.com/".ljust(MAX_LINK_CHARS, "a")
    assert fold({}, source_link=link, source_modified_at=None) == {"source_link": link}


@pytest.mark.parametrize(
    "date",
    [
        "2024-05-01T10:00:00",  # no offset
        "2024-05-01",
        "yesterday",
        "1700000000",
        "1969-12-31T23:59:59+00:00",
        "1970-01-01T00:59:59+01:00",  # 1969 in UTC
        "2100-01-01T00:00:00+00:00",
        "2099-12-31T23:30:00-01:00",  # 2100 in UTC
        "0001-01-01T00:00:00+00:00",
        "9999-12-31T23:59:59+00:00",
        "0001-01-01T00:00:00+14:00",  # before the first representable time in UTC
        "9999-12-31T23:59:59-14:00",  # past the last one
    ],
)
def test_a_date_without_an_offset_or_outside_the_range_is_refused(date: str) -> None:
    """Fails when a time with no offset, an unreadable one, or one before 1970 or at or
    after 2100 in UTC is stored: the `dated_at` column would read the write time."""
    assert stored_date(date) is None
    with pytest.raises(ValidationError, match="source_modified_at"):
        fold({}, source_link=None, source_modified_at=date)


@pytest.mark.parametrize(
    ("date", "stored"),
    [
        ("1970-01-01T00:00:00+00:00", "1970-01-01T00:00:00+00:00"),
        ("2099-12-31T23:59:59Z", "2099-12-31T23:59:59+00:00"),
        ("2024-05-01T05:30:00-04:30", "2024-05-01T10:00:00+00:00"),
        ("2024-05-01T10:00:00.250+00:00", "2024-05-01T10:00:00.250000+00:00"),
    ],
)
def test_a_date_is_stored_in_utc(date: str, stored: str) -> None:
    assert stored_date(date) == stored
    assert fold({}, source_link=None, source_modified_at=date) == {"source_modified_at": stored}


@pytest.mark.parametrize(
    ("metadata", "fields"),
    [
        ({"source_link": "https://elsewhere.example.com/x"}, {"source_link": LINK}),
        ({"source_link": ""}, {"source_link": LINK}),
        ({"source_link": None}, {"source_link": LINK}),
        (
            {"source_modified_at": "2024-05-02T10:00:00+00:00"},
            {"source_modified_at": "2024-05-01T10:00:00+00:00"},
        ),
        ({"source_modified_at": 1714557600}, {"source_modified_at": "2024-05-01T10:00:00Z"}),
    ],
)
def test_metadata_that_disagrees_with_the_field_is_refused(
    metadata: dict[str, Any], fields: dict[str, str]
) -> None:
    """Fails when a write whose `metadata` names a key with another value than its
    field stores either: the caller would not know which of the two it wrote."""
    given = {"source_link": None, "source_modified_at": None, **fields}
    with pytest.raises(ValidationError, match="metadata"):
        fold(metadata, **given)


def test_metadata_that_agrees_with_the_field_is_stored_once() -> None:
    """The field as the caller sent it, or as it is stored, is no disagreement."""
    sent = "2024-05-01T12:00:00+02:00"
    for named in (sent, "2024-05-01T10:00:00+00:00"):
        assert fold(
            {"source_link": LINK, "source_modified_at": named},
            source_link=LINK,
            source_modified_at=sent,
        ) == {"source_link": LINK, "source_modified_at": "2024-05-01T10:00:00+00:00"}


def test_a_creation_time_is_never_the_epoch_or_a_time_without_an_offset() -> None:
    assert stored_created("1970-01-01T00:00:00Z") is None
    assert stored_created("1970-01-01T00:00:01Z") == "1970-01-01T00:00:01+00:00"
    assert stored_created("2024-05-01T10:00:00") is None
    assert stored_created("") is None


@pytest.mark.parametrize("name", ["ann@example.com", "Ann Lee <ann@example.com>"])
def test_an_author_holding_an_email_address_is_left_out(name: str) -> None:
    assert stored_author(name) == ""


def test_an_author_is_one_line_cut_to_its_bound() -> None:
    assert stored_author("Zoë 张") == "Zoë 张"
    assert stored_author(" Ann\nLee\t ") == "Ann Lee"
    assert stored_author("x" * (MAX_AUTHOR_CHARS + 10)) == "x" * MAX_AUTHOR_CHARS


def test_stamped_adds_only_the_keys_it_knows() -> None:
    assert stamped("2024-05-01T10:00:00Z", "Ann Lee", item_type="slack_thread") == {
        "source_created_at": "2024-05-01T10:00:00+00:00",
        "source_author": "Ann Lee",
        "source_item_type": "slack_thread",
    }
    assert stamped("1970-01-01T00:00:00Z", "ann@example.com") == {}
    assert stamped(None, "") == {}
