"""The cursors of the agent-use reads that page: the keyset cursor of
`code.agent_sessions` and the offset cursor of `code.session_timeline`, what each carries
back, what it is bound to, and each way a cursor is refused before it is read as a
position."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.domain import agent_use_cursor as cur
from server.code.domain.session_timeline import STEP_CAP
from server.core import cursor_envelope
from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorVersionUnknownError,
)

FILTERS = {
    "org": "acme",
    "namespace": "code-api",
    "branch": "",
    "repo_group": "",
    "since_days": 28,
    "client": "",
}
POSITION = cur.Keyset(
    at=datetime(2026, 12, 10, 9, 30, 15, 123000, tzinfo=UTC),
    sid="sess-1",
    until=datetime(2026, 12, 13, 8, 0, tzinfo=UTC),
)


def _raw(fields: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(fields).encode()).decode().rstrip("=")


def _fields(cursor: str) -> dict[str, Any]:
    return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


def test_a_cursor_reads_back_its_position_to_the_millisecond() -> None:
    cursor = cur.encode_keyset(POSITION, FILTERS)
    assert cur.decode_keyset(cursor, FILTERS) == POSITION
    assert "=" not in cursor and "+" not in cursor and "/" not in cursor
    # A naive time from ClickHouse reads as UTC.
    naive = cur.Keyset(POSITION.at.replace(tzinfo=None), "s", POSITION.until.replace(tzinfo=None))
    assert cur.decode_keyset(cur.encode_keyset(naive, FILTERS), FILTERS).at == POSITION.at
    # The last millisecond a DateTime64(3) holds is a position; the next one is none.
    last = cur.Keyset(datetime(2299, 12, 31, 23, 59, 59, 999000, tzinfo=UTC), "s", POSITION.until)
    assert cur.decode_keyset(cur.encode_keyset(last, FILTERS), FILTERS) == last
    past = {**_fields(cur.encode_keyset(last, FILTERS)), "at": cur._LAST_MS + 1}
    with pytest.raises(CursorInvalidError, match="does not name a position"):
        cur.decode_keyset(_raw(past), FILTERS)


def test_the_digest_reads_lists_as_sets_and_holds_no_filter_value() -> None:
    with_list = {**FILTERS, "clients": ["codex", "claude-code"]}
    cursor = cur.encode_keyset(POSITION, with_list)
    assert cur.decode_keyset(cursor, {**FILTERS, "clients": ["claude-code", "codex"]})
    assert "code-api" not in json.dumps(_fields(cursor))


@pytest.mark.parametrize(
    "changed",
    [
        {"namespace": "code-web"},
        {"branch": "code-api-rel"},
        {"since_days": 7},
        {"client": "codex"},
        {"org": "other"},
    ],
)
def test_a_cursor_sent_with_other_filters_is_refused(changed: dict[str, Any]) -> None:
    cursor = cur.encode_keyset(POSITION, FILTERS)
    with pytest.raises(CursorFiltersChangedError, match="Send the filters the cursor was made"):
        cur.decode_keyset(cursor, {**FILTERS, **changed})


def test_a_text_over_4096_characters_is_refused_before_it_is_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*a: object, **kw: object) -> bytes:
        raise AssertionError("decoded")

    monkeypatch.setattr(cursor_envelope.base64, "b64decode", never)
    with pytest.raises(CursorInvalidError, match="too long"):
        cur.decode_keyset("e" * (cur.MAX_CURSOR_CHARS + 1), FILTERS)


@pytest.mark.parametrize(
    "cursor",
    [
        "not base64!",
        _raw([1, 2])[:-1] + "@",
        base64.urlsafe_b64encode(b"\xff\xfe").decode(),
        _raw([1, 2]),  # JSON, not an object
    ],
)
def test_a_text_that_is_no_cursor_is_refused(cursor: str) -> None:
    with pytest.raises(CursorInvalidError, match="Start again without a cursor"):
        cur.decode_keyset(cursor, FILTERS)


def test_a_cursor_of_another_version_names_it() -> None:
    fields = _fields(cur.encode_keyset(POSITION, FILTERS))
    with pytest.raises(CursorVersionUnknownError, match="version 2"):
        cur.decode_keyset(_raw({**fields, "v": 2}), FILTERS)


@pytest.mark.parametrize(
    "edit",
    [
        {"at": -1},
        {"at": "1765359015123"},
        {"at": True},
        {"at": 10**15},
        {"sid": 7},
        {"until": None},
        {"f": 1},
        {"v": True},
        {"extra": 1},
    ],
)
def test_a_cursor_that_names_no_position_is_refused(edit: dict[str, Any]) -> None:
    fields = _fields(cur.encode_keyset(POSITION, FILTERS))
    with pytest.raises(CursorInvalidError, match="does not name a position"):
        cur.decode_keyset(_raw({**fields, **edit}), FILTERS)


TIMELINE_FILTERS = {
    "org": "acme",
    "session_id": "sess-1",
    "run_id": "",
    "client": "",
    "since_hours": 720,
    "compare_with": "",
}
STEP = cur.Offset(offset=200, until=datetime(2026, 12, 13, 8, 0, 5, tzinfo=UTC))


def test_an_offset_cursor_reads_back_its_step_and_the_end_of_page_1s_window() -> None:
    cursor = cur.encode_offset(STEP, TIMELINE_FILTERS)
    assert cur.decode_offset(cursor, TIMELINE_FILTERS) == STEP
    assert _fields(cursor) == {
        "v": 1,
        "o": 200,
        "until": cur._ms(STEP.until),
        "f": _fields(cursor)["f"],
    }


@pytest.mark.parametrize(
    "changed",
    [
        {"session_id": "sess-2"},
        {"run_id": "run-1"},
        {"client": "codex"},
        {"since_hours": 24},
        {"compare_with": "sess-3"},
        {"org": "other"},
    ],
)
def test_an_offset_cursor_sent_with_other_filters_is_refused(changed: dict[str, Any]) -> None:
    cursor = cur.encode_offset(STEP, TIMELINE_FILTERS)
    with pytest.raises(CursorFiltersChangedError):
        cur.decode_offset(cursor, {**TIMELINE_FILTERS, **changed})


@pytest.mark.parametrize(
    "edit",
    [{"o": -1}, {"o": STEP_CAP + 1}, {"o": "200"}, {"o": True}, {"o": 1.5}, {"o": None}],
)
def test_an_offset_cursor_that_names_no_step_is_refused(edit: dict[str, Any]) -> None:
    fields = _fields(cur.encode_offset(STEP, TIMELINE_FILTERS))
    with pytest.raises(CursorInvalidError, match="does not name a position"):
        cur.decode_offset(_raw({**fields, **edit}), TIMELINE_FILTERS)


def test_neither_cursor_is_read_as_the_other() -> None:
    keyset = cur.encode_keyset(POSITION, TIMELINE_FILTERS)
    with pytest.raises(CursorInvalidError, match="does not name a position"):
        cur.decode_offset(keyset, TIMELINE_FILTERS)
    offset = cur.encode_offset(STEP, FILTERS)
    with pytest.raises(CursorInvalidError, match="does not name a position"):
        cur.decode_keyset(offset, FILTERS)
