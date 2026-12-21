"""Budget warnings use an explicitly configured namespace-owned task inbox: each is one
inbox notice (`server.tasks.app.inbox_notices`) per user, cap, share and UTC day."""

from __future__ import annotations

from server.observability.budget_notifications import BudgetWarning
from server.tasks.app import inbox_notices
from server.tasks.app.inbox_notices import InboxNotice

EVENT = "budget.warning"


def notice(warning: BudgetWarning) -> InboxNotice:
    """The inbox notice a warning is. A user's warning carries no spend: the namespace's
    spend sums every user's."""
    return InboxNotice(
        warning.org,
        warning.namespace,
        warning.inbox,
        EVENT,
        key=(warning.user_id, warning.cap, warning.share),
        observed_at=warning.observed_at,
        payload={
            "namespace": warning.namespace,
            "user_id": warning.user_id or None,
            "cap_usd": warning.cap,
            "spent_24h_usd": None if warning.user_id else warning.spent,
            "share": warning.share,
        },
        note="User budget warning" if warning.user_id else "Namespace budget warning",
        actor="process:budget_warning",
        user_id=warning.user_id,
        # Aggregate spend includes other users too: conservatively fence every user erasure.
        user_scoped=True,
    )


def schedule(warning: BudgetWarning) -> None:
    inbox_notices.schedule(notice(warning))
