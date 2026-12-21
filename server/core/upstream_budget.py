"""One upstream budget per (org, credential, upstream, method class), held in the
deployment's store, so every process calling an upstream on one credential keeps to one
limit, one pause and one set of fair shares (docs/architecture/upstream-budgets.md).

Each call reads the budget with the store's clock, decides with the pure `gcra` and writes
the new state by a compare-and-set on the budget's fencing token: a row of
`loom.upstream_budgets` under the Postgres memory authority, a key of the KeeperMap
`loom.upstream_budgets_km` otherwise. A call reads and decides at most `CAS_ATTEMPTS`
times, with a full-jitter wait after each conflict, then answers `contended`. A grant
commits durably; a refusal writes at most the caller's seen mark, which is never retried. A
store that does not answer grants nothing: `acquire`, `reserve` and `states_for` raise
`Unavailable`, so no upstream call is made. Each call tags its ClickHouse statements
`upstream_budget.<call>` for its own duration, leaving the caller's tag in place after it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from server.core import ch, ch_errors, gcra, pg
from server.core.errors import BackendUnavailableError
from server.core.leases import key_exists
from server.settings import settings

log = logging.getLogger(__name__)

CAS_ATTEMPTS = 6  # not a setting: conflicts past it answer `contended`, which the caller waits out
BACKOFF_BASE_S = 0.005  # not a setting: the full-jitter base between two conflicting writes
BACKOFF_CAP_S = 0.2  # not a setting: the full-jitter cap between two conflicting writes
STORE_WAIT_S = 1.0  # not a setting: the longest a draw waits for the store before it refuses
MAX_DRAW = 100  # not a setting: the tokens one acquire may take
MAX_BUDGETS = 1000  # not a setting: the budgets one states_for may name
MAX_WANT_RPS = 10_000.0  # not a setting: the largest reservation one holder may ask for
# not a setting: a key part, principal or holder longer than this is refused
MAX_PART = 256
# not a setting: the hex digits of a principal's digest, its key in a budget's shares and holds
SHARE_KEY_HEX = 16
LIVE_WEIGHT = 1.0  # not a setting: a live principal's weight; the sync weight is a setting
STATS: dict[str, int] = {"conflicts": 0, "contended": 0, "unavailable": 0, "unwritten_reports": 0}


def _check_part(name: str, value: str) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_PART or pg.unstorable(value):
        raise ValueError(
            f"an upstream budget's {name} is 1 to {MAX_PART} characters, with no NUL "
            "character or lone surrogate"
        )


@dataclass(frozen=True, slots=True)
class BudgetKey:
    """A budget's identity: the credential's id (never its secret), the upstream (a source
    kind) and a method class of the upstream's client."""

    org: str
    credential_id: str
    upstream: str
    method_class: str = "default"

    def __post_init__(self) -> None:
        for name in ("org", "credential_id", "upstream", "method_class"):
            _check_part(name, getattr(self, name))
        if pg.unstorable_key([self.org, self.credential_id, self.upstream, self.method_class]):
            raise ValueError(
                f"an upstream budget's key is at most {pg.KEY_MAX_BYTES} bytes of UTF-8 in all"
            )

    @property
    def keeper_key(self) -> str:
        """The KeeperMap key: a fixed width that no separator in a part can collide on."""
        parts = [self.org, self.credential_id, self.upstream, self.method_class]
        return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Declared:
    """A limit the caller declares for a budget: the admin's, or the upstream's documented
    rate."""

    rps: float
    burst: float | None = None

    def __post_init__(self) -> None:
        if not (math.isfinite(self.rps) and self.rps > 0):
            raise ValueError("a declared rate is a finite number of calls a second above 0")
        if self.burst is not None and not (math.isfinite(self.burst) and self.burst >= 1):
            raise ValueError("a declared burst is a finite number of calls, at least 1")


@dataclass(frozen=True, slots=True)
class Grant:
    tokens: int
    lease_until: datetime  # send the granted calls before this, or draw again
    at: datetime  # the store's clock at the decision


@dataclass(frozen=True, slots=True)
class Deny:
    retry_after_s: float
    reason: gcra.DenyReason
    paused_until: datetime | None


@dataclass(frozen=True, slots=True)
class Reservation:
    """A remote holder's share, which the holder paces its own calls to."""

    rps: float
    until: datetime
    paused_until: datetime | None
    at: datetime  # until - at is the holder's time left


