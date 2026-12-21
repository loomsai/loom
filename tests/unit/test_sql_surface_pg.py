"""The SQL surface under the Postgres authority (`server.insights.app.sql_surface_pg`): a
boot that finds the source views pointed or closed reads one catalog row set and takes no
lock; `loom migrate` gives the surface its own Postgres role, by SCRAM verifier, a named
collection, three PostgreSQL-engine tables and the views' Postgres bodies, in that order;
any failure closes both source views and is answered, not raised. ClickHouse-only sends
nothing."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from server.core import ch as core_ch
from server.core import pg
from server.insights.app import sql_surface_pg as app
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import sql_surface_pg as store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, server_error

DEPLOYMENT = "0123456789ab-cdef-0123-4567-89abcdef0123"
ROLE = "loom_sql_surface_0123456789abcdef"
PASSWORD = "drawn" * 8
NAME = "loom_sql_surface"


def _grant(
    obj: str, privilege: str, grantee: str = ROLE, grantor: str = "loom", *, orphan: bool = False
) -> dict[str, Any]:
    """An entry as the store reads it: by default the owner's grant to the role on an object
    of schema loom that Loom's Postgres role owns."""
    return {
        "object": obj,
        "privilege": privilege,
        "grantee": grantee,
        "grantor": grantor,
        "orphan": orphan,
    }


def _entry(*args: Any, **kw: Any) -> surface_pg.Entry:
    return surface_pg.Entry(**_grant(*args, **kw))


SCOPE_VIEW = "view loom.sql_surface_scope"
USER_NAME = "view column loom.sql_surface_scope.user_name"
# What the setup grants the role.
GRANTED = [
    _grant("schema loom", "USAGE"),
    _grant("view loom.sql_surface_link", "SELECT"),
    _grant("view loom.sql_surface_restricted", "SELECT"),
    _grant(SCOPE_VIEW, "SELECT"),
]
GOOD_ROLE = {
    "conn_limit": 32,
    "config": ["statement_timeout=30s", "transaction_timeout=60s"],
    "admin_option": True,
    "entries": GRANTED,
}


