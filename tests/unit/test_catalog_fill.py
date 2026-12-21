"""The catalogue's entry order, its pages under a room in characters, and its cursor
(`server.knowledge.domain.catalog_fill`): every entry once, in order, whatever the room."""

from __future__ import annotations

import base64
import dataclasses
import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from server.core import cursor_envelope
from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorVersionUnknownError,
)
from server.knowledge.domain import catalog_fill
from server.knowledge.domain.catalog_fill import (
    PHASES,
    CatalogPosition,
    Entry,
    PageTooSmall,
    card_sort_key,
    decode_position,
    encode_position,
    entries_digest,
    fill,
    item_sort_key,
    pending_sort_key,
    pushed_sort_key,
    resumable,
    summary_sort_key,
)

_GENERATED = settings(max_examples=300, derandomize=True, database=None, deadline=None)
DIGEST = "d" * 64
NS, OTHER = 0, 1
HEADER = 7  # what each test card's header adds, less than any test card


def _size(entry: Entry) -> int:
    """Each test entry's value is the characters it adds."""
    return int(entry.value)


def _header(entry: Entry) -> int:
    return HEADER


def _fill(entries: list[Entry], *, measure: Any = _size, **kw: Any) -> catalog_fill.FillResult:
    return fill(entries, measure=measure, header=_header, **kw)


def _card(ns: int, name: str, size: int = 10, kind: str = "source") -> Entry:
    return Entry("cards", card_sort_key(ns, kind, name), size, (str(ns), kind, name))


def _item(
    card: Entry, key: str, documents: int, size: int = 10, *, described: bool = False
) -> Entry:
    assert card.card is not None
    ns = int(card.card[0])
    phase = "described" if described else "undescribed"
    return Entry(phase, item_sort_key(documents, ns, 0, card.card[2], key), size, card.card)


def _mixed() -> list[Entry]:
    chat, wiki = _card(NS, "chat"), _card(NS, "wiki")
    repo = _card(NS, "repo:0123456789", kind="repository_set")
    other = _card(OTHER, "drive")
    return [
        Entry("pushed", pushed_sort_key(NS, 5, 1_000, "archive:old"), 10),
        Entry("pushed", pushed_sort_key(NS, 5, 2_000, "archive:chat"), 10),
        Entry("summary", summary_sort_key(NS, "chat"), 10),
        _item(chat, "channel:a", 3),
        _item(wiki, "page:1", 9),
        _item(chat, "channel:b", 1, described=True),
        Entry("pending", pending_sort_key(None, NS, 0, "chat", "channel:w"), 10, chat.card),
        Entry("pending", pending_sort_key(1_000, NS, 0, "chat", "channel:v"), 10, chat.card),
        other,
        repo,
        wiki,
        chat,
    ]


def _names(entries: list[Entry]) -> list[tuple[str, Any]]:
    return [(e.phase, e.key[-1]) for e in entries]


def test_the_entries_come_in_the_fixed_order_of_the_six_phases() -> None:
    page = _fill(_mixed(), room=None, start=None, most=100)
    assert _names(page.kept) == [
        ("cards", "chat"),
        ("cards", "wiki"),
        ("cards", "repo:0123456789"),
        ("cards", "drive"),
        ("pending", "channel:v"),  # the longest waiting first, an unknown start last
        ("pending", "channel:w"),
        ("described", "channel:b"),
        ("undescribed", "page:1"),  # the most documents first
        ("undescribed", "channel:a"),
        ("summary", "chat"),
        ("pushed", "archive:chat"),  # the newest first
        ("pushed", "archive:old"),
    ]
    assert [p[0] for p in (e.place for e in page.kept)] == sorted(
        p[0] for p in (e.place for e in page.kept)
    )
    assert {e.phase for e in page.kept} == set(PHASES)
    assert (page.next_at, page.remaining) == (None, 0)


def test_no_room_measures_nothing_and_ends_the_answer() -> None:
    def never(entry: Entry) -> int:
        raise AssertionError("measured")

    page = _fill(_mixed(), room=None, start=None, most=100, measure=never)
    assert len(page.kept) == 12 and page.next_at is None


def test_a_room_of_k_entries_keeps_k_and_the_next_page_starts_after_them() -> None:
    entries = _mixed()
    first = _fill(entries, room=4 * 10, start=None, most=100)
    assert _names(first.kept) == [
        ("cards", "chat"),
        ("cards", "wiki"),
        ("cards", "repo:0123456789"),
        ("cards", "drive"),
    ]
    assert first.next_at == first.kept[-1].place and first.remaining == 8
    second = _fill(entries, room=10 + HEADER, start=first.next_at, most=100)
    # The chat card was served on the first page: its header is paid for on this one.
    assert _names(second.kept) == [("pending", "channel:v")]
    assert second.next_at == second.kept[-1].place


