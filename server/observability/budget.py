"""Shared namespace and named-user cost-cap gates.

Workers that spend upstream tokens (conversation seeding, entity extraction)
check this before doing LLM/embed work so a runaway namespace can't blow its
budget. Reads the per-namespace `daily_cost_cap_usd` override, falling back to
`settings.default_daily_cost_cap_usd`; 0 on both tiers means uncapped.

Spend is read from the hourly rollup `loom.agent_spend_hourly` plus the ledger rows
its last refresh has not folded yet: the current hour and the 24 before it.

Each process keeps one entry per namespace: its caps and alert inbox, its spend by
operation and, where a user cap applies, by named user, read in one statement
(`spend_sql`). Under the Postgres authority the caps and inbox are the registry head's,
and the spend is one ClickHouse statement (`_SPEND_SQL`), matched to them by namespace.
A check is answered from an entry read within `budget_spend_cache_seconds`. A fail-open
check (`namespace_over_cap`, `namespace_budget_ratio`) is also answered from an older
one, up to `budget_spend_stale_seconds`, while the entry is read again in the
background. A read that fails backs its namespace off: no background read of it is sent
for a while, and for a second no read in line either.

Fail-open: any error in the budget read returns False (not over cap) so a
transient ClickHouse blip never silently halts a worker; a caller that spends in the
background (the conflict resolver) passes `fail_open=False`, reads uncached, and a
failed read is over. `operation_over_share` and `namespaces_over_share` raise instead,
for a caller that answers an unreadable spend apart from a spent one.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from server.core import pg, pg_registry
from server.core.background import detached_task
from server.core.errors import BackendUnavailableError
from server.core.event_source import ALL_EVENTS
from server.core.grant_cache import shared_load
from server.core.naming import ANONYMOUS_IDS
from server.core.ttl_cache import TtlCache
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

# The rollup's mark: where its last refresh stopped folding the ledger, kept in the
# scope 'w' sentinel rows. org and namespace '' make it a key-prefix read.
SPEND_MARK_SQL = (
    "SELECT max(ingested_hwm) FROM loom.agent_spend_hourly "
    "WHERE org = '' AND namespace = '' AND scope = 'w'"
)

_PAIRS = "(org, namespace) IN {pairs:Array(Tuple(String, String))}"
# Whose named users are read: every pair when `{users:Bool}` (a positive default user cap,
# or a status call that asks for a user), else the pairs whose own user cap is positive.
_USERS_READ = (
    "({users:Bool} OR (org, namespace) IN (SELECT org, namespace FROM loom.namespaces FINAL "
    f"WHERE {_PAIRS} AND daily_user_cost_cap_usd > 0))"
)
_NAMED = f"user_id NOT IN ({', '.join(repr(v) for v in ANONYMOUS_IDS)})"
# Where a cap's window starts: the start of the hour a day ago, so it holds the current hour
# and the 24 before it.
SPEND_SINCE_SQL = "toStartOfHour(now() - INTERVAL 1 DAY)"


def spend_sql(*, with_users: bool) -> str:
    """Per (org, namespace) in `{pairs}`: its `loom.namespaces` row (scope 'p', with
    `cap`, `user_cap`, `inbox` and `users_read`), and its spend from the rollup's hours
    since the start of the hour a day ago, by operation (scope 'n') and by named user
    (scope 'u'), plus the ledger's paid rows taken after the rollup's mark by both (scope
    't'). With `with_users`, the 'u' rows and the users of 't' rows are read where
    `_USERS_READ` holds, and `users_read` says whether it held; without, never. A
    namespace with no row and no spend returns nothing."""
    return _spend(_USERS_READ if with_users else "0", registry=True)


def _spend(read_users: str, *, registry: bool) -> str:
    """`spend_sql`, its named users read where `read_users` holds. Without `registry`, the
    spend alone, with no 'p' rows and no policy columns: the Postgres authority reads the
    caps from the registry's head."""
    policy = first = pad = ""
    cost = "cost_usd AS cost"
    if registry:
        policy = (
            ", any(cap) AS cap, any(user_cap) AS user_cap, any(inbox) AS inbox, "
            "any(users_read) AS users_read"
        )
        first = f"""
            SELECT org, namespace, 'p' AS scope, '' AS operation, '' AS user_id,
                   toDecimal128(0, 6) AS cost, toFloat64(daily_cost_cap_usd) AS cap,
                   daily_user_cost_cap_usd AS user_cap, budget_alert_inbox AS inbox,
                   {read_users} AS users_read
            FROM loom.namespaces FINAL
            WHERE {_PAIRS}
            UNION ALL"""
        # The 'p' leg names the columns; the spend legs leave its policy columns empty.
        cost, pad = "cost_usd", ", 0, 0, '', 0"
    return f"""
        WITH ({SPEND_MARK_SQL}) AS mark,
             {SPEND_SINCE_SQL} AS since
        SELECT org, namespace, scope, operation, user_id, toFloat64(sum(cost)) AS spent{policy}
        FROM ({first}
            SELECT org, namespace, scope, operation, user_id, {cost}{pad}
            FROM loom.agent_spend_hourly
            WHERE {_PAIRS} AND hour >= since
              AND (scope = 'n' OR (scope = 'u' AND {read_users}))
            UNION ALL
            SELECT org, namespace, 't', operation,
                   if({read_users} AND {_NAMED}, user_id, ''), upstream_cost_usd{pad}
            FROM {ALL_EVENTS}
            WHERE {_PAIRS} AND ingested_at > mark AND upstream_cost_usd > 0 AND ts >= since
        )
        GROUP BY org, namespace, scope, operation, user_id
    """