@dataclass(frozen=True, slots=True)
class BudgetState:
    key: BudgetKey
    rate_rps: float
    declared_rps: float | None
    learned_rps: float | None
    paused_until: datetime | None  # None once passed
    throttled_24h: int
    principals: int


class Unavailable(BackendUnavailableError):
    """The upstream budget store did not answer: no upstream call is made."""


class _Store(Protocol):
    name: str

    async def read(self, key: BudgetKey) -> tuple[gcra.State, float]: ...

    async def write(
        self, key: BudgetKey, read: gcra.State, new: gcra.State, *, durable: bool
    ) -> bool: ...

    async def scan(
        self, org: str, keys: Sequence[BudgetKey]
    ) -> list[tuple[BudgetKey, gcra.State, float]]: ...


# Times travel as float8 epoch seconds, so '-infinity' reads as -inf with no driver mapping.
_PG_COLUMNS = """fencing_token, EXTRACT(EPOCH FROM tat)::float8 AS tat, declared_rps,
       header_rps, learned_rps, EXTRACT(EPOCH FROM clean_since)::float8 AS clean_since,
       EXTRACT(EPOCH FROM last_decrease)::float8 AS last_decrease,
       EXTRACT(EPOCH FROM paused_until)::float8 AS paused_until, shares, holds, throttled"""
# One row always: the clock, joined with the key's row if there is one.
_PG_READ = f"""
SELECT b.*, EXTRACT(EPOCH FROM c.now)::float8 AS now
FROM (SELECT clock_timestamp() AS now) c
LEFT JOIN (SELECT {_PG_COLUMNS} FROM loom.upstream_budgets
           WHERE org = $1 AND credential_id = $2 AND upstream = $3 AND method_class = $4) b
  ON true
"""
# A write lands only on the token it read. Only a durable write's commit waits for its WAL
# flush, and for the synchronous standbys where they are configured; the setting is the
# transaction's own, so the pooled session keeps none of it.
_PG_UPDATE = """
WITH w AS (
  UPDATE loom.upstream_budgets SET
    fencing_token = fencing_token + 1, tat = to_timestamp($6), declared_rps = $7,
    header_rps = $8, learned_rps = $9, clean_since = to_timestamp($10),
    last_decrease = to_timestamp($11),
    paused_until = to_timestamp(NULLIF($12, '-Infinity'::float8)), shares = $13::jsonb,
    holds = $14::jsonb, throttled = $15::jsonb, updated_at = clock_timestamp()
  WHERE org = $1 AND credential_id = $2 AND upstream = $3 AND method_class = $4
    AND fencing_token = $5
  RETURNING fencing_token)
SELECT w.fencing_token,
       set_config('synchronous_commit',
                  CASE WHEN w.fencing_token IS NOT NULL AND $16 THEN 'on' ELSE 'off' END, true)
FROM (SELECT 1) one LEFT JOIN w ON true
"""
# The first write of a key: of two, one inserts and the other reads a conflict.
_PG_INSERT = """
INSERT INTO loom.upstream_budgets (org, credential_id, upstream, method_class, fencing_token,
    tat, declared_rps, header_rps, learned_rps, clean_since, last_decrease, paused_until,
    shares, holds, throttled)
VALUES ($1, $2, $3, $4, 1, to_timestamp($5), $6, $7, $8, to_timestamp($9), to_timestamp($10),
        to_timestamp(NULLIF($11, '-Infinity'::float8)), $12::jsonb, $13::jsonb, $14::jsonb)
ON CONFLICT (org, credential_id, upstream, method_class) DO NOTHING
RETURNING fencing_token
"""
_PG_SCAN = f"""
SELECT credential_id, upstream, method_class, {_PG_COLUMNS},
       EXTRACT(EPOCH FROM clock_timestamp())::float8 AS now
FROM loom.upstream_budgets
WHERE org = $1 AND (credential_id, upstream, method_class) IN
      (SELECT * FROM unnest($2::text[], $3::text[], $4::text[]))
"""


_PG_STATE = (
    "tat",
    "declared_rps",
    "header_rps",
    "learned_rps",
    "clean_since",
    "last_decrease",
    "paused_until",
    "shares",
    "holds",
    "throttled",
)


