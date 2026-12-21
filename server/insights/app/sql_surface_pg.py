"""Under the Postgres authority, point the SQL surface's two source views at Postgres
(docs/reference/sql-surface.md, "Under the Postgres authority").

The migration makes `loom.sql_surface_scope` and `loom.sql_surface_restricted` read
ClickHouse in both modes. `point` gives the surface a Postgres role of its own, a named
collection that holds the role's password, three PostgreSQL-engine tables over it and the
views' Postgres bodies, then logs in as a SQL user of the surface to read every sql_v1 view.
It runs in every Postgres boot before serving and in `loom migrate`, before the grants'
one-time copy, which refuses while the scope view still reads ClickHouse.

A boot does the work only while the views have never been pointed or their tables are
missing; `loom migrate` always does it, with a new password when Loom owns the role. Any
failure gives both views a body that reads no table and admits no row, and is reported
(`sql_surface_unprovisioned`, which each serving process re-reads on its heartbeat:
`refresh`): the boot and `loom migrate` go on, and the surface serves no one until a later
`loom migrate` opens it. Under ClickHouse-only nothing here runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from server.core import pg, pg_profile
from server.core.ch import AnalystCHClient, query_tag
from server.core.ch_errors import error_code, error_line
from server.core.ch_names import database
from server.core.schema.preflight import ACCESS_DENIED
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import sql_access as access_store
from server.insights.store import sql_surface_pg as store
from server.settings import settings

log = logging.getLogger(__name__)

# What a boot reports when it finds the scope view closed by an earlier run: boots do not
# try again, so a Postgres ClickHouse cannot reach costs every booting process nothing.
CLOSED_EARLIER = (
    "the scope view admits no row since an earlier run could not open it; `loom migrate` "
    "tries again and names why"
)
# Why `point` leaves the views as the migration made them: before the first boot has
# recorded the deployment, whose id names the role, and below the migration that makes them.
UNRECORDED = "Postgres records no deployment yet: the first boot points the SQL surface"
NOT_MADE = (
    "the SQL surface's source views are not made yet: the `loom migrate` that makes them "
    "points them"
)
# Why the probe did not run when the surface's profiles cannot inherit the operator's.
NO_OPERATOR_PROFILE = (
    "the settings profile LOOM_CH_PROFILE_ANALYST names does not exist in ClickHouse, so the "
    "surface's profiles are left as they were; create it or clear the setting, then run "
    "`loom migrate`"
)
# A replicated ClickHouse may apply a table's re-creation before the collection's change
# reaches it, and then logs in with the old password: so many tries, so far apart.
_ATTEMPTS = 3  # not a setting: covers a change's arrival at a replica, not a load
_RETRY_S = 5.0  # not a setting: as _ATTEMPTS
# ClickHouse's code for a failed connection to Postgres. Postgres words the refusal of an
# old password in its own lc_messages, so any failed connection is tried again.
_PG_CONNECTION_FAILED = 614

# Why this process last found the SQL surface closed: '' when it is open, None when this
# process did not look (ClickHouse-only, or a process that runs no boot).
_closed: str | None = None


class Unprovisioned(Exception):
    """What keeps the surface from reading Postgres, in Loom's words: `reason` says what to
    do."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Verdict:
    """What `point` left: all '' when the surface reads Postgres and passed its probe, and
    under ClickHouse-only."""

    # Why the views admit no row.
    closed: str = ""
    # Why they still read as the migration made them: UNRECORDED or NOT_MADE.
    unpointed: str = ""
    # Why the probe did not run on a surface that opened.
    unprobed: str = ""


def closed() -> str | None:
    return _closed


async def point(ch: Any, *, rotate: bool) -> Verdict:
    """Point the source views at Postgres unless they already read it (with `rotate`,
    `loom migrate`, always). Raises only when the closed bodies themselves cannot be
    written."""
    global _closed
    if not pg.enabled() or settings.storage == "chdb":
        return Verdict()
    name = surface_pg.collection(database())
    with query_tag("sql_surface.point"):
        found = await store.read_surface(ch)
        if not found.made:
            return Verdict(unpointed=NOT_MADE)
        verdict = None if rotate else _settled(found, name)
        if verdict is None:
            async with store.locked(wait=True) as conn:
                # Another process may have pointed them while this one waited.
                again = await store.read_surface(ch)
                verdict = None if rotate else _settled(again, name)
                if verdict is None:
                    verdict = await _provision(ch, conn, name)
    if not verdict.unpointed:
        _closed = verdict.closed
    return verdict