# The Postgres authority's spend: the named users are read for the pairs in `{read}`.
_SPEND_SQL = _spend("(org, namespace) IN {read:Array(Tuple(String, String))}", registry=False)
# The registry columns a check reads.
_POLICY = ("daily_cost_cap_usd", "daily_user_cost_cap_usd", "budget_alert_inbox")


type _Key = tuple[str, str]


@dataclass(frozen=True)
class _Entry:
    """One namespace's policy and spend as `_read` read them; never changed."""

    read_at: float  # time.monotonic() before the read
    policy: dict[str, Any]  # its loom.namespaces caps and inbox; {} without a row
    ops: dict[str, float]  # spend by operation
    users: dict[str, float] | None  # spend by named user; None when not read

    def fresh(self) -> bool:
        return time.monotonic() - self.read_at < float(settings.budget_spend_cache_seconds)


# Which named users a read returns: none, those of a namespace a positive user cap
# applies to, or every namespace's (a status call that asks for a user).
type _Users = Literal["none", "capped", "all"]


async def _read(pairs: list[_Key], *, users: _Users, ch: Any | None = None) -> dict[_Key, _Entry]:
    """One entry per pair, read in one statement; under the Postgres authority, the caps
    from the registry's head, then the spend."""
    from server.core.ch import get_client

    started = time.monotonic()
    every = users == "all" or float(settings.default_daily_user_cost_cap_usd) > 0
    params: dict[str, Any] = {"pairs": pairs}
    if users != "none":
        params["users"] = every
    found: dict[_Key, tuple[dict[str, Any], dict[str, float], dict[str, float]]] = {
        pair: ({}, {}, {}) for pair in pairs
    }
    # A namespace's row says whether its users were read; with no row it has no user cap
    # of its own, and `{users}` alone decided.
    users_read = dict.fromkeys(pairs, bool(params.get("users")))
    if pg.enabled():
        for row in await pg_registry.keyed(("org", "namespace", *_POLICY), pairs):
            pair = (row["org"], row["namespace"])
            found[pair][0].update({c: row[c] for c in _POLICY})
            users_read[pair] = users != "none" and (every or row["daily_user_cost_cap_usd"] > 0)
        read = [pair for pair in pairs if users_read[pair]]
        rows = await (ch or get_client()).query_all(
            _SPEND_SQL, params={"pairs": pairs, "read": read}
        )
    else:
        rows = await (ch or get_client()).query_all(
            spend_sql(with_users=users != "none"), params=params
        )
    for r in rows:
        pair = (str(r["org"]), str(r["namespace"]))
        policy, ops, figures = found[pair]
        if r["scope"] == "p":
            policy.update(daily_cost_cap_usd=r["cap"], daily_user_cost_cap_usd=r["user_cap"])
            policy["budget_alert_inbox"] = r["inbox"]
            users_read[pair] = bool(r["users_read"])
            continue
        spent = float(r["spent"])
        if r["scope"] != "u":
            ops[r["operation"]] = ops.get(r["operation"], 0.0) + spent
        if r["scope"] != "n" and r["user_id"]:
            figures[r["user_id"]] = figures.get(r["user_id"], 0.0) + spent
    return {
        pair: _Entry(started, policy, ops, figures if users_read[pair] else None)
        for pair, (policy, ops, figures) in found.items()
    }


