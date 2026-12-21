"""The assistant's error details as a client reads them: `assistant.ask`'s error hook,
which both op transports apply, and the chat route's refusals and stream errors."""

from __future__ import annotations

from typing import Any

from server.assistant.domain import outcomes
from server.observability import metrics


def with_outcome(detail: dict[str, Any], status: int) -> dict[str, Any]:
    """`detail` with its reason, outcome and next step (`outcomes.annotated`), counted
    once in `loom.assistant.refusals` by its reason: `none` for no reason, `other` for
    one the table does not name."""
    first = "outcome" not in detail
    out = outcomes.annotated(detail, status)
    if first:
        reason = str(out.get("reason") or "")
        metrics.record_assistant_refusal(
            reason if reason in outcomes.REASONS else "other" if reason else "none"
        )
    return out
