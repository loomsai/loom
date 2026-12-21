"""Versioned control state: one JSON document per key, changed by compare-and-set.

A feature that has to change several values together, or has to order a change against a
reader that may not have seen it yet, keeps its control state as one document per subject here
instead of a lease and a row per value. `key` names the feature and its subject
(`<feature>:<subject>` or `<feature>/<subject>`; the prefix is the feature's), `body` is the
feature's whole state for the subject, `rev` the document's version, `gen` its incarnation and
`by` a nonce of the write that made the current value. Nothing here knows what a body holds.

The contract (`ControlStore`): `read` a key, `read_prefix` the keys under a prefix, `create` a
key that is absent, `cas` a key at the `rev` and `gen` read, `delete_if` a key at the `rev` and
`gen` read, and `mutate`, the loop on top: read, decide the new body from what was read, write
it with one compare-and-set, and when another writer got there first decide again from the key
as it is then. Of two writers that read one value one lands. A delete removes the key; a key
created again has a new `gen` and starts at revision 1, so a write that read the earlier
document matches nothing.

`decide` must be a function of the key as read alone: a compare-and-set can land and be
superseded before its read-back observes it, and `mutate` then decides again on a key that
already holds its effect. Re-deciding after its own write landed returns `keep` (or the same
body and answer), so the change applies once. `mutate` writes nothing when `decide` returns
`keep` or a body whose JSON text equals the one it read, and answers the revision it read.

One contract, two backends, chosen once by the storage authority (`pg.enabled()`,
`control_state()`): `KeeperControlState` on the KeeperMap table `loom.control_state` (the
`control_state` migration in `schemas/migrations`, `keeper_map_strict_mode = 1`: Keeper checks
the znode version in the same multi-op as the write), and `pg_control_state.PgControlState` on
a row of `loom.control_state` (`schemas/pg_migrations`), imported only under `pg.enabled()`.
"""

from __future__ import annotations

import asyncio
import json
import random
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from server.core import pg, write_deadline
from server.core.errors import BackendUnavailableError, OverloadedError

_STRICT = "SETTINGS keeper_map_strict_mode = 1"
READ = "SELECT key, rev, by, gen, body FROM loom.control_state"
# `insert_keeper_max_retries = 0`: the KeeperMap sink would otherwise retry its create multi
# inside the server after a Keeper connection loss, and a retry of a create that landed answers
# `Node exists`. The server ends `gen` with a UUID of its own, so an insert the client sends again
# after the key was deleted makes another incarnation.
INSERT = (
    f"INSERT INTO loom.control_state (key, rev, by, gen, body) {_STRICT}, async_insert = 0, "
    "insert_keeper_max_retries = 0 "
    "VALUES ({key:String}, 1, {by:String}, concat({gen:String}, '-', toString(generateUUIDv4())), "
    "{body:String})"
)
# The version and incarnation test sits in the WHERE: it is evaluated on the znode version the
# write checks, so a write that read an older value or another incarnation changes nothing.
# The statements spell out the table name so the static ClickHouse mutation inventory
# (`tests/unit/test_clickhouse_mutation_inventory.py`) sees these KeeperMap writes.
UPDATE = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, by = {by:String}, body = {body:String} "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} {_STRICT}"
)
DELETE = (
    "ALTER TABLE loom.control_state DELETE "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} {_STRICT}"
)

# How often a change decides again after the key moved under it before it answers OVERLOADED.
ATTEMPTS = 30  # not a setting: bounds a loop that only repeats while other writers win
# The pause after a lost write, drawn up to this many seconds times the attempt's number.
PAUSE_S = 0.02  # not a setting: spreads the writers that lost together


def lost_race(e: BaseException) -> bool:
    return "Bad version" in str(e) or "No node" in str(e)


@dataclass(frozen=True)
class Versioned:
    """A key as one read returned it: `rev` is its version, `gen` its incarnation, `by` the
    nonce of the write that made the value, `body` the feature's state."""

    key: str
    rev: int
    gen: str
    by: str
    body: dict[str, Any]