async def refresh(ch: Any) -> None:
    """Re-read on a serving process's heartbeat whether the views read Postgres, so that
    `/v1/health` follows a `loom migrate` run elsewhere that opened or closed them. One
    catalog read under Postgres, none under ClickHouse-only. Never raises: a failed read
    keeps the last reading."""
    global _closed
    if not pg.enabled() or settings.storage == "chdb":
        return
    try:
        with query_tag("sql_surface.refresh"):
            found = await store.read_surface(ch)
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        log.warning("the SQL surface's views were not re-read: %s", error_line(e, 200))
        return
    if found.pointed(surface_pg.collection(database())):
        _closed = ""
    elif found.closed():
        _closed = _closed or CLOSED_EARLIER


def _settled(found: surface_pg.Surface, name: str) -> Verdict | None:
    """What a boot finds when it has nothing to do; None when it must provision: the views
    were never pointed, or a table they read is missing."""
    if found.pointed(name):
        return Verdict()
    if found.closed():
        return Verdict(closed=CLOSED_EARLIER)
    return None


async def _provision(ch: Any, conn: Any, name: str) -> Verdict:
    deployment = await pg_profile.deployment_id()
    if not deployment:
        return Verdict(unpointed=UNRECORDED)
    try:
        async with _computes(ch) as computes:
            unprobed = await _open(computes, conn, name, deployment)
    except Exception as e:  # noqa: BLE001 — any failure closes the surface; the boot serves
        reason = e.reason if isinstance(e, Unprovisioned) else error_line(e, 300)
        await store.close_views(ch)
        log.warning("the SQL surface admits no row: %s", reason)
        return Verdict(closed=reason)
    return Verdict(unprobed=unprobed)


async def _open(computes: list[Any], conn: Any, name: str, deployment: str) -> str:
    """Open the surface; why the probe did not run, '' when it passed. Statements go to the
    serving ClickHouse, the first of `computes`; the tables are read on each."""
    ch = computes[0]
    # What can refuse with nothing written comes first: the link, then the replicas and the
    # split of the role's limit over them.
    link = _link()
    if problem := surface_pg.link_problem(link):
        raise Unprovisioned(problem)
    replicated, storage = await store.replicas(ch)
    if len(computes) > 1:
        storage |= (await store.replicas(computes[1]))[1]
    if replicated and (
        local := {h: s for h, s in storage.items() if s not in surface_pg.SHARED_STORAGE}
    ):
        listed = ", ".join(f"{host} ({kind or 'unset'})" for host, kind in local.items())
        raise Unprovisioned(
            "a replicated ClickHouse needs named collection storage every replica shares "
            f"(keeper or zookeeper); these replicas keep theirs apart: {listed}"
        )
    limit = settings.sql_surface_pg_connections
    replicas = len(storage)
    if problem := surface_pg.split_problem(limit, replicas):
        raise Unprovisioned(problem)
    role = surface_pg.role_name(deployment)
    version = await store.version_num(conn)
    password = await _role_password(conn, role, limit, version)
    state = await store.role_state(conn, role)
    if problem := surface_pg.role_problem(role, state, limit, version):
        raise Unprovisioned(f"the Postgres role {role}: {problem}")
    keys = surface_pg.collection_keys(link, role, password, surface_pg.pool_size(limit, replicas))
    await store.run(
        ch,
        [surface_pg.create_collection_sql(name, keys), surface_pg.alter_collection_sql(name, keys)],
    )
    for attempt in range(_ATTEMPTS):
        # Made again each time: a table keeps the pool, and the password, it was made with.
        await store.make_tables(ch, name, replace=True, split=surface_pg.Split(replicas, limit))
        try:
            for client in computes:
                await store.read_tables(client, replicated)
            break
        except Exception as e:  # re-raised unless a replica may still hold the old password
            retry = replicated and error_code(e) == _PG_CONNECTION_FAILED
            if not retry or attempt == _ATTEMPTS - 1:
                raise
            await asyncio.sleep(_RETRY_S)
    await store.point_views(ch)
    result = await probe(ch, deployment)
    if result.failed:
        raise Unprovisioned(f"a SQL user of the surface could not read the views: {result.failed}")
    if result.skipped:
        log.warning("the SQL surface's probe did not run: %s", result.skipped)
    return result.skipped


