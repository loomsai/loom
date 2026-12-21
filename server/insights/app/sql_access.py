"""`loom sql-access`: make, rescope and remove the SQL users of the SQL
surface (docs/reference/sql-surface.md). Each user reads the `sql_v1_*`
views its grant names and nothing else, and the views admit only the (org,
namespace) pairs `loom.sql_access` grants it.

Order keeps every step fail-closed: a new user exists, with no grant, before
its scope rows are written, and gets its grants last; a rescope takes away
the views the user no longer reads, then writes the rows that stay and go in
one insert, then grants, then reads the views back and takes away any that
another grant gave meanwhile; a revocation takes the rows away before the user
goes. A step that fails leaves fewer views or a narrower scope than the command
named, never a view or a namespace it did not name. Under ClickHouse-only two
grants of one user at once are the exception: each writes the scope rows from
the scope it read, so both sets of namespaces can stay granted until the next
grant. Under Postgres each reads and writes under a lock on the user's name
(`store.rescope`), so they run one after the other.

`insights.sql_access` is the read beside the command: the SQL users whose
granted scope rows cover one namespace, with the views each holds and the
user's name only for a caller who administers the namespace.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.code.domain.index.repos import config_entries
from server.core.ch_errors import error_code
from server.core.ch_names import DEFAULT_READER
from server.core.datetimes import as_aware_utc, utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.preflight import ACCESS_DENIED
from server.insights.api.models_sql_access import (
    InsightsSqlAccessInput,
    InsightsSqlAccessOutput,
    SqlAccessGrant,
)
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.store import sql_access as store
from server.operations.base import Role
from server.settings import settings


class AccessRefused(Exception):
    """A request `loom sql-access` will not carry out; the message says why."""


class LoginUnchecked(Exception):
    """A login check that could not run; the message says why."""


@dataclass(frozen=True)
class Granted:
    user: str
    created: bool
    # Set when the user was made or its password rotated: shown once, never stored.
    password: str | None
    rows: set[tuple[str, str]]
    # The views the user reads, in the surface's order.
    views: tuple[str, ...]


# Why a login of a SQL user is unsafe ('' when it is not), raising
# LoginUnchecked when it cannot tell: it runs one statement as the user and so
# needs its password.
LoginCheck = Callable[[str, str], str]


def config_restricted() -> set[tuple[str, str]]:
    """The namespaces this process's code repo configuration classifies
    restricted. The views cannot read it, so a grant checks it here: run the
    command with the server's configuration. A maintainer's access row is in
    loom.code_repos, which the views read themselves, so the configuration
    alone (before the registry's first read) is what this check needs."""
    return {
        (cfg.org, cfg.namespace) for cfg in config_entries() if cfg.classification == "restricted"
    }


def surface_profiles() -> list[str]:
    """The statements that write the surface's two profiles from the settings."""
    caps = surface.Caps(
        settings.ch_analysis_max_execution_s,
        settings.ch_analysis_max_rows_to_read,
        settings.ch_analysis_max_memory_bytes,
        settings.ch_analysis_max_threads,
        settings.ch_analysis_max_concurrent,
    )
    return surface.profile_sql(caps, settings.ch_profile_analyst)


def _reserved() -> set[str]:
    reader = settings.ch_reader_user or DEFAULT_READER
    return {"default", settings.ch_user, reader, boundary.ANALYST_USER}


async def grant(
    user: str,
    scope: surface.Scope,
    *,
    login_check: LoginCheck,
    rotate: bool = False,
    views: tuple[str, ...] | None = None,
    ch: _CHClient | None = None,
) -> Granted:
    """Make `user` read exactly `scope` through the views the short names
    `views` name, creating it when there is none. With no `views` a new user
    reads the earlier views and an existing one keeps the views it holds. A
    user whose password this call sets is checked with `login_check` before it
    gets any scope or grant, and dropped when the check fails."""
    ch = ch or _default_client()
    wanted, unnamed = surface.views_named(views) if views is not None else ((), "")
    if problem := (
        surface.user_name_problem(user, _reserved()) or surface.scope_problem(scope) or unnamed
    ):
        raise AccessRefused(problem)
    by_config = config_restricted()
    by_directory = await store.restricted(scope.org, ch=ch)
    if reached := surface.restricted_reach(scope, by_config, by_directory):
        names = ", ".join(f"{org}/{ns}" for org, ns in reached)
        raise AccessRefused(
            f"the scope reaches restricted namespaces ({names}): Loom audits each read of a "
            "restricted namespace, which a SQL view cannot, so grant the other namespaces by name"
        )
    kind = await store.user_kind(user, ch=ch)
    if kind == "other":
        raise AccessRefused(
            f"a ClickHouse user named {user} exists and is not a SQL user of the surface "
            f"(it carries neither the {surface.PROFILE} nor the {surface.PROFILE_VIEWS} "
            "profile): pick another name"
        )
    if views is None:
        wanted = await _held_views(user, ch) if kind else surface.EARLIER_VIEWS
    await store.run(surface_profiles(), ch=ch)
    again = f"--rotate --views {surface.short_names(wanted)}"
    password: str | None = None
    if not kind:
        password = surface.draw_password()
        statements = [surface.create_user_sql(user, password)]
    else:
        statements = [surface.profile_user_sql(user)]
        if rotate:
            password = surface.draw_password()
            statements.append(surface.password_sql(user, password))
    await store.run(statements, ch=ch)
    if password:
        await _check_login(user, password, login_check, created=not kind, again=again, ch=ch)
    try:
        await _set(user, scope, wanted, existing=bool(kind), ch=ch)
    except Exception as e:  # re-raised: the new password is never shown, so say to rotate
        if password is None:
            raise
        raise AccessRefused(
            f"{user} has a new password but the grant did not finish; run grant again with {again}"
        ) from e
    return Granted(user, not kind, password, scope.rows(), wanted)


def _to_grant(what: str) -> str:
    """What the operator runs so the command's own ClickHouse user can do `what`."""
    return f"run GRANT {what} TO `{settings.ch_user}`"


async def _held_views(user: str, ch: _CHClient) -> tuple[str, ...]:
    """The views an existing user keeps when the grant names none. The command
    never guesses a view set: one it cannot read, or an empty one, is refused."""
    try:
        held = (await store.views_of([user], ch=ch))[user]
    except Exception as e:  # re-raised unless it is ClickHouse's refusal of the read
        if error_code(e) != ACCESS_DENIED:
            raise
        raise AccessRefused(
            f"the views {user} holds could not be read: name them with --views, or "
            f"{_to_grant('SELECT ON system.grants')}"
        ) from e
    if not held:
        raise AccessRefused(f"{user} holds no view: name its views with --views")
    return held


async def _on_views(
    statements: Callable[[str, str, tuple[str, ...]], list[str]],
    user: str,
    views: tuple[str, ...],
    ch: _CHClient,
) -> None:
    """Grant or revoke each of `views`; a refusal names the grant the command's
    own ClickHouse user lacks on that view."""
    db = store.target_database()
    for view in views:
        try:
            await store.run(statements(db, user, (view,)), ch=ch)
        except Exception as e:  # re-raised unless it is ClickHouse's refusal of the statement
            if error_code(e) != ACCESS_DENIED:
                raise
            on_view = f"SELECT ON {db}.{view}"
            raise AccessRefused(
                f"{view} could not be granted to or revoked from {user}: "
                f"{_to_grant(on_view)} WITH GRANT OPTION"
            ) from e


async def _set(
    user: str, scope: surface.Scope, wanted: tuple[str, ...], *, existing: bool, ch: _CHClient
) -> None:
    """Give `user` exactly `scope` through exactly `wanted`: the views it loses
    go first, the views it reads are granted last, and an existing user's views
    are read back, since another grant may have run meanwhile: a view that one
    left is taken away before the refusal."""
    if existing:
        dropped = tuple(view for view in surface.VIEWS if view not in wanted)
        await _on_views(surface.revoke_sql, user, dropped, ch)

    def rows(held: set[tuple[str, str]], last: datetime | None) -> list[dict[str, object]]:
        return surface.access_rows(user, scope, held, surface.next_version(utc_now(), last))

    await store.rescope(user, rows, ch=ch)
    await _on_views(surface.grant_sql, user, wanted, ch)
    if not existing:
        return
    names = surface.short_names(wanted)
    try:
        after = (await store.views_of([user], ch=ch))[user]
    except Exception as e:  # re-raised unless it is ClickHouse's refusal of the read
        if error_code(e) != ACCESS_DENIED:
            raise
        raise AccessRefused(
            f"{user}'s views are set to {names} but could not be read back: "
            f"{_to_grant('SELECT ON system.grants')}"
        ) from e
    if after != wanted:
        # A view another grant gave meanwhile would be read over this command's scope.
        extra = tuple(view for view in after if view not in wanted)
        await _on_views(surface.revoke_sql, user, extra, ch)
        taken = "; the views this one did not name were taken away" if extra else ""
        raise AccessRefused(
            f"{user} held {surface.short_names(after) or 'no view'}, not {names}: another "
            f"grant changed its views meanwhile{taken}; run grant again with --views {names}"
        )


async def listed(
    *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]] | None]:
    """Every granted scope row, and each listed user's views: None when
    ClickHouse refuses the read of the views."""
    rows = await store.grants(ch=ch)
    try:
        return rows, await store.views_of(sorted({str(r["user_name"]) for r in rows}), ch=ch)
    except Exception as e:  # re-raised unless it is ClickHouse's refusal of the read
        if error_code(e) != ACCESS_DENIED:
            raise
        return rows, None


