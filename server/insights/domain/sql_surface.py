"""The SQL surface as data: the views a SQL user of the surface reads, the
scope rows `loom sql-access` writes, and the ClickHouse statements that make
the user. The views and `loom.sql_access` are made by the migrations
(docs/reference/sql-surface.md); each view admits only the rows
`loom.sql_access` grants to `currentUser()`, so a user with SELECT on a
view and no scope row reads nothing. A grant names the views it gives.

Pure: no I/O. `server.insights.store.sql_access` runs the statements.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from server.core.sql_literal import sql_string
from server.insights.domain.analysis import inherit_settings

# What a grant that names no view gives a new SQL user.
EARLIER_VIEWS: tuple[str, ...] = (
    "sql_v1_memories",
    "sql_v1_memory_history",
    "sql_v1_conversations",
    "sql_v1_agent_events",
    "sql_v1_usage_daily",
)
VIEWS: tuple[str, ...] = (*EARLIER_VIEWS, "sql_v1_runs")
_PREFIX = "sql_v1_"
# Every SQL user of the surface carries one of these profiles, so `loom
# sql-access` tells its own users from any other ClickHouse user of the same
# name. A grant puts its user on PROFILE_VIEWS alone: a build that knows only
# PROFILE, and would give the user every earlier view, refuses it.
PROFILE = "loom_sql_surface"
PROFILE_VIEWS = "loom_sql_surface_views"
PROFILES: tuple[str, ...] = (PROFILE, PROFILE_VIEWS)
ALL = "*"
# The SQL user Loom itself logs in as to check the views under the Postgres authority
# (server/insights/app/sql_surface_pg.py), a deployment's id after it.
PROBE_PREFIX = "loom_sql_surface_probe_"
# Names go into the SQL between backticks.
_USER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


@dataclass(frozen=True)
class Scope:
    """What a SQL user reads: one org's namespaces (ALL for every one of
    them), or with org ALL the whole deployment."""

    org: str
    namespaces: tuple[str, ...]

    def rows(self) -> set[tuple[str, str]]:
        if self.org == ALL:
            return {(ALL, ALL)}
        return {(self.org, ns) for ns in self.namespaces}


def user_name_problem(name: str, reserved: set[str]) -> str:
    """Why `name` cannot be a SQL user of the surface, or ''."""
    if not _USER_NAME.match(name):
        return "a user name is a letter followed by up to 63 letters, digits or underscores"
    if name in reserved or name.startswith(PROBE_PREFIX):
        return f"{name} is one of Loom's own ClickHouse users"
    return ""


def short_list(views: tuple[str, ...]) -> list[str]:
    """`views` by the short names `--views` takes."""
    return [view.removeprefix(_PREFIX) for view in views]


def short_names(views: tuple[str, ...]) -> str:
    """`views` as `--views` takes them: `memories,runs`."""
    return ",".join(short_list(views))


def views_named(names: tuple[str, ...]) -> tuple[tuple[str, ...], str]:
    """The views the short `names` name, in the surface's order, and ''; or no
    view and why the names name none."""
    known = short_names(VIEWS).replace(",", ", ")
    if not names or not all(names):
        return (), f"name at least one view: {known}"
    wanted = {_PREFIX + name for name in names}
    if unknown := sorted(wanted - set(VIEWS)):
        return (), f"{unknown[0].removeprefix(_PREFIX)} is not a view: the views are {known}"
    return tuple(view for view in VIEWS if view in wanted), ""


def scope_problem(scope: Scope) -> str:
    """Why `scope` names nothing a SQL user can read, or ''."""
    if scope.org == ALL:
        return "" if not scope.namespaces else "the whole deployment takes no namespaces"
    if not scope.org:
        return "name the org"
    if not scope.namespaces:
        return "name the namespaces, or * for every namespace of the org"
    if ALL in scope.namespaces and len(scope.namespaces) > 1:
        return "* already names every namespace of the org"
    if not all(scope.namespaces):
        return "a namespace name is empty"
    return ""


# Every column of loom.sql_access; a row is written whole.
ACCESS_COLUMNS = ("user_name", "org", "namespace", "granted", "updated_at")


def restricted_reach(
    scope: Scope, by_config: set[tuple[str, str]], by_directory: set[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The restricted namespaces `scope` would reach that the views cannot
    leave out themselves: any it names literally, and, through a wildcard, the
    ones only the code repo config classifies (the views read the directory's
    classification at query time)."""
    literal = {(scope.org, ns) for ns in scope.namespaces if ns != ALL}
    reached = {(org, ns) for org, ns in by_config if scope.org in (ALL, org)}
    if scope.org != ALL and ALL not in scope.namespaces:
        reached &= literal
    return sorted(reached | (literal & by_directory))