def _with(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    """The setup's grants and `entries` beyond them."""
    return [*GRANTED, *entries]


# The owner's grant option on the scope view, which `loom migrate`'s revoke takes.
SCOPE_OPTION = _grant(SCOPE_VIEW, "SELECT WITH GRANT OPTION")
# A column grant the role made to PUBLIC through it, which that revoke leaves, with no
# option behind it.
MADE = _grant(USER_NAME, "SELECT", "PUBLIC", ROLE)
LEFT_MADE = _grant(USER_NAME, "SELECT", "PUBLIC", ROLE, orphan=True)
# The owner's grant options a grant the role made on a table or the schema goes with.
ACCESS_OPTION = _grant("table loom.sql_access", "SELECT WITH GRANT OPTION")
USAGE_OPTION = _grant("schema loom", "USAGE WITH GRANT OPTION")
MADE_LINE = f"{USER_NAME}: SELECT to PUBLIC granted by {ROLE}"
# How a line marks a grant a revoke by its grantor leaves.
GRANTOR_LEAVES = ", which a revoke by its grantor leaves"
# A membership and an attribute, which `loom migrate` never resets.
MEMBER = _grant("role pg_read_all_data", "membership", grantor="postgres")
MEMBER_LINE = f"role pg_read_all_data: membership to {ROLE} granted by postgres"
SUPERUSER = _grant(f"role {ROLE}", "SUPERUSER", "", "")
# A role that does not exist, in `_Conn.roles`, read with the surface's entries.
MISSING = "missing"
_BEYOND = "beyond the setup's grants: "
# The admin's step when the setup's revokes take back none of those entries.
_EVERY = "every entry beyond the setup's grants"
_ORPHAN_STEP = (
    "; to remove a grant its grantor's revoke leaves, an admin takes SUPERUSER from the grantor if "
    "it has it (Postgres runs a superuser's revoke as the owner) and may give it back afterwards, "
    "the object's owner grants the grantor the privilege on the same object WITH GRANT OPTION "
    "unless the grantor holds that option itself, the grantor revokes its grant, and, if the "
    "owner granted it the option, the owner takes back what that grant added: the privilege, or "
    "only its grant option (REVOKE GRANT OPTION FOR) when the owner had granted the grantor the "
    "privilege before"
)
# What the setup's and the doctor's transactions send first under Postgres's default
# deadlock_timeout of 1 s.
_LOCK_WAIT = "SET LOCAL lock_timeout = '100ms'"
# The relations the setup's revokes run on when the role holds the setup's grants alone.
TARGETS = [f"TABLE loom.{view}" for view in surface_pg.PG_VIEWS]
NO_ROW = f"WHERE user_name = '{surface_pg.NO_USER}'"
OPEN = app.Verdict()
ON_CLICKHOUSE = {
    surface_pg.SCOPE: "SELECT user_name, org, namespace FROM loom.sql_access FINAL WHERE granted",
    surface_pg.RESTRICTED: "SELECT org, namespace FROM loom.namespaces FINAL",
}


def _pointed(split: tuple[int, int] = (1, 32)) -> list[dict[str, Any]]:
    """The catalog's rows once the views read Postgres, the tables' pools made for `split`
    (replicas, limit)."""
    rows = [
        {"name": surface_pg.SCOPE, "engine_full": "", "as_select": surface_pg.scope_sql("loom")},
        {
            "name": surface_pg.RESTRICTED,
            "engine_full": "",
            "as_select": surface_pg.restricted_sql("loom"),
        },
    ]
    rows += [
        {
            "name": t,
            "engine_full": surface_pg.engine_full(NAME, t),
            "as_select": "",
            "comment": surface_pg.split_comment(surface_pg.Split(*split)),
        }
        for t in surface_pg.TABLES
    ]
    return rows


def _views(bodies: dict[str, str]) -> list[dict[str, Any]]:
    return [{"name": n, "engine_full": "", "as_select": b} for n, b in bodies.items()]


@dataclass
class _CH(RecordingCH):
    """Records, for each execute, its settings and whether it ran out of the capture."""

    hidden: list[tuple[str, Any, bool]] = field(default_factory=list)
    # Statements ClickHouse refuses to this user, as without access management, and the
    # error it refuses them with.
    denied: tuple[str, ...] = ()
    refusal: Exception = field(
        default_factory=lambda: server_error("Not enough privileges", code=497)
    )
    disconnected: bool = False

    async def execute(self, sql: str, params: Any = None, settings: Any = None, **kw: Any) -> None:
        self.hidden.append((sql, settings, core_ch._uncaptured_var.get()))
        await super().execute(sql, params, settings, **kw)
        if sql.startswith(self.denied or ("\0",)):
            raise self.refusal

    async def disconnect(self) -> None:
        self.disconnected = True

    def executed(self) -> list[str]:
        return [s.sql for s in self.calls if s.kind == "execute"]

    async def raw_bytes(self, sql: str, params: Any = None, **kw: Any) -> bytes:
        """CHECK GRANT's unnamed column, as text."""
        rows = self._read("raw_bytes", sql, params)
        return str(next(iter(rows[0].values()))).encode() if rows else b""


class _Tx:
    """A transaction of `_Conn`: what it sends waits in `_Conn.pending` until a commit moves
    it to `sent` or a rollback to `undone`."""

    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    async def start(self) -> None:
        assert not self.conn.open, "a transaction is open already"
        self.conn.open = True

    async def commit(self) -> None:
        self.conn.end(self.conn.sent)

    async def rollback(self) -> None:
        self.conn.end(self.conn.undone)


class _Conn:
    """The migration session: the authority row, the role's catalogs and every statement
    sent, in order: `sent` holds those committed, `undone` those rolled back, and `pending`
    those of the transaction still open."""

    def __init__(
        self,
        *,
        deployment: str | None = DEPLOYMENT,
        superuser: bool = False,
        createrole: bool = True,
        unreachable: tuple[str, ...] = (),
        roles: Any = None,
        refuses: str = "",
        deadlock_ms: int = 1000,
        waits: Any = (),
        targets: Any = None,
    ) -> None:
        self.deployment = deployment
        # Loom's own role, and the relations of schema loom its revokes cannot run on.
        self.superuser = superuser
        self.createrole = createrole
        self.unreachable = list(unreachable)
        # role_state's answers, one per read: the role before the run, then after. None, or
        # MISSING with the surface's entries, for a role that does not exist.
        self.roles = list(roles) if roles is not None else [None, GOOD_ROLE]
        self.role: Any = None
        # Statements Postgres refuses, by their start.
        self.refuses = refuses
        self.deadlock_ms = deadlock_ms
        # The errors that end the waits of the setup's revoke, one per transaction, in turn.
        self.waits = list(waits)
        # revoke_targets' answers, one per read, the last one for every read after it.
        self.targets = list(targets) if targets is not None else [TARGETS]
        self.sent: list[str] = []
        self.undone: list[str] = []
        self.pending: list[str] = []
        self.open = False

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql == store._DEADLOCK_TIMEOUT_MS:
            return self.deadlock_ms
        assert "server_version_num" in sql, sql
        return 170000

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if sql == store._LOOM_ROLE:
            assert args == (ROLE, list(surface_pg.PG_VIEWS))
            return {
                "name": "loom",
                "rolsuper": self.superuser,
                "rolcreaterole": self.createrole,
                "unreachable": self.unreachable,
            }
        assert sql == store._ROLE and args == (ROLE,), sql
        self.role = self.roles.pop(0) if len(self.roles) > 1 else self.roles[0]
        return None if self.role is None or self.role.get(MISSING) else self.role

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == store._TARGETS:
            assert args == (ROLE, list(surface_pg.PG_VIEWS))
            found = self.targets.pop(0) if len(self.targets) > 1 else self.targets[0]
            return [{"target": t} for t in found]
        assert sql == store._ENTRIES and args == (ROLE, list(surface_pg.RELATIONS)), sql
        return list(self.role["entries"]) if self.role else []

    async def execute(self, sql: str, *args: Any) -> str:
        (self.pending if self.open else self.sent).append(sql)
        if self.refuses and sql.startswith(self.refuses):
            raise asyncpg.InsufficientPrivilegeError("permission denied for table sql_access")
        if self.waits and sql.startswith("REVOKE ALL ON TABLE"):
            raise self.waits.pop(0)
        return "OK"

    def transaction(self) -> _Tx:
        return _Tx(self)

    def end(self, into: list[str]) -> None:
        into += self.pending
        self.pending, self.open = [], False

    def close(self) -> None:
        """Postgres rolls back the transaction a session closes in."""
        if self.open:
            self.end(self.undone)


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The Postgres mode with `store.locked` handing out `state['conn']`, and each lock
    taken logged in `state['locks']`."""
    state: dict[str, Any] = {"conn": _Conn(), "locks": [], "read": "", "hosts": []}

    @asynccontextmanager
    async def locked(*, wait: bool) -> AsyncIterator[Any]:
        state["locks"].append(wait)
        conn = state["conn"]
        try:
            yield conn
        finally:
            conn.close()

    async def deployment_id() -> str:
        return state["conn"].deployment or ""

    def read_views(user: str, password: str, host: str) -> str:
        assert user == surface_pg.probe_user(DEPLOYMENT)
        state["hosts"].append(host)
        return str(state["read"]) if not host else ""

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(store, "locked", locked)
    monkeypatch.setattr(app.pg_profile, "deployment_id", deployment_id)
    monkeypatch.setattr(app, "_read_views", read_views)
    monkeypatch.setattr(app, "_closed", None)
    monkeypatch.setattr(surface_pg, "draw_password", lambda: PASSWORD)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "ch_database", "loom")
    monkeypatch.setattr(settings, "ch_replicated_mergetree", False)
    monkeypatch.setattr(settings, "ch_analyst_host", "")
    monkeypatch.setattr(settings, "ch_profile_analyst", "")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://loom:secret@pg.internal:5433/loomdb")
    monkeypatch.setattr(settings, "sql_surface_pg_connections", 32)
    monkeypatch.setattr(settings, "sql_surface_pg_host", "")
    monkeypatch.setattr(settings, "sql_surface_pg_password", "")
    monkeypatch.setattr(settings, "sql_surface_pg_ca_pem", "")
    yield state


def _fresh(
    *,
    tables: Any = None,
    storage: Any = None,
    engine: str = "Atomic",
    read: Any = None,
    times: int | None = None,
) -> _CH:
    """A ClickHouse with the views on ClickHouse; `read` answers the tables' first `times`
    reads (every read for None)."""
    ch = _CH()
    ch.on("FROM system.tables", _views(ON_CLICKHOUSE) if tables is None else tables)
    ch.on("FROM system.databases", [{"engine": engine}])
    ch.on("named_collections_storage.type", storage or [{"host": "ch1", "storage": "local"}])
    ch.on("FROM system.users", [{"n": 0}])
    if read is not None:
        ch.on(NO_ROW, read, times=times)
    ch.on(NO_ROW, [{"n": 0}])
    ch.on("loom.sql_surface_link_pg", [{"n": 0}])
    return ch


# -- ClickHouse-only and the boot's fast path ----------------------------------------------


async def test_clickhouse_only_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH()
    assert await app.point(ch, rotate=True) == OPEN
    assert await app.doctor_checks(ch) == []
    await app.refresh(ch)
    assert ch.calls == [] and app.closed() is None


async def test_chdb_sends_nothing(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    ch = RecordingCH()
    assert await app.point(ch, rotate=True) == OPEN
    await app.refresh(ch)
    assert ch.calls == [] and postgres["locks"] == []


async def test_a_boot_that_finds_the_views_pointed_reads_the_catalog_once(
    postgres: dict[str, Any],
) -> None:
    ch = _CH().on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN
    assert len(ch.calls) == 1 and postgres["locks"] == []
    assert app.closed() == ""


async def test_a_boot_that_finds_the_scope_closed_does_not_try_again(
    postgres: dict[str, Any],
) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _views(closed))
    assert await app.point(ch, rotate=False) == app.Verdict(closed=app.CLOSED_EARLIER)
    assert len(ch.calls) == 1 and postgres["locks"] == []
    assert app.closed() == app.CLOSED_EARLIER


async def test_a_boot_that_finds_a_table_missing_provisions_again(
    postgres: dict[str, Any],
) -> None:
    """A restore that brings the views back without the tables they read."""
    ch = _fresh(tables=[r for r in _pointed() if r["name"] != surface_pg.LINK_TABLE])
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    assert await app.point(ch, rotate=False) == OPEN
    assert postgres["locks"] == [True]
    assert sum("CREATE OR REPLACE TABLE" in s for s in ch.executed()) == 3


async def test_a_boot_that_waited_for_another_run_finds_nothing_to_do(
    postgres: dict[str, Any],
) -> None:
    """Two boots at once: the second reads the views again once it holds the lock, and
    finds them pointed by the first."""
    ch = _CH()
    ch.on("FROM system.tables", _views(ON_CLICKHOUSE), times=1)
    ch.on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN
    assert postgres["locks"] == [True]
    assert ch.executed() == [] and postgres["conn"].sent == []


async def test_before_the_first_boot_records_the_deployment_the_views_stay(
    postgres: dict[str, Any],
) -> None:
    postgres["conn"] = _Conn(deployment=None)
    ch = _fresh()
    assert await app.point(ch, rotate=True) == app.Verdict(unpointed=app.UNRECORDED)
    assert ch.executed() == [] and postgres["conn"].sent == []
    assert app.closed() is None


async def test_below_the_migration_that_makes_the_views_nothing_is_pointed(
    postgres: dict[str, Any],
) -> None:
    """`loom migrate --target` below the file that makes them."""
    ch = _fresh(tables=[])
    assert await app.point(ch, rotate=True) == app.Verdict(unpointed=app.NOT_MADE)
    assert ch.executed() == [] and postgres["locks"] == []
    assert app.closed() is None


async def test_each_beat_follows_a_migrate_run_elsewhere(postgres: dict[str, Any]) -> None:
    """A process's health follows the catalog, not only its own boot's run."""
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _pointed(), times=1)
    ch.on("FROM system.tables", _views(closed), times=1)
    ch.on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN and app.closed() == ""
    await app.refresh(ch)
    assert app.closed() == app.CLOSED_EARLIER
    await app.refresh(ch)
    assert app.closed() == ""
    assert ch.executed() == [] and postgres["locks"] == []


async def test_a_beat_keeps_its_own_runs_reason_and_its_last_reading_on_a_failed_read(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}

    def down(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection refused", code=210)

    ch = _CH().on("FROM system.tables", _views(closed), times=1)
    ch.on("FROM system.tables", down)
    monkeypatch.setattr(app, "_closed", "the CA file LOOM_PG_DSN names could not be read")
    await app.refresh(ch)
    assert app.closed() == "the CA file LOOM_PG_DSN names could not be read"
    await app.refresh(ch)
    assert app.closed() == "the CA file LOOM_PG_DSN names could not be read"


async def test_the_beat_rereads_the_surface_after_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server import boot
    from server.workers import leader

    ran: list[str] = []

    async def protect(ch: Any) -> None:
        ran.append("protection")

    async def holder(ch: Any) -> None:
        ran.append("lease")

    async def refresh(ch: Any) -> None:
        ran.append("surface")

    monkeypatch.setattr(boot, "require_session_protection", protect)
    monkeypatch.setattr(leader, "read_holder", holder)
    monkeypatch.setattr(app, "refresh", refresh)
    await boot.refresh_instance_state(object())
    assert ran == ["protection", "lease", "surface"]


# -- provisioning --------------------------------------------------------------------------


async def test_provisioning_makes_the_role_then_the_collection_tables_and_views(
    postgres: dict[str, Any],
) -> None:
    ch = _fresh()
    assert await app.point(ch, rotate=True) == OPEN
    sent = postgres["conn"].sent
    assert sent[0] == _LOCK_WAIT
    assert sent[1].startswith(f"CREATE ROLE {ROLE} LOGIN NOINHERIT CONNECTION LIMIT 32 PASSWORD ")
    assert "'SCRAM-SHA-256$4096:" in sent[1]
    assert sent[2:] == surface_pg.role_spec_sql(ROLE, 32, 170000, TARGETS)
    assert not [s for s in sent if PASSWORD in s]
    executed = ch.executed()
    assert executed[0].startswith(f"CREATE NAMED COLLECTION IF NOT EXISTS `{NAME}` AS ")
    assert f"password = '{PASSWORD}'" in executed[0] and f"user = '{ROLE}'" in executed[0]
    assert "host = 'pg.internal'" in executed[0] and "port = 5433" in executed[0]
    assert "database = 'loomdb'" in executed[0]
    assert "postgresql_connection_pool_size = 10" in executed[0]
    assert executed[1].startswith(f"ALTER NAMED COLLECTION `{NAME}` SET host = ")
    assert "database = 'loomdb'" in executed[1] and f"user = '{ROLE}'" in executed[1]
    assert [s.split(" (")[0] for s in executed[2:5]] == [
        f"CREATE OR REPLACE TABLE loom.{t}" for t in surface_pg.TABLES
    ]
    assert all(
        s.endswith(" COMMENT 'pools split for replicas: 1 under limit: 32'") for s in executed[2:5]
    )
    assert executed[5] == surface_pg.restricted_sql("loom")
    assert executed[6] == surface_pg.scope_sql("loom")
    probe = surface_pg.probe_user(DEPLOYMENT)
    assert any(s.startswith(f"CREATE USER `{probe}`") for s in executed[7:])
    for sql in executed:
        assert "OR REPLACE NAMED COLLECTION" not in sql and "ON CLUSTER" not in sql
    # Every statement that can carry a password stays out of the logs and the capture.
    for sql, sent_settings, hidden in ch.hidden:
        assert sent_settings == boundary.LOG_TEXT_CUT and hidden, sql
    assert app.closed() == ""


async def test_a_rotation_alters_the_existing_roles_password(postgres: dict[str, Any]) -> None:
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    assert await app.point(_fresh(tables=_pointed()), rotate=True) == OPEN
    first = postgres["conn"].sent[1]
    assert first.startswith(f"ALTER ROLE {ROLE} PASSWORD 'SCRAM-SHA-256$4096:")


async def test_without_createrole_or_a_password_the_views_close_and_name_the_admin_sql(
    postgres: dict[str, Any],
) -> None:
    postgres["conn"] = _Conn(createrole=False)
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    admin = surface_pg.admin_role_sql(ROLE, 32, 170000, TARGETS, exists=False)
    assert admin[0] == (
        f"CREATE ROLE {ROLE} LOGIN NOINHERIT CONNECTION LIMIT 32 PASSWORD '<password>'"
    )
    assert admin[1:] == surface_pg.role_access_sql(ROLE, 170000, TARGETS)
    assert "; ".join(admin) in reason
    assert f"ALTER ROLE {ROLE} SET statement_timeout = '30s'" in reason
    assert "LOOM_SQL_SURFACE_PG_PASSWORD" in reason
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == [] and app.closed() == reason


_CANNOT_CREATE = "Loom's Postgres role cannot create roles"
# What the admin's steps add for a role holding entries beyond the setup's grants, which
# Loom cannot run the statements to narrow.
_REMOVES = ", then removes every entry beyond the setup's grants they leave"
_NO_ADMIN = "Loom's Postgres role lacks the ADMIN option on the surface's role"
# The grant that lets Loom's role, holding CREATEROLE, alter the role, and the step that
# leads the admin's steps when the ADMIN option is all it lacks.
_GRANT = f"GRANT {ROLE} TO loom WITH ADMIN OPTION, INHERIT FALSE, SET FALSE"
_LEAD = f"an admin runs {_GRANT}, then run `loom migrate`; or "


@pytest.mark.parametrize(
    ("createrole", "admin_option", "why", "lead"),
    [
        (False, True, _CANNOT_CREATE, ""),
        # Postgres 16 and newer: CREATEROLE alters another role only with the ADMIN option,
        # which the admin may grant instead, so that the role stays Loom's.
        (True, False, _NO_ADMIN, _LEAD),
    ],
)
async def test_when_loom_may_not_alter_the_role_the_setup_names_the_admins_steps(
    postgres: dict[str, Any], createrole: bool, admin_option: bool, why: str, lead: str
) -> None:
    """A role that exists is not made again: the admin's steps give it a password and set it
    as `loom migrate` would, led by the grant that keeps the role Loom's when the ADMIN
    option is all Loom's role lacks."""
    role = {**GOOD_ROLE, "admin_option": admin_option}
    postgres["conn"] = _Conn(createrole=createrole, roles=[role])
    reason = (await app.point(_fresh(), rotate=True)).closed
    assert reason.startswith(
        f"LOOM_SQL_SURFACE_PG_PASSWORD is unset and {why}, so the setup refuses the role and "
        f"closes the surface: {lead}an admin runs ALTER ROLE "
    )
    admin = surface_pg.admin_role_sql(ROLE, 32, 170000, TARGETS, exists=True)
    assert admin == [
        f"ALTER ROLE {ROLE} PASSWORD '<password>'",
        *surface_pg.role_spec_sql(ROLE, 32, 170000, TARGETS),
    ]
    assert "; ".join(admin) in reason and "CREATE ROLE" not in reason
    assert postgres["conn"].sent == []


def _tried(first: str) -> list[str]:
    """What the setup sends in its transaction: the bound on its lock waits, the password
    statement `first`, then the role's limit, bounds and grants."""
    return [_LOCK_WAIT, first, *surface_pg.role_spec_sql(ROLE, 32, 170000, TARGETS)]


_ALTERED = f"ALTER ROLE {ROLE} PASSWORD 'SCRAM-SHA-256$4096:"
# A grant to PUBLIC on a surface view, which statements naming the role leave, and what the
# setup and the doctor say of it while the role does not exist.
_PUBLIC_VIEW = _grant(SCOPE_VIEW, "SELECT", "PUBLIC")
_MISSING_FOUND = (
    f"the Postgres role {ROLE}: {_BEYOND}{SCOPE_VIEW}: SELECT to PUBLIC granted by loom; it "
    f"does not exist: an admin removes {_EVERY}, then run `loom migrate`"
)


@pytest.mark.parametrize(
    ("extra", "after", "removes"),
    [
        ([MEMBER], [MEMBER], _EVERY),
        # Another role's grants, which the owner's revoke leaves.
        (
            [_grant("table column loom.sql_access.org", "SELECT", grantor="g")],
            [_grant("table column loom.sql_access.org", "SELECT", grantor="g")],
            _EVERY,
        ),
        (
            [_grant("schema x", f"owned by {ROLE}", "", ""), SCOPE_OPTION],
            [_grant("schema x", f"owned by {ROLE}", "", "")],
            f"schema x: owned by {ROLE}",
        ),
        # The revoke takes the owner's option and leaves the column grant the role made
        # through it, with no option behind it: the owner's step removes such a grant.
        ([SCOPE_OPTION, MADE], [LEFT_MADE], f"{MADE_LINE}{GRANTOR_LEAVES}"),
        # A grant on a view to PUBLIC, which the setup's revokes from the role leave.
        (
            [_grant(SCOPE_VIEW, "SELECT", "PUBLIC")],
            [_grant(SCOPE_VIEW, "SELECT", "PUBLIC")],
            _EVERY,
        ),
    ],
)
async def test_a_role_the_setup_leaves_entries_in_is_rolled_back_and_refused(
    postgres: dict[str, Any],
    extra: list[dict[str, Any]],
    after: list[dict[str, Any]],
    removes: str,
) -> None:
    """The setup's statements run in one transaction, and the role is read again in it:
    entries beyond the setup's grants left after them roll it back, and the refusal names
    every entry the role held and the ones an admin removes."""
    role = {**GOOD_ROLE, "entries": _with(*extra)}
    postgres["conn"] = _Conn(roles=[role, {**GOOD_ROLE, "entries": _with(*after)}])
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    lines = "; ".join(sorted(surface_pg.Entry(**e).line() for e in extra))
    orphan = _ORPHAN_STEP if after == [LEFT_MADE] else ""
    assert reason == (
        f"the Postgres role {ROLE}: {_BEYOND}{lines}: an admin removes {removes}{orphan}, then "
        "run `loom migrate`"
    )
    conn = postgres["conn"]
    assert conn.sent == [] and conn.undone[1].startswith(_ALTERED)
    assert conn.undone == _tried(conn.undone[1])
    assert ch.executed() == surface_pg.closed_sql("loom")


@pytest.mark.parametrize(
    ("extra", "removes"),
    [([SUPERUSER], _EVERY), ([SUPERUSER, MEMBER], f"role {ROLE}: SUPERUSER")],
)
async def test_a_superuser_role_is_refused_before_any_statement(
    postgres: dict[str, Any], extra: list[dict[str, Any]], removes: str
) -> None:
    """The setup never removes SUPERUSER, and a Loom role that is not a superuser may not
    alter such a role, so the setup sends it nothing and the admin removes SUPERUSER
    first."""
    postgres["conn"] = _Conn(roles=[{**GOOD_ROLE, "entries": _with(*extra)}])
    reason = (await app.point(_fresh(), rotate=True)).closed
    lines = "; ".join(sorted(surface_pg.Entry(**e).line() for e in extra))
    assert reason == (
        f"the Postgres role {ROLE}: {_BEYOND}{lines}: an admin removes {removes}, then run "
        "`loom migrate`"
    )
    assert postgres["conn"].sent == [] and postgres["conn"].undone == []


async def test_a_missing_role_is_refused_while_a_surface_view_is_granted_to_public(
    postgres: dict[str, Any],
) -> None:
    """Statements naming a role that does not exist take no grant to PUBLIC, so the setup
    sends none: the role still does not exist, and the refusal names the grant and an
    admin, as the doctor does."""
    postgres["conn"] = _Conn(roles=[{MISSING: True, "entries": [_PUBLIC_VIEW]}])
    assert (await app.point(_fresh(), rotate=True)).closed == _MISSING_FOUND
    assert postgres["conn"].sent == [] and postgres["conn"].undone == []


async def test_a_role_loom_may_not_alter_is_refused_before_any_statement(
    postgres: dict[str, Any],
) -> None:
    """Without the ADMIN option the setup cannot run its statements, so the refusal names
    every entry and the admin's steps, without asking Postgres what the statements leave."""
    role = {**GOOD_ROLE, "admin_option": False, "entries": _with(MEMBER)}
    postgres["conn"] = _Conn(roles=[role])
    reason = (await app.point(_fresh(), rotate=True)).closed
    steps = "; ".join(surface_pg.admin_role_sql(ROLE, 32, 170000, TARGETS, exists=True))
    assert reason == (
        f"the Postgres role {ROLE}: {_BEYOND}{MEMBER_LINE}; LOOM_SQL_SURFACE_PG_PASSWORD is "
        f"unset and {_NO_ADMIN}, so the setup refuses the role and closes the surface: "
        f"{_LEAD}an admin runs {steps}{_REMOVES}; then set LOOM_SQL_SURFACE_PG_PASSWORD to "
        "that password and run `loom migrate`"
    )
    assert postgres["conn"].sent == [] and postgres["conn"].undone == []


async def test_a_role_the_setup_leaves_nothing_beyond_in_is_committed(
    postgres: dict[str, Any],
) -> None:
    """The owner's grant option on a view and the grants the role made through it, and the
    owner's grant on a column: Postgres leaves none after the setup's statements, which
    commit."""
    extra = [
        SCOPE_OPTION,
        _grant(SCOPE_VIEW, "SELECT", "x", ROLE),
        _grant("table column loom.sql_access.org", "SELECT"),
    ]
    postgres["conn"] = _Conn(roles=[{**GOOD_ROLE, "entries": _with(*extra)}, GOOD_ROLE])
    assert await app.point(_fresh(), rotate=True) == OPEN
    conn = postgres["conn"]
    # Committed: a transaction left open would roll back when the session closes.
    assert conn.sent[1].startswith(_ALTERED) and conn.sent == _tried(conn.sent[1])
    assert conn.undone == []


async def test_a_statement_postgres_refuses_rolls_back_and_closes_the_surface(
    postgres: dict[str, Any],
) -> None:
    postgres["conn"] = _Conn(roles=[GOOD_ROLE], refuses="REVOKE ALL ON TABLE")
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == "permission denied for table sql_access"
    assert postgres["conn"].sent == [] and postgres["conn"].undone[1].startswith(_ALTERED)
    assert ch.executed() == surface_pg.closed_sql("loom")


@pytest.fixture
def naps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds `pg.retry_lock_waits` sleeps between tries, slept at once."""
    slept: list[float] = []

    async def nap(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(pg, "sleep", nap)
    return slept


@pytest.mark.parametrize(
    "wait",
    [
        asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock timeout"),
        asyncpg.exceptions.InternalServerError("tuple concurrently updated"),
        asyncpg.exceptions.InternalServerError("tuple concurrently deleted"),
        asyncpg.exceptions.UndefinedTableError('relation "loom.dropped" does not exist'),
    ],
)
async def test_the_setup_tries_its_transaction_again_after_a_lock_wait_or_a_ddl_commit(
    postgres: dict[str, Any],
    naps: list[float],
    caplog: pytest.LogCaptureFixture,
    wait: Exception,
) -> None:
    """DDL in schema loom holds a relation or catalog row the setup's revokes change: the
    setup's transaction gives up its wait, or its wait ends in an internal error as the DDL
    commits a change to the row or its removal, or in a missing relation once the DDL drops
    it, and it rolls back and runs again with the same password, which commits. The log
    names the error each try ended in."""
    postgres["conn"] = _Conn(roles=[GOOD_ROLE], waits=[wait])
    with caplog.at_level("WARNING", logger=pg.__name__):
        assert await app.point(_fresh(), rotate=True) == OPEN
    conn = postgres["conn"]
    tried = _tried(conn.sent[1])
    # Rolled back at its first revoke.
    assert conn.undone == tried[:6] and conn.sent == tried
    assert naps == [1]
    assert [r.getMessage() for r in caplog.records if r.name == pg.__name__] == [
        f"the setup of the Postgres role {ROLE}: {wait}; trying again"
    ]


@pytest.mark.parametrize(
    "dropped",
    [
        asyncpg.exceptions.InternalServerError("tuple concurrently deleted"),
        asyncpg.exceptions.UndefinedTableError('relation "loom.dropped" does not exist'),
    ],
)
async def test_each_try_revokes_on_the_relations_its_transaction_reads(
    postgres: dict[str, Any], naps: list[float], dropped: Exception
) -> None:
    """A relation the role held a grant on, which DDL dropped while the setup waited for it:
    the next try reads the relations again and sends no revoke on it."""
    gone = ["TABLE loom.dropped", *TARGETS]
    postgres["conn"] = _Conn(roles=[GOOD_ROLE], waits=[dropped], targets=[gone, TARGETS])
    assert await app.point(_fresh(), rotate=True) == OPEN
    conn = postgres["conn"]
    first = conn.sent[1]
    assert conn.undone == [_LOCK_WAIT, first, *surface_pg.role_spec_sql(ROLE, 32, 170000, gone)][:6]
    assert conn.sent == _tried(first)
    assert naps == [1]


@pytest.mark.parametrize(
    "corrupt",
    [
        asyncpg.exceptions.DataCorruptedError("invalid page in block 7 of relation base/5/1259"),
        asyncpg.exceptions.IndexCorruptedError(
            'index "pg_class_oid_index" contains corrupted page'
        ),
    ],
)
async def test_a_corruption_error_closes_the_surface_without_a_second_try(
    postgres: dict[str, Any], naps: list[float], corrupt: Exception
) -> None:
    """A corrupted page or index is an internal error too, and fails every try alike: the
    setup raises it at once."""
    postgres["conn"] = _Conn(roles=[GOOD_ROLE], waits=[corrupt])
    ch = _fresh()
    assert (await app.point(ch, rotate=True)).closed == str(corrupt)
    conn = postgres["conn"]
    assert conn.sent == [] and conn.undone == _tried(conn.undone[1])[:6]
    assert naps == []
    assert ch.executed() == surface_pg.closed_sql("loom")


async def test_the_setup_closes_the_surface_after_five_tries(
    postgres: dict[str, Any], naps: list[float]
) -> None:
    """Each try rolls back; the last one's error closes the surface, as any failed setup
    does."""
    timeout = "canceling statement due to lock timeout"
    waits = [asyncpg.exceptions.LockNotAvailableError(timeout) for _ in range(5)]
    postgres["conn"] = _Conn(roles=[GOOD_ROLE], waits=waits)
    ch = _fresh()
    assert (await app.point(ch, rotate=True)).closed == timeout
    conn = postgres["conn"]
    assert conn.sent == [] and conn.undone == _tried(conn.undone[1])[:6] * 5
    assert naps == [1, 2, 3, 4]
    assert ch.executed() == surface_pg.closed_sql("loom")


async def test_a_superuser_sets_the_role_up_without_createrole(postgres: dict[str, Any]) -> None:
    postgres["conn"] = _Conn(superuser=True, createrole=False)
    assert await app.point(_fresh(), rotate=True) == OPEN
    assert postgres["conn"].sent[1].startswith(f"CREATE ROLE {ROLE} LOGIN NOINHERIT")


async def test_an_admins_role_is_checked_and_never_altered(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sql_surface_pg_password", "the admin's")
    wide = {**GOOD_ROLE, "entries": _with(_grant("table loom.sql_access", "SELECT"))}
    postgres["conn"] = _Conn(roles=[wide])
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == (
        f"the Postgres role {ROLE}: {_BEYOND}table loom.sql_access: SELECT to {ROLE} granted by "
        "loom"
    )
    assert postgres["conn"].sent == []
    assert ch.executed() == surface_pg.closed_sql("loom")


async def test_a_replicated_clickhouse_needs_shared_collection_storage(
    postgres: dict[str, Any],
) -> None:
    storage = [{"host": "ch1", "storage": "keeper"}, {"host": "ch2", "storage": "local"}]
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("these replicas keep theirs apart: ch2 (local)")
    assert not [s for s in ch.executed() if "NAMED COLLECTION" in s]
    assert postgres["conn"].sent == []  # nor is the role given a password it cannot use


async def test_a_replicated_clickhouse_shares_the_pool_across_its_replicas(
    postgres: dict[str, Any],
) -> None:
    storage = [{"host": f"ch{i}", "storage": "keeper"} for i in range(4)]
    ch = _fresh(engine="Replicated", storage=storage)
    assert await app.point(ch, rotate=True) == OPEN
    assert "postgresql_connection_pool_size = 2" in ch.executed()[0]
    assert all("clusterAllReplicas" in s.sql for s in ch.statements(NO_ROW))
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert all(s.endswith(" COMMENT 'pools split for replicas: 4 under limit: 32'") for s in made)


async def test_a_limit_that_leaves_a_pool_no_connection_closes_the_surface_unwritten(
    postgres: dict[str, Any],
) -> None:
    """11 replicas build 33 pools, past the limit of 32: the setup names the limit to set
    before it writes the role, the collection or a table."""
    storage = [{"host": f"ch{i}", "storage": "keeper"} for i in range(11)]
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == (
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32 cannot give a connection to each of the 33 pools "
        "of 11 ClickHouse replica(s), one per table: raise it to at least 33 and run "
        "`loom migrate`"
    )
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == []


def _waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The retries' sleeps, recorded instead of slept."""
    waits: list[float] = []

    async def wait(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(app.asyncio, "sleep", wait)
    return waits


def _failed_connections(*messages: str) -> Any:
    """A table read that fails with ClickHouse's code for a failed Postgres connection,
    carrying each message in turn and the last one from then on."""
    left = list(messages)

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error(left.pop(0) if len(left) > 1 else left[0], code=614)

    return read


# A refused password as Postgres words it under lc_messages=de_DE.UTF-8.
_OLD_PASSWORD = f"FATAL:  Passwort-Authentifizierung für Benutzer »{ROLE}« fehlgeschlagen"
_REPLICAS = [{"host": f"ch{i}", "storage": "keeper"} for i in range(2)]


async def test_a_replica_still_on_the_old_password_gets_the_tables_again(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica that applied the re-created table before the collection's change reached it
    logs in with the old password, refused in whatever language Postgres speaks: the tables
    are made again, 5 s apart."""
    waits = _waits(monkeypatch)
    read = _failed_connections(_OLD_PASSWORD)
    ch = _fresh(engine="Replicated", storage=_REPLICAS, read=read, times=2)
    assert await app.point(ch, rotate=True) == OPEN
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == 3 * len(surface_pg.TABLES)
    assert waits == [5.0, 5.0]


async def test_a_replica_that_fails_every_attempt_closes_the_surface_with_the_last_error(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any failed connection may be a replica the collection's change has not reached, so a
    replica that cannot reach Postgres is reported on the third read, by its last error."""
    waits = _waits(monkeypatch)
    read = _failed_connections(_OLD_PASSWORD, _OLD_PASSWORD, "Connection to `nowhere:5432` failed")
    ch = _fresh(engine="Replicated", storage=_REPLICAS, read=read)
    reason = (await app.point(ch, rotate=True)).closed
    assert "nowhere:5432" in reason and "Passwort" not in reason
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == app._ATTEMPTS * len(surface_pg.TABLES)
    assert waits == [5.0, 5.0]
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


@pytest.mark.parametrize(
    ("engine", "storage", "code", "message"),
    [
        ("Atomic", None, 614, _OLD_PASSWORD),
        ("Replicated", _REPLICAS, 497, "Not enough privileges"),
    ],
    ids=["one-server", "replica-denied"],
)
async def test_a_read_that_fails_closes_the_views_at_once(
    postgres: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    storage: Any,
    code: int,
    message: str,
) -> None:
    """Only a replica's failed connection to Postgres is tried again: one server holds the
    collection it was just given, and no other error comes from a collection on its way."""
    waits = _waits(monkeypatch)

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error(message, code=code)

    ch = _fresh(engine=engine, storage=storage, read=read)
    assert message in (await app.point(ch, rotate=True)).closed
    executed = ch.executed()
    made = [s for s in executed if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == len(surface_pg.TABLES) and waits == []
    assert executed[-2:] == surface_pg.closed_sql("loom")
    assert surface_pg.scope_sql("loom") not in executed


def _analyst_compute(
    monkeypatch: pytest.MonkeyPatch,
    analyst: _CH | None = None,
    *,
    storage: Any = None,
    read: Any = None,
) -> _CH:
    """Send SQL clients to LOOM_CH_ANALYST_HOST's compute, served by `analyst`: by default
    two replicas on the serving compute's storage, whose reads of the tables `read`
    answers."""
    if analyst is None:
        analyst = _CH()
        analyst.on("FROM system.databases", [{"engine": "Replicated"}])
        replicas = [{"host": f"an{i}", "storage": "keeper"} for i in range(2)]
        analyst.on("named_collections_storage.type", storage or replicas)
        if read is not None:
            analyst.on(NO_ROW, read)
        analyst.on(NO_ROW, [{"n": 0}])
        analyst.on("loom.sql_surface_link_pg", [{"n": 0}])

    async def connected(host: str) -> _CH:
        return analyst

    monkeypatch.setattr(settings, "ch_analyst_host", "analyst.internal")
    monkeypatch.setattr(app, "_analyst", connected)
    return analyst


async def test_the_analyst_compute_shares_the_pool_and_is_read_and_probed(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQL clients go to LOOM_CH_ANALYST_HOST's compute, whose replicas build pools of their
    own from the shared tables: the role's limit is split over both computes' replicas, and
    each compute reads the tables and the probe's views."""
    analyst = _analyst_compute(monkeypatch)
    ch = _fresh(engine="Replicated", storage=_REPLICAS)
    assert await app.point(ch, rotate=True) == OPEN
    assert "postgresql_connection_pool_size = 2" in ch.executed()[0]
    reads = analyst.statements("FROM clusterAllReplicas('default', loom.sql_surface_")
    assert len(reads) == len(surface_pg.TABLES)
    assert analyst.executed() == []  # every write goes to the serving compute
    assert sorted(postgres["hosts"]) == ["", "analyst.internal"]  # read side by side
    assert analyst.disconnected


async def test_the_analyst_compute_is_held_to_what_the_serving_one_is(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its replicas' collection storage, its reads of the tables and the probe's read there
    each close the surface, as the serving compute's do."""
    storage = [{"host": "ch0", "storage": "keeper"}]
    _analyst_compute(monkeypatch, storage=[{"host": "an0", "storage": "local"}])
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("these replicas keep theirs apart: an0 (local)")
    assert postgres["conn"].sent == []

    waits = _waits(monkeypatch)
    unreachable = _failed_connections("Connection to `pg.internal:5433` failed")
    analyst = _analyst_compute(monkeypatch, read=unreachable)
    ch = _fresh(engine="Replicated", storage=storage)
    assert "pg.internal:5433" in (await app.point(ch, rotate=True)).closed
    assert waits == [5.0, 5.0]
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom") and analyst.disconnected

    _analyst_compute(monkeypatch)
    monkeypatch.setattr(app, "_read_views", lambda user, pw, host: "refused" if host else "")
    reason = (await app.point(_fresh(engine="Replicated", storage=storage), rotate=True)).closed
    assert reason == "a SQL user of the surface could not read the views: refused"


async def test_an_analyst_compute_that_does_not_answer_closes_the_surface_by_its_setting(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing retries the setup, so the reason names the cause and the command to run."""
    _refused(monkeypatch)
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == (
        "Loom could not connect to LOOM_CH_ANALYST_HOST (analyst.internal): Connection "
        "refused; run `loom migrate` once it answers"
    )
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == []


def _refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOOM_CH_ANALYST_HOST names a host that refuses the connection."""

    async def refused(self: Any) -> None:
        raise ConnectionRefusedError("Connection refused")

    monkeypatch.setattr(settings, "ch_analyst_host", "analyst.internal")
    monkeypatch.setattr(core_ch.AnalystCHClient, "connect", refused)


async def test_without_access_management_the_probe_is_skipped_and_the_surface_opens(
    postgres: dict[str, Any],
) -> None:
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    verdict = await app.point(ch, rotate=True)
    assert verdict.unprobed.endswith("lacks access management, as `loom sql-access` needs")
    assert not verdict.closed
    assert ch.executed()[-1].startswith("CREATE SETTINGS PROFILE")
    assert surface_pg.scope_sql("loom") in ch.executed()
    assert app.closed() == ""


async def test_the_probe_writes_the_profiles_as_a_grant_does(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each setup rewrites both profiles, so it keeps the operator's profile inherited."""
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _fresh()
    assert await app.point(ch, rotate=True) == OPEN
    profiles = ("CREATE SETTINGS PROFILE", "ALTER SETTINGS PROFILE")
    written = [s for s in ch.executed() if s.startswith(profiles)]
    assert len(written) == 2 * len(surface.PROFILES)
    assert all("SETTINGS INHERIT 'analyst_work', " in s for s in written)


async def test_a_missing_operator_profile_skips_the_probe_and_names_its_setting(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As under ClickHouse-only, where it fails only the next grant, the SQL users keep
    reading through the profiles they hold."""
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error(
        "There is no settings profile `analyst_work` in `user directories`", code=180
    )
    verdict = await app.point(ch, rotate=True)
    assert verdict == app.Verdict(unprobed=app.NO_OPERATOR_PROFILE)
    assert "LOOM_CH_PROFILE_ANALYST" in verdict.unprobed
    assert surface_pg.scope_sql("loom") in ch.executed() and app.closed() == ""
    assert not [s for s in ch.executed() if s.startswith("CREATE USER")]

    # A missing profile the setting does not name fails the setup closed.
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error(
        "There is no settings profile `other` in `user directories`", code=180
    )
    assert "There is no settings profile `other`" in (await app.point(ch, rotate=True)).closed
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


async def test_a_probe_that_reads_a_row_closes_the_views(postgres: dict[str, Any]) -> None:
    postgres["read"] = "sql_v1_memories answered rows to a user with no scope row"
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("sql_v1_memories answered rows to a user with no scope row")
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


# -- the domain ----------------------------------------------------------------------------


def test_two_deployments_on_one_cluster_name_two_roles_and_probe_users() -> None:
    other = "fedcba9876543210-0000"
    assert surface_pg.role_name(DEPLOYMENT) == ROLE
    assert surface_pg.role_name(other) == "loom_sql_surface_fedcba9876543210"
    assert surface_pg.probe_user(DEPLOYMENT) != surface_pg.probe_user(other)
    assert surface_pg.collection("loom") != surface_pg.collection("loom_b")
    with pytest.raises(ValueError):
        surface_pg.role_name("")


def test_the_verifier_answers_the_rfc_7677_exchange() -> None:
    """RFC 7677's SCRAM-SHA-256 example: a server holding the verifier accepts the client's
    proof and signs back as the RFC shows."""
    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
    verifier = surface_pg.scram_verifier("pencil", salt)
    head, keys = verifier.split("$", 1)[1].split("$")
    assert head == f"4096:{base64.b64encode(salt).decode()}"
    stored, server = (base64.b64decode(k) for k in keys.split(":"))
    nonce = "rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
    auth = (
        f"n=user,r=rOprNGfwEbeRWgbNEkqO,r={nonce},s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
        f"c=biws,r={nonce}"
    )
    proof = base64.b64decode("dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    signature = hmac.new(stored, auth.encode(), "sha256").digest()
    client_key = bytes(a ^ b for a, b in zip(proof, signature, strict=True))
    assert hashlib.sha256(client_key).digest() == stored
    expected = base64.b64decode("6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")
    assert hmac.new(server, auth.encode(), "sha256").digest() == expected


def test_the_role_is_bounded_by_the_transaction_setting_its_postgres_has() -> None:
    assert f"ALTER ROLE {ROLE} SET transaction_timeout = '60s'" in surface_pg.role_spec_sql(
        ROLE, 8, 170004, TARGETS
    )
    assert f"ALTER ROLE {ROLE} SET idle_in_transaction_session_timeout = '60s'" in (
        surface_pg.role_spec_sql(ROLE, 8, 160009, TARGETS)
    )


def test_the_setup_revokes_all_on_schema_loom_before_its_usage() -> None:
    """CREATE and a grant option the owner gave go with the USAGE, which is granted
    again in the same transaction. Each revoke cascades: a grant the role made through an
    option the owner gave it would otherwise make Postgres refuse the revoke."""
    access = surface_pg.role_access_sql(ROLE, 170000, TARGETS)
    revoke = access.index(f"REVOKE ALL ON SCHEMA loom FROM {ROLE} CASCADE")
    assert revoke < access.index(f"GRANT USAGE ON SCHEMA loom TO {ROLE}")
    revokes = [sql for sql in access if sql.startswith("REVOKE")]
    assert len(revokes) == len(TARGETS) + 1
    assert all(sql.endswith(" CASCADE") for sql in revokes)


def test_the_setup_revokes_on_each_target_and_no_other_relation() -> None:
    """One revoke per relation the role's ACL entries name, a sequence's as a sequence's,
    before the grants; none names every relation of schema loom."""
    targets = ["SEQUENCE loom.lease_tokens", "TABLE loom.sql_access", *TARGETS]
    access = surface_pg.role_access_sql(ROLE, 170000, targets)
    assert [sql for sql in access if sql.startswith("REVOKE")] == [
        *(f"REVOKE ALL ON {t} FROM {ROLE} CASCADE" for t in targets),
        f"REVOKE ALL ON SCHEMA loom FROM {ROLE} CASCADE",
    ]
    assert not [sql for sql in access if " ALL TABLES " in sql or " ALL SEQUENCES " in sql]


def _state(*extra: dict[str, Any], **changes: Any) -> surface_pg.RoleState:
    """The role as the setup leaves it, with `extra` entries beyond its grants."""
    base = {
        "limit": 32,
        "config": ("statement_timeout=30s", "transaction_timeout=1min"),
        "entries": tuple(surface_pg.Entry(**e) for e in _with(*extra)),
    }
    return surface_pg.RoleState(True, **{**base, **changes})


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        (
            _entry(SCOPE_VIEW, "SELECT", "PUBLIC", "x"),
            f"{SCOPE_VIEW}: SELECT to PUBLIC granted by x",
        ),
        (
            _entry(USER_NAME, "SELECT", "PUBLIC", "x", orphan=True),
            f"{USER_NAME}: SELECT to PUBLIC granted by x{GRANTOR_LEAVES}",
        ),
        # Postgres records no grantor for an object's ACL that the role's database does not
        # read, and no grant for what the role owns or an attribute.
        (
            _entry("function public.f(integer)", "privileges", ROLE, "unknown"),
            f"function public.f(integer): privileges to {ROLE} granted by unknown",
        ),
        (_entry("schema x", f"owned by {ROLE}", "", ""), f"schema x: owned by {ROLE}"),
        (surface_pg.Entry(**SUPERUSER), f"role {ROLE}: SUPERUSER"),
    ],
)
def test_each_entry_is_one_line_naming_its_grantor(entry: surface_pg.Entry, line: str) -> None:
    assert entry.line() == line


_PUBLIC_COLUMN = _grant(USER_NAME, "SELECT", "PUBLIC", "x")


@pytest.mark.parametrize(
    "state, problem",
    [
        (surface_pg.RoleState(False), "it does not exist"),
        # A surface relation's entries are read while the role does not exist too.
        (
            surface_pg.RoleState(False, entries=(surface_pg.Entry(**_PUBLIC_VIEW),)),
            f"{_BEYOND}{SCOPE_VIEW}: SELECT to PUBLIC granted by loom; it does not exist",
        ),
        (_state(), ""),
        (_state(limit=-1), "its connection limit is -1, not LOOM_SQL_SURFACE_PG_CONNECTIONS 32"),
        (
            _state(config=("statement_timeout=30s",)),
            "it sets transaction_timeout to nothing, not at most 60s",
        ),
        (
            _state(config=("statement_timeout=0", "transaction_timeout=60s")),
            "it sets statement_timeout to 0, not at most 30s",
        ),
        (
            _state(config=("statement_timeout=2min", "transaction_timeout=60s")),
            "it sets statement_timeout to 2min, not at most 30s",
        ),
        (
            _state(entries=tuple(surface_pg.Entry(**e) for e in GRANTED[:3])),
            f"it lacks SELECT on {SCOPE_VIEW}",
        ),
        (
            _state(entries=tuple(surface_pg.Entry(**e) for e in GRANTED[1:])),
            "it lacks USAGE on schema loom",
        ),
        # A grant option is an entry of its own, beyond the privilege the role holds.
        (
            _state(entries=tuple(surface_pg.Entry(**e) for e in [*GRANTED[:3], SCOPE_OPTION])),
            f"{_BEYOND}{SCOPE_VIEW}: SELECT WITH GRANT OPTION to {ROLE} granted by loom",
        ),
        # Another role's grant of what the setup grants is no more than it.
        (_state(_grant(SCOPE_VIEW, "SELECT", grantor="g")), ""),
        # A surface relation's grant to PUBLIC, or one its owner did not make.
        (_state(_PUBLIC_COLUMN), f"{_BEYOND}{USER_NAME}: SELECT to PUBLIC granted by x"),
        (
            _state(_grant("table loom.sql_access", "SELECT", "x", "g")),
            f"{_BEYOND}table loom.sql_access: SELECT to x granted by g",
        ),
        # A role that inherits the role, or may SET it.
        (
            _state(_grant(f"role {ROLE}", "membership", "spy", "postgres")),
            f"{_BEYOND}role {ROLE}: membership to spy granted by postgres",
        ),
        # Every entry in one run, with what `loom migrate` resets.
        (
            _state(
                MEMBER,
                SUPERUSER,
                _grant("schema public", "CREATE", grantor="postgres"),
                limit=40,
            ),
            f"{_BEYOND}role {ROLE}: SUPERUSER; {MEMBER_LINE}; schema public: CREATE to {ROLE} "
            "granted by postgres; its connection limit is 40, not LOOM_SQL_SURFACE_PG_CONNECTIONS "
            "32",
        ),
    ],
)
def test_the_role_holds_its_limit_bounds_and_three_selects_alone(
    state: surface_pg.RoleState, problem: str
) -> None:
    assert surface_pg.role_problem(ROLE, state, 32, 170000) == problem


ACCESS_SELECT = _grant("table loom.sql_access", "SELECT")


@pytest.mark.parametrize(
    ("extra", "left", "step"),
    [
        ((), (), ""),
        ((ACCESS_SELECT,), (), ""),
        # Every entry left says so rather than listing each a second time.
        ((MEMBER,), (MEMBER,), f"an admin removes {_EVERY}"),
        ((MEMBER, SUPERUSER), (MEMBER, SUPERUSER), f"an admin removes {_EVERY}"),
        # Only what the setup's statements leave is named.
        ((MEMBER, ACCESS_SELECT, SCOPE_OPTION), (MEMBER,), f"an admin removes {MEMBER_LINE}"),
        (
            (MEMBER, SUPERUSER, ACCESS_SELECT),
            (SUPERUSER, MEMBER),
            f"an admin removes role {ROLE}: SUPERUSER; {MEMBER_LINE}",
        ),
    ],
)
def test_the_admin_step_names_what_the_setup_leaves(
    extra: tuple[dict[str, Any], ...], left: tuple[dict[str, Any], ...], step: str
) -> None:
    entries = [surface_pg.Entry(**e) for e in left]
    assert surface_pg.admin_step(ROLE, _state(*extra), entries) == step


def test_the_admin_step_says_how_the_owner_removes_a_grant_its_grantor_cannot() -> None:
    """A column grant whose grantor lost the grant option on the table: the grantor's revoke
    takes nothing, so the table's owner gives the grantor an option of its own to revoke
    it with."""
    left = [surface_pg.Entry(**LEFT_MADE)]
    step = surface_pg.admin_step(ROLE, _state(SCOPE_OPTION, MADE), left)
    assert step == f"an admin removes {MADE_LINE}{GRANTOR_LEAVES}{_ORPHAN_STEP}"
    step = surface_pg.admin_step(ROLE, _state(LEFT_MADE), left)
    assert step == f"an admin removes {_EVERY}{_ORPHAN_STEP}"


def test_a_superuser_is_its_attribute_alone() -> None:
    """The one entry an admin removes before the setup sends the role anything."""
    member_of_super = _grant("role super", "membership", grantor="postgres")
    assert surface_pg.superuser_attribute(_state(MEMBER, member_of_super)) == []
    found = surface_pg.superuser_attribute(_state(MEMBER, SUPERUSER))
    assert found == [surface_pg.Entry(**SUPERUSER)]


@pytest.mark.parametrize(
    ("superuser", "createrole", "state", "why", "grant"),
    [
        # A superuser holds CREATEROLE's powers without the attribute.
        (True, False, surface_pg.RoleState(False), "", ""),
        (True, False, _state(), "", ""),
        (False, True, surface_pg.RoleState(False), "", ""),
        (False, True, _state(admin_option=True), "", ""),
        # Postgres 16 and newer: CREATEROLE alters another role only with the ADMIN option,
        # which the grant gives.
        (False, True, _state(), _NO_ADMIN, _GRANT),
        (False, False, surface_pg.RoleState(False), _CANNOT_CREATE, ""),
        (False, False, _state(admin_option=True), _CANNOT_CREATE, ""),
    ],
)
def test_loom_sets_the_role_up_as_postgres_lets_it(
    superuser: bool, createrole: bool, state: surface_pg.RoleState, why: str, grant: str
) -> None:
    found = surface_pg.setup_problem(
        ROLE, state, member="loom", superuser=superuser, createrole=createrole, unreachable=()
    )
    assert found == (why, grant)


_ALIEN = "may not revoke on loom.t, loom.s, which it neither owns nor holds a privilege on"


@pytest.mark.parametrize(
    ("superuser", "state", "why", "grant"),
    [
        (True, _state(), "", ""),
        (
            False,
            surface_pg.RoleState(False),
            f"Loom's Postgres role {_ALIEN}",
            "GRANT SELECT ON loom.t, loom.s TO loom",
        ),
        (
            False,
            _state(),
            f"{_NO_ADMIN} and {_ALIEN}",
            f"{_GRANT}; GRANT SELECT ON loom.t, loom.s TO loom",
        ),
    ],
)
def test_the_setup_needs_a_privilege_on_every_relation_of_schema_loom(
    superuser: bool, state: surface_pg.RoleState, why: str, grant: str
) -> None:
    """Postgres refuses the setup's revokes on a relation of schema loom that Loom's role
    neither owns nor holds a privilege on, so the setup names each, with a grant that lets
    them run, whether or not the role exists."""
    found = surface_pg.setup_problem(
        ROLE,
        state,
        member="loom",
        superuser=superuser,
        createrole=True,
        unreachable=["loom.t", "loom.s"],
    )
    assert found == (why, grant)


@pytest.mark.parametrize(
    "dsn, parts",
    [
        (
            "postgresql://u:p%40ss@db1.internal:6432,db2:5432/loom?sslmode=verify-full"
            "&sslrootcert=/etc/ca.pem",
            ("db1.internal", "6432", "loom", "verify-full", "/etc/ca.pem"),
        ),
        ("postgres://u@[::1]/loom", ("::1", "5432", "loom", "", "")),
        (
            "host=db1,db2 port=6432,5432 dbname='lo om' sslmode=require user=u",
            ("db1", "6432", "lo om", "require", ""),
        ),
    ],
)
def test_the_link_is_the_dsns_first_host(dsn: str, parts: tuple[str, ...]) -> None:
    found = surface_pg.dsn_parts(dsn)
    keys = ("host", "port", "dbname", "sslmode", "sslrootcert")
    assert tuple(found.get(k, "") for k in keys) == parts


def test_a_verifying_link_needs_a_ca_clickhouse_can_be_given() -> None:
    link = surface_pg.Link("db", 5432, "loom", "verify-full", "")
    assert "LOOM_SQL_SURFACE_PG_CA_PEM" in surface_pg.link_problem(link)
    assert surface_pg.link_problem(surface_pg.Link("db", 5432, "loom", "verify-full", "PEM")) == ""
    assert "no host" in surface_pg.link_problem(surface_pg.Link("", 5432, "loom", "", ""))


def test_the_collection_quotes_every_value_and_an_alter_sets_them_all_again() -> None:
    """A DSN moved to another database moves the collection at the next `loom migrate`."""
    link = surface_pg.Link("db", 5432, "lo'om", "verify-full", "-----BEGIN-----\nx\n")
    keys = surface_pg.collection_keys(link, ROLE, "pa'ss", 3)
    create = surface_pg.create_collection_sql(NAME, keys)
    assert "password = 'pa\\'ss'" in create and "database = 'lo\\'om'" in create
    assert "sslmode = 'verify-full'" in create and "sslrootcert_pem = '-----BEGIN-----" in create
    assert "postgresql_connection_pool_auto_close_connection = 1" in create
    alter = surface_pg.alter_collection_sql(NAME, keys)
    assert alter == f"ALTER NAMED COLLECTION `{NAME}` SET {', '.join(keys)}"
    assert "database = 'lo\\'om'" in alter and f"user = '{ROLE}'" in alter


@pytest.mark.parametrize(
    "limit, replicas, size", [(32, 1, 10), (32, 3, 3), (32, 4, 2), (3, 1, 1), (32, 10, 1)]
)
def test_every_replicas_three_pools_fit_under_the_roles_limit(
    limit: int, replicas: int, size: int
) -> None:
    """The link table's pool counts beside the scope and restricted ones."""
    assert surface_pg.pool_size(limit, replicas) == size
    assert len(surface_pg.TABLES) * replicas * size <= limit
    assert surface_pg.split_problem(limit, replicas) == ""


@pytest.mark.parametrize("limit, replicas, pools", [(32, 20, 60), (32, 11, 33), (2, 1, 3)])
def test_a_limit_under_one_connection_per_pool_is_refused(
    limit: int, replicas: int, pools: int
) -> None:
    assert surface_pg.pool_size(limit, replicas) == 0
    problem = surface_pg.split_problem(limit, replicas)
    assert problem.startswith(f"LOOM_SQL_SURFACE_PG_CONNECTIONS {limit} cannot give")
    assert f"raise it to at least {pools} and run `loom migrate`" in problem


def test_the_tables_record_the_replica_count_and_the_limit_their_pools_were_split_for() -> None:
    split = surface_pg.Split(replicas=6, limit=64)
    made = surface_pg.table_sql("loom", surface_pg.SCOPE_TABLE, NAME, replace=True, split=split)
    assert made.endswith(
        "ENGINE = PostgreSQL(`loom_sql_surface`, table = 'sql_surface_scope', schema = 'loom') "
        "COMMENT 'pools split for replicas: 6 under limit: 64'"
    )
    assert surface_pg.split_for(surface_pg.split_comment(split)) == split
    for unrecorded in ("", "hand made", "pools split for replicas: 6"):
        assert surface_pg.split_for(unrecorded) == (0, 0)
    tables = {t: surface_pg.engine_full(NAME, t) for t in surface_pg.TABLES}
    comments = dict.fromkeys(surface_pg.TABLES, surface_pg.split_comment(split))
    assert surface_pg.Surface("", "", tables, comments).split() == split
    # None while one table records another split, or none.
    differing = (surface_pg.Split(2, 64), surface_pg.Split(6, 32))
    for other in ["", *map(surface_pg.split_comment, differing)]:
        mixed = {**comments, surface_pg.LINK_TABLE: other}
        assert surface_pg.Surface("", "", tables, mixed).split() == (0, 0)
    assert surface_pg.Surface("", "", tables, {}).split() == (0, 0)


@pytest.mark.parametrize(
    "setting, split, replicas, overrun",
    [
        (32, (2, 32), 2, False),
        (32, (6, 32), 6, False),
        (32, (6, 32), 2, False),
        (32, (4, 32), 5, False),  # pools of 2: 30 sessions
        (32, (2, 32), 3, True),
        (32, (2, 32), 6, True),
        (64, (4, 64), 4, False),
        (64, (4, 64), 5, True),  # pools of 5: 75 sessions
    ],
)
def test_more_replicas_than_the_split_was_made_for_can_overrun_the_limit(
    setting: int, split: tuple[int, int], replicas: int, overrun: bool
) -> None:
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert bool(problem) is overrun
    assert not problem or f"and the {replicas} that read them could open " in problem
    assert not problem or problem.endswith("run `loom migrate`")


@pytest.mark.parametrize(
    "setting, split, replicas",
    [(32, (4, 64), 4), (32, (4, 64), 5), (64, (4, 32), 5), (8, (4, 32), 2)],
)
def test_a_setting_that_differs_from_the_recorded_limit_asks_for_migrate(
    setting: int, split: tuple[int, int], replicas: int
) -> None:
    """The setting was lowered or raised since the split: the role and the pools keep the
    recorded limit until `loom migrate` applies the new one, whatever the replica count."""
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert problem.endswith(
        f"split under a limit of {split[1]}, not LOOM_SQL_SURFACE_PG_CONNECTIONS {setting}: "
        "run `loom migrate`"
    )


@pytest.mark.parametrize(
    "setting, split, replicas", [(32, (4, 32), 11), (8, (4, 32), 100), (8, (0, 0), 3)]
)
def test_a_limit_the_replicas_cannot_be_split_over_comes_before_the_overrun(
    setting: int, split: tuple[int, int], replicas: int
) -> None:
    """A `loom migrate` would refuse these replicas at this setting, so the limit to set is
    what to fix, whatever the tables record."""
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert problem == surface_pg.split_problem(setting, replicas) != ""


@pytest.mark.parametrize(
    "engine, own",
    [
        ("PostgreSQL(loom_sql_surface, `table` = 'sql_surface_scope', schema = 'loom')", True),
        (r"PostgreSQL(`loom_sql_surface`, table = \'sql_surface_scope\', schema = \'loom\')", True),
        ("PostgreSQL(other_sql_surface, `table` = 'sql_surface_scope', schema = 'loom')", False),
        ("PostgreSQL(loom_sql_surface, `table` = 'sql_access', schema = 'loom')", False),
        ("MergeTree", False),
    ],
)
def test_a_table_is_the_deployments_own_only_over_its_collection_and_view(
    engine: str, own: bool
) -> None:
    assert surface_pg.own_table(NAME, surface_pg.SCOPE_TABLE, engine) is own


def test_the_surface_reads_postgres_only_when_both_views_and_all_three_tables_do() -> None:
    def surface(rows: list[dict[str, Any]]) -> surface_pg.Surface:
        found = {r["name"]: r for r in rows}
        tables = {t: found[t]["engine_full"] for t in surface_pg.TABLES if t in found}
        return surface_pg.Surface(
            found[surface_pg.SCOPE]["as_select"],
            found[surface_pg.RESTRICTED]["as_select"],
            tables,
            {},
        )

    assert surface(_pointed()).pointed(NAME)
    assert not surface(_pointed()).pointed("loom_b_sql_surface")
    clickhouse = surface(_views(ON_CLICKHOUSE))
    assert clickhouse.made and clickhouse.on_clickhouse() and not clickhouse.closed()
    closed = surface(_views({**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}))
    assert closed.closed() and not closed.on_clickhouse() and not closed.pointed(NAME)
    assert not surface_pg.Surface("", "", {}, {}).made


# -- loom doctor ---------------------------------------------------------------------------


def _link(**changes: Any) -> dict[str, Any]:
    row = {
        "host": "ch1",
        "ssl": "true",
        "version": "TLSv1.3",
        "client_addr": "10.1.2.3",
        "statement_timeout": "30s",
        "transaction_timeout": "1min",
        "idle_timeout": "0",
    }
    return {**row, **changes}


@pytest.mark.parametrize(
    "rows, sslmode, grade, says",
    [
        ([_link()], "verify-full", "PASS", "1 replica(s): TLS, bounded"),
        ([_link(ssl="false")], "verify-full", "FAIL", "ch1: not TLS"),
        ([_link(statement_timeout="0")], "verify-full", "FAIL", "statement_timeout is 0"),
        (
            [_link(transaction_timeout="", idle_timeout="1min")],
            "verify-full",
            "PASS",
            "1 replica(s)",
        ),
        ([_link(client_addr="8.8.4.4/32")], "verify-full", "WARN", "from 8.8.4.4"),
        ([_link()], "require", "FAIL", "sslmode is require, not verify-full"),
        ([_link(ssl="false")], "", "FAIL", "sslmode is unset, not verify-full; ch1: not TLS"),
    ],
)
def test_the_link_check_wants_tls_the_roles_bounds_and_a_private_address(
    rows: list[dict[str, Any]], sslmode: str, grade: str, says: str
) -> None:
    name, found, text = app.link_check(rows, sslmode)
    assert name == "sql_surface_link" and found == grade and says in text


async def test_the_doctor_reports_a_closed_scope_as_the_problem(postgres: dict[str, Any]) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _views(closed))
    [(name, grade, text)] = await app.doctor_checks(ch)
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "sql_surface_unprovisioned" in text and "admits no row" in text


def _doctored(
    *,
    granted: int = 1,
    sources: Any = None,
    split: tuple[int, int] = (1, 32),
    replicas: int = 1,
) -> _CH:
    """A ClickHouse whose views read Postgres, as `loom doctor` finds it, with `replicas`
    replicas and the tables' pools made for `split` (replicas, limit); `sources` answers
    the reads of the two source views."""
    ch = _CH().on("FROM system.tables", _pointed(split))
    ch.on("CHECK GRANT", [{"": granted}])
    ch.on("FROM system.databases", [{"engine": "Replicated" if replicas > 1 else "Atomic"}])
    storage = "keeper" if replicas > 1 else "local"
    hosts = [{"host": f"ch{i + 1}", "storage": storage} for i in range(replicas)]
    ch.on("named_collections_storage.type", hosts)
    ch.on("AS host, count() AS n FROM ", sources or [{"view": "v", "host": "ch1", "n": 0}])
    ch.on("FROM loom.sql_surface_link_pg", [_link()])
    ch.on("FROM system.users", [{"n": 0}])
    return ch


@pytest.fixture
def doctor(postgres: dict[str, Any]) -> dict[str, Any]:
    """The Postgres mode with the surface's role as `loom migrate` set it."""
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    return postgres


# The statements the doctor runs in a transaction it rolls back: the setup's, without the
# password, with the setup's bound on their lock waits.
_SPEC = surface_pg.role_spec_sql(ROLE, 32, 170000, TARGETS)
_TRIED = [_LOCK_WAIT, *_SPEC]


@pytest.mark.parametrize(
    ("password", "fix", "tried"),
    [
        ("", "run `loom migrate`", _TRIED),
        ("the admin's", "an admin fixes it, then run `loom migrate`", []),
    ],
)
async def test_the_doctor_reads_the_role_as_postgres_holds_it(
    doctor: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    password: str,
    fix: str,
    tried: list[str],
) -> None:
    """A connection limit changed in Postgres after `loom migrate` fails the doctor, and so
    does a grant in schema loom beyond the setup's. `loom migrate` resets both in a role Loom
    owns, but refuses an admin's role (LOOM_SQL_SURFACE_PG_PASSWORD) that differs and closes
    the surface, so an admin fixes that one first. The doctor commits nothing: for a role
    Loom owns that holds more than the setup's grants, it runs the setup's statements and
    rolls them back."""
    monkeypatch.setattr(settings, "sql_surface_pg_password", password)
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "conn_limit": 40}])
    name, grade, text = (await app.doctor_checks(_doctored()))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        f"the Postgres role {ROLE}: its connection limit is 40, not "
        f"LOOM_SQL_SURFACE_PG_CONNECTIONS 32: {fix}"
    )
    assert doctor["conn"].sent == [] and doctor["conn"].undone == []
    wide = _with(_grant("schema loom", "CREATE"), ACCESS_SELECT)
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "entries": wide}, GOOD_ROLE])
    text = (await app.doctor_checks(_doctored()))[0][2]
    assert text == (
        f"the Postgres role {ROLE}: {_BEYOND}schema loom: CREATE to {ROLE} granted by loom; "
        f"table loom.sql_access: SELECT to {ROLE} granted by loom: {fix}"
    )
    assert doctor["conn"].sent == [] and doctor["conn"].undone == tried


@pytest.mark.parametrize(
    ("extra", "after", "removes"),
    [
        ([MEMBER], [MEMBER], _EVERY),
        (
            [_grant("table public.other", "SELECT", grantor="postgres")],
            [_grant("table public.other", "SELECT", grantor="postgres")],
            _EVERY,
        ),
        ([_PUBLIC_COLUMN], [_PUBLIC_COLUMN], _EVERY),
        ([SCOPE_OPTION, MADE], [LEFT_MADE], f"{MADE_LINE}{GRANTOR_LEAVES}"),
        # The limit `loom migrate` resets, and the option it revokes, are not the admin's.
        ([MEMBER, SCOPE_OPTION], [MEMBER], MEMBER_LINE),
    ],
)
async def test_the_doctor_sends_an_admin_to_what_the_setup_leaves_in_a_role_loom_owns(
    doctor: dict[str, Any],
    extra: list[dict[str, Any]],
    after: list[dict[str, Any]],
    removes: str,
) -> None:
    """`loom migrate` refuses a role its statements leave an entry beyond its grants in and
    closes the surface: the doctor names every entry, and the admin's step those the same
    statements, rolled back, leave."""
    before = {**GOOD_ROLE, "conn_limit": 40, "entries": _with(*extra)}
    doctor["conn"] = _Conn(roles=[before, {**GOOD_ROLE, "entries": _with(*after)}])
    text = (await app.doctor_checks(_doctored()))[0][2]
    lines = "; ".join(sorted(surface_pg.Entry(**e).line() for e in extra))
    orphan = _ORPHAN_STEP if after == [LEFT_MADE] else ""
    assert text == (
        f"the Postgres role {ROLE}: {_BEYOND}{lines}; its connection limit is 40, not "
        f"LOOM_SQL_SURFACE_PG_CONNECTIONS 32: an admin removes {removes}{orphan}, then run "
        "`loom migrate`"
    )
    assert doctor["conn"].sent == [] and doctor["conn"].undone == _TRIED


async def test_the_doctor_sends_a_superuser_role_nothing(doctor: dict[str, Any]) -> None:
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "entries": _with(SUPERUSER, MEMBER)}])
    text = (await app.doctor_checks(_doctored()))[0][2]
    assert text.endswith(f": an admin removes role {ROLE}: SUPERUSER, then run `loom migrate`")
    assert doctor["conn"].sent == [] and doctor["conn"].undone == []


