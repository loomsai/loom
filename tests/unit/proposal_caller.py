"""`proposals.decide` as `memory.proposal_decide` calls it, for the bound caller that
`proposals.decider_for` reads, in a namespace that is or is not the caller's own."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import capture_review, proposals


async def decide_as_caller(
    org: str, namespace: str, keys: list[str], decision: Any, *, actor: str, **more: Any
) -> list[proposals.DecideResult]:
    """`proposals.decide` with the decider the handler reads for the bound caller."""
    decider = await proposals.decider_for(org, namespace, decision, actor)
    return await proposals.decide(
        org, namespace, keys, decision, actor=actor, decider=decider, **more
    )


def own_namespace(monkeypatch: pytest.MonkeyPatch, own: bool) -> None:
    """`capture_review.own` answers `own` for every caller and namespace, with no read."""

    async def answer(*_a: Any, **_k: Any) -> bool:
        return own

    monkeypatch.setattr(capture_review, "own", answer)
