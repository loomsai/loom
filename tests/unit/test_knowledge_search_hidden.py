"""A document search leaves hidden chunks out of its scope unless a person asks for them
(`server/knowledge/app/search.py`, `knowledge_search.py`), and a hit says why the
original hid its text.

A defect these fail on: a default search whose statements read hidden chunks, a search
with `include_hidden` that still drops them, `include_hidden` counted as a filter, a hit
read without its reason, and a cursor of a request without the field that a build
before it reads as another request's. CH-free.
"""

from __future__ import annotations

from typing import Any

from server.core.cursor_envelope import filters_digest
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25, knowledge_search, search
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.store import source_candidates


def _q(**over: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "acme",
        "namespaces": ("docs",),
        "embedding_model": "m",
        "query_vec": [0.5] * 4,
        "top_k": 10,
    }
    return HybridSearchQuery(**{**base, **over})


def test_a_default_search_reads_visible_chunks_only() -> None:
    where, _params = search._common_where(_q())
    assert "hidden = 0" in where


def test_a_search_with_include_hidden_reads_hidden_chunks_too() -> None:
    where, _params = search._common_where(_q(include_hidden=True))
    assert not any("hidden" in clause for clause in where)


def test_include_hidden_is_scope_not_a_filter() -> None:
    """A filter sends the request to the scan for the index's sake; the index
    refuses an `include_hidden` request on its own (`vector_index_read`)."""
    assert not search.filtered(_q(include_hidden=True))


def test_a_hit_is_read_with_the_reason_the_original_hid_it() -> None:
    assert "hidden_reason" in source_candidates.HIT_FIELDS
    assert "hidden" in source_candidates.HIT_FIELDS.replace("hidden_reason", "")
    assert (
        search._structure({"chunk_metadata": "{}", "hidden_reason": "low_contrast"})["hidden"]
        == "low_contrast"
    )
    assert search._structure({"chunk_metadata": "{}", "hidden_reason": ""})["hidden"] == ""
    assert search._structure({"chunk_metadata": "{}"})["hidden"] == ""


def _digest_without_the_field(input: KnowledgeSearchInput) -> str:
    """The digest as a build without `include_hidden` computes it."""
    names = (
        "org",
        "namespace",
        "namespace_scope",
        "namespaces",
        "tags",
        "tags_every",
        "since_seconds",
        "since",
        "until",
        "uri_prefix",
        "session_ids",
        "source_classes",
        "formats",
        "block_types",
    )
    return filters_digest(
        {"tokens": bm25.tokenize(input.query), **{n: getattr(input, n) for n in names}}
    )


def test_a_cursor_without_include_hidden_digests_as_before_and_with_it_differs() -> None:
    plain = KnowledgeSearchInput(org="acme", namespace="docs", query="refund policy")
    hidden = KnowledgeSearchInput(
        org="acme", namespace="docs", query="refund policy", include_hidden=True
    )

    assert knowledge_search._cursor_digest(plain) == _digest_without_the_field(plain)
    assert knowledge_search._cursor_digest(hidden) != knowledge_search._cursor_digest(plain)