class ControlStore(Protocol):
    """What a backend promises. Each write is atomic with its version and incarnation test."""

    async def read(self, key: str) -> Versioned | None:
        """The key as it reads now, None when it holds none."""
        ...

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        """Every key that starts with `prefix` (up to `limit`), sorted by key."""
        ...

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """Make the key at revision 1 with a fresh `gen`: 1, or False when a key is there
        (False can also mean this call's create landed and was deleted or replaced before the
        read-back; a caller deciding again must decide idempotently from the key it reads
        next)."""
        ...

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Replace the body of `key` while it is at `rev` and `gen`, raising `rev` by one;
        True when this write landed, False when the key had moved on, is gone or is another
        incarnation. A caller that decides again after False must decide idempotently from
        the key it reads next: this write may have landed and been superseded."""
        ...

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        """Remove the key while it is at `rev` and `gen`; True when it is gone."""
        ...


def control_state(ch: Any = None) -> ControlStore:
    """The backend of the deployment's storage authority."""
    if pg.enabled():
        from server.core.pg_control_state import PgControlState

        return PgControlState()
    return KeeperControlState(ch)


def _versioned(r: dict[str, Any]) -> Versioned:
    return Versioned(
        str(r["key"]), int(r["rev"]), str(r["gen"]), str(r["by"]), json.loads(str(r["body"]))
    )


def _nonce() -> str:
    return secrets.token_hex(8)


def _body_text(body: dict[str, Any]) -> str:
    """The JSON text both stores write for `body`, and the one a body is compared by: sorted
    keys, no NaN or infinity."""
    return json.dumps(body, sort_keys=True, allow_nan=False)


def _client(ch: Any) -> Any:
    if ch is not None:
        return ch
    from server.core.ch import get_client

    return get_client()


def _each_attempt(what: str) -> Any:
    """The write deadline checked before every attempt the client sends: its own check covers
    INSERT alone."""
    from server.core.ch import checked_attempts

    return checked_attempts(lambda: write_deadline.check(what))


class KeeperControlState:
    """The statements over `loom.control_state` as a KeeperMap table, through one client."""

    def __init__(self, ch: Any = None) -> None:
        self._arg = ch

    @property
    def ch(self) -> Any:
        return _client(self._arg)

    async def read(self, key: str) -> Versioned | None:
        from server.core.ch import decision_reads, sequential_reads

        with sequential_reads(), decision_reads():
            row = await self.ch.query_one(f"{READ} WHERE key = {{key:String}}", {"key": key})
        return None if row is None else _versioned(row)

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        from server.core.ch import decision_reads, sequential_reads

        sql = f"{READ} WHERE startsWith(key, {{prefix:String}}) ORDER BY key"
        params: dict[str, Any] = {"prefix": prefix}
        if limit is not None:
            sql += " LIMIT {limit:UInt64}"
            params["limit"] = int(limit)
        with sequential_reads(), decision_reads():
            rows = await self.ch.query_all(sql, params)
        return sorted((_versioned(r) for r in rows), key=lambda v: v.key)

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """Insert the key, whatever the insert answers (success, an error, `Node exists`
        included: the client library may resend a request on its own), and then one read of
        the key decides: a `gen` that begins with this call's answers revision 1, another key
        answers False, and no key raises the insert's error, or `BackendUnavailableError` when
        the insert answered success. The write deadline is checked before the insert."""
        gen = _nonce()
        params = {"key": key, "by": _nonce(), "gen": gen, "body": _body_text(body)}
        write_deadline.check("a control-state create")
        failed: Exception | None = None
        try:
            await self.ch.execute(INSERT, params=params)
        except Exception as e:  # noqa: BLE001 - the read-back decides, the error is kept
            failed = e
        now = await self.read(key)
        if now is not None:
            return 1 if now.gen.startswith(gen) else False
        if failed is not None:
            raise failed
        raise BackendUnavailableError("a control-state create was answered and wrote no row")

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Landed when the key reads back at `rev + 1` with this write's nonce and `gen`."""
        by = _nonce()
        params = {"key": key, "rev": rev, "gen": gen, "by": by, "body": _body_text(body)}
        write_deadline.check("a control-state write")
        try:
            with _each_attempt("a control-state write"):
                await self.ch.execute(UPDATE, params=params)
        except Exception as e:
            if not lost_race(e):
                if _landed(await self.read(key), rev, by, gen):
                    return True
                raise
        return _landed(await self.read(key), rev, by, gen)

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        params = {"key": key, "rev": rev, "gen": gen}
        write_deadline.check("a control-state delete")
        try:
            with _each_attempt("a control-state delete"):
                await self.ch.execute(DELETE, params=params)
        except Exception as e:
            if not lost_race(e):
                if await self.read(key) is None:
                    return True
                raise
        return await self.read(key) is None


