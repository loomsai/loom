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

An org at `NEAR_RATIO` of a limit that holds is near it: `standings` says so for the Orgs
page and `ops.incidents`, and `near_counts` counts such orgs for `LoomQuotaNear`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from server.core import pg
from server.core import runtime_overrides as ro
from server.core.errors import QuotaExceededError
from server.settings import settings

log = logging.getLogger("loom.org_quota")

Unit = Literal["memories", "documents", "code_repos"]
MEMORIES: Final = "memories"
DOCUMENTS: Final = "documents"
CODE_REPOS: Final = "code_repos"
COUNTED_UNITS: Final[tuple[Unit, ...]] = (MEMORIES, DOCUMENTS)
UNITS: Final[tuple[Unit, ...]] = (*COUNTED_UNITS, CODE_REPOS)
# The share of a limit at which an org is near it.
NEAR_RATIO: Final = 0.8  # not a setting: the share LoomQuotaNear and the Orgs page document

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
    """Take the org limits of a `runtime_overrides.load()` snapshot (`_usable`)."""
    global _limits
    _limits = _usable(snapshot)


async def stored_limits() -> dict[tuple[str, str], int]:
    """(org, unit) → the org's own limit as stored, a set made on another process
    included before this one adopts it."""
    return _usable(await ro.load())


def _usable(snapshot: ro.Snapshot) -> dict[tuple[str, str], int]:
    """The org limits of a `runtime_overrides.load()` snapshot; a row that is not
    `{"limit": n}` with n >= 1 for a known unit is skipped with one warning."""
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
    return limits


def set_limit(org: str, unit: str, limit: int) -> None:
    _limits[(org, unit)] = limit


def clear_limit(org: str, unit: str) -> None:
    _limits.pop((org, unit), None)


def own_limit(org: str, unit: str) -> int | None:
    """The org's own limit, or None when the default applies."""
    return _limits.get((org, unit))


def default_limit(unit: str) -> int:
    """The deployment's limit in `unit` for an org with none of its own: 0 is no limit on
    memories or documents, and no repository index for code_repos."""
    if unit == MEMORIES:
        return settings.org_default_max_memories
    if unit == DOCUMENTS:
        return settings.org_default_max_documents
    return settings.code_self_service_max_repos


def limit(org: str, unit: str) -> int:
    """The limit `org` is held to in `unit` (`default_limit` reads 0)."""
    own = _limits.get((org, unit))
    return default_limit(unit) if own is None else own


@dataclass(frozen=True, slots=True)
class Standing:
    """One org's limit in one unit beside what it holds."""

    org: str
    unit: Unit
    # The org's own limit; None while the default applies.
    own: int | None
    default: int
    # None while the org is not counted, or when its count was not read.
    usage: int | None
    # False for a memories or documents limit on a ClickHouse-only deployment.
    enforced: bool

    @property
    def limit(self) -> int:
        return self.default if self.own is None else self.own

    @property
    def ratio(self) -> float | None:
        """Usage over the limit; None with no usage or a limit of 0."""
        if self.usage is None or self.limit <= 0:
            return None
        return self.usage / self.limit

    @property
    def near(self) -> bool:
        ratio = self.ratio
        return self.enforced and ratio is not None and ratio >= NEAR_RATIO

    @property
    def at_limit(self) -> bool:
        return self.near and self.usage is not None and self.usage >= self.limit

    @property
    def percent(self) -> int | None:
        """The ratio as a whole percent, rounded down: 82 for 820 of 1,000."""
        if self.usage is None or self.limit <= 0:
            return None
        return self.usage * 100 // self.limit


def standings(
    orgs: Sequence[str],
    usages: Mapping[tuple[str, str], int | None],
    repo_counts: Mapping[str, int],
    own: Mapping[tuple[str, str], int] | None = None,
) -> list[Standing]:
    """Each org's standing in every unit, in `orgs` then `UNITS` order: memories and
    documents usage from `usages` (`counted_usages`), code_repos from `repo_counts`; an
    org missing from either has no usage there. The own limits are `own`
    (`stored_limits`), or this process's with None."""
    counted = pg.enabled()
    limits = _limits if own is None else own
    return [
        Standing(
            org=org,
            unit=unit,
            own=limits.get((org, unit)),
            default=default_limit(unit),
            usage=repo_counts.get(org) if unit == CODE_REPOS else usages.get((org, unit)),
            enforced=counted or unit == CODE_REPOS,
        )
        for org in orgs
        for unit in UNITS
    ]


COUNT_SQL = (
    "SELECT coalesce(sum(n), 0)::bigint FROM loom.org_usage_counts WHERE org = $1 AND unit = $2"
)
# Every unit of each org named: the table holds only the counted units.
_USAGES_SQL = (
    "SELECT org, unit, sum(n)::bigint AS n, max(counted_at) IS NOT NULL AS counted "
    "FROM loom.org_usage_counts WHERE org = ANY($1::text[]) GROUP BY org, unit"
)


async def counted_usages(orgs: Sequence[str]) -> dict[tuple[str, str], int | None]:
    """Each org's count of memories and of documents (`server.core.usage_counts`), in one
    primary-key read: None in a unit while the org is not counted there, when its commits
    check nothing either and the sum may be off either way, and absent when it never
    committed one. {} on a ClickHouse-only deployment, which reads nothing."""
    if not pg.enabled() or not orgs:
        return {}
    rows = await pg.fetch(_USAGES_SQL, pg.storable(orgs))
    return {(str(r["org"]), str(r["unit"])): int(r["n"]) if r["counted"] else None for r in rows}


async def counted_usage(org: str, unit: str) -> int | None:
    """`counted_usages` of one org in one unit: None while it is not counted."""
    return (await counted_usages([org])).get((org, unit))


# The counted orgs of the units in `$1` at or above their unit's floor: `$2` for memories,
# `$3` for documents.
_NEAR_SQL = (
    "SELECT org, unit, sum(n)::bigint AS n FROM loom.org_usage_counts "
    "WHERE unit = ANY($1::text[]) GROUP BY org, unit "
    "HAVING max(counted_at) IS NOT NULL "
    "AND sum(n) >= CASE unit WHEN 'memories' THEN $2::bigint ELSE $3::bigint END"
)


async def near_counts() -> dict[str, int]:
    """For each counted unit, how many counted orgs hold `NEAR_RATIO` or more of their
    limit, their own or the default (a limit of 0 holds none). One statement over the
    whole table, which keeps to the orgs past the near share of their unit's lowest limit,
    leaves out a unit with no limit and runs not at all while neither has one; it raises
    when it fails."""
    near: dict[str, int] = dict.fromkeys(COUNTED_UNITS, 0)
    lowest = {unit: _lowest_limit(unit) for unit in COUNTED_UNITS}
    units = [unit for unit, n in lowest.items() if n > 0]
    if not units:
        return near
    # Rounded down, so no org at the near share of a unit's lowest limit is left out.
    floors = [int(NEAR_RATIO * lowest[unit]) for unit in (MEMORIES, DOCUMENTS)]
    for r in await pg.fetch(_NEAR_SQL, units, *floors):
        org, unit = str(r["org"]), r["unit"]
        own = _limits.get((org, unit))
        if Standing(org, unit, own, default_limit(unit), int(r["n"]), True).near:
            near[unit] += 1
    return near


def _lowest_limit(unit: str) -> int:
    """The lowest limit any org is held to in `unit`, the default or an org's own; 0 with
    none."""
    limits = [default_limit(unit), *(n for (_, u), n in _limits.items() if u == unit)]
    return min((n for n in limits if n > 0), default=0)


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
