"""The read that completes an answer's verified citations once it ends: the live rows of
the documents whose read carried no title, link or date, one read per answer.

A row is read only at an address a verified receipt named, inside the answer's namespace,
which is never a mirror's, so no mirror row is read. A failed read leaves the fields as
the receipts gave them and notes the degradation: the answer and its verification never
depend on it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.assistant.api.models import AssistantCitation
from server.assistant.domain.citation_fields import row_fields
from server.knowledge.app import hit_documents
from server.observability import degradations

log = logging.getLogger(__name__)


async def live_rows(
    org: str, namespace: str, refs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """`row_fields` of the live documents at `refs`, each `(namespace, source_uri)`, in
    one read: a ref outside `namespace` is never read. A failed read answers {} and notes
    `assistant: citation_rows_unread`."""
    wanted = sorted({(ns, uri) for ns, uri in refs if uri and ns == namespace})
    if not wanted:
        return {}
    try:
        rows = await hit_documents.page_rows(org, wanted)
    except Exception as e:  # noqa: BLE001 — a citation keeps the fields its read gave it
        degradations.partial("assistant", "citation_rows_unread", e)
        log.warning("citation rows unread: %s", type(e).__name__)
        return {}
    return {(row["namespace"], row["source_uri"]): row_fields(row) for row in rows}


async def fill(org: str, namespace: str, citations: Sequence[AssistantCitation]) -> None:
    """Complete `citations` in place: a verified document citation whose read carried no
    title, link or date takes the ones its live row in `namespace` holds."""
    lacking = [
        c
        for c in citations
        if c.kind == "doc"
        and c.verified
        and not (c.title or c.link or c.modified_at or c.created_at)
    ]
    rows = await live_rows(org, namespace, [(c.namespace or namespace, c.ref) for c in lacking])
    for c in lacking:
        for key, value in rows.get((c.namespace or namespace, c.ref), {}).items():
            if value and not getattr(c, key):
                setattr(c, key, value)


__all__ = ["fill", "live_rows"]