@contextlib.asynccontextmanager
async def _computes(ch: Any, problems: list[str] | None = None) -> AsyncIterator[list[Any]]:
    """The serving ClickHouse, and the compute LOOM_CH_ANALYST_HOST names when it is set,
    connected for this run. SQL clients are sent to that compute, whose replicas build pools
    of their own from the shared tables: they count in the role's limit and are checked as
    the serving replicas are. A compute that cannot be connected raises Unprovisioned, which
    names `loom migrate` as the next step; with `problems` (`loom doctor`, on a surface that
    is open) its cause goes there and the serving ClickHouse is checked alone."""
    host = settings.ch_analyst_host
    if not host:
        yield [ch]
        return
    try:
        analyst = await _analyst(host)
    except Exception as e:  # re-raised with its cause, or the doctor's finding
        cause = f"Loom could not connect to LOOM_CH_ANALYST_HOST ({host}): {error_line(e, 200)}"
        if problems is None:
            raise Unprovisioned(f"{cause}; run `loom migrate` once it answers") from e
        problems.append(cause)
        yield [ch]
        return
    try:
        yield [ch, analyst]
    finally:
        await analyst.disconnect()


async def _analyst(host: str) -> Any:
    client = AnalystCHClient(host)
    await client.connect()
    return client


async def _role_password(conn: Any, role: str, limit: int, version: int) -> str:
    """The password the collection carries. An admin's role keeps the admin's
    (LOOM_SQL_SURFACE_PG_PASSWORD) and is never altered. A role Loom owns gets a new one, as
    its SCRAM verifier, and its limit, bounds and grants in schema loom set again, in one
    transaction that commits only when it leaves nothing beyond the setup's grants. Else it
    rolls back and the role is refused, as it is before any statement when `_refusal` says
    an admin acts first. A try that gives up a lock wait, or that fails as DDL commits while
    it waits (an internal error such as `tuple concurrently updated`, or a relation the DDL
    dropped), is rolled back and run again, five tries in all (`pg.retry_lock_waits`); the
    last error closes the surface."""
    import asyncpg

    if settings.sql_surface_pg_password:
        return settings.sql_surface_pg_password
    state = await store.role_state(conn, role)
    if refusal := await _refusal(conn, role, state, limit, version):
        raise Unprovisioned(refusal)
    password = surface_pg.draw_password()
    verifier = surface_pg.scram_verifier(password)
    first = (
        surface_pg.password_role_sql(role, verifier)
        if state.exists
        else surface_pg.create_role_sql(role, verifier, limit)
    )

    def statements(targets: list[str]) -> list[str]:
        return [first, *surface_pg.role_spec_sql(role, limit, version, targets)]

    def kept(found: surface_pg.RoleState) -> bool:
        return not surface_pg.beyond(role, found)

    after = await pg.retry_lock_waits(
        f"the setup of the Postgres role {role}",
        lambda: store.role_after(conn, role, statements, kept),
        busy=(asyncpg.exceptions.InternalServerError, asyncpg.exceptions.UndefinedTableError),
    )
    if left := surface_pg.beyond(role, after):
        raise Unprovisioned(_role_finding(role, state, limit, version, left))
    return password


async def _refusal(
    conn: Any, role: str, state: surface_pg.RoleState, limit: int, version: int
) -> str:
    """Why the setup refuses a role Loom owns before it sends a statement, with the admin's
    steps, or '': Loom's Postgres role may not set the role up, the role is a superuser, or
    it does not exist while the surface's relations hold an entry, which statements naming
    the role cannot take. The setup and `loom doctor` both say it."""
    why, steps = await _setup_problem(conn, role, state, limit, version)
    if why:
        problem = surface_pg.role_problem(role, state, limit, version)
        lead = f"the Postgres role {role}: {problem}; " if problem else ""
        return (
            f"{lead}LOOM_SQL_SURFACE_PG_PASSWORD is unset and {why}, so the setup refuses the "
            f"role and closes the surface: {steps}"
        )
    if superuser := surface_pg.superuser_attribute(state):
        return _role_finding(role, state, limit, version, superuser)
    if not state.exists and (left := surface_pg.beyond(role, state)):
        return _role_finding(role, state, limit, version, left)
    return ""


