"""The corrections under the Postgres authority: loom.corrections in Postgres, one row per
correction, its head (schemas/pg_migrations/134_corrections.sql), beside the ClickHouse
table of the same name, which no build writes there once the first boot copied it
(`server/knowledge/app/corrections_boot.py`). Each read of
`server/knowledge/store/corrections.py` answers from here under the Postgres authority,
with the same arguments and the same rows.

The writes and the row codec are those of every head table (`pg_heads.HeadTable`): a
correction's first version is an insert that an open of the same attempt meets as a
primary-key conflict, and every later version replaces the head under the version it was
read at. Each write runs under the correction's claim, in a transaction that holds the
org's corrections lock shared (`pg.CORRECTIONS_LOCK_KEY`, `record_writes.committed`); each
transaction of the erasure step `pg_corrections.delete` holds it alone. The canceller's and
the reviewer's words (`WORDS`) are stored as json.dumps of their text; `inputs`, `limits`,
`stages`, `plan` and `outcomes` are stored as the JSON text the writer gives, which
`plan_sha256` is taken over. `person_keys` is computed from the columns a user erasure
reads (`corrections.row_person_keys`).

A namespace's corrections grow with its reports, so a page of the list walks one index in
the list's order, under its own predicate, at most `knowledge_corrections_scan_cap` rows,
and applies the caller's other filters to the rows it walked: what it reads is bounded
whatever the filters match, and a walk that stopped at the cap names where it stopped
(`CorrectionPage.resume`). A report's corrections are read through the GIN index on
`report_ids`. A statement that the waiting index serves writes its predicate as literals,
which a generic plan can prove.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, NamedTuple

from server.core import pg
from server.core.datetimes import to_naive_utc
from server.core.errors import OverloadedError
from server.knowledge.domain.corrections import RESUMED_PLAN_STATES, CorrectionPage, row_person_keys
from server.knowledge.store.pg_heads import HeadTable, millisecond
from server.settings import settings

TABLE = "loom.corrections"
KEY = ("org", "namespace", "correction_id")
# The ClickHouse table's columns, in its order (`corrections.COLUMNS`, which a unit test
# ties to this): what a write stores and a read answers.
COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "correction_id",
    "version",
    "attempt",
    "opened_by",
    "people",
    "report_ids",
    "run_id",
    "inputs",
    "limits",
    "max_idle_s",
    "state",
    "result",
    "reason",
    "stages",
    "cost_usd",
    "plan",
    "plan_sha256",
    "plan_state",
    "plan_items",
    "applied_items",
    "outcomes",
    "decided_by",
    "decision_reason",
    "actor",
    "source_class",
    "opened_at",
    "updated_at",
)
# The canceller's and the reviewer's words, stored as json.dumps of their text.
WORDS = frozenset({"reason", "decision_reason"})
# The columns that are not text. The integers are UInt64, UInt32 and UInt8 in ClickHouse.
_TYPES = {
    "version": "bigint",
    "attempt": "bigint",
    "people": "text[]",
    "report_ids": "text[]",
    "max_idle_s": "bigint",
    "cost_usd": "double precision",
    "plan_items": "smallint",
    "applied_items": "smallint",
    "opened_at": "timestamptz",
    "updated_at": "timestamptz",
}
HEADS = HeadTable(TABLE, KEY, COLUMNS, words=WORDS, types=_TYPES, person_keys=row_person_keys)
refuse_unstorable = HEADS.refuse_unstorable
copyable = HEADS.copyable
insert_new = HEADS.insert_new
update_at_version = HEADS.update_at_version
latest = HEADS.latest
copied = HEADS.copied
copy_columns = HEADS.copy_columns
copy = HEADS.copy


class CorrectionsBusy(OverloadedError):
    """A correction write waited past `pg_commit_lock_timeout_ms` for the org's corrections
    lock, which a page of an erasure holds, or for the correction's row, which another
    write holds."""


# The newest attempt of an id base: a range of the primary key.
_NEWEST_ATTEMPT = (
    f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "AND correction_id >= $3 AND correction_id < $4 ORDER BY correction_id DESC LIMIT 1"
)


async def newest_attempt(
    org: str, namespace: str, base: str, base_end: str
) -> dict[str, Any] | None:
    """The head of the newest attempt whose id is in [`base`, `base_end`), or None when
    the range holds none."""
    bound = (org, namespace, base, base_end)
    if pg.unstorable(bound):
        return None
    row = await pg.fetchrow(_NEWEST_ATTEMPT, *bound)
    return None if row is None else HEADS.out(row)


# ---- the reads of a namespace's corrections ----------------------------------------------

# `domain.corrections.interrupted` on the store's clock, as `corrections.INTERRUPTED` spells
# it for ClickHouse (tests/unit/test_corrections_list_sql.py ties the two).
INTERRUPTED = "(state = 'open' AND updated_at < now() - make_interval(secs => max_idle_s))"
# The waiting index's predicate, and RESUMED_PLAN_STATES, as literals (a unit test ties
# them to the migration and the domain).
_RESUMED = "plan_state IN ('awaiting_review', 'partly_applied')"
_WAITING = f"(state = 'open' OR {_RESUMED})"
# What a list row holds, `corrections.LIST_COLUMNS` (a unit test ties the two).
LIST_COLUMNS: tuple[str, ...] = (
    "correction_id",
    "version",
    "state",
    "result",
    "plan_state",
    "plan_items",
    "applied_items",
    "opened_by",
    "report_ids",
    "attempt",
    "cost_usd",
    "max_idle_s",
    "opened_at",
    "updated_at",
)
_LISTED = ", ".join(LIST_COLUMNS)
_NEWEST = "updated_at DESC, correction_id DESC"
# Whether more corrections name a report than the scan cap.
_NAMED_PAST_CAP = (
    f"SELECT 1 FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "AND report_ids @> ARRAY[$3]::text[] OFFSET $4 LIMIT 1"
)
_WAITING_ROWS = (
    "SELECT correction_id, plan_state, plan_items, applied_items, updated_at, "
    f"{INTERRUPTED} AS interrupted, count(*) OVER () AS total FROM {TABLE} "
    f"WHERE org = $1 AND namespace = $2 AND {_WAITING} AND ({INTERRUPTED} OR {_RESUMED})"
)
_NEWEST_BY_REPORTS = (
    "SELECT DISTINCT ON (r) r AS report_id, correction_id, state, result, plan_state, "
    f"opened_by, updated_at FROM {TABLE}, unnest(report_ids) AS r "
    "WHERE org = $1 AND namespace = $2 AND report_ids && $3::text[] AND r = ANY($3::text[]) "
    "ORDER BY r, updated_at DESC, correction_id DESC"
)


@asynccontextmanager
async def _snapshot() -> AsyncIterator[Any]:
    """A read-only transaction whose statements read one snapshot."""
    async with pg.connection() as conn:
        try:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                yield conn
        except Exception as e:
            pg.raise_if_unavailable_on(conn, e)
            raise


class _Filters(NamedTuple):
    """The list's filters the caller sent: those of the ClickHouse list one for one."""

    opener: str | None
    states: Sequence[str] | None
    plan_states: Sequence[str] | None
    interrupted: bool | None
    report_id: str

    def walk(self, args: pg.Args) -> str:
        """The index a page walks, the first that applies, as its predicate past org and
        namespace: an opener's corrections; the waiting ones, when every match waits (plan
        states among RESUMED_PLAN_STATES, the open state alone, or interrupted ones); else
        every correction of the namespace."""
        if self.opener is not None:
            return f"opened_by = {args(self.opener)}"
        plan_states = set(self.plan_states or ())
        if (
            (plan_states and plan_states <= RESUMED_PLAN_STATES)
            or set(self.states or ()) == {"open"}
            or self.interrupted
        ):
            return _WAITING
        return "TRUE"

    def where(self, args: pg.Args) -> list[str]:
        """Each filter as a predicate over a walked row."""
        out = []
        if self.opener is not None:
            out.append(f"opened_by = {args(self.opener)}")
        if self.states is not None:
            out.append(f"state = ANY({args(list(self.states))}::text[])")
        if self.plan_states is not None:
            out.append(f"plan_state = ANY({args(list(self.plan_states))}::text[])")
        if self.interrupted is not None:
            out.append(f"interrupted = {args(self.interrupted)}::boolean")
        if self.report_id:
            out.append(f"report_ids @> ARRAY[{args(self.report_id)}]::text[]")
        return out