def test_a_card_served_on_the_page_is_paid_once() -> None:
    chat = _card(NS, "chat")
    entries = [chat, _item(chat, "channel:a", 2), _item(chat, "channel:b", 1)]
    page = _fill(entries, room=30, start=None, most=100)
    assert len(page.kept) == 3 and page.next_at is None
    later = _fill(entries, room=10 + HEADER, start=chat.place, most=100)
    assert _names(later.kept) == [("undescribed", "channel:a")]  # header paid, then one item
    assert later.remaining == 1


def test_an_oversize_entry_ends_the_page_and_is_never_skipped() -> None:
    small, big, after = (
        Entry("summary", summary_sort_key(NS, name), size)
        for name, size in (("a", 5), ("b", 50), ("c", 5))
    )
    page = _fill([small, big, after], room=20, start=None, most=100)
    assert page.kept == [small] and page.next_at == small.place and page.remaining == 2


def test_a_room_that_holds_not_the_first_entry_refuses_with_its_size() -> None:
    chat = _card(NS, "chat")
    item = _item(chat, "channel:a", 1, size=40)
    with pytest.raises(PageTooSmall) as caught:
        _fill([chat, item], room=30, start=chat.place, most=100)
    assert caught.value.least == 40 + HEADER
    assert _fill([chat], room=0, start=chat.place, most=100).kept == []


def test_the_entries_bound_ends_a_page() -> None:
    page = _fill(_mixed(), room=None, start=None, most=3)
    assert len(page.kept) == 3 and page.remaining == 9 and page.next_at == page.kept[-1].place


def test_the_digest_names_the_entries_and_their_order_not_their_input_order() -> None:
    entries = _mixed()
    assert entries_digest(entries) == entries_digest(list(reversed(entries)))
    assert entries_digest(entries) != entries_digest(entries[1:])
    assert len(entries_digest(entries)) == catalog_fill.DIGEST_CHARS


def test_the_digest_names_what_a_card_edit_changes_of_an_entry() -> None:
    """An entry whose version changed, in its place, changes the digest: a card edited
    between two pages makes the later one say the answer changed."""
    entries = _mixed()
    edited = [
        dataclasses.replace(e, version="edited") if e.phase == "cards" else e for e in entries
    ]
    assert entries_digest(edited) != entries_digest(entries)
    assert [e.place for e in edited] == [e.place for e in entries]


def _position(phase: str = "undescribed") -> CatalogPosition:
    key = item_sort_key(3, NS, 0, "chat", "channel:a")
    return CatalogPosition(PHASES.index(phase), key, 1_700_000_000_000, "a" * 32)


def test_a_cursor_names_its_position_back() -> None:
    position = _position()
    cursor = encode_position(position, DIGEST)
    assert decode_position(cursor, DIGEST) == position
    assert len(cursor) <= catalog_fill.longest_cursor(
        [Entry("undescribed", position.key, 1)], position.at_ms, position.generations
    )


def _pushed(tag: str) -> Entry:
    return Entry("pushed", pushed_sort_key(NS, 1000, 1_700_000_000_000, tag), 1)


def test_a_page_may_end_at_an_entry_whose_key_a_cursor_names() -> None:
    """A pushed set's tag of 1,025 characters is named by a cursor that reads back; one of
    4,000 is not, so it is never served; and the longest text that is not measured, all of
    it escaped in JSON, beside the longest numbers a key holds, still fits a cursor."""
    long = _pushed("archive:" + "x" * 1017)
    assert len(long.key[-1]) == 1025 and resumable(long)
    position = CatalogPosition(PHASES.index("pushed"), long.key, 1_700_000_000_000, "a" * 32)
    assert decode_position(encode_position(position, DIGEST), DIGEST) == position
    assert not resumable(_pushed("archive:" + "x" * 4000))
    short = "\x01" * catalog_fill._SHORT_TEXT
    widest = (-(2**63) + 1,) * 4 + (short,)
    position = CatalogPosition(len(PHASES) - 1, widest, catalog_fill._LATEST_MS, "a" * 32)
    assert len(encode_position(position, DIGEST)) <= catalog_fill.MAX_CURSOR_CHARS
    assert resumable(Entry("pushed", widest, 1))


def test_the_longest_cursor_is_measured_in_bytes() -> None:
    """A tag of 150 characters outside ASCII, 450 bytes of UTF-8, makes a longer cursor
    than one of 300 ASCII characters, so the page keeps room for the longer."""
    wide, narrow = _pushed("\u6587" * 150), _pushed("x" * 300)
    at, generations = 1_700_000_000_000, "a" * 32

    def cursor(e: Entry) -> str:
        return encode_position(
            CatalogPosition(PHASES.index("pushed"), e.key, at, generations), DIGEST
        )

    assert len(cursor(wide)) > len(cursor(narrow)) + 100
    assert len(cursor(wide)) <= catalog_fill.longest_cursor([narrow, wide], at, generations)