def _pg_state(row: Mapping[str, Any]) -> gcra.State:
    """A row's state: its time columns are epoch seconds (`-inf` for '-infinity', None for
    an unset pause), its JSON columns decoded by the pool's codec."""
    return gcra.from_json(int(row["fencing_token"]), {c: row[c] for c in _PG_STATE})


def _pg_values(state: gcra.State) -> list[Any]:
    """The written columns from `tat` on, in statement order; the JSON columns go to the
    pool's codec as objects."""
    body = gcra.to_json(state)
    return [
        state.tat,
        state.declared_rps,
        state.header_rps,
        state.learned_rps,
        state.clean_since,
        state.last_decrease,
        state.paused_until,
        body["shares"],
        body["holds"],
        body["throttled"],
    ]


class _PgBudgets:
    """Rows of `loom.upstream_budgets`, under the Postgres memory authority."""

    name = "postgres"

    async def read(self, key: BudgetKey) -> tuple[gcra.State, float]:
        parts = (key.org, key.credential_id, key.upstream, key.method_class)
        row = await pg.fetchrow(_PG_READ, *parts)
        now = float(row["now"])
        if row["fencing_token"] is None:
            return gcra.EMPTY, now
        return _pg_state(row), now

    async def write(
        self, key: BudgetKey, read: gcra.State, new: gcra.State, *, durable: bool
    ) -> bool:
        parts = (key.org, key.credential_id, key.upstream, key.method_class)
        if read.fencing_token == 0:
            return await pg.fetchrow(_PG_INSERT, *parts, *_pg_values(new)) is not None
        row = await pg.fetchrow(_PG_UPDATE, *parts, read.fencing_token, *_pg_values(new), durable)
        return row is not None and row["fencing_token"] is not None

    async def scan(
        self, org: str, keys: Sequence[BudgetKey]
    ) -> list[tuple[BudgetKey, gcra.State, float]]:
        rows = await pg.fetch(
            _PG_SCAN,
            org,
            [k.credential_id for k in keys],
            [k.upstream for k in keys],
            [k.method_class for k in keys],
        )
        return [
            (
                BudgetKey(org, r["credential_id"], r["upstream"], r["method_class"]),
                _pg_state(r),
                float(r["now"]),
            )
            for r in rows
        ]


_BOUNDED = f"max_execution_time = {STORE_WAIT_S:g}"
# One row always: an empty array marks a missing key.
_KM_READ = (
    "SELECT toUnixTimestamp64Micro(now64(6)) AS now_us, "
    "groupArray((fencing_token, state)) AS found "
    "FROM loom.upstream_budgets_km WHERE budget_key = {k:String}"
)
# Under strict mode one INSERT of a key lands; another reads "Node exists".
_KM_CREATE = (
    "INSERT INTO loom.upstream_budgets_km "
    "(budget_key, org, credential_id, upstream, method_class, fencing_token, state, "
    f"updated_at) SETTINGS keeper_map_strict_mode = 1, {_BOUNDED} "
    "VALUES ({k:String}, {org:String}, {cred:String}, {up:String}, {mc:String}, 1, "
    "{state:String}, now64(3))"
)
_STALE = "stale upstream budget token"
# Lands only on the token it read, else raises: a token moved before the update read the
# key fails its throwIf, and one moved between that read and the Keeper write fails strict
# mode's version check ("Bad version"). So the statement answers whether it landed, with no
# read-back. A key deleted with its org since the read takes no write and raises nothing.
_KM_WRITE = (
    "ALTER TABLE loom.upstream_budgets_km UPDATE "
    f"fencing_token = {{t1:UInt64}} + throwIf(fencing_token != {{t:UInt64}}, '{_STALE}'), "
    "state = {state:String}, updated_at = now64(3) "
    "WHERE budget_key = {k:String} "
    f"SETTINGS keeper_map_strict_mode = 1, {_BOUNDED}"
)
# Point reads of the named keys: a filter on any other column would read every key.
_KM_SCAN = (
    "SELECT credential_id, upstream, method_class, fencing_token, state, "
    "toUnixTimestamp64Micro(now64(6)) AS now_us "
    "FROM loom.upstream_budgets_km WHERE budget_key IN {keys:Array(String)} "
    f"LIMIT {MAX_BUDGETS}"
)