def _walked(where: str, after: tuple[datetime, str] | None, args: pg.Args) -> str:
    """The walk's rows past the cursor `after`, in the list's order."""
    sql = f"FROM {TABLE} WHERE org = $1 AND namespace = $2 AND {where}"
    if after is not None:
        at, ident = after
        sql += f" AND (updated_at, correction_id) < ({args(millisecond(at))}, {args(ident)})"
    return f"{sql} ORDER BY {_NEWEST}"


async def _resume(
    conn: Any, where: str, args: pg.Args, after: tuple[datetime, str] | None, cap: int
) -> tuple[datetime, str] | None:
    """The key of the walk's last row when its range holds more rows than `cap`, so a
    page continues past it: one index-only read. `where` is the walk's predicate, and
    `args` holds its parameters."""
    sql = (
        f"SELECT updated_at, correction_id {_walked(where, after, args)} "
        f"OFFSET {args(cap - 1)} LIMIT 2"
    )
    rows = await conn.fetch(sql, *args.values)
    if len(rows) < 2:
        return None
    return to_naive_utc(rows[0]["updated_at"]), str(rows[0]["correction_id"])


async def _report_corrections(
    conn: Any,
    org: str,
    namespace: str,
    f: _Filters,
    after: tuple[datetime, str] | None,
    limit: int,
) -> list[dict[str, Any]]:
    """The page among the corrections that name one report, read through the GIN index on
    `report_ids` with no order, then filtered, sorted and cut: the caller has checked that
    at most the scan cap's corrections name it."""
    args = pg.Args(org, namespace)
    named = (
        f"SELECT {_LISTED}, {INTERRUPTED} AS interrupted FROM {TABLE} "
        f"WHERE org = $1 AND namespace = $2 AND report_ids @> ARRAY[{args(f.report_id)}]"
        "::text[]"
    )
    rest = f._replace(report_id="").where(args)
    if after is not None:
        at, ident = after
        rest.append(f"(updated_at, correction_id) < ({args(millisecond(at))}, {args(ident)})")
    where = f" WHERE {' AND '.join(rest)}" if rest else ""
    sql = (
        f"WITH named AS MATERIALIZED ({named}) SELECT * FROM named{where} "
        f"ORDER BY {_NEWEST} LIMIT {args(limit)}"
    )
    return [HEADS.out(r) for r in await conn.fetch(sql, *args.values)]