async def test_the_doctor_names_a_grant_to_public_while_the_role_is_missing(
    doctor: dict[str, Any],
) -> None:
    """As the setup does, and with no statement: a role that does not exist holds no grant
    they could take."""
    doctor["conn"] = _Conn(roles=[{MISSING: True, "entries": [_PUBLIC_VIEW]}])
    assert (await app.doctor_checks(_doctored()))[0][2] == _MISSING_FOUND
    assert doctor["conn"].sent == [] and doctor["conn"].undone == []


async def test_the_doctor_names_a_statement_postgres_refuses(doctor: dict[str, Any]) -> None:
    """The next `loom migrate` would fail on it and close the surface."""
    role = {**GOOD_ROLE, "entries": _with(ACCESS_SELECT)}
    doctor["conn"] = _Conn(roles=[role], refuses="REVOKE ALL ON TABLE")
    name, grade, text = (await app.doctor_checks(_doctored()))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        f"the Postgres role {ROLE} was not checked: permission denied for table sql_access"
    )
    # The refused revoke is the fourth statement after the lock wait.
    assert doctor["conn"].sent == [] and doctor["conn"].undone == _TRIED[:5]


@pytest.mark.parametrize(
    ("deadlock_ms", "wait_ms"), [(1000, 100), (200, 100), (150, 75), (50, 25), (3, 1), (1, 1)]
)
def test_the_lock_wait_is_half_of_deadlock_timeout_from_1_to_100_ms(
    deadlock_ms: int, wait_ms: int
) -> None:
    """Half of deadlock_timeout, at most 100 ms, and at least 1 ms, since 0 would wait
    forever."""
    assert surface_pg.lock_wait_ms(deadlock_ms) == wait_ms