def _keeper_conflict(e: BaseException) -> bool:
    """Another writer changed the key first: the update's throwIf refusal, or strict mode's
    "Bad version" or "Node exists". Another error that quotes the statement, and so its
    throwIf literal, is no conflict, nor is a Keeper connection loss, which arrives as
    KEEPER_EXCEPTION too: both refuse."""
    return ch_errors.is_throw_if_refusal(e, _STALE) or "Bad version" in str(e) or key_exists(e)


def _keeper_state(token: Any, state: Any) -> gcra.State:
    try:
        data = json.loads(state)
    except (TypeError, ValueError):
        data = None
    return gcra.from_json(int(token), data)


class _KeeperBudgets:
    """Keys of the KeeperMap `loom.upstream_budgets_km`, under the ClickHouse authority.
    Every Keeper write is durable, so `durable` changes nothing here."""

    name = "keeper"

    def __init__(self, client: Any) -> None:
        self.ch = client

    async def read(self, key: BudgetKey) -> tuple[gcra.State, float]:
        row = await self.ch.query_one(_KM_READ, {"k": key.keeper_key})
        now = int(row["now_us"]) / 1e6
        if not row["found"]:
            return gcra.EMPTY, now
        token, state = row["found"][0]
        return _keeper_state(token, state), now

    async def write(
        self, key: BudgetKey, read: gcra.State, new: gcra.State, *, durable: bool
    ) -> bool:
        """Whether the write landed. A write the driver sent again after it landed reads as
        a conflict, so the budget counts a grant nobody uses: it can only grant less."""
        params: dict[str, Any] = {
            "k": key.keeper_key,
            "state": json.dumps(gcra.to_json(new), separators=(",", ":")),
        }
        if read.fencing_token == 0:
            sql = _KM_CREATE
            params |= {
                "org": key.org,
                "cred": key.credential_id,
                "up": key.upstream,
                "mc": key.method_class,
            }
        else:
            sql = _KM_WRITE
            params |= {"t": read.fencing_token, "t1": read.fencing_token + 1}
        try:
            await self.ch.execute(sql, params)
        except Exception as e:  # a conflict is an answer; any other error is raised
            if not _keeper_conflict(e):
                raise
            return False
        return True

    async def scan(
        self, org: str, keys: Sequence[BudgetKey]
    ) -> list[tuple[BudgetKey, gcra.State, float]]:
        rows = await self.ch.query_all(_KM_SCAN, {"keys": [k.keeper_key for k in keys]})
        return [
            (
                BudgetKey(org, r["credential_id"], r["upstream"], r["method_class"]),
                _keeper_state(r["fencing_token"], r["state"]),
                int(r["now_us"]) / 1e6,
            )
            for r in rows
        ]


def _store() -> _Store:
    """Rows under the Postgres memory authority, KeeperMap keys otherwise, as
    `leases._store` chooses."""
    return _PgBudgets() if pg.enabled() else _KeeperBudgets(ch.get_client())


def policy(declared: Declared | None) -> gcra.Policy:
    """The settings and a declared limit, read on every call so a change applies at the
    next draw."""
    return gcra.Policy(
        unknown_rps=settings.upstream_budget_unknown_rps,
        lease_s=float(settings.upstream_budget_lease_seconds),
        fair_share=settings.upstream_budget_fair_share,
        declared_rps=declared.rps if declared else None,
        burst=declared.burst if declared else None,
    )


def share_key(principal: str) -> str:
    """How a budget's state names `principal`, as its share's key and its holds'
    principal: a pseudonymous digest. Unsalted, so it hides no principal from whoever
    guesses it, but neither store holds one in clear."""
    return hashlib.sha256(principal.encode()).hexdigest()[:SHARE_KEY_HEX]


def _caller(principal: str, cls: gcra.PrincipalClass) -> gcra.Caller:
    _check_part("principal", principal)
    if cls not in gcra.PRINCIPAL_CLASSES:
        raise ValueError(
            f"an upstream budget's principal class is one of {', '.join(gcra.PRINCIPAL_CLASSES)}"
        )
    weight = LIVE_WEIGHT if cls == "live" else settings.upstream_budget_sync_weight
    return gcra.Caller(share_key(principal), cls, weight)