async def list_corrections(
    org: str,
    namespace: str,
    *,
    limit: int,
    opener: str | None = None,
    states: Sequence[str] | None = None,
    plan_states: Sequence[str] | None = None,
    interrupted: bool | None = None,
    report_id: str = "",
    after: tuple[datetime, str] | None = None,
) -> CorrectionPage:
    """The ClickHouse list (`corrections.list_corrections`) over at most
    `knowledge_corrections_scan_cap` rows, newest change first, each with `interrupted`.

    The corrections that name `report_id` are read through its GIN index when at most the
    cap's corrections name it. Any other page walks one index in the list's order from
    `after` (`_Filters.walk`), reads at most the cap's rows and applies the other filters
    to them: a page short of `limit` whose walk read the cap with more rows past it names
    the last row it read (`resume`), where the next page goes on. Every statement of a page
    (the GIN probe, the page and the resume probe) reads one snapshot."""
    bound = (org, namespace, opener or "", states or [], plan_states or [], report_id)
    if pg.unstorable(bound) or (after is not None and pg.unstorable(after[1])):
        return CorrectionPage([])
    f = _Filters(opener, states, plan_states, interrupted, report_id)
    cap = settings.knowledge_corrections_scan_cap
    async with _snapshot() as conn:
        if (
            report_id
            and await conn.fetchval(_NAMED_PAST_CAP, org, namespace, report_id, cap) is None
        ):
            return CorrectionPage(await _report_corrections(conn, org, namespace, f, after, limit))
        args = pg.Args(org, namespace)
        where = f.walk(args)
        walked = list(args.values)
        inner = f"SELECT {_LISTED}, {INTERRUPTED} AS interrupted {_walked(where, after, args)}"
        inner += f" LIMIT {args(cap)}"
        # An opener's walk holds the opener filter.
        rest = f._replace(opener=None).where(args)
        outer = f" WHERE {' AND '.join(rest)}" if rest else ""
        sql = f"SELECT * FROM ({inner}) w{outer} ORDER BY {_NEWEST} LIMIT {args(limit)}"
        rows = [HEADS.out(r) for r in await conn.fetch(sql, *args.values)]
        # A full page goes on from its own last row; a short one walked to its range's end
        # unless a filter dropped walked rows or the walk read the cap.
        resume = None
        if len(rows) < limit and (rest or len(rows) >= cap):
            resume = await _resume(conn, where, pg.Args(*walked), after, cap)
    return CorrectionPage(rows, resume)


async def waiting_corrections(
    org: str, namespace: str, *, opened_by: str | None, limit: int
) -> list[dict[str, Any]]:
    """The ClickHouse read of the corrections that wait (`corrections.waiting_corrections`)
    over the waiting index, oldest change first: each row with `interrupted` and `total`,
    the count of every correction that waits. It reads every waiting correction of the
    namespace, which the count needs."""
    if pg.unstorable((org, namespace, opened_by or "")):
        return []
    args = pg.Args(org, namespace)
    sql = _WAITING_ROWS
    if opened_by is not None:
        sql += f" AND opened_by = {args(opened_by)}"
    sql += f" ORDER BY updated_at, correction_id LIMIT {args(int(limit))}"
    rows = await pg.fetch(sql, *args.values)
    return [HEADS.out(r) for r in rows]


async def newest_by_reports(
    org: str, namespace: str, report_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """For each of `report_ids` a correction of the namespace names, the correction that
    changed last, then the higher id (`corrections.newest_by_reports`): the corrections
    that name an asked report, read through the GIN index on `report_ids`, and no other."""
    ids = [r for r in report_ids if not pg.unstorable(r)]
    if not ids or pg.unstorable((org, namespace)):
        return []
    rows = await pg.fetch(_NEWEST_BY_REPORTS, org, namespace, ids)
    return [HEADS.out(r) for r in rows]