def access_rows(
    user: str, scope: Scope, held: set[tuple[str, str]], now: datetime
) -> list[dict[str, object]]:
    """The `loom.sql_access` rows that give `user` exactly `scope`: each pair
    of it granted, each pair it held before and does not keep revoked."""
    keep = scope.rows()
    return [_row(user, org, ns, (org, ns) in keep, now) for org, ns in sorted(keep | held)]


def next_version(now: datetime, last: datetime | None) -> datetime:
    """The version a user's next rows carry: past every row it holds, so a
    revocation from a host whose clock runs behind the grant's still wins
    (`loom.sql_access` keeps the row with the highest `updated_at`)."""
    if last is None:
        return now
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    return max(now, last + timedelta(milliseconds=1))


def revoke_rows(user: str, held: set[tuple[str, str]], now: datetime) -> list[dict[str, object]]:
    return [_row(user, org, ns, False, now) for org, ns in sorted(held)]


def _row(user: str, org: str, ns: str, granted: bool, now: datetime) -> dict[str, object]:
    return dict(zip(ACCESS_COLUMNS, (user, org, ns, granted, now), strict=True))


# The SQL users one answer of `insights.sql_access` lists. A fixed bound, so
# the answer and its one read of the users' grants stay small.
LISTED_USERS = 500


