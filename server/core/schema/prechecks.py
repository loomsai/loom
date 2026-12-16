"""Checks the migration runner makes before a file, dry runs included: each refuses the
run, naming what stands in its way, where the file alone could not say why it must not
run. Keyed by the file's name without its number, so a renumbered file keeps its check."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from server.core.ch_names import SCHEMA, physical
from server.core.naming import MIRROR_REFUSED, STORE_REFUSED, mirror_name_sql, store_name_sql

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

# Each table where a namespace is registered or holds content: the condition under which
# its row is live, and whether it is read FINAL (a ReplacingMergeTree). A ledger row only
# names a namespace, and a chunk belongs to a document read here. The namespace census
# also counts state a new owner of a name would inherit (grants, hooks, open erasures);
# this asks only whether the name is in use.
_LIVE_ROWS = {
    "namespaces": ("active", True),
    "code_repos": ("active", True),
    "knowledge_sources": ("active", True),
    "memory": ("tombstoned_at IS NULL", True),
    "documents": ("superseded_at IS NULL", True),
    "conversation_threads": ("tombstoned_at IS NULL", True),
    "conversations": ("tombstoned_at IS NULL", False),
}


def no_mirror_names(ch: Client) -> None:
    """Once the gate reserves `acl-<24 hex>` for mirrors, a namespace already of that form
    would be cut off from every token: refuse while one is registered or holds live rows
    in ClickHouse."""
    _refuse_while_held(ch, mirror_name_sql(), MIRROR_REFUSED)


def no_store_names(ch: Client) -> None:
    """Once the gate reserves `crs-<24 hex>` for code stores, a namespace already of that
    form would be cut off from every token: refuse while one is registered or holds live
    rows in ClickHouse."""
    _refuse_while_held(ch, store_name_sql(), STORE_REFUSED)


def _refuse_while_held(ch: Client, name_term: str, refused: str) -> None:
    """Refuse the run while a namespace whose name `name_term` matches is registered or
    holds live rows. A scan of the namespace column finds the names; only their rows are
    read whole, by key, to tell whether any is live."""
    db = physical(SCHEMA)
    # A dry run against a new server has not made the tables yet: nothing to find there.
    present = ch.query(
        "SELECT name FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        parameters={"db": db, "names": list(_LIVE_ROWS)},
    ).result_rows
    # Each live namespace of the form, with the tables it holds rows in.
    found: dict[str, list[str]] = {}
    for (table,) in present:
        live, final = _LIVE_ROWS[table]
        # The client names the configured database for each `loom.` table.
        read = f"loom.{table}" + (" FINAL" if final else "")
        rows = ch.query(
            f"SELECT DISTINCT org, namespace FROM {read} WHERE (org, namespace) IN "
            f"(SELECT org, namespace FROM loom.{table} WHERE {name_term}) "
            f"AND {live}"
        ).result_rows
        for org, namespace in rows:
            found.setdefault(f"{org}/{namespace}", []).append(table)
    if found:
        raise RuntimeError(
            f"{refused}, and these exist: {_listed(found)}. With the "
            "build before this one, erase what each holds (erasure.request), remove its code "
            "repository (code.repo.remove) and delete it (namespace.delete), then migrate again"
        )


def _listed(found: dict[str, list[str]]) -> str:
    """The first ten namespaces with their tables, and how many more there are."""
    names = sorted(found)
    shown = ", ".join(f"{name} ({', '.join(found[name])})" for name in names[:10])
    return shown if len(names) <= 10 else f"{shown} and {len(names) - 10} more"


# The `corpus` of loom.session_term_freq's progress markers: (org, namespace, BACKFILLED)
# once `loom lexical-stats-rebuild` filled a namespace, ('', '', BACKFILLED) once
# `--backfill` filled every one. No statistics read names it.
BACKFILLED = "backfilled"
# The most rows the session_term_backfill migration takes on at boot, in both tables
# together: below what it aggregated in 120 s, half its statements' max_execution_time,
# on a busy two-CPU, 3 GiB server with turns of about 900 characters, one word in ten
# unique to its turn (1.5 million).
SESSION_BACKFILL_MAX_ROWS = 1_000_000  # not a setting: a measured bound
# Minutes `loom lexical-stats-rebuild --backfill` takes per 100M turns: that server took
# 150, and a turn with more unique words (paths, hashes, ids) takes longer.
SESSION_BACKFILL_MIN_PER_100M = 180  # not a setting: a measured rate


def session_backfill_fits(ch: Client) -> None:
    """Refuse the session_term_backfill migration where its two statements, which cannot
    resume, could outlast their max_execution_time: more rows in loom.conversations and
    loom.memory_evidence than SESSION_BACKFILL_MAX_ROWS, and no marker from
    `loom lexical-stats-rebuild --backfill`. Part metadata counts every row, deleted and
    tool turns included, so the check errs toward refusing."""
    db = physical(SCHEMA)
    # A dry run against a new server has not made the table yet.
    present = ch.query(
        "SELECT name FROM system.tables WHERE database = {db:String} AND name = {t:String}",
        parameters={"db": db, "t": "session_term_freq"},
    ).result_rows
    if present:
        marked = ch.query(
            "SELECT count() FROM loom.session_term_freq "
            "WHERE org = '' AND namespace = '' AND corpus = {c:String}",
            parameters={"c": BACKFILLED},
        ).result_rows[0][0]
        if marked:
            return
    rows = ch.query(
        "SELECT sum(rows) FROM system.parts WHERE active AND database = {db:String} "
        "AND table IN ('conversations', 'memory_evidence')",
        parameters={"db": db},
    ).result_rows[0][0]
    if int(rows or 0) > SESSION_BACKFILL_MAX_ROWS:
        raise RuntimeError(
            f"session word statistics: {int(rows):,} turns are too many to backfill at boot. "
            "The previous build keeps serving. With this build's CLI against this database, "
            "run loom lexical-stats-rebuild --backfill (resumable; about "
            f"{SESSION_BACKFILL_MIN_PER_100M} min per 100M turns), then migrate again."
        )


PRECHECKS: dict[str, Callable[[Client], None]] = {
    "mirror_names_reserved.sql": no_mirror_names,
    "store_names_reserved.sql": no_store_names,
    "session_term_backfill.sql": session_backfill_fits,
}
