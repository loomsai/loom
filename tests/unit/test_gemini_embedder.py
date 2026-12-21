"""Unit tests for GeminiEmbedder — HTTP fully mocked, no network.

Covers the pieces that differ from OpenAIEmbedder: response parsing
(`embedding.values` / `embeddings[].values`), the `x-goog-api-key` header,
`outputDimensionality` in the request, positional batch mapping, the
size-mismatch hard failure, and the size guard at 0.8 of the 2048-token limit.
"""

from __future__ import annotations

import pytest

from server.embedding import _cache as cache_mod
from server.embedding.gemini import _MAX_INPUT_TOKENS, GeminiEmbedder
from server.embedding.openai import EmbedderInputTooLarge


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Records every post; replies from a queued list of payloads."""

    def __init__(self, payloads: list[dict]) -> None:
        self._payloads = list(payloads)
        self.calls: list[dict] = []

    async def post(self, url, *, json, headers):
        self.calls.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(self._payloads.pop(0))


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    # A key so the constructor doesn't raise; the client is mocked anyway.
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-123")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    cache_mod._cache.clear()
    yield
    cache_mod._cache.clear()


def _wire(monkeypatch: pytest.MonkeyPatch, payloads: list[dict]) -> _FakeClient:
    client = _FakeClient(payloads)
    monkeypatch.setattr("server.embedding.gemini._http_client", lambda: client)
    return client


@pytest.mark.asyncio
async def test_embed_single_parses_values_and_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _wire(monkeypatch, [{"embedding": {"values": [0.1, 0.2, 0.3]}}])
    emb = GeminiEmbedder(model="gemini-embedding-001", dim=3)
    vec = await emb.embed("hello world")
    assert vec == [0.1, 0.2, 0.3]
    call = client.calls[0]
    # Auth via header, never the URL query param.
    assert call["headers"]["x-goog-api-key"] == "test-key-123"
    assert "key=" not in call["url"]
    assert call["url"].endswith("gemini-embedding-001:embedContent")
    assert call["json"]["outputDimensionality"] == 3
    assert call["json"]["content"]["parts"][0]["text"] == "hello world"


@pytest.mark.asyncio
async def test_embed_many_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"embeddings": [{"values": [1.0]}, {"values": [2.0]}, {"values": [3.0]}]}
    client = _wire(monkeypatch, [payload])
    emb = GeminiEmbedder(dim=1)
    out = await emb.embed_many(["a", "b", "c"])
    assert out == [[1.0], [2.0], [3.0]]
    # One batch call, batchEmbedContents, one request per text in order.
    assert client.calls[0]["url"].endswith("gemini-embedding-001:batchEmbedContents")
    reqs = client.calls[0]["json"]["requests"]
    assert [r["content"]["parts"][0]["text"] for r in reqs] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_batch_size_mismatch_is_hard_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two inputs, provider returns one embedding — must raise, not misalign.
    _wire(monkeypatch, [{"embeddings": [{"values": [1.0]}]}])
    emb = GeminiEmbedder(dim=1)
    with pytest.raises(RuntimeError, match="batch size mismatch"):
        await emb.embed_many(["a", "b"])


@pytest.mark.asyncio
async def test_oversized_input_rejected_before_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _wire(monkeypatch, [])
    emb = GeminiEmbedder(dim=1)
    assert emb.max_input_tokens == int(_MAX_INPUT_TOKENS * 0.8)  # cl100k is not its tokenizer
    huge = "x " * (_MAX_INPUT_TOKENS * 5)  # well over 2048 tokens
    with pytest.raises(EmbedderInputTooLarge):
        await emb.embed_many([huge])
    assert client.calls == []  # never hit the provider


@pytest.mark.asyncio
async def test_an_oversized_query_is_cut_to_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _wire(monkeypatch, [{"embedding": {"values": [0.0]}}])
    emb = GeminiEmbedder(dim=1)
    await emb.embed("x " * (_MAX_INPUT_TOKENS * 5))
    (call,) = client.calls
    sent = call["json"]["content"]["parts"][0]["text"]
    assert sent.endswith("[truncated for embedding]")
    assert emb.count_tokens(sent) <= emb.max_input_tokens


def test_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiEmbedder()


@pytest.mark.asyncio
async def test_cache_misses_are_reported_as_estimated_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.embedding._provider import count_tokens
    from server.observability import cost_accumulator

    reported: list[tuple[str, int, bool]] = []
    # The process cache keys by org: a call for no org is never cached.
    monkeypatch.setattr("server.embedding._cache.cache_org", lambda: "acme")
    monkeypatch.setattr("server.observability.genai.cache_org", lambda: "acme")
    monkeypatch.setattr(
        "server.embedding.gemini.report_embed",
        lambda model, tokens, *, estimated=False: reported.append((model, tokens, estimated)),
    )
    _wire(
        monkeypatch,
        [
            {"embedding": {"values": [0.5]}},
            {"embeddings": [{"values": [1.0]}, {"values": [2.0]}]},
            {"embeddings": [{"values": [3.0]}]},
        ],
    )
    emb = GeminiEmbedder(dim=1)
    await emb.embed("hello world")
    await emb.embed("hello world")  # a cache hit: nothing sent, nothing reported
    await emb.embed_many(["a", "b"])
    await emb.embed_many(["a", "b", "c"])  # two hits, one sent
    assert reported == [
        ("gemini-embedding-001", count_tokens("hello world"), True),
        ("gemini-embedding-001", count_tokens("a") + count_tokens("b"), True),
        ("gemini-embedding-001", count_tokens("c"), True),
    ]
    assert cost_accumulator.is_priced_for("gemini-embedding-001", embedding=True)


@pytest.mark.asyncio
async def test_an_answer_that_fails_to_parse_is_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.embedding._provider import MalformedEmbedding, count_tokens

    reported: list[int] = []
    monkeypatch.setattr(
        "server.embedding.gemini.report_embed",
        lambda model, tokens, *, estimated=False: reported.append(tokens),
    )
    # The provider answered, and billed, both calls; neither answer is usable.
    _wire(
        monkeypatch,
        [{"embedding": {"values": [0.5, 0.5]}}, {"embeddings": [{"values": [1.0]}]}],
    )
    emb = GeminiEmbedder(dim=1)
    with pytest.raises(MalformedEmbedding):
        await emb.embed("hello world")
    with pytest.raises(MalformedEmbedding):
        await emb.embed_many(["a", "b"])
    assert reported == [count_tokens("hello world"), count_tokens("a") + count_tokens("b")]
