"""The evidence fields a search hit carries: their defaults, the stable ref, the order
of the match kinds and the floor under every served time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.core.evidence import (
    EPOCH_FLOOR,
    MATCH_ORDER,
    Evidence,
    SyncedFrom,
    TextRange,
    clean_iso,
    clean_time,
    hit_ref,
    ordered_matches,
)


def test_every_field_has_its_default_and_is_served() -> None:
    """Fails when a field is missing from the serialized hit or defaults to a guess: an
    unknown time, place, score or ranking is null, a hit is a passage found and its
    source is unrated."""
    assert Evidence().model_dump() == {
        "ref": "",
        "created_at": None,
        "authority": "unrated",
        "evidence": "discovery",
        "matched_by": [],
        "text_range": None,
        "rerank_score": None,
        "ranked_by": None,
        "next": None,
    }


def test_a_ref_is_stable_and_names_no_address() -> None:
    """Fails when the ref changes between two searches of the same chunk, when two chunks
    share one, or when it holds the address it was made from."""
    ref = hit_ref("team", "docs/handbook.md", 3, 2)
    assert ref == hit_ref("team", "docs/handbook.md", 3, 2)
    assert ref.startswith("doc:") and len(ref) == len("doc:") + 24
    assert int(ref.removeprefix("doc:"), 16) >= 0
    others = {
        hit_ref("lab", "docs/handbook.md", 3, 2),
        hit_ref("team", "docs/other.md", 3, 2),
        hit_ref("team", "docs/handbook.md", 4, 2),
        hit_ref("team", "docs/handbook.md", 3, 3),
    }
    assert ref not in others and len(others) == 4
    assert "handbook" not in ref and "team" not in ref


def test_a_ref_keeps_its_parts_apart() -> None:
    """Fails when two addresses whose parts join to the same text share a ref."""
    assert hit_ref("a:b", "c", 1, 1) != hit_ref("a", "b:c", 1, 1)


def test_match_kinds_are_listed_most_exact_first_once_each() -> None:
    """Fails when the order follows the legs' order, a kind repeats, or a value that is
    no match kind is served."""
    assert MATCH_ORDER == ("literal", "words", "meaning", "key", "title")
    assert ordered_matches(["meaning", "words", "meaning", "literal", "other"]) == [
        "literal",
        "words",
        "meaning",
    ]
    assert ordered_matches(["key", "title"]) == ["key", "title"]
    assert ordered_matches([]) == []


@pytest.mark.parametrize(
    ("value", "served"),
    [
        (datetime(2031, 2, 3, 4, 5, 6, tzinfo=UTC), "2031-02-03T04:05:06+00:00"),
        (datetime(2031, 2, 3, 4, 5, 6), "2031-02-03T04:05:06+00:00"),
        (
            datetime(2031, 2, 3, 6, 5, 6, tzinfo=timezone(timedelta(hours=2))),
            "2031-02-03T04:05:06+00:00",
        ),
        ("2031-02-03T04:05:06Z", "2031-02-03T04:05:06+00:00"),
        ("2031-02-03", "2031-02-03T00:00:00+00:00"),
        ("1970-01-01T00:00:00+00:00", None),
        (datetime(1970, 12, 31, 23, 59, 59, tzinfo=UTC), None),
        ("not a time", None),
        ("", None),
        (0, None),
        (None, None),
        ("9999-12-31T23:59:59-12:00", None),
        ("0001-01-01T00:00:00+14:00", None),
        (datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-12))), None),
    ],
)
def test_a_served_time_is_utc_and_never_before_1971(value: object, served: str | None) -> None:
    """Fails when a time is served in another zone, when a stored epoch (an unknown time
    an upstream wrote as 0) is served as a date, when anything that is no time is, or when
    a time whose offset moves it past the range of a date raises instead of reading
    null."""
    assert clean_iso(value) == served


def test_the_floor_is_the_first_instant_of_1971() -> None:
    """Fails when the floor moves: the first instant of 1971 is served, the one before
    it is not."""
    assert clean_time(EPOCH_FLOOR) == EPOCH_FLOOR
    assert clean_time(EPOCH_FLOOR - timedelta(microseconds=1)) is None
    assert clean_time(None) is None


def test_a_text_range_takes_no_negative_place() -> None:
    """Fails when a range can say a character before the text or a line before the
    first."""
    with pytest.raises(ValueError):
        TextRange(char_start=-1, char_end=3)
    with pytest.raises(ValueError):
        TextRange(char_start=0, char_end=3, line_start=0, line_end=1)
    assert TextRange(char_start=0, char_end=3).line_start is None


def test_an_origin_s_unknown_time_is_an_empty_string() -> None:
    """Fails when `synced_at` defaults to null: a released decoder types it a string."""
    assert SyncedFrom(name="notes").model_dump()["synced_at"] == ""