async def namespaces_over_cap(
    pairs: Iterable[tuple[str, str]],
    *,
    operation: str = "",
    share: float = 1.0,
    fail_open: bool = True,
    ch: Any | None = None,
) -> dict[tuple[str, str], bool]:
    """`namespace_over_cap` for a set of namespaces in ONE uncached read (`_read`); a
    namespace without a `namespaces` row, or with cap 0, takes
    `settings.default_daily_cost_cap_usd`; cap 0 on both tiers is uncapped. The
    entity extractor asks once per pass for the namespaces of the rows it is
    about to extract, instead of two point reads per namespace. With `operation`, a
    namespace is also over once that operation's own spend reaches `share` of the cap
    (a worker held to its part of the cap). On a read error every pair reads
    `not fail_open`, as the single form does."""
    wanted = sorted({(str(o), str(n)) for o, n in pairs})
    try:
        return await namespaces_over_share(wanted, operation=operation, share=share, ch=ch)
    except Exception:
        log.warning(
            "budget guard failed for %d namespaces (%s)",
            len(wanted),
            "proceeding without cap" if fail_open else "taken as over the cap",
            exc_info=True,
        )
        return dict.fromkeys(wanted, not fail_open)


async def namespaces_over_share(
    pairs: Iterable[tuple[str, str]],
    *,
    operation: str = "",
    share: float = 1.0,
    reserve: float = 0.0,
    fallback_cap: float = 0.0,
    ch: Any | None = None,
) -> dict[tuple[str, str], bool]:
    """`namespaces_over_cap` with no choice made for a failed read: it raises, for a
    caller that answers an unreadable spend apart from a spent one. With `operation`, a
    namespace is also over once the namespace's whole spend reaches the `reserve` it keeps
    for the callers without a share, and, uncapped, once the operation's own spend
    reaches `fallback_cap` (`BudgetSnapshot.over`)."""
    wanted = sorted({(str(o), str(n)) for o, n in pairs})
    if not wanted:
        return {}
    read = await _read(wanted, users="none", ch=ch)
    return {
        pair: _snapshot(entry, operation, "").over(
            "", operation, share, reserve=reserve, fallback_cap=fallback_cap
        )
        for pair, entry in read.items()
    }


def effective_cap(ns_cap: Any) -> tuple[float, Literal["namespace", "global", "uncapped"]]:
    """(cap, where it came from): the namespace's own cap when set above 0,
    else the server default; 0 on both tiers is uncapped."""
    own = float(ns_cap or 0.0)
    if own > 0:
        return own, "namespace"
    default = float(settings.default_daily_cost_cap_usd)
    return (default, "global") if default > 0 else (0.0, "uncapped")


def _over(
    cap: float, spent: float, own: float, operation: str, share: float, reserve: float = 0.0
) -> bool:
    """Over the whole cap, or, for `operation`, its own spend over its share of it, or the
    namespace's spend into the `reserve` kept for the callers without a share."""
    return spent >= cap or (
        bool(operation) and (own >= share * cap or spent >= (1 - reserve) * cap)
    )


@dataclass(frozen=True)
class BudgetSnapshot:
    cap: float
    cap_source: Literal["namespace", "global", "uncapped"]
    user_cap: float
    user_cap_source: Literal["namespace_user", "global_user", "uncapped"]
    spent: float = 0.0
    own: float = 0.0
    user_spent: float = 0.0
    inbox: str = ""

    def ratio(self, user_id: str) -> float:
        return max(
            self.spent / self.cap if self.cap > 0 else 0.0,
            self.user_spent / self.user_cap if user_id and self.user_cap > 0 else 0.0,
        )

    def over(
        self,
        user_id: str,
        operation: str,
        share: float,
        *,
        reserve: float = 0.0,
        fallback_cap: float = 0.0,
    ) -> bool:
        """Over the namespace's cap (or `operation`'s share of it, or into the `reserve`
        its other callers keep), or, with no cap, `operation`'s own spend over
        `fallback_cap` (0: unbounded), or over the named user's cap. A user's spend is
        read across operations: no caller holds a user to one operation's share."""
        whole = (
            _over(self.cap, self.spent, self.own, operation, share, reserve)
            if self.cap > 0
            else bool(operation) and fallback_cap > 0 and self.own >= fallback_cap
        )
        return whole or (bool(user_id) and self.user_cap > 0 and self.user_spent >= self.user_cap)


