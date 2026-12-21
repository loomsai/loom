"""A code index whose search legs rank three units of one file ahead of one unit of another,
its embedder, a bug report for them and a pick model that keeps what it was sent: code.search
over made-up rows, with or without its listwise pick."""

from __future__ import annotations

from typing import Any

from server.code.app.search import rerank as cs_rerank
from server.llm.client import LLMResult

ISSUE = "the upload crashes with a timeout error when the bucket name is empty"


def chunk_row(chunk_id: str, path: str, scope: str, line: int, **leg: float) -> dict[str, Any]:
    """A function unit's chunk row, with the legs' scores in `leg`."""
    return {
        "chunk_id": chunk_id,
        "path": path,
        "scope": scope,
        "kind": "function",
        "start_line": line,
        "end_line": line + 8,
        "content": f"@retry\ndef {scope.rsplit('::', 1)[-1]}(bucket, key):\n    return 1\n",
        "symbol_ids": [],
        "context_description": "",
        **leg,
    }


class ChunkRepo:
    """Both legs rank three units of one file ahead of one unit of another."""

    rows = (
        chunk_row("a1", "src/a.py", "app.a::send", 1, lex_score=9.0, distance=0.1),
        chunk_row("a2", "src/a.py", "app.a::retry", 20, lex_score=8.0, distance=0.2),
        chunk_row("a3", "src/a.py", "app.a::Uploader::close", 40, lex_score=7.0, distance=0.3),
        chunk_row("b1", "src/b.py", "app.b::validate", 1, lex_score=6.0, distance=0.4),
    )

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        return {}, 100, 56.0

    async def lexical_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        return []

    async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def symbol_stats(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}  # the fan-in read answers; a missing read would make the search a fallback's


class Embedder:
    """An embedder whose every vector is the same."""

    model_name, dim = "fake-embed", 3

    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3]


class PickModel:
    """A provider client that answers every pick call with `text` and keeps what it was
    sent. The call for the cause sentence after a `high` pick is answered `cause` and
    kept apart (`tests/unit/test_code_search_cause.py`)."""

    provider, model = "stub", "pick-model"

    def __init__(self, text: str, cause: str = "NONE") -> None:
        self.text, self.cause = text, cause
        self.calls: list[dict[str, Any]] = []
        self.cause_calls: list[dict[str, Any]] = []

    async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
        pick = system == cs_rerank._PICK_SYSTEM
        (self.calls if pick else self.cause_calls).append({"system": system, "user": user, **kw})
        text = self.text if pick else self.cause
        return LLMResult(text=text, tokens_in=1, tokens_out=1, provider="stub", model="m")
