"""An embedder with a tokenizer of its own, a small input limit and a call ledger, for tests
of what reaches an embedder and what is cut or refused before it, and the window spec the
chunkers' tests cut by its count.

Its tokenizer counts each run of word characters as one token, and each other
non-space character (a CJK character, a punctuation mark) as one, plus two special
tokens, as a real model's tokenizer counts dense text more finely than prose."""

from __future__ import annotations

import hashlib
import math
import re

import pytest

from server.core.errors import ProviderUnavailableError
from server.core.token_counter import TokenCounter
from server.embedding._provider import check_size, fit_query
from server.knowledge.domain.chunking import WindowSpec
from server.knowledge.domain.content_class import ContentClass

_TOKEN = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
SPECIAL_TOKENS = 2


def unit_vector(text: str, dim: int) -> list[float]:
    """A deterministic unit vector of `text`."""
    digest = hashlib.sha256(text.encode()).digest()
    raw = [digest[i % len(digest)] - 127.5 for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in raw)) or 1.0
    return [x / norm for x in raw]


class CountsTokens:
    """This module's tokenizer and no input limit, for an embedder double of a write path that
    windows text by its embedder's count: its windows are the window settings'."""

    max_input_tokens: int | None = None

    def count_tokens(self, text: str) -> int:
        return len(_TOKEN.findall(text)) + SPECIAL_TOKENS


class TokenEmbedder:
    """`calls` holds the texts of every `embed_many` call that reached the provider;
    `down` makes every call fail as an outage."""

    def __init__(self, limit: int = 64, dim: int = 8) -> None:
        self.model_name = "token-test-embedder"
        self.max_input_tokens = limit
        self.dim = dim
        self.calls: list[list[str]] = []
        self.down = False

    def count_tokens(self, text: str) -> int:
        return len(_TOKEN.findall(text)) + SPECIAL_TOKENS

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([fit_query(self, text)]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise ProviderUnavailableError(
                "the token-test embedder is down", provider="test", model=self.model_name
            )
        for text in texts:
            check_size(text, self.max_input_tokens, self.model_name, count=self.count_tokens)
        self.calls.append(list(texts))
        return [unit_vector(text, self.dim) for text in texts]


class PricedEmbedder(TokenEmbedder):
    """Reports each call's tokens as a hosted embedder does, for a test that prices its
    model in the price tables."""

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        from server.observability import cost_accumulator

        vectors = await super().embed_many(texts)
        cost_accumulator.report_embed(self.model_name, sum(map(self.count_tokens, texts)))
        return vectors

    def sent(self) -> list[str]:
        """Every text the calls sent, in order."""
        return [text for call in self.calls for text in call]


def count_embed_inputs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, str]]]:
    """Records the attributes of each loom.embed.inputs_cut ("cut") and
    loom.embed.inputs_refused ("refused") increment."""
    from server.observability import metrics

    seen: dict[str, list[dict[str, str]]] = {"cut": [], "refused": []}

    class _Counter:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen[self.kind].extend([dict(attributes or {})] * amount)

    monkeypatch.setattr(metrics, "_embed_inputs_cut", _Counter("cut"))
    monkeypatch.setattr(metrics, "_embed_inputs_refused", _Counter("refused"))
    return seen


def set_windows(
    monkeypatch: pytest.MonkeyPatch, tokens: int, stride_share: float | None = None
) -> None:
    """Every class's window setting at `tokens`, and the stride share at `stride_share`
    when one is given, for the test."""
    from server.knowledge.app.window_settings import WINDOW_SETTINGS
    from server.settings import settings

    for name in WINDOW_SETTINGS:
        monkeypatch.setattr(settings, name, tokens)
    if stride_share is not None:
        monkeypatch.setattr(settings, "knowledge_window_stride_share", stride_share)


def window_spec(
    budget_tokens: int,
    stride_share: float = 0.82,
    content_class: ContentClass = "prose",
    *,
    counter: TokenCounter | None = None,
    title: str = "",
    description: str = "",
) -> WindowSpec:
    """Windows of `budget_tokens` by `counter`'s count, a `TokenEmbedder`'s by default, for
    the chunkers' tests."""
    return WindowSpec(
        counter or TokenEmbedder(),
        budget_tokens,
        stride_share,
        content_class,
        title,
        description,
    )
