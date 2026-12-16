"""`entity.history`'s cursor (`server.memory.domain.entity_history_cursor`) and the
field rules that decide which lists a call answers."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from server.core.cursor_envelope import filters_digest, pack
from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    ValidationError,
)
from server.memory.api.models_entity import EntityHistoryInput, NameMatch
from server.memory.app import entity_history
from server.memory.domain import entity_history_cursor as cursors

_ID = str(uuid.uuid4())
_DIGEST = filters_digest({"org": "acme", "namespace": "home", "only": None})


def test_each_list_continues_from_its_own_position() -> None:
    positions = {
        "decisions": ("billing", _ID),
        "automatic_joins": ("m-end", 0.93, "payment"),
        "upgrade_separated": ("issue-123", _ID),
    }
    cursor = cursors.encode(positions, _DIGEST)
    assert cursor is not None
    assert cursors.decode(cursor, _DIGEST, by_entity=False) == positions
    by_entity = cursors.encode({"decisions": (1_767_225_600_000, _ID)}, _DIGEST)
    assert by_entity is not None
    assert cursors.decode(by_entity, _DIGEST, by_entity=True) == {
        "decisions": (1_767_225_600_000, _ID)
    }
    # no list has more: no cursor
    assert cursors.encode({}, _DIGEST) is None


def test_a_cursor_made_under_other_filters_is_refused() -> None:
    cursor = cursors.encode({"decisions": ("billing", _ID)}, _DIGEST)
    assert cursor is not None
    other = filters_digest({"org": "acme", "namespace": "home", "only": "decisions"})
    with pytest.raises(CursorFiltersChangedError):
        cursors.decode(cursor, other, by_entity=False)


@pytest.mark.parametrize(
    "lists",
    [
        {},
        {"matches": ["billing", _ID]},
        {"decisions": ["billing", "not-a-uuid"]},
        {"decisions": [True, _ID]},
        {"automatic_joins": ["", "0.9", "payment"]},
        {"upgrade_separated": [3, _ID]},
        ["decisions"],
    ],
)
def test_a_cursor_of_another_shape_is_invalid(lists: Any) -> None:
    with pytest.raises(CursorInvalidError):
        cursors.decode(pack({"lists": lists}, _DIGEST), _DIGEST, by_entity=False)


def test_a_decisions_position_of_the_other_mode_is_invalid() -> None:
    by_name = cursors.encode({"decisions": ("billing", _ID)}, _DIGEST)
    assert by_name is not None
    with pytest.raises(CursorInvalidError):
        cursors.decode(by_name, _DIGEST, by_entity=True)


def _history(**fields: Any) -> Any:
    return asyncio.run(
        entity_history.handle_entity_history(
            EntityHistoryInput(org="acme", namespace="home", **fields)
        )
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"entity": "billing", "prefix": "bi"},
        {"entity": "billing", "only": "decisions"},
        {"only": "matches"},
        {"prefix": "bi", "only": "matches", "decided_by": "person"},
        {"prefix": "bi", "only": "automatic_joins"},
        {"only": "automatic_joins", "decided_by": "person"},
    ],
)
def test_field_combinations_no_list_answers_are_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as refused:
        _history(**fields)
    assert refused.value.extra["reason"] == "field_not_allowed"


def test_only_matches_runs_no_list_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> Any:
        raise AssertionError("a list statement ran")

    for read in ("history_page", "history_counts", "joins_window_end", "joins_page"):
        monkeypatch.setattr(entity_history.store, read, fails)
    monkeypatch.setattr(entity_history.identity_app, "decisions_in_window", fails)

    async def matches(_ch: Any, _input: Any, prefix: str | None) -> list[NameMatch]:
        assert prefix == "billing"
        return [NameMatch(name="billing-svc", display_name="billing-svc")]

    monkeypatch.setattr(entity_history, "_matches", matches)
    monkeypatch.setattr(entity_history, "get_client", lambda: None)
    out = _history(prefix="Billing", only="matches")
    assert [m.name for m in out.matches] == ["billing-svc"]
    assert out.decisions == [] and out.automatic_joins is None
    assert out.upgrade_separated is None and out.next_cursor is None
