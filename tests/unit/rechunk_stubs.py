"""The reads of a `loom rechunk` run besides its documents', answered with no store, for
the tests that drive the command over documents of their own."""

from __future__ import annotations

from typing import Any

import pytest


def offline(monkeypatch: pytest.MonkeyPatch, embedder: Any) -> None:
    """`embedder` serves, no address holds a live chunk, the spend cap never holds and the
    emitter holds nothing."""
    from server.embedding import embedder as served
    from server.knowledge.store import chunks as chunks_repo
    from server.observability import budget, events

    async def no_inputs(*_: Any, **__: Any) -> dict[str, list[str]]:
        return {}

    async def under_cap(*_: Any, **__: Any) -> bool:
        return False

    class _Emitter:
        async def flush_now(self) -> None:
            return None

    monkeypatch.setattr(served, "_cached", embedder)
    monkeypatch.setattr(chunks_repo, "live_inputs", no_inputs)
    monkeypatch.setattr(budget, "namespace_over_cap", under_cap)
    monkeypatch.setattr(events, "get_emitter", _Emitter)
