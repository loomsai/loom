"""The erasure fence of a skill's and a guide's read at a past record time."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.domain.ledger_sql import unfinished_reaching_params
from server.identity.app import past_reads

OLDEST = datetime(2026, 10, 21, 12, 0, 0, tzinfo=UTC)


def test_the_fence_reads_the_erasures_of_no_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """A skill and a guide are removed only by an erasure of their namespace, so the
    fence's statement binds no user: it answers the namespace's erasures and the
    namespace lists, and none of the user erasures the ledger holds. Fails when the
    fence reads every user's erasure since the oldest row, which it would then drop."""
    bound: list[dict[str, Any]] = []

    async def unfinished_reaching(
        org: str, namespace: str, user_id: str | None, since_s: int, margin_s: int
    ) -> list[dict[str, Any]]:
        bound.append(unfinished_reaching_params(org, namespace, user_id, since_s, margin_s))
        return [{"scope_type": "namespace", "scope_value": "ns"}]

    monkeypatch.setattr(past_reads.ledger_reads, "unfinished_reaching", unfinished_reaching)
    assert asyncio.run(past_reads.fenced("o", "ns", OLDEST)) is True
    [params] = bound
    assert (params["any_user"], params["uid"]) == (False, "")
    assert (params["org"], params["ns"]) == ("o", "ns")
    assert params["since"] == int(OLDEST.timestamp())


def test_an_erasure_of_another_namespace_does_not_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace list that does not name the namespace covers none of its rows. Fails
    when every row the ledger answers fences the read."""

    async def unfinished_reaching(*args: Any) -> list[dict[str, Any]]:
        return [{"scope_type": "namespace_list", "scope_value": '["elsewhere"]'}]

    monkeypatch.setattr(past_reads.ledger_reads, "unfinished_reaching", unfinished_reaching)
    assert asyncio.run(past_reads.fenced("o", "ns", OLDEST)) is False
