"""The conflicts API returns stored, signed capture provenance to reviewers, and leaves
out a row whose listed version was gone before its value was read."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_conflicts import ConflictsListInput, ConflictsListOutput
from server.memory.app import conflicts_ops
from server.memory.store import conflicts as conflicts_repo


def _located(version: int, value: str | None, sensitivity: str = "") -> dict[str, Any]:
    """One row as the store returns it: `value` None for a high row and for a row its
    fetch did not return."""
    return {
        "memory_id": f"m{version}",
        "memory_key": f"decision/{version}",
        "memory_type": "fact",
        "value": value,
        "version": version,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "conflict_with": [],
        "sensitivity": sensitivity,
        "capture_origin": "",
    }


async def _listed(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], limit: int
) -> ConflictsListOutput:
    """`conflicts.list` with `limit` over a store that located `rows`, newest first."""
    monkeypatch.setattr(conflicts_ops, "request_scope", lambda: WHOLE_NAMESPACE)

    async def list_conflicted(*_args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        assert kwargs["limit"] == limit + 1
        return rows[: kwargs["limit"]]

    monkeypatch.setattr(conflicts_repo, "list_conflicted", list_conflicted)
    return await conflicts_ops.handle_conflicts_list(
        ConflictsListInput(org="o", namespace="n", limit=limit)
    )


@pytest.mark.asyncio
async def test_conflicts_list_projects_persisted_capture_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conflicts_ops, "request_scope", lambda: WHOLE_NAMESPACE)

    async def list_conflicted(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_id": "m1",
                "memory_key": "decision",
                "memory_type": "fact",
                "value": '"the build is green"',
                "version": 7,
                "pinned": False,
                "created_at": datetime(2026, 1, 1),
                "conflict_with": ["m2"],
                "sensitivity": "",
                "capture_origin": "claude-code",
            }
        ]

    monkeypatch.setattr(conflicts_repo, "list_conflicted", list_conflicted)
    output = await conflicts_ops.handle_conflicts_list(ConflictsListInput(org="o", namespace="n"))

    assert output.rows[0].capture_origin == "claude-code"


@pytest.mark.asyncio
async def test_a_row_says_when_the_read_scope_left_out_a_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hidden = {**_located(5, '"the build is red"'), "conflict_with_hidden": True}
    output = await _listed(monkeypatch, [hidden, _located(4, '"the build is green"')], limit=5)
    assert [r.conflict_with_hidden for r in output.rows] == [True, False]


@pytest.mark.asyncio
async def test_a_row_whose_value_was_not_read_is_left_out_and_the_rest_keep_their_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the unread row is served with a null value and an empty hash, which is
    how a high row reads. A stored empty value was read: its row is served."""
    out = await _listed(
        monkeypatch, [_located(30, '"a"'), _located(20, None), _located(10, "")], limit=5
    )
    assert [(r.version, r.value) for r in out.rows] == [(30, "a"), (10, None)]
    assert out.next_before_version is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "served"),
    [
        (('"a"', None), [30]),  # the last row of the cut page is the one left out
        ((None, None), []),  # every row of the cut page is left out
    ],
)
async def test_the_cursor_is_the_last_located_version_whichever_rows_are_served(
    monkeypatch: pytest.MonkeyPatch, values: tuple[str | None, str | None], served: list[int]
) -> None:
    """Three rows located for a page of two. Fails when the cursor is taken from the
    served rows: it would name version 30, so the next page lists row 20 again, or be
    null on a page with more rows behind it, so the pager stops short."""
    first, second = values
    out = await _listed(
        monkeypatch, [_located(30, first), _located(20, second), _located(10, '"c"')], limit=2
    )
    assert [r.version for r in out.rows] == served
    assert out.next_before_version == 20


@pytest.mark.asyncio
async def test_a_high_row_keeps_its_place_with_a_null_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A high row's value is never fetched: it is listed for review as before."""
    out = await _listed(monkeypatch, [_located(30, None, "high"), _located(20, '"b"')], limit=5)
    assert [(r.version, r.value, r.content_sha256, r.sensitivity) for r in out.rows][0] == (
        30,
        None,
        "",
        "high",
    )
    assert [r.version for r in out.rows] == [30, 20]
