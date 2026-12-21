"""loom.runtime_overrides: limits and settings an operator sets at runtime through
`/v1/admin/ratelimit.set`, `/v1/admin/budget.set`, `/v1/admin/settings.set`,
`/v1/admin/tenant_quota.set` and `/v1/admin/tenant_inflight.set`.

The admin route writes the row, then applies it in its own process; every
process re-reads the table every `runtime_overrides_refresh_seconds`, so an
override binds the whole deployment within that interval and outlives a
restart or a move to another host. Under the Postgres authority the table is in
Postgres (`server.core.pg_overrides`).
"""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from server.core import pg, pg_generations, pg_overrides
from server.core.ch_errors import error_code
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.governance_fields import UNREAD
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client

if TYPE_CHECKING:
    from server.core.mode_steps import Step

logger = logging.getLogger("loom.runtime_overrides")

TABLE = "loom.runtime_overrides"
# key (namespace, op_class) / (org, op_class) → {"capacity": float, "rate": float}
RATELIMIT_NAMESPACE = "ratelimit.namespace"
RATELIMIT_ORG = "ratelimit.org"
# key (op,) / (consumer, op) → milliseconds, or "<n>x"
BUDGET_OP = "budget.op"
BUDGET_CONSUMER = "budget.consumer"
# key (field,) → the value of a LIVE setting (server.core.settings_overrides)
SETTING = "setting"
# key (org, unit) → {"limit": int}: an org's own limit on what it holds (server.core.org_quota)
TENANT_QUOTA = "tenant.quota"
# key (org,) → {"per_process": int}: an org's in-flight request cap per process
# (server.core.tenant_slots)
TENANT_INFLIGHT = "tenant.inflight"

Snapshot = dict[str, dict[tuple[str, ...], Any]]

# An own write a read never shows (lost with a replica) stops overlaying after this
# (this process's monotonic clock).
_OWN_HOLD_NS = 300 * 10**9

# This process's own writes, (kind, key) → (value or None for cleared, row version,
# monotonic ns when written). A read may not show one yet (it began first, or a lagging
# replica answered); `load` lays it over what it read until a read shows that version or
# a newer one, so a refresh never undoes the override this process just set.
_own: dict[tuple[str, tuple[str, ...]], tuple[Any, int, int]] = {}
# The last version this process wrote: two of its writes never tie.
_last_version = 0

# A row's version is the ClickHouse server's clock, so writes made through different
# hosts order as they happened, whatever the hosts' own clocks say.
_VERSION_SQL = "SELECT toUnixTimestamp64Nano(now64(9)) AS v"

# Server refusals that repeat on every retry: no such column or table, a read-only
# user, no privilege.
_REFUSED_CODES = frozenset({16, 47, 60, 164, 497})

# Rows already reported as unparsable: said once per row, not on every refresh.
_unparsed: set[tuple[str, str, str]] = set()

# Under Postgres: the `config` generation the table was last read at, what that read
# parsed to and the version of each key it held, kept until the generation moves.
_read_at: tuple[int, Snapshot, dict[tuple[str, tuple[str, ...]], int]] | None = None


class OverrideNotStoredError(LoomServerError):
    """409 — the store refused the override (a read-only user, for example), so no
    process changed; the server log has the reason. Not a 503: the refusal repeats
    until the deployment's database user changes."""

    code = "OVERRIDE_NOT_STORED"
    status_code = 409


async def put(
    kind: str,
    key: tuple[str, ...],
    value: Any,
    *,
    default: Any = UNREAD,
    ch: _CHClient | None = None,
) -> None:
    """Store an override of `kind` for `key`. `default`: the value in force with none, in
    the shape of `value` (the deployment default), which the governance journal compares
    a first override with."""
    version = await _write(kind, key, json.dumps(value), deleted=0, default=default, ch=ch)
    _own[(kind, key)] = (value, version, time.monotonic_ns())


async def clear(
    kind: str, key: tuple[str, ...], *, default: Any = UNREAD, ch: _CHClient | None = None
) -> None:
    """Clear `key`'s override of `kind`: `default` applies again, as for `put`."""
    version = await _write(kind, key, "null", deleted=1, default=default, ch=ch)
    _own[(kind, key)] = (None, version, time.monotonic_ns())


async def _write(
    kind: str,
    key: tuple[str, ...],
    value: str,
    *,
    deleted: int,
    default: Any,
    ch: _CHClient | None,
) -> int:
    """Store one row; returns its version. A refused write raises
    `OverrideNotStoredError`, one a retry may store `BackendUnavailableError` (under
    Postgres, the 503 `server.core.pg` raises)."""
    # Imported here: the ClickHouse client imports this module.
    from server.core import governance_journal

    row = {"kind": kind, "key": json.dumps(list(key)), "value": value, "deleted": deleted}
    return await governance_journal.governed_write(
        TABLE, [row], lambda: _store(kind, key, value, deleted=deleted, ch=ch), default=default
    )


