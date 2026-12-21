"""A two-call memory.ask against fakes: its search returns two excerpts, its deep pass
one raw turn, and its answering model (`_RecordingLLM`) records each (system, user) pair,
answering the selector with a pick and every synthesis with a fixed sentence.
`ask_memory` asks it on org `o`, namespace `ns`, with any body field overridden.

    env = make_env(monkeypatch)
    out = await ask_memory(depth="raw")
    assert len(env.llm.synth_calls()) == 1
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit

_SELECTOR_MARK = "worth opening at full detail"


class _RecordingLLM:
    """Records (system, user) per call; answers the selector with a JSON pick
    and every synthesis with `text`."""

    provider = "fake"

    def __init__(self, text: str, model: str = "fake-llm") -> None:
        self._text = text
        self.model = model
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        self.calls.append((system, user))
        if _SELECTOR_MARK in system:
            return SimpleNamespace(text=json.dumps({"picks": [0]}), model=self.model)
        return SimpleNamespace(text=self._text, model=self.model)

    def synth_calls(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if _SELECTOR_MARK not in c[0]]


def _hit(key: str, excerpt: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


def make_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A two-call ask against fakes: `e.llm` records each call and `e.settings` is the
    process's settings."""
    import server.llm.client as llm_client
    import server.memory.app.deep_evidence as deep
    import server.memory.app.search as hsearch
    import server.observability.budget as budget
    from server.settings import settings

    e = SimpleNamespace()
    e.llm = _RecordingLLM("She met Samantha on 21 May 2023 [m1].")
    e.settings = settings

    async def fake_search(search_input: Any) -> MemorySearchOutput:
        return MemorySearchOutput(
            results=[_hit("m1", "met Samantha at the beach"), _hit("m2", "likes hiking")],
            embedding_model="fake-embed",
        )

    async def fake_over_cap(org: str, ns: str, *, user_id: str = "") -> bool:
        return False

    async def fake_fetch(**kw: Any) -> list[Any]:
        return [
            deep.EvidenceTurn(
                memory_key="m1",
                role="user",
                observed_at="2023-05-21 10:00",
                content="I met Samantha at the beach outing",
            )
        ]

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    monkeypatch.setattr(budget, "namespace_over_cap", fake_over_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: e.llm)
    monkeypatch.setattr(deep, "fetch_raw_evidence", fake_fetch)
    monkeypatch.setattr(settings, "memory_ask_synth_model", "")
    monkeypatch.setattr(settings, "memory_ask_synth_model_cheap", "")
    monkeypatch.setattr(settings, "memory_ask_deep_select_tier", "cheap")
    monkeypatch.setattr(settings, "memory_ask_consistency_check", False, raising=False)
    monkeypatch.setattr(settings, "memory_ask_precedents", False, raising=False)
    monkeypatch.setattr(settings, "memory_ask_llm_cache_default", False, raising=False)
    return e


async def ask_memory(**overrides: Any) -> Any:
    from server.memory.app.ask.handler import handle_memory_ask

    body: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "query": "when did she meet Samantha",
        "decompose": "off",
        "deep_first": False,  # two calls: excerpt first, then deep
    }
    body.update(overrides)
    return await handle_memory_ask(MemoryAskInput(**body))
