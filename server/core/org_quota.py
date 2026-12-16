"""What an org may hold: its limits on live memories, live knowledge sources and code
repositories (docs/architecture/org-quotas.md).

Limits: `org_default_max_memories` and `org_default_max_documents` (0 = no limit) and
`code_self_service_max_repos`, each replaced for one org by a `tenant.quota` runtime
override (/v1/admin/tenant_quota.set), which every process adopts with the other overrides.

The memories and documents limits hold under the Postgres authority only: each commit
keeps an exact count and checks the limit in its own transaction
(`server.core.usage_counts`), and a process refuses early only an org it saw at its limit
(its hints), after one read of the org's count. A ClickHouse-only deployment checks
neither. The code repositories limit holds in both modes (`server.code.app.repo_admin`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from server.core import pg
from server.core import runtime_overrides as ro
from server.core.errors import QuotaExceededError
from server.settings import settings

log = logging.getLogger("loom.org_quota")

MEMORIES = "memories"
DOCUMENTS = "documents"
CODE_REPOS = "code_repos"
COUNTED_UNITS = (MEMORIES, DOCUMENTS)
UNITS = (*COUNTED_UNITS, CODE_REPOS)

# (org, unit) → the org's own limit, from loom.runtime_overrides.
_limits: dict[tuple[str, str], int] = {}
# Override rows already reported as unusable: said once per row.
_unusable: set[tuple[str, ...]] = set()

# The live heads the running op retires right after the write it is making (a
# consolidation's members, the source of a move): they count against what it adds.
_retiring: ContextVar[int] = ContextVar("org_quota_retiring", default=0)

# The (org, unit) pairs this process saw at or past their limit, oldest first: only these
# are refused before a write spends work.
_HINTS_CAP = 10_000  # not a setting: a bound on memory
_hints: dict[tuple[str, str], None] = {}


def adopt(snapshot: ro.Snapshot) -> None:
    """Take the org limits of a `runtime_overrides.load()` snapshot; a row that is not
    `{"limit": n}` with n >= 1 for a known unit is skipped with one warning."""
    global _limits
    limits: dict[tuple[str, str], int] = {}
    for key, value in snapshot.get(ro.TENANT_QUOTA, {}).items():
        try:
            org, unit = key
            n = value["limit"]
            if unit not in UNITS or type(n) is not int or n < 1:
                raise ValueError(f"{value!r}")
        except (TypeError, ValueError, KeyError) as e:
            if key not in _unusable:
                _unusable.add(key)
                log.warning("tenant.quota override %r is not usable (%s); skipped", key, e)
            continue
        limits[(org, unit)] = n
    _limits = limits


def set_limit(org: str, unit: str, limit: int) -> None:
    _limits[(org, unit)] = limit


def clear_limit(org: str, unit: str) -> None:
    _limits.pop((org, unit), None)


def own_limit(org: str, unit: str) -> int | None:
    """The org's own limit, or None when the default applies."""
    return _limits.get((org, unit))


def limit(org: str, unit: str) -> int:
    """The limit `org` is held to in `unit`; 0 = none."""
    own = _limits.get((org, unit))
    if own is not None:
        return own
    if unit == MEMORIES:
        return settings.org_default_max_memories
    if unit == DOCUMENTS:
        return settings.org_default_max_documents
    return settings.code_self_service_max_repos


COUNT_SQL = (
    "SELECT coalesce(sum(n), 0)::bigint FROM loom.org_usage_counts WHERE org = $1 AND unit = $2"
)
_COUNTED_SQL = (
    "SELECT coalesce(sum(n), 0)::bigint AS n, max(counted_at) IS NOT NULL AS counted "
    "FROM loom.org_usage_counts WHERE org = $1 AND unit = $2"
)


async def counted_usage(org: str, unit: str) -> int | None:
    """The org's count of `unit` (`server.core.usage_counts`) in one primary-key read;
    None while the org is not counted, when its commits check nothing either and the sum
    may be off either way."""
    row = await pg.fetchrow(_COUNTED_SQL, org, unit)
    return int(row["n"]) if row["counted"] else None


async def refuse(org: str, unit: str, n: int, *, read: bool = False) -> None:
    """The early refusal, before a write that adds `n` live heads of `unit` spends work.
    The commit is the check, so this reads the org's count only for an org this process
    saw at its limit, or always with `read` (a bulk op that commits in batches), refuses
    only a counted org, as the commit does, and drops the hint once the org has room or
    is not counted. A ClickHouse-only deployment refuses nothing and reads nothing."""
    if not pg.enabled():
        return
    n -= _retiring.get()
    cap = limit(org, unit)
    if n <= 0 or cap <= 0 or not (read or (org, unit) in _hints):
        return
    count = await counted_usage(org, unit)
    if count is not None and count + n > cap:
        hold(org, unit)
        raise QuotaExceededError(unit, cap, count, n, datetime.now(UTC).isoformat())
    _hints.pop((org, unit), None)


async def room(org: str, unit: str, *, read: bool = False) -> int | None:
    """How many more live heads of `unit` the org may add, or None when nothing holds it
    back before the commit checks: the org's count is read only for an org this process
    saw at its limit, or always with `read`; otherwise, while the org is not counted, and
    on a ClickHouse-only deployment, None."""
    if not pg.enabled():
        return None
    cap = limit(org, unit)
    if cap <= 0 or not (read or (org, unit) in _hints):
        return None
    count = await counted_usage(org, unit)
    if count is None or count < cap:
        _hints.pop((org, unit), None)
    return None if count is None else cap - count


def refuse_past_room(org: str, unit: str, n: int, left: int) -> None:
    """Refuse a write that adds `n` live heads of `unit` with QUOTA_EXCEEDED when they do
    not fit in `left`, the room `room` returned, at no further read. One that adds none
    is admitted, even to an org past its limit."""
    n -= _retiring.get()
    if n > 0 and n > left:
        cap = limit(org, unit)
        raise QuotaExceededError(unit, cap, cap - left, n, datetime.now(UTC).isoformat())


def hold(org: str, unit: str) -> None:
    """Note that `org` reached its limit in `unit`."""
    _hints.pop((org, unit), None)
    _hints[(org, unit)] = None
    if len(_hints) > _HINTS_CAP:
        del _hints[next(iter(_hints))]


def retiring_heads() -> int:
    """The live heads the running op retires after its write (`retiring`)."""
    return _retiring.get()


@contextmanager
def retiring(n: int) -> Iterator[None]:
    """Mark the writes made inside as followed by the retirement of `n` live heads by
    the same op, so a write that adds no more heads than that is admitted whatever the
    org holds."""
    token = _retiring.set(n)
    try:
        yield
    finally:
        _retiring.reset(token)


async def load_once() -> None:
    """What a process with no override refresh (a CLI command) reads before it writes: the
    org limits its early refusals and commits check."""
    adopt(await ro.load())


def reset() -> None:
    """Test hook: no limits or hints, as at import."""
    _limits.clear()
    _unusable.clear()
    _hints.clear()


def _state() -> dict[str, Any]:
    """Test hook: what this process holds."""
    return {"hints": list(_hints)}