async def handle_insights_sql_access(input: InsightsSqlAccessInput) -> InsightsSqlAccessOutput:
    """The SQL users whose grant covers the namespace, each once with its views.
    Three reads, none cached: the classification the views read, the scope rows
    that cover the namespace, the listed users' grants. Views ClickHouse would
    not show are null and said so; any other failed read fails the call."""
    from server.auth import authz

    org, namespace = input.org, input.namespace
    if (org, namespace) in await store.restricted(org):
        # The views leave a restricted namespace out, whatever scope row names it.
        return InsightsSqlAccessOutput(
            restricted=True, statement=surface.access_statement(restricted=True)
        )
    rows = await store.covering(org, namespace)
    truncated = len(rows) > surface.LISTED_USERS
    rows = rows[: surface.LISTED_USERS]
    held: dict[str, tuple[str, ...]] | None = {}
    if rows:
        try:
            held = await store.views_of([str(r["user_name"]) for r in rows])
        except Exception as e:  # re-raised unless it is ClickHouse's refusal of the read
            if error_code(e) != ACCESS_DENIED:
                raise
            held = None
    # A SQL user's name is the namespace administrator's to know.
    named = await authz.row_in_scope(org, namespace, Role.ADMIN, hides_answer=False)
    config_only = (org, namespace) in config_restricted()
    return InsightsSqlAccessOutput(
        grants=[
            SqlAccessGrant(
                user=str(r["user_name"]) if named else None,
                views=None if held is None else surface.short_list(held[str(r["user_name"])]),
                scope=r["scope"],
                updated_at=as_aware_utc(r["at"]),
            )
            for r in rows
        ],
        total=len(rows),
        truncated=truncated,
        views_unread=held is None,
        restricted_in_configuration_only=config_only,
        statement=surface.access_statement(
            users=len(rows),
            views=None if held is None else surface.held_by_any(held),
            truncated=truncated,
            config_only=config_only,
        ),
    )