async def _store(
    kind: str, key: tuple[str, ...], value: str, *, deleted: int, ch: _CHClient | None
) -> int:
    global _last_version
    if pg.enabled():
        try:
            return await pg_overrides.write(
                kind, json.dumps(list(key)), value, deleted=deleted == 1
            )
        except LoomServerError:
            raise  # already typed by server.core.pg
        except Exception as e:  # a refusal (no privilege, no table) repeats: the caller's 409
            logger.warning(
                "runtime override %s %s not stored: %s",
                log_value(kind),
                log_value(key),
                log_value(e),
            )
            raise OverrideNotStoredError(
                f"the override was not stored: Postgres refused the write to {TABLE}; "
                "no process changed"
            ) from e
    client = ch or _default_client()
    row = {"kind": kind, "key": json.dumps(list(key)), "value": value, "deleted": deleted}
    try:
        stamp = await client.query_one(_VERSION_SQL)
        version = max(int((stamp or {})["v"]), _last_version + 1)
        await client.insert(TABLE, [{**row, "version": version}], settings={"async_insert": 0})
    except LoomServerError:
        raise  # already typed: unreachable or timed out
    except Exception as e:  # a refusal is the caller's 409, anything else a 503
        logger.warning(
            "runtime override %s %s not stored: %s", log_value(kind), log_value(key), log_value(e)
        )
        if error_code(e) in _REFUSED_CODES:
            raise OverrideNotStoredError(
                "the override was not stored: ClickHouse refused the write to "
                f"{TABLE}; no process changed"
            ) from e
        raise BackendUnavailableError(
            f"the override was not stored ({TABLE} write failed); no process changed",
            operation="runtime_overrides.write",
        ) from e
    _last_version = version
    return version


async def load(*, ch: _CHClient | None = None) -> Snapshot:
    """kind → key → value, cleared keys left out. A row that does not parse is
    skipped, the rest adopted."""
    if pg.enabled():
        out, seen = await _read_postgres()
    else:
        out, seen = _parse(
            await (ch or _default_client()).query_all(
                f"SELECT kind, key, value, deleted, version FROM {TABLE} FINAL"
            )
        )
    now = time.monotonic_ns()
    for (kind, key), (value, version, written) in list(_own.items()):
        if seen.get((kind, key), -1) >= version or now - written > _OWN_HOLD_NS:
            del _own[(kind, key)]  # the read shows it (or a newer write)
        elif value is None:
            out.get(kind, {}).pop(key, None)
        else:
            out.setdefault(kind, {})[key] = value
    return out


async def _read_postgres() -> tuple[Snapshot, dict[tuple[str, tuple[str, ...]], int]]:
    """The table as of the `config` generation read first: read again only when that
    generation is not the one of the last read. A copy of the snapshot, which `load`
    changes."""
    global _read_at
    generation = await pg_generations.current(pg_generations.CONFIG)
    if _read_at is None or _read_at[0] != generation:
        _read_at = (generation, *_parse(await pg_overrides.rows()))
    _, out, seen = _read_at
    return {kind: dict(keys) for kind, keys in out.items()}, seen


def _parse(
    rows: list[dict[str, Any]],
) -> tuple[Snapshot, dict[tuple[str, tuple[str, ...]], int]]:
    """The stored overrides, cleared keys left out, and the version of every key."""
    out: Snapshot = {}
    seen: dict[tuple[str, tuple[str, ...]], int] = {}
    for r in rows:
        try:
            kind, key = str(r["kind"]), tuple(json.loads(r["key"]))
            version, deleted = int(r["version"]), bool(int(r["deleted"]))
            value = None if deleted else json.loads(r["value"])
        except (KeyError, TypeError, ValueError) as e:
            _warn_unparsed(r, e)
            continue
        seen[(kind, key)] = version
        if not deleted:
            out.setdefault(kind, {})[key] = value
    return out, seen


_COPY_PAGE = 1000  # not a setting: rows a page of the copy reads and inserts


def copy_step(ch: Any) -> Step:
    """Under the Postgres authority, the first boot's one-time step that copies the rows,
    cleared ones too, into the Postgres table a page at a time in key order, leaving a row
    already copied as it is (`pg_overrides.copy_rows`). The rows have no org, so no erasure
    reaches them and no saga's scope is left out; the ClickHouse table is left as it was,
    read by nothing under Postgres."""
    # Not at import: the ClickHouse client's module imports this one.
    from server.core import mode_steps

    async def page(after: list[str] | None) -> mode_steps.Page:
        kind, key = after or ("", "")
        found = await ch.query_all(
            f"SELECT kind, key, value, deleted, version FROM {TABLE} FINAL "
            "WHERE kind > {kind:String} OR (kind = {kind:String} AND key > {key:String}) "
            "ORDER BY kind, key LIMIT {n:UInt32}",
            params={"kind": kind, "key": key, "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)
        cursor = [str(found[-1]["kind"]), str(found[-1]["key"])]

        async def insert(conn: Any) -> int:
            return await pg_overrides.copy_rows(conn, found)

        return mode_steps.Page(insert, cursor if len(found) == _COPY_PAGE else None)

    return mode_steps.Step(page)


def _warn_unparsed(r: dict[str, Any], e: Exception) -> None:
    ident = (str(r.get("kind")), str(r.get("key")), str(r.get("version")))
    if ident in _unparsed:
        return
    if len(_unparsed) >= 10_000:
        _unparsed.clear()
    _unparsed.add(ident)
    logger.warning("runtime override %s %s does not parse (%s); skipped", ident[0], ident[1], e)