def _role_finding(
    role: str, state: surface_pg.RoleState, limit: int, version: int, left: list[surface_pg.Entry]
) -> str:
    """What the setup refuses in a role Loom owns, as `state` holds it, with the next step,
    or '': an admin removes `left`, the entries beyond the setup's grants that its
    statements leave, and `loom migrate` resets the rest."""
    problem = surface_pg.role_problem(role, state, limit, version)
    if not problem:
        return ""
    if step := surface_pg.admin_step(role, state, left):
        return f"the Postgres role {role}: {problem}: {step}, then run `loom migrate`"
    return f"the Postgres role {role}: {problem}: run `loom migrate`"


async def _setup_problem(
    conn: Any, role: str, state: surface_pg.RoleState, limit: int, version: int
) -> tuple[str, str]:
    """Why Loom's Postgres role may not set the role up, and what an admin runs, or two
    empty strings."""
    member, superuser, createrole, unreachable = await store.loom_role(conn, role)
    why, grant = surface_pg.setup_problem(
        role,
        state,
        member=member,
        superuser=superuser,
        createrole=createrole,
        unreachable=unreachable,
    )
    if not why:
        return "", ""
    targets = await store.revoke_targets(conn, role)
    admin = surface_pg.admin_role_sql(role, limit, version, targets, exists=state.exists)
    sql = "; ".join(admin)
    # Loom cannot run the statements to learn which entries they leave.
    removes = ""
    if surface_pg.beyond(role, state):
        removes = ", then removes every entry beyond the setup's grants they leave"
    steps = (
        f"an admin runs {sql}{removes}; then set LOOM_SQL_SURFACE_PG_PASSWORD to that "
        "password and run `loom migrate`"
    )
    if grant:
        steps = f"an admin runs {grant}, then run `loom migrate`; or {steps}"
    return why, steps


def _link() -> surface_pg.Link:
    parts = surface_pg.dsn_parts(settings.pg_dsn)
    host, port = parts["host"], parts["port"]
    if settings.sql_surface_pg_host:
        own = urlsplit("//" + settings.sql_surface_pg_host)
        host, port = own.hostname or "", str(own.port or port)
    ca = settings.sql_surface_pg_ca_pem
    root = parts.get("sslrootcert", "")
    if not ca and root and root != "system":
        try:
            ca = Path(root).expanduser().read_text()
        except OSError as e:
            raise Unprovisioned(f"the CA file LOOM_PG_DSN names, {root}, could not be read") from e
    return surface_pg.Link(host, int(port), parts.get("dbname", ""), parts.get("sslmode", ""), ca)


@dataclass(frozen=True)
class Probe:
    """A probe's outcome: why a read failed, or why the probe did not run ('' for none)."""

    failed: str = ""
    skipped: str = ""


async def probe(ch: Any, deployment: str, *, analyst: bool = True) -> Probe:
    """Log in as the surface's probe user, which holds the six views and no scope row, and
    read each: no error and no row passes, on the serving ClickHouse and, with `analyst`, at
    LOOM_CH_ANALYST_HOST when it is set. It is made as `loom sql-access` makes a user, and
    gets a new password each time, never stored or shown."""
    from server.insights.app.sql_access import surface_profiles

    user = surface_pg.probe_user(deployment)
    kind = await access_store.user_kind(user, ch=ch)
    if kind == "other":
        return Probe(skipped=f"a ClickHouse user named {user} is not a SQL user of the surface")
    password = surface.draw_password()
    made = surface.password_sql(user, password) if kind else surface.create_user_sql(user, password)
    try:
        await access_store.run(surface_profiles() + [made], ch=ch)
        await access_store.run(
            surface.grant_sql(access_store.target_database(), user, surface.VIEWS), ch=ch
        )
    except Exception as e:  # re-raised but for a missing privilege or operator profile
        if error_code(e) == ACCESS_DENIED:
            return Probe(
                skipped="this ClickHouse user lacks access management, as `loom sql-access` needs"
            )
        # The SQL users keep reading, as under ClickHouse-only, where a missing profile
        # fails only the next `loom sql-access grant`.
        if _no_operator_profile(e):
            return Probe(skipped=NO_OPERATOR_PROFILE)
        raise
    hosts = ["", settings.ch_analyst_host] if analyst and settings.ch_analyst_host else [""]
    failed = await asyncio.gather(
        *(asyncio.to_thread(_read_views, user, password, host) for host in hosts)
    )
    return Probe(failed="; ".join(f for f in failed if f))


