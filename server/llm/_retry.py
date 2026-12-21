"""The retry policy every LLM provider client runs."""

from __future__ import annotations

from tenacity import AsyncRetrying

from server.clients import _retry


def retrying(upstream: str) -> AsyncRetrying:
    """Retries of one call to `upstream` within `llm_retry_total_s`."""
    from server.settings import settings

    return _retry.retrying(total_s=settings.llm_retry_total_s, upstream=upstream)