async def test_the_doctors_lock_wait_follows_deadlock_timeout(doctor: dict[str, Any]) -> None:
    """Postgres allows a deadlock_timeout under 100 ms: the doctor's statements then wait half
    of it, so a migration waiting on them still goes on."""
    role = {**GOOD_ROLE, "entries": _with(ACCESS_SELECT)}
    doctor["conn"] = _Conn(roles=[role, GOOD_ROLE], deadlock_ms=50)
    assert (await app.doctor_checks(_doctored()))[0][2].endswith(": run `loom migrate`")
    assert doctor["conn"].undone == ["SET LOCAL lock_timeout = '25ms'", *_SPEC]


async def test_a_bug_on_the_doctors_path_is_raised_not_reported(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a statement Postgres refuses becomes the doctor's finding."""

    async def broken(conn: Any, role: str, statements: list[str]) -> Any:
        raise TypeError("a bug")

    monkeypatch.setattr(store, "role_tried", broken)
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "entries": _with(ACCESS_SELECT)}])
    with pytest.raises(TypeError):
        await app.doctor_checks(_doctored())


@pytest.mark.parametrize(
    ("createrole", "why", "lead"),
    [(False, _CANNOT_CREATE, ""), (True, _NO_ADMIN, _LEAD)],
)
@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({}, ""),
        (
            {"conn_limit": 40},
            f"the Postgres role {ROLE}: its connection limit is 40, not "
            "LOOM_SQL_SURFACE_PG_CONNECTIONS 32; ",
        ),
        # Loom's role cannot run the setup's statements, so none runs.
        (
            {"entries": _with(MEMBER)},
            f"the Postgres role {ROLE}: {_BEYOND}{MEMBER_LINE}; ",
        ),
    ],
)
async def test_when_loom_may_not_set_the_role_up_the_doctor_names_the_admins_steps(
    doctor: dict[str, Any],
    createrole: bool,
    why: str,
    lead: str,
    change: dict[str, Any],
    found: str,
) -> None:
    """Loom's Postgres role cannot create roles, or lacks the ADMIN option on the role that
    exists: the next `loom migrate` refuses a role Loom owns before it reads it and closes
    the surface, so the doctor fails a sound role too and gives the admin's steps in place
    of `loom migrate`, led by the grant of the ADMIN option when that is all it lacks."""
    role = {**GOOD_ROLE, "admin_option": False, **change}
    doctor["conn"] = _Conn(createrole=createrole, roles=[role])
    name, grade, text = (await app.doctor_checks(_doctored()))[0]
    steps = "; ".join(surface_pg.admin_role_sql(ROLE, 32, 170000, TARGETS, exists=True))
    removes = _REMOVES if "entries" in change else ""
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        f"{found}LOOM_SQL_SURFACE_PG_PASSWORD is unset and {why}, so the setup refuses the role "
        f"and closes the surface: {lead}an admin runs {steps}{removes}; then set "
        "LOOM_SQL_SURFACE_PG_PASSWORD to that password and run `loom migrate`"
    )
    assert doctor["conn"].sent == [] and doctor["conn"].undone == []


