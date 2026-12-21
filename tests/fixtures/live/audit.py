"""The broker's audit rows, captured in place of its one audit write (`broker._emit`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.live.app import broker


def audit_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every audit row the broker writes from now on: its event, scope, actor, request id
    and subject."""
    written: list[dict[str, Any]] = []

    async def emit(
        event: str,
        org: str,
        namespace: str,
        actor: str,
        subjects: list[dict[str, Any]],
        request_id: str = "",
    ) -> None:
        written.extend(
            {
                "event": event,
                "org": org,
                "namespace": namespace,
                "actor": actor,
                "request_id": request_id,
                "subject": subject,
            }
            for subject in subjects
        )

    monkeypatch.setattr(broker, "_emit", emit)
    return written