def effective_user_cap(
    ns_cap: Any,
) -> tuple[float, Literal["namespace_user", "global_user", "uncapped"]]:
    own = float(ns_cap or 0.0)
    if own > 0:
        return own, "namespace_user"
    default = float(settings.default_daily_user_cost_cap_usd)
    return (default, "global_user") if default > 0 else (0.0, "uncapped")


def named_user(user_id: str | None) -> str:
    from server.core.naming import named

    return named(user_id) or ""


def _snapshot(entry: _Entry, operation: str, uid: str) -> BudgetSnapshot:
    """The figures a check of `operation` by named user `uid` reads off `entry`. An entry
    read without users had no user cap when read, and reads no user spend."""
    cap, source = effective_cap(entry.policy.get("daily_cost_cap_usd"))
    user_cap, user_source = effective_user_cap(entry.policy.get("daily_user_cost_cap_usd"))
    return BudgetSnapshot(
        cap=cap,
        cap_source=source,
        user_cap=user_cap,
        user_cap_source=user_source,
        spent=sum(entry.ops.values()),
        own=entry.ops.get(operation, 0.0),
        user_spent=(entry.users or {}).get(uid, 0.0) if uid else 0.0,
        inbox=str(entry.policy.get("budget_alert_inbox") or ""),
    )


def _stale_s() -> float:
    return max(
        float(settings.budget_spend_stale_seconds), float(settings.budget_spend_cache_seconds)
    )


# not a setting: a memory bound
_ENTRIES_MAX = 50_000
# not a setting: a memory bound, about 50 MB at about 100 bytes a user figure
_USER_FIGURES_MAX = 500_000
# not a setting: the refresh's load is one statement a second per process, whatever the TTL
_GATHER_S = 1.0
# not a setting: a check that must read in line sends none this long after a failed read
_INLINE_RETRY_S = 1.0

# One entry per namespace, kept for the stale window; `_Entry.fresh` says whether it
# still answers every check.
_entries: TtlCache[_Key, _Entry] = TtlCache(
    _stale_s,
    name="budget.namespace",
    maxsize=_ENTRIES_MAX,
    weigh=lambda entry: 1 + len(entry.users or ()),
    maxweight=_USER_FIGURES_MAX,
)
# When each namespace's last read failed, kept while it backs off.
# not a setting: a memory bound
_failed_at: TtlCache[_Key, float] = TtlCache(1.0, name="budget.failed_at", maxsize=50_000)
# The read in flight per (org, namespace, whether it reads every named user), the
# background read's included.
_loading: dict[tuple[str, str, bool], tuple[asyncio.Task[Any], int | None]] = {}
_waiting: set[_Key] = set()  # stale keys for the next background read
_refresher: asyncio.Task[None] | None = None


class BudgetUnread(BackendUnavailableError):
    """The namespace's budget read failed less than a second ago, so this check sends
    none: ask again in a second."""


def _back_off(key: _Key) -> None:
    """No background read of `key` for half to one `budget_spend_cache_seconds`, at least
    a second, drawn so that processes that failed together do not retry together."""
    ttl = float(settings.budget_spend_cache_seconds)
    _failed_at.put(key, time.monotonic(), ttl_s=max(1.0, random.uniform(ttl / 2, ttl)))


async def _load(keys: list[_Key], users: _Users) -> dict[_Key, _Entry]:
    """Read `keys` in one statement and keep their entries, unless a `forget` ran
    meanwhile; a failed read backs them off."""
    generation = _entries.generation  # a `forget` while the read runs voids its puts
    try:
        read = await _read(keys, users=users)
    except Exception:
        for key in keys:
            _back_off(key)
        raise
    for key in keys:
        _failed_at.pop(key)
    if float(settings.budget_spend_cache_seconds) > 0:
        for key, entry in read.items():
            _entries.put(key, entry, started=entry.read_at, generation=generation)
    return read


