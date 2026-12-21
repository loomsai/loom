"""A search hit of a meeting or chat names the author of each passage it cites
(`locator.authors`): who said it, when, and the message's own link, up to
`knowledge_hit_authors_max`, with how many there are."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import discussion_hits
from server.knowledge.domain.discussion import UNKNOWN_AUTHOR, Turn, TurnMap, authors_of
from server.settings import settings

WHEN = datetime(2031, 5, 6, 9, 0, tzinfo=UTC)
LINK = "https://chat.example.com/archives/C1/p{n}"


def _turn(n: int, speaker: str, *, width: int = 10, **over: Any) -> Turn:
    fields: dict[str, Any] = {
        "turn_id": n,
        "speaker": speaker,
        "speaker_ref": -1,
        "offset_start_ms": None,
        "offset_end_ms": None,
        "said_at": WHEN + timedelta(minutes=n),
        "char_start": (n - 1) * width,
        "char_end": n * width,
        "permalink": LINK.format(n=n),
        "asr_confidence": None,
    }
    return Turn(**(fields | over))


def _map(turns: list[Turn]) -> TurnMap:
    return TurnMap(
        kind="chat",
        item_type="thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
        recording_files=0,
    )


def _hit(start: int, length: int) -> _SearchHit:
    hit = _SearchHit(
        source_uri="chat://c/1",
        chunk_idx=0,
        content="x" * length,
        tags=[],
        distance=0.1,
        similarity=0.9,
        namespace="team",
        revision=2,
        locator={"lines": "1-3"},
    )
    hit._char_start = start
    hit._discussion_kind = "chat"
    return hit


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> dict[Any, TurnMap]:
    """The turn maps the one keyed read finds."""
    held: dict[Any, TurnMap] = {}

    async def turn_maps_many(org: str, keys: Any, **_: Any) -> Any:
        return {k: held[k] for k in keys if k in held}

    async def page_rows(org: str, keys: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(discussion_hits.discussion_turns, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(discussion_hits.hit_documents, "page_rows", page_rows)
    return held


def _attach(hits: list[_SearchHit]) -> None:
    asyncio.run(discussion_hits.attach_discussion("acme", hits, include_turns=False, narrow=False))


def test_twenty_five_cited_turns_list_the_cap_and_count_them_all(
    maps: dict[Any, TurnMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit lists more authors than the cap, loses the count of the rest, or
    drops the locator it already had."""
    monkeypatch.setattr(settings, "knowledge_hit_authors_max", 20)
    maps["team", "chat://c/1", 2] = _map([_turn(n, f"Member {n}") for n in range(1, 26)])
    hit = _hit(0, 250)
    _attach([hit])
    assert hit.locator is not None
    assert len(hit.locator["authors"]) == 20 and hit.locator["authors_total"] == 25
    assert hit.locator["authors"][0] == {
        "name": "Member 1",
        "at": (WHEN + timedelta(minutes=1)).isoformat(),
        "permalink": LINK.format(n=1),
    }
    assert hit.locator["lines"] == "1-3"


def test_authors_are_the_cited_passages_only(maps: dict[Any, TurnMap]) -> None:
    """Fails when a hit names an author of a passage outside its own text."""
    maps["team", "chat://c/1", 2] = _map([_turn(n, f"Member {n}") for n in range(1, 6)])
    hit = _hit(20, 15)  # turns 3 and 4
    _attach([hit])
    assert hit.locator is not None
    assert [a["name"] for a in hit.locator["authors"]] == ["Member 3", "Member 4"]
    assert hit.locator["authors_total"] == 2


def test_a_hit_with_no_place_or_no_map_names_no_author(maps: dict[Any, TurnMap]) -> None:
    """Fails when a chunk that records no place, or a revision with no turn map, is
    served authors it may not have."""
    maps["team", "chat://c/1", 2] = _map([_turn(1, "Member 1")])
    unplaced = _hit(-1, 10)
    _attach([unplaced])
    assert unplaced.locator == {"lines": "1-3"}
    maps.clear()
    unmapped = _hit(0, 10)
    _attach([unmapped])
    assert unmapped.locator == {"lines": "1-3"}


def test_a_speakerless_turn_is_unknown_and_its_missing_link_null() -> None:
    """Fails when a passage with no speaker label gets a guessed name, or a turn with no
    link or time is served an empty string for them."""
    authors, total = authors_of([_turn(1, "", permalink="", said_at=None)], 20)
    assert total == 1
    assert [a.model_dump() for a in authors] == [
        {"name": UNKNOWN_AUTHOR, "at": None, "permalink": None}
    ]


def test_chat_permalinks_are_carried() -> None:
    """Fails when a chat message's own link is dropped."""
    authors, _ = authors_of([_turn(1, "Member 1"), _turn(2, "Member 2")], 20)
    assert [a.permalink for a in authors] == [LINK.format(n=1), LINK.format(n=2)]


def test_an_epoch_time_reads_null() -> None:
    """Fails when a turn stamped with the epoch (an unknown time sent as 0) is served as
    a date."""
    (author,), _ = authors_of([_turn(1, "Member 1", said_at=datetime(1970, 1, 1, tzinfo=UTC))], 5)
    assert author.at is None
