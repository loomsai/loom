"""Bound what the code plane sends to the embedding provider.

A chunk too large for the embedder (a generated table, a JSON fixture) is still
worth a vector of its head, not a stub row that the recovery worker retries
into the same refusal, flipping the provider health flag each time. Code and
data tokenise densely (2.5–3.5 chars/token), so 20,000 chars is a cheap first
cut; the embedder's own token count then cuts to its limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from server.core.token_counter import TRUNCATION_MARK, fit_text
from server.embedding import Embedder, input_token_limit
from server.observability.metrics import record_embed_input_cut

EMBED_MAX_CHARS = 20_000  # the cheap first cut, and the only one for an embedder with no limit


async def clip_for_embedding(texts: Sequence[str], embedder: Embedder | None) -> list[str]:
    """The texts the provider sees: each unchanged when it fits, else its head and
    TRUNCATION_MARK. The char cap applies first, then the embedder's own token limit
    (`fit_text`), counted on a worker thread; one loom.embed.inputs_cut{path="code"} per
    text cut by either. Never changes what is stored, only what is embedded."""
    limit = None if embedder is None else input_token_limit(embedder)
    if limit is None:
        return [_clip(text, None, None) for text in texts]
    return await asyncio.to_thread(lambda: [_clip(text, embedder, limit) for text in texts])


def _clip(text: str, embedder: Embedder | None, limit: int | None) -> str:
    cut = len(text) > EMBED_MAX_CHARS
    if cut:
        text = text[: EMBED_MAX_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK
    if embedder is not None:
        text, fitted = fit_text(text, embedder, limit)
        cut = cut or fitted
    if cut:
        record_embed_input_cut("code")
    return text