def _landed(now: Versioned | None, rev: int, by: str, gen: str) -> bool:
    """Whether the key as read back after a compare-and-set on `rev` and `gen` is this write:
    at `rev + 1` with this write's nonce. Anything else (another nonce, a key past `rev + 1`,
    another incarnation, no key) answers not landed: the caller reads again and decides again
    from what is there."""
    return now is not None and (now.rev, now.by, now.gen) == (rev + 1, by, gen)


@dataclass(frozen=True)
class Change[T]:
    """What a decision hands back: the new body (None writes nothing; a body equal to the one
    read writes nothing too) and the call's answer."""

    body: dict[str, Any] | None
    result: T


@dataclass(frozen=True)
class Done[T]:
    """The answer of a change, and the key's revision after it: this call's write (`create`
    returns the revision it wrote; a compare-and-set answers its `rev + 1`), or the revision
    it found when it had nothing to write."""

    result: T
    rev: int


def write[T](body: dict[str, Any], result: T) -> Change[T]:
    return Change(body, result)


def keep[T](result: T) -> Change[T]:
    return Change(None, result)


async def mutate[T](
    state: ControlStore,
    key: str,
    decide: Callable[[Versioned | None], Awaitable[Change[T]]],
    *,
    before_write: Callable[[], None] | None = None,
) -> Done[T]:
    """Change `key`: read it, `decide` the new body, write it with one compare-and-set on the
    `rev` and `gen` read (a create when there is no key). A write that lost to another
    writer's decides again from the key as it is then; `OverloadedError` (retry) when it keeps
    losing. `decide` runs between the read and the write and may wait on anything: what it saw
    is only used if the key is still at the `rev` and `gen` it was read at when the write
    lands. `before_write` is called before each write is sent, for a caller that must know the
    write may land from there on whatever the answer."""
    for attempt in range(ATTEMPTS):
        cur = await state.read(key)
        original = None if cur is None else _body_text(cur.body)
        change = await decide(cur)
        body = change.body
        if body is None or (cur is not None and _body_text(body) == original):
            return Done(change.result, cur.rev if cur is not None else 0)
        if before_write is not None:
            before_write()
        if cur is None:
            written = await state.create(key, body)
            if written is not False:
                return Done(change.result, written)
            landed, rev = False, 0
        else:
            landed, rev = await state.cas(key, cur.rev, cur.gen, body), cur.rev + 1
        if landed:
            return Done(change.result, rev)
        await asyncio.sleep(random.uniform(0.0, PAUSE_S * min(attempt + 1, 10)))
    raise OverloadedError("a control key is being changed by other writers; retry", retry_after_s=5)


__all__ = [
    "Change",
    "ControlStore",
    "Done",
    "KeeperControlState",
    "Versioned",
    "control_state",
    "keep",
    "lost_race",
    "mutate",
    "write",
]
