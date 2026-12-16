"""The reminder task: the kind Loom reserves for the task that reminds a namespace's
people of what waits for them, and the names its rows carry.

A reminder's brief lists the accounts that should act, so the kind is posted by Loom
alone, never edited and never moved to another inbox: the brief stays the one place a
reminder names an account, and user erasure deletes the task by it
(`server.erasure.store.predicates.REMINDER_ACCOUNTS`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

# The `kind` of a reminder task. `task.create` refuses it.
REMINDER_KIND: Final = "namespace_reminder"
# The poster of a reminder (`from_subject`) and the actor of its events. No token is
# this poster: a reminder has no poster side.
REMINDER_SUBJECT: Final = "process:namespace_reminder"
# The agent label of a reminder's rows.
REMINDER_AGENT: Final = "namespace_reminder"
# The migration every live replica holds before a reminder is posted: a build with it
# knows the setting, the kind's rules and the kind's erasure step.
REMINDER_MIGRATION: Final = 153


def is_reminder(task: Mapping[str, Any]) -> bool:
    """Whether the task row is a reminder."""
    return task.get("kind") == REMINDER_KIND