async def _load_one(key: _Key, users: _Users) -> _Entry:
    """`key` read now, in line. Concurrent reads of one key share one; one that reads
    users also answers a call that wants none, never the other way round."""
    org, namespace = key
    if users == "capped" and (org, namespace, True) in _loading:
        users = "all"
    read = await shared_load(
        _loading, (org, namespace, users == "all"), None, lambda: _load([key], users)
    )
    entry: _Entry = read[key]
    return entry


def _in_flight(key: _Key) -> bool:
    return (*key, False) in _loading or (*key, True) in _loading


def _refresh_later(key: _Key) -> None:
    """Read `key` again in the background, with every key that goes stale within the
    same second: one statement for them all."""
    global _refresher
    if _in_flight(key):
        return
    _waiting.add(key)
    if _refresher is None or _refresher.done():
        _refresher = detached_task(_refresh(), name="budget.refresh")


async def _refresh() -> None:
    from server.core.ch import set_query_tag

    set_query_tag("budget.refresh")
    while _waiting:
        await asyncio.sleep(_GATHER_S)
        keys = sorted(key for key in _waiting if not _in_flight(key))
        _waiting.clear()
        if keys:
            await _read_again(keys)


async def _read_again(keys: list[_Key]) -> None:
    """One read of `keys`, entered as the read in flight of each, so that a check that
    must read one of them in line waits for it rather than sending its own."""
    read = asyncio.get_running_loop().create_task(_load(keys, "capped"))
    flights = [(org, namespace, False) for org, namespace in keys]
    for flight in flights:
        _loading[flight] = (read, None)
    try:
        await read
    except Exception as e:  # noqa: BLE001 — the keys back off; their old entries answer
        log.warning("budget refresh of %d namespaces failed: %s", len(keys), e)
    finally:
        for flight in flights:
            if _loading.get(flight, (None, None))[0] is read:
                del _loading[flight]


async def _entry(key: _Key, *, users: _Users, stale: bool) -> _Entry:
    """`key`'s entry: a fresh one; with `stale`, one inside the stale window too, read
    again in the background unless `key` backs off. Else read now, unless the last read
    of `key` failed less than `_INLINE_RETRY_S` ago: then this raises without a read."""
    # A TTL of 0 reads on every call.
    entry = _entries.get(key) if float(settings.budget_spend_cache_seconds) > 0 else None
    if entry is not None and (entry.users is not None or users != "all"):
        if entry.fresh():
            return entry
        if stale:
            if key in _failed_at:
                metrics.record_budget_backoff_served()
            else:
                _refresh_later(key)
            return entry
    failed_at = _failed_at.get(key)
    if failed_at is not None and time.monotonic() - failed_at < _INLINE_RETRY_S:
        raise BudgetUnread(f"the budget of {key[1]!r} could not be read: ask again in a second")
    return await _load_one(key, users)


async def budget_snapshot(
    org: str,
    namespace: str,
    *,
    operation: str = "",
    user_id: str = "",
    for_status: bool = False,
    serve: Literal["fresh", "stale", "uncached"] = "fresh",
) -> BudgetSnapshot:
    """The namespace's caps and spend for `operation` and the named user, shared by
    status and the guards: from this process's entry read within
    `budget_spend_cache_seconds`, else read now. `stale`: an entry inside the stale window
    answers too (a fail-open check). `uncached`: always read now (a background spender).
    `for_status` reads the named user's spend even with no user cap. A read that fails
    raises."""
    uid = named_user(user_id)
    users: _Users = "all" if for_status and uid else "capped"
    key = (org, namespace)
    if serve == "uncached":
        # Kept for no other check: it reads users only when it names one.
        entry = (await _read([key], users=users if uid else "none"))[key]
    else:
        entry = await _entry(key, users=users, stale=serve == "stale")
    snapshot = _snapshot(entry, operation, uid)
    if snapshot.inbox:
        from server.observability.budget_notifications import BudgetWarning, notify

        share = float(settings.cost_budget_alert_share)
        observed_at = time.time()
        for who, limit, spent in (
            ("", snapshot.cap, snapshot.spent),
            (uid, snapshot.user_cap if uid else 0.0, snapshot.user_spent),
        ):
            if limit > 0 and spent >= share * limit:
                notify(
                    BudgetWarning(
                        org, namespace, snapshot.inbox, who, limit, spent, share, observed_at
                    )
                )
    return snapshot


