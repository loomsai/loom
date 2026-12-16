"""The Python SDK's `MemoryClient.apply` writes by the rows a preview answered.

These tests fail when `rows_of` keeps a row the preview refused, sends a version as a
number (a nanosecond version is above 2^53), builds rows from a preview that carries no
version, or when `apply` sends `rows` anywhere but `target.rows`.
"""

from __future__ import annotations

from typing import Any

import pytest
from loom import Agent
from loom.memory import MemoryClient

from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput

_BIG = 2**53 + 1
PREVIEW: dict[str, Any] = MemoryApplyOutput(
    action="delete",
    dry_run=True,
    target="filter",
    matched=3,
    would_apply=2,
    refused=1,
    rows=[
        {"memory_key": "note/a", "status": "would_apply", "version": _BIG},
        {"memory_key": "note/locked", "status": "refused", "version": 11, "detail": "locked"},
        {"memory_key": "note/b", "status": "would_apply", "version": 12},
    ],
).model_dump(mode="json")


def test_rows_of_keeps_the_rows_that_would_apply_with_their_versions_as_text() -> None:
    assert MemoryClient.rows_of(PREVIEW) == [
        {"memory_key": "note/a", "version": str(_BIG)},
        {"memory_key": "note/b", "version": "12"},
    ]
    assert MemoryClient.rows_of({"rows": []}) == [] and MemoryClient.rows_of({}) == []


def test_rows_of_refuses_a_preview_without_versions() -> None:
    """A server one release behind answers rows with no `version_text`: the helper
    raises instead of building rows the server would refuse, or rows from a rounded
    number."""
    versionless = {
        "rows": [
            {name: value for name, value in row.items() if name != "version_text"}
            for row in PREVIEW["rows"]
        ]
    }
    with pytest.raises(ValueError, match="cannot apply a reviewed preview"):
        MemoryClient.rows_of(versionless)
    # A row that would not apply needs no version.
    assert MemoryClient.rows_of({"rows": [{"memory_key": "k", "status": "refused"}]}) == []


@pytest.mark.asyncio
async def test_apply_sends_rows_as_the_target() -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    class _T:
        async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            posts.append((path, dict(payload)))
            return {}

    agent = Agent("o", "n", "a", api_key="k")
    agent.transport = _T()  # type: ignore[assignment]
    await MemoryClient(agent).apply(
        "expire",
        reason="old notes",
        rows=MemoryClient.rows_of(PREVIEW),
        dry_run=False,
        expire={"ttl_seconds": 60},
    )
    [(path, sent)] = posts
    assert path == "/v1/memory.apply"
    assert sent["target"] == {
        "rows": [
            {"memory_key": "note/a", "version": str(_BIG)},
            {"memory_key": "note/b", "version": "12"},
        ]
    }
    assert sent["dry_run"] is False and "limit" not in sent
    # The body is one the op accepts, and the version reads back exact.
    accepted = MemoryApplyInput.model_validate(sent)
    assert accepted.target.rows is not None and accepted.target.rows[0].version == _BIG