def _at(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


def _paused(state: gcra.State, now: float) -> datetime | None:
    return _at(state.paused_until) if state.paused_until > now else None


def _missed(op: str, outcome: str) -> None:
    """Count a draw the store left undecided (`contended`, `unavailable`), or an observation
    it left unwritten, which `report` counts apart."""
    STATS["unwritten_reports" if op == "report" else outcome] += 1


def _unavailable(
    op: str, store: _Store, upstream: str, method_class: str, e: BaseException
) -> Unavailable:
    """Count and log a store failure, never naming the credential. A Postgres refusal is a
    bug in the statement, logged as an error; an unwritten observation costs only learning,
    logged as information."""
    _missed(op, "unavailable")
    if isinstance(e, pg.PostgresRefusedError):
        level = logging.ERROR
    else:
        level = logging.INFO if op == "report" else logging.WARNING
    log.log(
        level,
        "upstream budget: the store failed: op=%s store=%s upstream=%s class=%s error=%s",
        op,
        store.name,
        upstream,
        method_class,
        type(e).__name__,
    )
    return Unavailable("the upstream budget store did not answer", operation=op)


async def _decided[T](
    key: BudgetKey,
    op: str,
    decide: Callable[[gcra.State, float], tuple[T, gcra.State | None, bool]],
    contended: Callable[[float], T],
    *,
    within_s: float | None,
) -> T:
    """Read, decide with `decide(state, now)` (the answer, the state to write or None, and
    whether the write must be durable) and write by compare-and-set; a conflict reads again.
    Raises Unavailable when the store fails or gives no answer in time."""
    store = _store()
    wait = STORE_WAIT_S if within_s is None else min(STORE_WAIT_S, within_s)
    if wait <= 0:
        raise Unavailable("no time is left to ask the upstream budget store", operation=op)
    answered = False
    try:
        with ch.query_tag(f"upstream_budget.{op}"):
            async with asyncio.timeout(wait):
                now = 0.0
                for attempt in range(CAS_ATTEMPTS):
                    state, now = await store.read(key)
                    answered = True
                    answer, new, durable = decide(state, now)
                    if new is None or await store.write(key, state, new, durable=durable):
                        return answer
                    if not durable:
                        return answer  # a seen mark lost to another writer: that writer's counts
                    STATS["conflicts"] += 1
                    await asyncio.sleep(
                        random.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt))
                    )
                _missed(op, "contended")
                return contended(now)
    except TimeoutError as e:
        if answered:
            _missed(op, "contended")
            return contended(time.time())
        raise _unavailable(op, store, key.upstream, key.method_class, e) from None
    except Exception as e:  # any other store failure grants nothing: fails closed
        raise _unavailable(op, store, key.upstream, key.method_class, e) from e


async def acquire(
    key: BudgetKey,
    n: int,
    cls: gcra.PrincipalClass,
    *,
    principal: str,
    declared: Declared | None = None,
    within_s: float | None = None,
) -> Grant | Deny:
    """Draw `n` calls from the budget for `principal`: a Grant to send them before its
    `lease_until`, or a Deny naming the wait. Raises Unavailable when the store cannot
    answer within `min(within_s, STORE_WAIT_S)`."""
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_DRAW:
        raise ValueError(f"an upstream budget draw takes 1 to {MAX_DRAW} calls")
    caller = _caller(principal, cls)
    pol = policy(declared)

    def decide(state: gcra.State, now: float) -> tuple[Grant | Deny, gcra.State | None, bool]:
        verdict = gcra.decide(state, caller, n, now, pol)
        if isinstance(verdict, gcra.Admit):
            return Grant(n, _at(now + pol.lease_s), _at(now)), verdict.state, True
        deny = Deny(verdict.retry_after_s, verdict.reason, _paused(state, now))
        return deny, verdict.state, False

    def contended(_now: float) -> Grant | Deny:
        return Deny(gcra.MIN_WAIT_S * 2**CAS_ATTEMPTS, "contended", None)

    return await _decided(key, "acquire", decide, contended, within_s=within_s)


