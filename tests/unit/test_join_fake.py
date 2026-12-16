"""The join fake answers the directory row and the admins, records the rows written, and
answers the stored spellings from the grant lookup a test sets."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.grants import GrantState
from tests.unit.join_fake import directory_row, wire_join


@pytest.mark.asyncio
async def test_the_join_fake_plays_the_join_s_reads_and_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.auth.aliases as aliases
    import server.identity.app.namespace as registry
    from server.identity.store import grants as grants_repo

    row = directory_row(join_policy="approval")
    assert row == {
        "visibility": "private",
        "active": True,
        "requires_approval": False,
        "kind": "code",
        "join_policy": "approval",
    }
    ch = wire_join(monkeypatch, row)
    ch.admins = ["ann"]
    assert await ch.query_one("SELECT …") == row
    assert await ch.query_all("SELECT …") == [{"subject": "ann"}]
    assert registry.resolve_subject() == "alice"
    assert await aliases.verified_spellings("o", "alice") == ["alice"]
    spellings = ["alice", "alice@x.com"]
    assert await grants_repo.stored_spellings("o", "ns", spellings) == []

    async def _held(*_: Any, **__: Any) -> GrantState:
        return GrantState.from_row({"role": "viewer", "status": "active", "granted_by": "ops"})

    monkeypatch.setattr(grants_repo, "find_any_grant", _held)
    assert await grants_repo.stored_spellings("o", "ns", spellings) == spellings
    await grants_repo.insert_row({"subject": "alice"})
    assert ch.inserted == [{"subject": "alice"}]
