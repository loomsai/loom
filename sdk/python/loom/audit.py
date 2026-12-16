"""Audit client. Surfaces tenant-scoped rows from loom.audit_log.

page = await admin.audit.list(event_type="memory.deleted", limit=100)
for row in page["rows"]:
    ...
while page.get("next_cursor"):
    # the cursor carries only the position: pass the filters again
    page = await admin.audit.list(
        event_type="memory.deleted", cursor=page["next_cursor"], limit=100
    )
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loom.agent import Agent


class AuditClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def list(
        self,
        *,
        event_type: str | None = None,
        actor: list[str] | None = None,
        since: datetime | None = None,
        limit: int = 50,
        cursor: str | None = None,
        fields: list[str] | None = None,
        document: str | None = None,
        document_source: str | None = None,
        document_day: date | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "limit": limit,
        }
        if event_type is not None:
            payload["event_type"] = event_type
        if actor is not None:
            # Exact actors, at most 20; pass them again with every cursor.
            payload["actor"] = actor
        if since is not None:
            payload["since"] = since.isoformat()
        if cursor is not None:
            payload["cursor"] = cursor
        if fields:
            # The row fields to return; unset, every field.
            payload["fields"] = list(fields)
        if document is not None:
            # One document's rows, by its address or a Drive or Slack link (namespace admins).
            payload["document"] = document
        if document_source is not None:
            payload["document_source"] = document_source
        if document_day is not None:
            # With document_source: the rows of its documents whose item time falls on this UTC day.
            payload["document_day"] = document_day.isoformat()
        return await self._agent.transport.post("/v1/audit.list", payload)
