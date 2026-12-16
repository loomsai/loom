"""An orphan memory's reconciled embedding row keeps the memory's
`invalid_at` and current attestation: a default there would serve a
superseded fact as current and drop an attested row's trust."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.domain.repair_walk import KeySlice
from server.memory.store.sweeps import find_memories_without_embedding_rows, find_orphans_in_slice


class _CH:
    def __init__(self) -> None:
        self.sql: list[str] = []
        key = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
        self.returns: list[list[dict[str, Any]]] = [[{**key, "memory_key": "k"}], []]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sql.append(sql)
        return self.returns.pop(0) if self.returns else []


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["window", "slice"])
async def test_the_reconcile_select_carries_invalid_at_and_verified(form: str) -> None:
    ch = _CH()
    if form == "window":
        await find_memories_without_embedding_rows(
            batch_size=10, embedding_model="m", since_seconds=900, ch=ch
        )
    else:
        await find_orphans_in_slice(batch_size=10, key_slice=KeySlice("o", None, None), ch=ch)
    rows_sql = ch.sql[-1]
    assert "m.invalid_at" in rows_sql
    assert "AS verified" in rows_sql
    # verified means a CURRENT attestation, as memory.verify mirrors it
    assert "m.verified_sha256 = m.content_sha256" in rows_sql