def _forged(fields: dict[str, Any]) -> str:
    body = {"v": 1, "f": DIGEST, **fields}
    raw = json.dumps(body, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


GOOD = {"ph": 3, "k": [-3, 0, 0, "chat", "channel:a"], "t": 5, "g": "a" * 32}


@pytest.mark.parametrize(
    "fields",
    [
        {k: v for k, v in GOOD.items() if k != "g"},  # a field missing
        {**GOOD, "x": 1},  # a field too many
        {**GOOD, "ph": len(PHASES)},  # no such phase
        {**GOOD, "ph": True},
        {**GOOD, "k": "chat"},  # a key that is not a list
        {**GOOD, "k": []},
        {**GOOD, "k": [-3, 0, "chat", "channel:a"]},  # another phase's shape
        {**GOOD, "ph": 0},  # a card's phase with an item's key
        {**GOOD, "k": [-3, 0, 0, "chat", 7]},
        {**GOOD, "k": [-3.5, 0, 0, "chat", "channel:a"]},
        {**GOOD, "t": -1},
        {**GOOD, "t": catalog_fill._LATEST_MS + 1},  # past what a DateTime64(3) holds
        {**GOOD, "t": 2**53},  # past what a datetime holds
        {**GOOD, "g": "not a digest"},
    ],
)
def test_a_forged_cursor_is_refused_as_naming_no_position(fields: dict[str, Any]) -> None:
    with pytest.raises(CursorInvalidError, match="a phase, a sort key, a time and a generation"):
        decode_position(_forged(fields), DIGEST)


def test_a_cursor_of_other_filters_or_another_version_is_refused() -> None:
    cursor = encode_position(_position(), DIGEST)
    with pytest.raises(CursorFiltersChangedError):
        decode_position(cursor, "e" * 64)
    old = _forged({**GOOD, "v": 9})
    with pytest.raises(CursorVersionUnknownError):
        decode_position(old, DIGEST)
    with pytest.raises(CursorInvalidError):
        decode_position("x" * (catalog_fill.MAX_CURSOR_CHARS + 1), DIGEST)
    assert cursor_envelope.VERSION == 1


_ENTRIES = st.lists(
    st.tuples(
        st.sampled_from(PHASES),
        st.integers(0, 2),  # the namespace
        st.integers(0, 3),  # the card
        st.integers(0, 40),  # the item, the line or the set
        st.integers(-5, 5),  # its documents or its time
        st.integers(1, 60),  # its characters
    ),
    max_size=40,
)


def _entries(drawn: list[tuple[str, int, int, int, int, int]]) -> list[Entry]:
    """One card entry for each card an item or a waiting channel names, and every entry
    once by its key."""
    out: dict[tuple[str, tuple[Any, ...]], Entry] = {}
    for phase, ns, c, n, x, size in drawn:
        card = (str(ns), "source", f"c{c}")
        head = Entry("cards", card_sort_key(ns, "source", f"c{c}"), size, card)
        if phase == "cards":
            entry = head
        elif phase == "pending":
            entry = Entry(
                phase, pending_sort_key(x if x >= 0 else None, ns, 0, f"c{c}", f"i{n}"), size, card
            )
        elif phase in ("described", "undescribed"):
            entry = Entry(phase, item_sort_key(x, ns, 0, f"c{c}", f"i{n}"), size, card)
        elif phase == "summary":
            entry = Entry(phase, summary_sort_key(ns, f"c{n}"), size)
        else:
            entry = Entry(phase, pushed_sort_key(ns, x, x, f"t{n}"), size)
        out.setdefault((entry.phase, entry.key), entry)
        if entry.card is not None:
            out.setdefault(("cards", head.key), Entry("cards", head.key, 7, card))
    return list(out.values())


@_GENERATED
@given(_ENTRIES, st.integers(1, 5), st.integers(1, 50))
def test_following_the_pages_to_the_end_serves_every_entry_once_in_order(
    drawn: list[tuple[str, int, int, int, int, int]], scale: int, most: int
) -> None:
    entries = _entries(drawn)
    largest = max((_size(e) for e in entries), default=1)
    room = scale * 2 * largest + HEADER  # any entry with its card's header fits
    served: list[Entry] = []
    start = None
    for _ in range(len(entries) + 1):
        page = _fill(entries, room=room, start=start, most=most)
        cards = {e.card for e in page.kept if e.phase == "cards"}
        copies = {e.card for e in page.kept if e.phase != "cards" and e.card is not None} - cards
        cost = sum(_size(e) for e in page.kept) + HEADER * len(copies)
        assert cost <= room
        assert page.kept or not entries
        served += page.kept
        if page.next_at is None:
            break
        start = page.next_at
    assert served == sorted(entries, key=lambda e: e.place)
    assert len({e.place for e in served}) == len(served)
