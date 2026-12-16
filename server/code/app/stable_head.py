"""A result built at one indexed head: built again when the head moved during the build,
and kept by a cache only when nothing degraded it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from server.code.store.index import CodeRepo
from server.core.errors import OverloadedError
from server.observability import degradations
from server.settings import settings


async def at_stable_head[T](
    repo: CodeRepo,
    org: str,
    ns: str,
    build: Callable[[str], Awaitable[T]],
    *,
    what: str,
    head: str | None = None,
) -> tuple[T, str, bool]:
    """(value, head, keepable): `build(head)` at the namespace's indexed head, retried up
    to `code_map_render_attempts` times while the head moves under it. `head` is one the
    caller has just read (to look up its cache), which the first attempt builds at; every
    other attempt reads the head again. Each attempt's degradation notes are its own: a
    retried attempt's are dropped, and the served one's reach the response only when it
    degraded, which also makes it not keepable. Raises a retryable OverloadedError naming
    `what` when the head never held still."""
    for _ in range(settings.code_map_render_attempts):
        if head is None:
            head = await repo.get_state(org, ns, "git_head")
        with degradations.scoped() as noted:
            value = await build(head)
            kept = degradations.keepable()
        # A completed index advance, not a snapshot of its progressive writes.
        if await repo.get_state(org, ns, "git_head") != head:
            head = None
            continue
        if not kept:
            degradations.restore(noted)
        return value, head, kept
    raise OverloadedError(f"Repository index changed while {what}; retry shortly.")