def _no_operator_profile(e: Exception) -> bool:
    """Whether ClickHouse refused the surface's profiles for want of the one they inherit."""
    return boundary.profile_missing(error_code(e), str(e), settings.ch_profile_analyst)


def _read_views(user: str, password: str, host: str = "") -> str:
    """Why `user` could not read every view at `host` ('' for LOOM_CH_HOST), or read a row;
    '' when it read none. Each request times out within the login's LOGIN_WITHIN_S."""
    at = " at LOOM_CH_ANALYST_HOST" if host else ""
    try:
        client = access_store.log_in(user, password, host)
    except Exception as e:  # noqa: BLE001 — past the replicas' grace the failure is the answer
        return f"could not log in{at}: {error_line(e, 200)}"
    try:
        counts = store.view_counts(client)
    except Exception as e:  # noqa: BLE001 — the refusal is the probe's answer
        return f"could not read the views{at}: {error_line(e, 300)}"
    finally:
        client.close()
    if read := [view for view, n in counts if n]:
        return f"{read[0]} answered rows{at} to a user with no scope row"
    return ""


# -- loom doctor ---------------------------------------------------------------------------


async def doctor_checks(ch: Any) -> list[tuple[str, str, str]]:
    """`loom doctor`'s view of the surface under Postgres: whether the views read Postgres,
    the grants this ClickHouse user holds, each replica's read of both sources and its
    collection storage, whether LOOM_SQL_SURFACE_PG_CONNECTIONS can be split over the
    replicas, is the limit the tables record and holds every session their pools can open,
    the surface's Postgres role as the setup checks it, a SQL user's read of the six views,
    and the link each replica opens (`sql_surface_link`), with the replicas of
    LOOM_CH_ANALYST_HOST's compute when it is set: one that cannot be connected or read is a
    problem, and the rest is checked on the serving ClickHouse alone. Empty under
    ClickHouse-only."""
    if not pg.enabled() or settings.storage == "chdb":
        return []
    name = surface_pg.collection(database())
    found = await store.read_surface(ch)
    if not found.made:
        return [("sql_surface", "WARN", "the source views are not made yet: run `loom migrate`")]
    if not found.pointed(name):
        why = "admits no row" if found.closed() else "does not read Postgres"
        return [
            (
                "sql_surface",
                "FAIL",
                f"problem sql_surface_unprovisioned: the scope view {why}; "
                "`loom migrate` opens it or names why it cannot",
            )
        ]
    problems: list[str] = []
    limit = settings.sql_surface_pg_connections
    if lacking := await store.lacking_grants(ch, name):
        problems.append(f"this ClickHouse user lacks {', '.join(lacking)}")
    async with _computes(ch, problems) as computes:
        replicated, storage = await store.replicas(ch)
        if len(computes) > 1:
            try:
                storage |= (await store.replicas(computes[1]))[1]
            except Exception as e:  # noqa: BLE001 — the failed read is the finding
                problems.append(f"LOOM_CH_ANALYST_HOST's replicas were not read: {error_line(e)}")
                computes = computes[:1]
        if replicated and (
            local := sorted(h for h, s in storage.items() if s not in surface_pg.SHARED_STORAGE)
        ):
            problems.append(f"replicas keeping named collections apart: {', '.join(local)}")
        if overrun := surface_pg.overrun_problem(limit, found.split(), len(storage)):
            problems.append(overrun)
        try:
            for client in computes:
                await store.source_counts(client, replicated)
        except Exception as e:  # noqa: BLE001 — the failed read is the finding
            problems.append(f"a source view failed: {error_line(e, 300)}")
        try:
            rows = [r for client in computes for r in await store.link_rows(client, replicated)]
        except Exception as e:  # noqa: BLE001 — the failed read is the finding
            link = ("sql_surface_link", "FAIL", f"not read: {error_line(e, 300)}")
        else:
            # Once per host: LOOM_CH_ANALYST_HOST may name a serving replica.
            rows = list({str(r["host"]): r for r in rows}.values())
            link = link_check(rows, surface_pg.dsn_parts(settings.pg_dsn).get("sslmode", ""))
        analyst = len(computes) > 1
    unprobed = ""
    async with store.locked(wait=False) as conn:
        if conn is None:
            problems.append(
                "the role and the probe were not checked: a provisioning run holds the lock"
            )
        else:
            deployment = await pg_profile.deployment_id()
            if finding := await _role_now(conn, deployment, limit):
                problems.append(finding)
            result = await probe(ch, deployment, analyst=analyst)
            if result.failed:
                problems.append(f"a SQL user could not read the views: {result.failed}")
            unprobed = result.skipped
    if problems:
        return [("sql_surface", "FAIL", "; ".join(problems)), link]
    if unprobed:
        return [("sql_surface", "WARN", f"reads Postgres; the probe did not run: {unprobed}"), link]
    return [("sql_surface", "PASS", "reads Postgres"), link]