async def _check_login(
    user: str, password: str, login_check: LoginCheck, *, created: bool, again: str, ch: _CHClient
) -> None:
    """Refuse a login `login_check` finds unsafe, dropping the user. One it
    could not check drops a user this call created; an existing user keeps its
    scope and grants, with a password no one holds until a rerun rotates it."""
    try:
        problem = await asyncio.to_thread(login_check, user, password)
    except LoginUnchecked as e:
        if created:
            await revoke(user, ch=ch)
            raise AccessRefused(f"{user} was dropped: its login could not be checked") from e
        raise AccessRefused(
            f"{user}'s new password could not be checked; its scope is unchanged: "
            f"run grant again with {again}"
        ) from e
    if problem:
        await revoke(user, ch=ch)
        raise AccessRefused(f"{user} was dropped: {problem}")


@dataclass(frozen=True)
class Revoked:
    held: set[tuple[str, str]]
    # Whether a SQL user of the surface by that name was there to drop.
    dropped: bool


async def revoke(user: str, *, ch: _CHClient | None = None) -> Revoked:
    """Take every scope row from `user`, then drop it. The rows go even when
    another ClickHouse user holds the name, since taking a scope away only
    narrows what anyone reads; that user stays."""
    ch = ch or _default_client()
    if problem := surface.user_name_problem(user, _reserved()):
        raise AccessRefused(problem)

    def rows(held: set[tuple[str, str]], last: datetime | None) -> list[dict[str, object]]:
        return surface.revoke_rows(user, held, surface.next_version(utc_now(), last))

    held = await store.rescope(user, rows, ch=ch)
    kind = await store.user_kind(user, ch=ch)
    if kind == "other":
        raise AccessRefused(
            f"{user} is not a SQL user of the surface (it carries neither the {surface.PROFILE} "
            f"nor the {surface.PROFILE_VIEWS} profile): its scope rows are revoked, drop the "
            "user yourself"
        )
    await store.run([f"DROP USER IF EXISTS `{user}`"], ch=ch)
    return Revoked(held, kind == "surface")