def held_by_any(held: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """The views at least one of the users holds, in the surface's order."""
    any_holds = {view for views in held.values() for view in views}
    return tuple(view for view in VIEWS if view in any_holds)


def access_statement(
    *,
    restricted: bool = False,
    users: int = 0,
    views: tuple[str, ...] | None = (),
    truncated: bool = False,
    config_only: bool = False,
) -> str:
    """Who reads a namespace through the SQL views, in words: `users` SQL
    users are granted it and hold `views` between them (None: their views were
    not read). A restricted namespace is read by none, whatever is granted."""
    if restricted:
        return "This namespace is restricted: the SQL views leave it out, so no SQL user reads it."
    one = users == 1
    who = f"{users} SQL user{'' if one else 's'} {'is' if one else 'are'} granted this namespace"
    if not users:
        said = "No SQL user is granted this namespace."
    elif views is None:
        said = f"{who}; {'its' if one else 'their'} views could not be read."
    elif not views:
        reads = "holds no view, so it reads" if one else "hold no view, so they read"
        said = f"{who} and {reads} nothing."
    else:
        said = f"{who} and {'reads' if one else 'read'} it through {', '.join(short_list(views))}."
    if truncated:
        said += f" The list stops at {LISTED_USERS} SQL users; more are granted."
    if config_only:
        said += (
            " The server's repository configuration restricts this namespace, "
            "and the SQL views still serve it."
        )
    return said


def draw_password() -> str:
    """192 random bits behind a fixed prefix that holds a lower and an upper
    case letter, a digit and a symbol, as ClickHouse Cloud requires."""
    return "Aa1-" + secrets.token_hex(24)


# A SQL user's statements change no setting (`readonly = 1`) but these, which
# leave every view's rows as they are and which clients send on their own
# (pg_clickhouse's defaults among them). Any other setting could turn a view's
# filter into a partial one: an overflow mode that cuts the restricted set
# short, `additional_table_filters` under the history's window, PREWHERE under
# FINAL.
CHANGEABLE = ("final", "join_use_nulls", "group_by_use_nulls", "transform_null_in")
# Every overflow mode: a `break` cuts a read, a set or a group short and
# answers with what it has, which can drop a restricted namespace from a
# view's NOT IN set or rows from a total.
OVERFLOW_MODES = (
    "read_overflow_mode",
    "read_overflow_mode_leaf",
    "timeout_overflow_mode",
    "timeout_overflow_mode_leaf",
    "set_overflow_mode",
    "transfer_overflow_mode",
    "join_overflow_mode",
    "sort_overflow_mode",
    "distinct_overflow_mode",
    "group_by_overflow_mode",
    "result_overflow_mode",
)
# Values the profile holds whatever the server's defaults are; why each one
# matters is in docs/reference/sql-surface.md#access. Each is CONST: a server
# profile that pins one (the bundled one pins read_overflow_mode) then agrees
# with it at login.
PINNED = (
    "readonly = 1 CONST",
    "apply_deleted_mask = 1 CONST",
    "apply_patch_parts = 1 CONST",
    "use_query_cache = 0 CONST",
    "use_query_condition_cache = 0 CONST",
    "use_skip_indexes_if_final_exact_mode = 1 CONST",
    "do_not_merge_across_partitions_select_final = 0 CONST",
    "optimize_move_to_prewhere_if_final = 0 CONST",
    # A caller's filter runs on what a view returns, never below its scope:
    # ClickHouse plans a definer view sealed, and these keep it so.
    "query_plan_filter_push_down = 0 CONST",
    "enable_optimize_predicate_expression = 0 CONST",
    "allow_introspection_functions = 0 CONST",
    "send_logs_level = 'none' CONST",
    *(f"{name} = 'throw' CONST" for name in OVERFLOW_MODES),
)


@dataclass(frozen=True)
class Caps:
    """The ceilings a statement of a SQL user runs under: `insights.query`'s,
    except its result caps, since a SQL client reads whole result sets."""

    max_execution_s: float
    max_rows_to_read: int
    max_memory_bytes: int
    max_threads: int
    max_concurrent: int


def profile_sql(caps: Caps, inherit: str = "") -> list[str]:
    """The two profiles a SQL user of the surface may carry, with the same settings: the
    operator's profile `inherit` ('' for none) first, so the pins and caps win over it."""
    settings = ", ".join(
        [
            *inherit_settings(inherit),
            *PINNED,
            f"max_execution_time = {caps.max_execution_s:g}",
            f"max_rows_to_read = {caps.max_rows_to_read}",
            f"max_memory_usage = {caps.max_memory_bytes}",
            f"max_threads = {caps.max_threads}",
            f"max_concurrent_queries_for_user = {caps.max_concurrent}",
            *(f"{name} CHANGEABLE_IN_READONLY" for name in CHANGEABLE),
        ]
    )
    return [
        f"{verb} `{profile}` SETTINGS {settings}"
        for profile in PROFILES
        for verb in ("CREATE SETTINGS PROFILE IF NOT EXISTS", "ALTER SETTINGS PROFILE")
    ]


def create_user_sql(user: str, password: str) -> str:
    """A new SQL user with no grant yet."""
    return (
        f"CREATE USER `{user}` IDENTIFIED WITH sha256_password BY {sql_string(password)} "
        f"SETTINGS PROFILE '{PROFILE_VIEWS}'"
    )


def profile_user_sql(user: str) -> str:
    """An existing SQL user carries PROFILE_VIEWS and no other profile."""
    return f"ALTER USER `{user}` SETTINGS PROFILE '{PROFILE_VIEWS}'"


def grant_sql(db: str, user: str, views: tuple[str, ...]) -> list[str]:
    """SELECT on `views` and nothing else; `db` is already quoted."""
    return [f"GRANT SELECT ON {db}.`{view}` TO `{user}`" for view in views]


def revoke_sql(db: str, user: str, views: tuple[str, ...]) -> list[str]:
    return [f"REVOKE SELECT ON {db}.`{view}` FROM `{user}`" for view in views]


def password_sql(user: str, password: str) -> str:
    return f"ALTER USER `{user}` IDENTIFIED WITH sha256_password BY {sql_string(password)}"