async def test_a_relation_loom_cannot_revoke_on_refuses_the_setup_and_fails_the_doctor(
    postgres: dict[str, Any],
) -> None:
    """Postgres would refuse the setup's revokes on the relation, so the setup refuses the
    role before it sends anything, and the doctor names the same steps, not `loom migrate`
    alone."""
    postgres["conn"] = _Conn(unreachable=("loom.t",), roles=[GOOD_ROLE])
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    steps = "; ".join(surface_pg.admin_role_sql(ROLE, 32, 170000, TARGETS, exists=True))
    assert reason == (
        f"LOOM_SQL_SURFACE_PG_PASSWORD is unset and Loom's Postgres role may not revoke on "
        "loom.t, which it neither owns nor holds a privilege on, so the setup refuses the role "
        "and closes the surface: an admin runs GRANT SELECT ON loom.t TO loom, then run "
        f"`loom migrate`; or an admin runs {steps}; then set LOOM_SQL_SURFACE_PG_PASSWORD to "
        "that password and run `loom migrate`"
    )
    assert postgres["conn"].sent == []
    assert ch.executed() == surface_pg.closed_sql("loom")
    postgres["conn"] = _Conn(unreachable=("loom.t",), roles=[GOOD_ROLE])
    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "FAIL", reason)


