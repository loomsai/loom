"""Whether captures in a namespace count user corrections: the deployment's
`memory_user_corrections_enabled` and the namespace's `user_corrections` switch
(`capture_switches.USER_CORRECTIONS`)."""

from __future__ import annotations

from server.identity.app.capture_switches import USER_CORRECTIONS
from server.settings import settings


async def counting(org: str, namespace: str) -> bool:
    """Whether captures in the namespace that declare it count user corrections: the
    setting on and the namespace's switch not false. An unread switch counts nothing."""
    return settings.memory_user_corrections_enabled and await USER_CORRECTIONS.on(org, namespace)