async def _role_now(conn: Any, deployment: str, limit: int) -> str:
    """What the setup refuses in the surface's role as Postgres holds it now, with the next
    step, or ''. For a role Loom owns that holds more than the setup's grants, the setup's
    statements run, without the password, in a transaction that rolls back, so the step is
    `loom migrate` exactly when they leave nothing beyond those grants."""
    import asyncpg

    role = surface_pg.role_name(deployment)
    state = await store.role_state(conn, role)
    version = await store.version_num(conn)
    if settings.sql_surface_pg_password:
        problem = surface_pg.role_problem(role, state, limit, version)
        if not problem:
            return ""
        return f"the Postgres role {role}: {problem}: an admin fixes it, then run `loom migrate`"
    if refusal := await _refusal(conn, role, state, limit, version):
        return refusal
    left = surface_pg.beyond(role, state)
    if left:

        def statements(targets: list[str]) -> list[str]:
            return surface_pg.role_spec_sql(role, limit, version, targets)

        try:
            left = surface_pg.beyond(role, await store.role_tried(conn, role, statements))
        except asyncpg.PostgresError as e:
            # The next `loom migrate` fails on it too, and closes the surface.
            return f"the Postgres role {role} was not checked: {error_line(e, 300)}"
    return _role_finding(role, state, limit, version, left)


def link_check(rows: list[dict[str, Any]], sslmode: str) -> tuple[str, str, str]:
    """Each replica's session to Postgres: TLS with the certificate checked, as LOOM_PG_DSN
    must ask (sslmode=verify-full), and the role's bounds. The link carries the security
    filter's rows, so anything less fails. A client address Postgres sees as globally
    routable is a warning: ClickHouse is meant to reach Postgres over a private network."""
    failed, warned = [], []
    if sslmode != "verify-full":
        failed.append(f"LOOM_PG_DSN's sslmode is {sslmode or 'unset'}, not verify-full")
    for r in rows:
        host = str(r.get("host", ""))
        if str(r["ssl"]) != "true":
            failed.append(f"{host}: not TLS")
        bound = str(r["transaction_timeout"]) or str(r["idle_timeout"])
        if why := surface_pg.bounds_problem(str(r["statement_timeout"]), bound):
            failed.append(f"{host}: {why}")
        addr = str(r["client_addr"]).split("/")[0]
        if addr and ipaddress.ip_address(addr).is_global:
            warned.append(f"{host}: reaches Postgres from {addr}")
    grade = "FAIL" if failed else "WARN" if warned else "PASS"
    return (
        "sql_surface_link",
        grade,
        "; ".join(failed + warned) or f"{len(rows)} replica(s): TLS, bounded",
    )