async def test_the_doctor_passes_a_superuser_without_createrole(doctor: dict[str, Any]) -> None:
    doctor["conn"] = _Conn(superuser=True, createrole=False, roles=[GOOD_ROLE])
    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_an_admins_role_needs_no_createrole(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sql_surface_pg_password", "the admin's")
    doctor["conn"] = _Conn(createrole=False, roles=[GOOD_ROLE])
    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_names_a_missing_grant_and_a_source_that_fails(
    doctor: dict[str, Any],
) -> None:
    def unreachable(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection to Postgres refused", code=614)

    [(name, grade, text), _link_check] = await app.doctor_checks(
        _doctored(granted=0, sources=unreachable)
    )
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "lacks CREATE NAMED COLLECTION, ALTER NAMED COLLECTION, NAMED COLLECTION ON" in text
    assert "TABLE ENGINE ON PostgreSQL" in text and "SELECT ON system.server_settings" in text
    assert "a source view failed: " in text and "Connection to Postgres refused" in text

    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_fails_when_more_replicas_read_the_tables_than_their_split_counts(
    doctor: dict[str, Any],
) -> None:
    """Pools split for 2 replicas hold 5 connections each: 6 replicas could open 90 sessions
    under a limit of 32. A `loom migrate` that splits for 6 clears it."""
    checks = await app.doctor_checks(_doctored(split=(2, 32), replicas=6))
    [(name, grade, text), _link_check] = checks
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split for 2 replica(s) under the role's limit of 32, "
        "and the 6 that read them could open 90 sessions, past it: run `loom migrate`"
    )
    checks = await app.doctor_checks(_doctored(split=(6, 32), replicas=6))
    assert checks[0] == ("sql_surface", "PASS", "reads Postgres")
    # Fewer replicas than the split was made for open fewer sessions.
    checks = await app.doctor_checks(_doctored(split=(6, 32), replicas=2))
    assert checks[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_counts_the_analyst_computes_replicas_against_the_split(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Analyst replicas added since the split was made build pools of their own."""
    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Replicated"}])
    replicas = [{"host": f"an{i}", "storage": "keeper"} for i in range(2)]
    analyst.on("named_collections_storage.type", replicas)
    analyst.on("AS host, count() AS n FROM ", [{"view": "v", "host": "an0", "n": 0}])
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0")])
    _analyst_compute(monkeypatch, analyst)
    name, grade, text = (await app.doctor_checks(_doctored(split=(2, 32), replicas=2)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split for 2 replica(s) under the role's limit of 32, "
        "and the 4 that read them could open 60 sessions, past it: run `loom migrate`"
    )


async def test_the_doctor_checks_the_limit_the_split_was_made_under(
    doctor: dict[str, Any],
) -> None:
    """LOOM_SQL_SURFACE_PG_CONNECTIONS lowered to 32 since a split for 4 replicas under 64:
    the pools hold 5 connections each and the role keeps 64 until `loom migrate`, so the 4
    replicas could open 60 sessions where the connection budget counts 32."""
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "conn_limit": 64}])
    name, grade, text = (await app.doctor_checks(_doctored(split=(4, 64), replicas=4)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split under a limit of 64, not "
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32: run `loom migrate`; the Postgres role "
        f"{ROLE}: its connection limit is 64, not LOOM_SQL_SURFACE_PG_CONNECTIONS 32: run "
        "`loom migrate`"
    )


async def test_the_doctor_names_the_limit_to_set_when_a_migrate_would_refuse_the_replicas(
    doctor: dict[str, Any],
) -> None:
    """Pools split for 4 replicas hold 2 connections each, so 11 replicas could open 66
    sessions under a limit of 32. A `loom migrate` would refuse 11 replicas at 32, so the
    doctor names the limit to set."""
    name, grade, text = (await app.doctor_checks(_doctored(split=(4, 32), replicas=11)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32 cannot give a connection to each of the 33 pools "
        "of 11 ClickHouse replica(s), one per table: raise it to at least 33 and run "
        "`loom migrate`"
    )


async def test_the_doctor_fails_tables_that_record_no_split(doctor: dict[str, Any]) -> None:
    name, grade, text = (await app.doctor_checks(_doctored(split=(0, 0))))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == "the source tables record no split, or differing ones: run `loom migrate`"


async def test_the_doctor_warns_of_a_probe_that_did_not_run(doctor: dict[str, Any]) -> None:
    ch = _doctored()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    name, grade, text = (await app.doctor_checks(ch))[0]
    assert (name, grade) == ("sql_surface", "WARN")
    assert text.startswith("reads Postgres; the probe did not run: this ClickHouse user lacks")


async def test_the_doctor_reads_the_analyst_compute_too(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection to `pg.internal:5433` failed", code=614)

    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", [{"host": "an0", "storage": "local"}])
    analyst.on("count() AS n FROM loom.sql_surface_", unreachable)
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0", ssl="false")])
    _analyst_compute(monkeypatch, analyst)
    checks = await app.doctor_checks(_doctored())
    assert checks[0][:2] == ("sql_surface", "FAIL")
    assert "a source view failed: " in checks[0][2] and "pg.internal:5433" in checks[0][2]
    assert checks[1][:2] == ("sql_surface_link", "FAIL") and "an0: not TLS" in checks[1][2]
    assert sorted(doctor["hosts"]) == ["", "analyst.internal"] and analyst.disconnected


async def test_the_doctor_checks_the_serving_compute_alone_past_an_analyst_it_cannot_reach(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An analyst compute that cannot be connected is a problem of its own, and the serving
    compute's checks, its link line and its probe still run."""
    _refused(monkeypatch)
    ch = _doctored(granted=0)
    [(name, grade, text), link] = await app.doctor_checks(ch)
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "lacks CREATE NAMED COLLECTION" in text
    assert "Loom could not connect to LOOM_CH_ANALYST_HOST (analyst.internal): " in text
    assert "loom migrate" not in text  # the surface is open: the host is what to fix
    assert link == ("sql_surface_link", "FAIL", "LOOM_PG_DSN's sslmode is unset, not verify-full")
    assert ch.statements("count() AS n FROM loom.sql_surface_")
    assert doctor["hosts"] == [""]


async def test_the_doctor_checks_the_serving_compute_alone_past_analyst_replicas_it_cannot_read(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An analyst compute that connects but whose replicas cannot be read is left out of
    the source, link and probe checks."""

    def unread(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("All connection tries failed", code=279)

    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", unread)
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0", ssl="false")])
    _analyst_compute(monkeypatch, analyst)
    [(name, grade, text), link] = await app.doctor_checks(_doctored())
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text.startswith("LOOM_CH_ANALYST_HOST's replicas were not read: ")
    assert "All connection tries failed" in text and "an0" not in link[2]
    assert not analyst.statements("count() AS n") and doctor["hosts"] == [""]
    assert analyst.disconnected


async def test_the_doctor_lists_a_replica_both_computes_reach_once(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOOM_CH_ANALYST_HOST may name a replica of the serving compute."""
    monkeypatch.setattr(settings, "pg_dsn", f"{settings.pg_dsn}?sslmode=verify-full")
    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", [{"host": "ch1", "storage": "local"}])
    analyst.on("count() AS n FROM loom.sql_surface_", [{"view": "v", "host": "ch1", "n": 0}])
    analyst.on("FROM loom.sql_surface_link_pg", [_link()])
    _analyst_compute(monkeypatch, analyst)
    checks = await app.doctor_checks(_doctored())
    assert checks == [
        ("sql_surface", "PASS", "reads Postgres"),
        ("sql_surface_link", "PASS", "1 replica(s): TLS, bounded"),
    ]


async def test_the_doctor_names_a_missing_operator_profile(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _doctored()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error("There is no settings profile `analyst_work`", code=180)
    name, grade, text = (await app.doctor_checks(ch))[0]
    assert (name, grade) == ("sql_surface", "WARN")
    assert text == f"reads Postgres; the probe did not run: {app.NO_OPERATOR_PROFILE}"


async def test_the_doctor_skips_the_role_and_the_probe_while_a_run_holds_the_lock(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def held(*, wait: bool) -> AsyncIterator[Any]:
        assert wait is False
        yield None

    monkeypatch.setattr(store, "locked", held)
    ch = _doctored()
    checks = await app.doctor_checks(ch)
    assert checks[0] == (
        "sql_surface",
        "FAIL",
        "the role and the probe were not checked: a provisioning run holds the lock",
    )
    assert checks[1][:2] == ("sql_surface_link", "FAIL")  # the DSN names no sslmode
    assert not ch.statements("system.users")


class _Reader:
    """A client logged in as the probe user: the views' read answers `counts`, or fails."""

    def __init__(self, counts: list[tuple[str, int]], fails: Exception | None = None) -> None:
        self.counts, self.fails, self.sql, self.closed = counts, fails, "", False

    def query(self, sql: str) -> Any:
        self.sql = sql
        if self.fails:
            raise self.fails
        return type("Result", (), {"result_rows": self.counts})()

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "counts, fails, says",
    [
        ([(v, 0) for v in surface.VIEWS], None, ""),
        ([("sql_v1_memories", 0), ("sql_v1_runs", 2)], None, "sql_v1_runs answered rows"),
        ([], server_error("Not enough privileges", code=497), "could not read the views: "),
    ],
)
def test_the_probe_reads_every_view_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, counts: list[tuple[str, int]], fails: Any, says: str
) -> None:
    from server.insights.store import sql_access as access_store

    reader = _Reader(counts, fails)
    monkeypatch.setattr(access_store, "log_in", lambda user, password, host: reader)
    monkeypatch.setattr(settings, "ch_database", "loom")
    found = app._read_views("probe", "pw")
    assert (says in found) if says else found == ""
    assert reader.closed and reader.sql.count(" UNION ALL ") == len(surface.VIEWS) - 1
    for view in surface.VIEWS:
        assert f"SELECT '{view}' AS view, count() AS n FROM loom.`{view}`" in reader.sql


def test_a_probe_that_cannot_log_in_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.insights.store import sql_access as access_store

    hosts: list[str] = []

    def refused(user: str, password: str, host: str) -> Any:
        hosts.append(host)
        raise server_error("Authentication failed", code=516)

    monkeypatch.setattr(access_store, "log_in", refused)
    assert app._read_views("probe", "pw").startswith("could not log in: ")
    found = app._read_views("probe", "pw", "analyst.internal")
    assert found.startswith("could not log in at LOOM_CH_ANALYST_HOST: ")
    assert hosts == ["", "analyst.internal"]


# -- where it runs -------------------------------------------------------------------------


def test_the_boot_points_the_views_before_the_one_time_copies() -> None:
    """The grants' copy refuses while the scope view reads ClickHouse, so every Postgres
    boot points it first, once the storage authority is checked."""
    from tests.unit.lifespan_calls import lifespan_calls

    wanted = [
        "boot.require_storage_authority",
        "boot.point_sql_surface",
        "boot.carry_clickhouse_only_rows",
    ]
    assert [c for c in lifespan_calls() if c in wanted] == wanted


def test_loom_migrate_points_the_views_before_the_copies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server import boot
    from server.cli import _ch
    from server.core import pg_profile
    from server.knowledge.app import saved_boot, source_states_boot, threads_boot

    ran: list[str] = []

    async def noop(*_a: Any, **_k: Any) -> int:
        return 0

    async def point(ch: Any, *, rotate: bool) -> app.Verdict:
        ran.append(f"point rotate={rotate}")
        return app.Verdict(closed="the role holds CREATEROLE")

    async def steps(ch: Any) -> list[str]:
        ran.append("one-time steps")
        return [boot.COPY_SQL_ACCESS]

    class _Client:
        async def connect(self) -> None:
            return None

    monkeypatch.setattr(core_ch, "get_client", _Client)
    monkeypatch.setattr(_ch, "disconnect", noop)
    monkeypatch.setattr(pg_profile, "check_recorded_deployment", noop)
    monkeypatch.setattr(source_states_boot, "copy_at_boot", noop)
    monkeypatch.setattr(threads_boot, "walk", AsyncMock(return_value=threads_boot.Copied()))
    monkeypatch.setattr(saved_boot, "walk", AsyncMock(return_value=saved_boot.Copied()))
    monkeypatch.setattr(app, "point", point)
    monkeypatch.setattr(boot, "carry_moved_queues", steps)
    # A surface that stays closed is reported, and `loom migrate` goes on.
    assert _ch.run_postgres_copies(one_time_steps=True) == 0
    assert ran == ["point rotate=True", "one-time steps"]
    assert "the SQL surface admits no row: the role holds CREATEROLE" in capsys.readouterr().err


@pytest.mark.parametrize(
    "verdict, out, err",
    [
        (OPEN, "✓ Postgres: the SQL surface reads its grants from Postgres", ""),
        (app.Verdict(unpointed=app.NOT_MADE), f"· Postgres: {app.NOT_MADE}", ""),
        (app.Verdict(unpointed=app.UNRECORDED), f"· Postgres: {app.UNRECORDED}", ""),
        (app.Verdict(unprobed="no access management"), "", "probe did not run: no access"),
        (app.Verdict(closed="no CA"), "", "✗ Postgres: the SQL surface admits no row: no CA"),
    ],
)
def test_loom_migrate_says_what_the_surface_reads(
    capsys: pytest.CaptureFixture[str], verdict: app.Verdict, out: str, err: str
) -> None:
    from server.cli import _ch

    _ch._print_sql_surface(verdict)
    printed = capsys.readouterr()
    assert (out in printed.out) if out else "✓" not in printed.out
    assert (err in printed.err) if err else printed.err == ""
