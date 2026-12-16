"""Bound what the code plane sends to the embedding provider.

OpenAI's text-embedding-3 models reject inputs over 8,191 tokens with a 400.
Code and data tokenise densely (2.5–3.5 chars/token), so 20,000 chars is a
safe ceiling. A chunk that large (a generated table, a JSON fixture) is still
worth a vector of its head, not a stub row that the recovery worker retries
into the same 400, flipping the provider health flag each time.
"""

from __future__ import annotations

from collections.abc import Callable

from server.embedding.documents import TRUNCATION_MARK

EMBED_MAX_CHARS = 20_000
EMBED_MAX_TOKENS = 8_000  # provider limit 8,191; leave headroom for the marker


def clip_for_embedding(
    text: str,
    limit: int = EMBED_MAX_CHARS,
    *,
    count_tokens: Callable[[str], int] | None = None,
    max_tokens: int = EMBED_MAX_TOKENS,
) -> str:
    """The text the provider actually sees: unchanged when short, else its
    head plus a marker. Never changes what is STORED — only what is embedded.

    The char limit alone is not enough: number-dense SQL and JSON fixtures
    tokenise at ~1.5 chars/token, so 20k chars can still be a 400. When the
    embedder can count tokens (OpenAIEmbedder._count_tokens via tiktoken),
    shrink proportionally until the count fits; the char cap stays as the
    floor for embedders that cannot."""
    if len(text) > limit:
        text = text[: limit - len(TRUNCATION_MARK)] + TRUNCATION_MARK
    if count_tokens is None:
        return text
    for _ in range(6):
        try:
            n = count_tokens(text)
        except Exception:  # noqa: BLE001 — counting is best effort
            return text
        if n <= max_tokens or len(text) <= 256:
            return text
        keep = max(256, int(len(text) * max_tokens / n * 0.9))
        text = text[:keep] + TRUNCATION_MARK
    return text