async def reserve(
    key: BudgetKey,
    cls: gcra.PrincipalClass,
    *,
    principal: str,
    holder: str,
    want_rps: float,
    declared: Declared | None = None,
    within_s: float | None = None,
) -> Reservation:
    """Reserve up to `want_rps` of the budget for a remote `holder` that paces its own
    calls, until the reservation's `until`; a renewal by the same holder replaces it."""
    if not 0 < want_rps <= MAX_WANT_RPS:
        raise ValueError(f"a reservation asks for above 0 and at most {MAX_WANT_RPS:g} a second")
    _check_part("holder", holder)
    caller = _caller(principal, cls)
    pol = policy(declared)

    def decide(state: gcra.State, now: float) -> tuple[Reservation, gcra.State | None, bool]:
        rps, until, new = gcra.reserve(state, caller, holder, want_rps, now, pol)
        return Reservation(rps, _at(until), _paused(new, now), _at(now)), new, True

    def contended(now: float) -> Reservation:
        # Nothing for one lease, so the holder renews no sooner than a granted share.
        return Reservation(0.0, _at(now + pol.lease_s), None, _at(now))

    return await _decided(key, "reserve", decide, contended, within_s=within_s)


async def release(key: BudgetKey, *, holder: str) -> None:
    """Drop `holder`'s reservation: one attempt, never raised. A hold left behind ends at
    its own `until`."""
    try:
        pol, store = policy(None), _store()
        with ch.query_tag("upstream_budget.release"):
            async with asyncio.timeout(STORE_WAIT_S):
                state, now = await store.read(key)
                new = gcra.release(state, holder, now, pol)
                if new is not None:
                    await store.write(key, state, new, durable=False)
    except Exception as e:  # noqa: BLE001 — a hold not released ends at its own until
        log.info(
            "upstream budget: a hold was not released: upstream=%s class=%s error=%s",
            key.upstream,
            key.method_class,
            type(e).__name__,
        )


async def report(
    key: BudgetKey, obs: gcra.Observation, *, declared: Declared | None = None
) -> datetime | None:
    """Teach the budget what an upstream answer says about its limit, as
    `gcra.parse_headers` read it: a throttle, a pause or a limit in its headers. Writes
    only when that changes the state, durably, so a pause outlives the process; never
    raised. Answers the budget's pause after the answer, on the store's clock, so every
    surface names the instant `states_for` reads; None for none, and when the store did
    not take the observation, which counts in `STATS["unwritten_reports"]` alone."""
    if obs.empty:
        return None
    pol = policy(declared)

    def decide(state: gcra.State, now: float) -> tuple[datetime | None, gcra.State | None, bool]:
        new = gcra.observe(state, obs, now, pol)
        return _paused(new or state, now), new, True

    try:
        return await _decided(key, "report", decide, lambda _now: None, within_s=None)
    except Unavailable:  # counted and logged: an unwritten observation costs only learning
        return None


async def states_for(
    org: str, budgets: Sequence[tuple[str, str, str]]
) -> dict[tuple[str, str], list[BudgetState]]:
    """The named budgets of `org`, each a (credential id, upstream, method class), as the
    surfaces show them, grouped under their (credential id, upstream) by method class; a
    pair none of whose budgets exists maps to an empty list. Each budget is a point read,
    so the cost follows the names, never the store's size."""
    _check_part("org", org)
    keys = list(dict.fromkeys(BudgetKey(org, c, u, m) for c, u, m in budgets))
    if len(keys) > MAX_BUDGETS:
        raise ValueError(f"states_for reads at most {MAX_BUDGETS} budgets")
    found: dict[tuple[str, str], list[BudgetState]] = {
        (k.credential_id, k.upstream): [] for k in keys
    }
    if not keys:
        return found
    store = _store()
    lease_s = float(settings.upstream_budget_lease_seconds)
    try:
        with ch.query_tag("upstream_budget.states_for"):
            async with asyncio.timeout(STORE_WAIT_S):
                rows = await store.scan(org, keys)
        for key, state, now in rows:
            pol = replace(policy(None), declared_rps=state.declared_rps)
            found[(key.credential_id, key.upstream)].append(
                BudgetState(
                    key=key,
                    rate_rps=gcra.rate(state, pol),
                    declared_rps=state.declared_rps,
                    learned_rps=state.learned_rps,
                    paused_until=_paused(state, now),
                    throttled_24h=gcra.throttled_24h(state, now),
                    principals=gcra.active_principals(state, now, lease_s),
                )
            )
    except Exception as e:  # a store failure or an unreadable row is no answer: fails closed
        raise _unavailable("states_for", store, "*", "*", e) from e
    for states in found.values():
        states.sort(key=lambda s: s.key.method_class)
    return found
