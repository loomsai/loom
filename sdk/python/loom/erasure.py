"""Erasure client. Scoped deletion across all configured backends.

# Erase a single user's data across all namespaces in the org
result = await admin.erasure.request_user_id(
    "alice@example.com", requester="ops@example.com",
)
assert result["status"] == "completed"
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loom.agent import Agent


class ErasureClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def request(
        self,
        *,
        scope_type: str,
        scope_value: str,
        requester: str,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        """Submit an erasure request. Returns the request payload with steps."""
        payload = {
            "org": self._agent.org,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": requester,
            "urgency": urgency,
        }
        return await self._agent.transport.post("/v1/erasure.request", payload)

    async def request_user_id(
        self,
        user_id: str,
        *,
        requester: str,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        return await self.request(
            scope_type="user_id",
            scope_value=user_id,
            requester=requester,
            urgency=urgency,
        )

    async def request_namespace(
        self,
        namespace: str,
        *,
        requester: str,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        return await self.request(
            scope_type="namespace",
            scope_value=namespace,
            requester=requester,
            urgency=urgency,
        )

    async def status(self, erasure_id: str) -> dict[str, Any] | None:
        result = await self._agent.transport.post("/v1/erasure.status", {"erasure_id": erasure_id})
        if not result.get("found"):
            return None
        return result

    async def export(
        self,
        *,
        scope_type: str,
        scope_value: str,
        requester: str,
        include_tombstoned: bool = True,
        section_limit: int = 10_000,
    ) -> dict[str, Any]:
        """Export all data Loom holds about a subject (data portability).

        Returns a dict with `counts` and per-section payloads (memory, knowledge,
        conversations, conversation_threads, agent_events, audit_log). Each section
        may carry `truncated=True` if it exceeded `section_limit`, and `conversations`
        also once its text passes the server's byte budget."""
        return await self._agent.transport.post(
            "/v1/erasure.export",
            {
                "org": self._agent.org,
                "scope_type": scope_type,
                "scope_value": scope_value,
                "requester": requester,
                "include_tombstoned": include_tombstoned,
                "section_limit": section_limit,
            },
        )

    async def export_user_id(
        self, user_id: str, *, requester: str, include_tombstoned: bool = True
    ) -> dict[str, Any]:
        return await self.export(
            scope_type="user_id",
            scope_value=user_id,
            requester=requester,
            include_tombstoned=include_tombstoned,
        )

    async def export_namespace(self, namespace: str, *, requester: str) -> dict[str, Any]:
        return await self.export(
            scope_type="namespace",
            scope_value=namespace,
            requester=requester,
        )

    async def speaker_preview(
        self,
        *,
        namespaces: list[str],
        emails: Sequence[str] = (),
        slack_user_ids: Sequence[str] = (),
        speaker_names: Sequence[str] = (),
        selection: Mapping[str, Mapping[str, list[str]]] | None = None,
        earlier: Mapping[str, Mapping[str, list[str]]] | None = None,
        earlier_revisions: Mapping[str, Mapping[str, int]] | None = None,
    ) -> dict[str, Any]:
        """Preview one person's words in meetings and chats: the documents and turns that
        match, what could not be checked, names they may appear under, titles naming
        them, documents on legal hold, and the decisions that quote or name them.
        `["*"]` searches every namespace with meetings or chats (org admin). Writes
        nothing but an audit row with hashed identifiers."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespaces": list(namespaces),
            "identifiers": {
                "emails": list(emails),
                "slack_user_ids": list(slack_user_ids),
                "speaker_names": list(speaker_names),
            },
        }
        for key, value in (
            ("selection", selection),
            ("earlier", earlier),
            ("earlier_revisions", earlier_revisions),
        ):
            if value:
                payload[key] = {ns: dict(by_uri) for ns, by_uri in value.items()}
        return await self._agent.transport.post("/v1/erasure.speaker_preview", payload)
