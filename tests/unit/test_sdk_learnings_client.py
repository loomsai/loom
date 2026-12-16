"""SDK LearningsClient.review leaves `destination` to the server unless given:
the server sends a bot's rule to knowledge only when the field is unset."""

from __future__ import annotations

from typing import Any

import pytest
from loom.learnings import LearningsClient


class _Transport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(
        self, op_path: str, payload: dict[str, Any], *a: Any, **k: Any
    ) -> dict[str, Any]:
        self.calls.append((op_path, payload))
        return {"ok": True}


class _Agent:
    def __init__(self) -> None:
        self.org = "acme"
        self.namespace = "support"
        self.transport = _Transport()


@pytest.mark.asyncio
async def test_review_sends_destination_only_when_given() -> None:
    ag = _Agent()
    c = LearningsClient(ag)  # type: ignore[arg-type]
    await c.review("cid-1", "promote")
    await c.review("cid-1", "promote", destination="memory")
    (op, unset), (_, given) = ag.transport.calls
    assert op == "/v1/learnings.review"
    assert "destination" not in unset
    assert given["destination"] == "memory"


@pytest.mark.asyncio
async def test_review_sends_the_approved_hash_only_when_given() -> None:
    """Fails when the helper drops the hash a draft is accepted by, or sends an empty
    one for every other candidate."""
    ag = _Agent()
    c = LearningsClient(ag)  # type: ignore[arg-type]
    await c.review("cid-1", "promote")
    await c.review("cid-1", "promote", approved_sha256="a" * 64)
    (_, unset), (_, given) = ag.transport.calls
    assert "approved_sha256" not in unset
    assert given["approved_sha256"] == "a" * 64


@pytest.mark.asyncio
async def test_review_sends_the_rewrite_value() -> None:
    """Fails when the helper drops the text a rewrite stores, or sends an empty `value`
    with a promotion or a rejection, which the server refuses."""
    ag = _Agent()
    c = LearningsClient(ag)  # type: ignore[arg-type]
    await c.review("cid-1", "reject", reason="out of date")
    await c.review("cid-1", "rewrite", approved_sha256="a" * 64, value="Thirty days.")
    (_, plain), (_, rewrite) = ag.transport.calls
    assert "value" not in plain
    assert (rewrite["decision"], rewrite["value"]) == ("rewrite", "Thirty days.")
    assert rewrite["approved_sha256"] == "a" * 64
