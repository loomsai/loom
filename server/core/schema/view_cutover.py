"""A refreshable view's query change that no refresh may race.

A migration declares the view, and the runner hands it the file's INSERT
statements and the view's MODIFY QUERY:

    -- loom: view-cutover loom.agent_cost_rollup_refresh
    INSERT INTO loom.agent_cost_rollup_daily ...;
    ALTER TABLE loom.agent_cost_rollup_refresh MODIFY QUERY ...;

`apply` stops the view, waits until no replica runs a refresh of it, runs the
statements in file order unless the MODIFY QUERY already ran, then starts the
view again. On a Shared (ClickHouse Cloud) or Replicated database any replica
may run the refresh, and a plain PAUSE or STOP VIEW reaches only the replica it
is sent to, so there it stops and starts the view on every replica and waits on
all of them through `clusterAllReplicas`, or, on a Shared database whose
`ch_cluster` is '', on the connected server only.

A retry relies on nothing surviving a restart: each attempt stops, drains and
reads the view's query again. When the query already outputs the new query's
columns, the MODIFY QUERY ran, and the INSERT before it, so both are skipped.
The new query must therefore change the view's output columns: one that
changes only its logic would be taken as already run. If the migration fails,
the view stays stopped until a retry succeeds.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from typing import Any

from server.core.ch_names import database

_DIRECTIVE_RE = re.compile(
    r"^--[ \t]*loom:[ \t]*view-cutover[ \t]+loom\.(\w+)[ \t]*(?:--.*)?$", re.MULTILINE
)
_MODIFY_RE = re.compile(r"^ALTER\s+TABLE\s+loom\.(\w+)\s+MODIFY\s+QUERY\s+(.*)$", re.DOTALL)
_POLL_S = 1.0  # not a setting: the pause between drain polls; the wait has its own setting


class DrainTimeout(RuntimeError):
    """A refresh of the view still ran when `migrate_view_drain_timeout_s` passed."""


def declared_view(sql: str) -> str | None:
    """The view a file declares for a cutover; a file declares at most one."""
    views = _DIRECTIVE_RE.findall(sql)
    if len(views) > 1:
        raise ValueError(f"a migration declares one view cutover, not {len(views)}: {views}")
    return views[0] if views else None


def _modify_query(stmt: str) -> tuple[str, str] | None:
    """(view, select) of a MODIFY QUERY statement; None for any other."""
    m = _MODIFY_RE.match(stmt.strip())
    return (m.group(1), m.group(2)) if m else None


def _modifies(stmt: str, view: str) -> bool:
    parts = _modify_query(stmt)
    return parts is not None and parts[0] == view


def targets_in(sql: str, stmts: Iterable[str]) -> dict[str, str]:
    """{statement: view} for the statements the cutover runs: every INSERT of
    the file and the declared view's MODIFY QUERY."""
    view = declared_view(sql)
    if view is None:
        return {}
    claimed = {
        s: view for s in stmts if s.lstrip().upper().startswith("INSERT") or _modifies(s, view)
    }
    if not any(_modifies(s, view) for s in claimed):
        raise ValueError(f"the view-cutover of loom.{view} has no MODIFY QUERY of it")
    return claimed


def _engine(ch: Any) -> str:
    rows = ch.query(
        "SELECT engine FROM system.databases WHERE name = {db:String}",
        parameters={"db": database()},
    ).result_rows
    return str(rows[0][0]) if rows else ""


def _refreshes_source(engine: str) -> str:
    """Where the view's refreshes are listed: every replica's on a database that
    shares its views, through the cluster a Replicated database is named after,
    or ClickHouse Cloud's configured one ('' reads only the connected server)."""
    from server.settings import settings

    if engine == "Replicated":
        return f"clusterAllReplicas('{database()}', system.view_refreshes)"
    if engine == "Shared" and settings.ch_cluster:
        return f"clusterAllReplicas('{settings.ch_cluster}', system.view_refreshes)"
    return "system.view_refreshes"


def drain(ch: Any, view: str, *, engine: str, timeout_s: float) -> None:
    """Wait until no replica runs a refresh of `view`."""
    sql = (
        f"SELECT count() FROM {_refreshes_source(engine)} "
        "WHERE database = {db:String} AND view = {view:String} AND status = 'Running'"
    )
    params = {"db": database(), "view": view}
    deadline = time.monotonic() + timeout_s
    while True:
        running = int(ch.query(sql, parameters=params).result_rows[0][0])
        if not running:
            return
        if time.monotonic() >= deadline:
            raise DrainTimeout(
                f"loom.{view} still refreshes on {running} replica(s) after {timeout_s:.0f} s "
                "(migrate_view_drain_timeout_s); the view stays stopped until a retry"
            )
        time.sleep(_POLL_S)


def _output_columns(ch: Any, select: str) -> list[str]:
    return [r[0] for r in ch.query(f"DESCRIBE TABLE ({select})").result_rows]


def query_ran(ch: Any, view: str, select: str) -> bool:
    """Whether the view's live query already writes the columns of the new
    `select`: a MODIFY QUERY that changes the output columns has run. (The
    view's own entry in system.columns lists its target table's columns, not its
    query's.)"""
    live = ch.query(
        "SELECT as_select FROM system.tables WHERE database = {db:String} AND name = {view:String}",
        parameters={"db": database(), "view": view},
    ).result_rows[0][0]
    return _output_columns(ch, live) == _output_columns(ch, select)


def apply(
    ch: Any,
    view: str,
    stmts: list[str],
    *,
    settings_for: Callable[[str], dict[str, int]],
) -> None:
    """Run the cutover of `view`: `stmts` are the claimed statements, in file order."""
    from server.settings import settings

    engine = _engine(ch)
    if engine in ("Shared", "Replicated"):
        # A coordinated view has no PAUSE: STOP cancels a running refresh, whose
        # insert comes at its end, so a cancelled one has written nothing.
        stop, start = "STOP REPLICATED VIEW", "START REPLICATED VIEW"
    else:
        # PAUSE lets a running refresh finish, where STOP would cancel it.
        stop, start = "PAUSE VIEW", "START VIEW"
    ch.command(f"SYSTEM {stop} loom.{view}")
    drain(ch, view, engine=engine, timeout_s=float(settings.migrate_view_drain_timeout_s))
    select = next(q for v, q in filter(None, map(_modify_query, stmts)) if v == view)
    if query_ran(ch, view, select):
        print(f"    ~ loom.{view} already runs the new query; its statements are skipped")
    else:
        for stmt in stmts:
            ch.command(stmt, settings=settings_for(stmt) or None)
    ch.command(f"SYSTEM {start} loom.{view}")
