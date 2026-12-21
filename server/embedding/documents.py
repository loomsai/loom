"""Document embeddings for writes, including single-item and recovery paths, and the
explicit cut of an input that is not a document window to its embedder's limit."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from server.core.token_counter import TRUNCATION_MARK
from server.embedding._provider import (
    CutPath,
    MalformedEmbedding,
    cut_inputs,
    input_token_limit,
    looks_too_long,
    vector,
)
from server.observability.metrics import record_embed_input_cut

if TYPE_CHECKING:
    from server.embedding.embedder import Embedder


async def fit_inputs(embedder: Embedder, texts: Sequence[str], *, path: CutPath) -> list[str]:
    """Each text cut to the embedder's limit (`_provider.cut_inputs`), counted on a worker
    thread: a cut counts its text many times (`fit_text`), which on the event loop would
    stall every other request. An embedder that states no limit is never counted."""
    if not texts or input_token_limit(embedder) is None:
        return list(texts)
    return await asyncio.to_thread(cut_inputs, embedder, texts, path=path)


async def document_vectors(
    embedder: Embedder, texts: list[str], *, path: CutPath
) -> list[list[float]]:
    """Embed raw document text, each cut to the embedder's limit, with one validated
    vector per input."""
    values = await embedder.embed_many(await fit_inputs(embedder, texts, path=path))
    if len(values) != len(texts):
        raise MalformedEmbedding(
            f"provider returned {len(values)} document vectors for {len(texts)} inputs"
        )
    return [vector(value, embedder.dim) for value in values]


async def document_vector(embedder: Embedder, text: str, *, path: CutPath) -> list[float]:
    """A single stored document uses the same provider purpose as a batch."""
    return (await document_vectors(embedder, [text], path=path))[0]


async def embed_shrinking(
    embedder: Any, text: str, *, path: CutPath, attempts: int = 5
) -> list[float]:
    """One stored vector for `text` (`embed_many`: the raw text, as ingest
    stores it; `embed` is the query path and normalises), halving the input on
    a provider "too long" rejection, each halving counted as a cut of `path`.
    Provider-driven on purpose: the local token counter degrades to
    len//4 without tiktoken and undercounts hex-heavy SQL threefold, so only
    the provider knows the true length. The first try is the text cut to the
    embedder's own limit (`fit_inputs`). Non-length errors propagate at once."""
    (text,) = await fit_inputs(embedder, [text], path=path)
    last: BaseException | None = None
    for _ in range(attempts):
        try:
            vecs: list[list[float]] = await embedder.embed_many([text])
            if len(vecs) != 1:
                raise RuntimeError(f"embed_many returned {len(vecs)} vectors for 1 input")
            return vecs[0]
        except Exception as e:
            from server.clients._http_errors import refused_credentials

            if refused_credentials(e) or not looks_too_long(e) or len(text) <= 256:
                raise
            last = e
            text = text[: max(256, len(text) // 2)] + TRUNCATION_MARK
            record_embed_input_cut(path)
    assert last is not None
    raise last