def forget(org: str, namespace: str) -> None:
    """Drop this process's entry for the namespace and its reads in flight, after a write
    of its caps or inbox, so the next check here reads them again. That read, like every
    other process's, sees the write once it reached the replica the read lands on."""
    _entries.pop((org, namespace))
    for every in (False, True):
        _loading.pop((org, namespace, every), None)


def forget_org(org: str) -> None:
    """Drop this process's entries of the org and their reads in flight: a user erasure
    scrubbed its spend rows."""
    _entries.pop_where(lambda key, _: key[0] == org)
    for flight in [flight for flight in _loading if flight[0] == org]:
        del _loading[flight]


async def namespace_over_cap(
    org: str,
    namespace: str,
    *,
    operation: str = "",
    share: float = 1.0,
    reserve: float = 0.0,
    fallback_cap: float = 0.0,
    fail_open: bool = True,
    user_id: str = "",
) -> bool:
    """True when the namespace or supplied named user has hit its daily ceiling; with
    `operation`, also once that operation's spend has reached `share` of it, the
    namespace's spend its `reserve`, or, uncapped, the operation's spend `fallback_cap`
    (`BudgetSnapshot.over`). A failed read is
    under the cap (a budget-read blip never halts a request), or over it with
    `fail_open=False` (a background spender, which reads uncached so it sees the spend
    it has flushed)."""
    try:
        return await operation_over_share(
            org,
            namespace,
            operation=operation,
            share=share,
            reserve=reserve,
            fallback_cap=fallback_cap,
            user_id=user_id,
            serve="stale" if fail_open else "uncached",
        )
    except BudgetUnread:
        pass  # its read failed a moment ago, and was logged then
    except Exception:  # the caller chose which way a failed read goes
        log.warning(
            "budget guard failed for %s/%s (%s)",
            org,
            namespace,
            "proceeding without cap" if fail_open else "taken as over the cap",
            exc_info=True,
        )
    if fail_open:
        metrics.record_budget_unverified()
    return not fail_open


async def operation_over_share(
    org: str,
    namespace: str,
    *,
    operation: str = "",
    share: float = 1.0,
    reserve: float = 0.0,
    fallback_cap: float = 0.0,
    user_id: str = "",
    serve: Literal["fresh", "stale", "uncached"] = "fresh",
) -> bool:
    """`namespace_over_cap` with no choice made for a failed read: it raises, for a
    caller that answers an unreadable spend apart from a spent one. A fresh entry answers
    it, unless `serve` says otherwise (`budget_snapshot`): a background spender reads
    `uncached`, so it sees the spend it has flushed."""
    snapshot = await budget_snapshot(
        org, namespace, operation=operation, user_id=user_id, serve=serve
    )
    return snapshot.over(
        named_user(user_id), operation, share, reserve=reserve, fallback_cap=fallback_cap
    )


async def namespace_budget_ratio(org: str, namespace: str, *, user_id: str = "") -> float:
    """Largest daily spend fraction of the namespace and supplied named user's caps.

    0.0 when no cap is configured (or on any read error — fail open, like
    `namespace_over_cap`), so a caller can treat >= 1.0 as capped and a
    value in between as budget PRESSURE. The same read as `namespace_over_cap`;
    callers that need both should call this once and derive the boolean.
    """
    try:
        snapshot = await budget_snapshot(org, namespace, user_id=user_id, serve="stale")
        return snapshot.ratio(named_user(user_id))
    except BudgetUnread:
        pass  # its read failed a moment ago, and was logged then
    except Exception:  # fail open: a budget-read blip never halts the caller
        log.warning(
            "budget: ratio check failed for %s/%s; treating as 0",
            org,
            namespace,
            exc_info=True,
        )
    metrics.record_budget_unverified()
    return 0.0
