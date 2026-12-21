"""The SQL surface under the Postgres authority, as data: the names, statements and checks
`server.insights.app.sql_surface_pg` sends to point the surface's two source views at
Postgres (docs/reference/sql-surface.md, "Under the Postgres authority").

The grants live in Postgres's `loom.sql_access`. ClickHouse reads them, and the restricted
namespaces, through three tables of its PostgreSQL engine over one named collection that
holds a Postgres role of the surface's own. The source views read those tables, each
filtered on the caller's name, so a revoke answers at its commit and no ClickHouse copy of
a grant exists.

Pure: no I/O.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

from server.core.sql_literal import sql_string
from server.insights.domain.sql_surface import PROBE_PREFIX

# The two views the sql_v1 views read; only this module changes them once the migration made
# them (tests/unit/test_sql_surface_sources.py).
SCOPE = "sql_surface_scope"
RESTRICTED = "sql_surface_restricted"
# Each PostgreSQL-engine table, the Postgres view it reads and its columns.
TABLES: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "sql_surface_scope_pg": (SCOPE, ("user_name", "org", "namespace")),
    "sql_surface_restricted_pg": (RESTRICTED, ("user_name", "org", "namespace")),
    "sql_surface_link_pg": (
        "sql_surface_link",
        (
            "ssl",
            "version",
            "client_addr",
            "statement_timeout",
            "transaction_timeout",
            "idle_timeout",
        ),
    ),
}
SCOPE_TABLE = "sql_surface_scope_pg"
RESTRICTED_TABLE = "sql_surface_restricted_pg"
LINK_TABLE = "sql_surface_link_pg"
# The Postgres views the role reads, and nothing else.
PG_VIEWS = tuple(sorted(view for view, _ in TABLES.values()))
# The surface's relations in schema loom: the three views and the table they read.
RELATIONS = ("sql_access", *PG_VIEWS)
# What the setup grants the role, as an entry names its object and privilege: USAGE on
# schema loom and SELECT on the three views.
_WANTED = frozenset({("schema loom", "USAGE"), *((f"view loom.{v}", "SELECT") for v in PG_VIEWS)})
_OPTION = " WITH GRANT OPTION"
# How an admin and the object's owner remove a grant its grantor's revoke leaves. The owner
# takes back only what its own grant added, if it made one, so the grantor keeps what it
# held before.
_ORPHAN_STEP = (
    "; to remove a grant its grantor's revoke leaves, an admin takes SUPERUSER from the grantor if "
    "it has it (Postgres runs a superuser's revoke as the owner) and may give it back afterwards, "
    "the object's owner grants the grantor the privilege on the same object WITH GRANT OPTION "
    "unless the grantor holds that option itself, the grantor revokes its grant, and, if the "
    "owner granted it the option, the owner takes back what that grant added: the privilege, or "
    "only its grant option (REVOKE GRANT OPTION FOR) when the owner had granted the grantor the "
    "privilege before"
)
# What the source views say when the surface cannot read Postgres: no row for anyone, and no
# table read, so a query opens no Postgres session.
CLOSED_SCOPE = "SELECT '' AS user_name, '' AS org, '' AS namespace WHERE 0"
CLOSED_RESTRICTED = "SELECT '' AS org, '' AS namespace WHERE 0"
# What provisioning's first reads filter on: no SQL user's name, which starts with a letter.
# Not '': ClickHouse turns `= ''` into empty(), which it does not send to Postgres.
NO_USER = "-"
# The role's bounds (docs/operations/postgres.md, "Long transactions"): a source read takes
# milliseconds, so these end only a read stalled on the ClickHouse side.
STATEMENT_TIMEOUT_S = 30  # not a setting: ends a stalled read, which no load needs longer
TRANSACTION_TIMEOUT_S = 60  # not a setting: as STATEMENT_TIMEOUT_S
# Postgres 17 has transaction_timeout; 16 bounds an idle transaction alone.
TRANSACTION_TIMEOUT_FROM = 170000  # not a setting: a Postgres version number
# The longest the setup's and the doctor's statements wait for a lock (`lock_wait_ms`).
LOCK_WAIT_MS = 100  # not a setting: kept under deadlock_timeout, as lock_wait_ms says
# How long ClickHouse tries to reach Postgres for one connection, in seconds: a boot that
# finds Postgres away waits this long.
CONNECT_TIMEOUT_S = 2  # not a setting: a source read's connection takes milliseconds
ROLE_PREFIX = "loom_sql_surface_"
# Collection storage every replica of a replicated ClickHouse shares.
SHARED_STORAGE = frozenset({"keeper", "zookeeper", "keeper_encrypted", "zookeeper_encrypted"})
# The sslmodes that check the server's certificate, and so need a CA.
VERIFYING = frozenset({"verify-ca", "verify-full"})


def _short(deployment_id: str) -> str:
    """The first 16 hex digits of the deployment id: two deployments on one Postgres
    cluster, whose roles are cluster-wide, never share a role or rotate each other's."""
    digits = re.sub(r"[^0-9a-f]", "", deployment_id.lower())[:16]
    if len(digits) < 16:
        raise ValueError("Postgres records no deployment id")
    return digits


def role_name(deployment_id: str) -> str:
    return ROLE_PREFIX + _short(deployment_id)


def probe_user(deployment_id: str) -> str:
    return PROBE_PREFIX + _short(deployment_id)


def collection(database: str) -> str:
    """One named collection per Loom schema: two schemas never share a ClickHouse
    database."""
    return f"{database}_sql_surface"


def scram_verifier(password: str, salt: bytes | None = None) -> str:
    """The SCRAM-SHA-256 verifier of `password`, which Postgres stores as given: the
    password itself reaches no Postgres statement or log."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode()

    return f"SCRAM-SHA-256$4096:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def draw_password() -> str:
    return secrets.token_hex(24)


def transaction_bound(version_num: int) -> tuple[str, int]:
    """The setting that bounds a transaction of the role on this Postgres, and its value."""
    if version_num >= TRANSACTION_TIMEOUT_FROM:
        return "transaction_timeout", TRANSACTION_TIMEOUT_S
    return "idle_in_transaction_session_timeout", TRANSACTION_TIMEOUT_S


def lock_wait_ms(deadlock_timeout_ms: int) -> int:
    """How long the setup's and the doctor's statements wait for a lock, in milliseconds:
    half of Postgres's deadlock_timeout, at most LOCK_WAIT_MS and at least 1, since a
    lock_timeout of 0 waits forever. When DDL in schema loom waits on them while they wait
    on it, they give up before the DDL's deadlock check could cancel it, unless the DDL had
    already waited on them for deadlock_timeout less this bound when they began to wait."""
    return max(1, min(LOCK_WAIT_MS, deadlock_timeout_ms // 2))


def role_access_sql(role: str, version_num: int, targets: Sequence[str]) -> list[str]:
    """The role's bounds, its USAGE on schema loom and its SELECT on the three views. The
    revokes run on schema loom and on `targets` (`TABLE loom.x`, `SEQUENCE loom.s`), as
    `revoke_targets` reads them. They take back only what the owner of schema loom and of
    its relations granted, grant options and a relation's columns too: Postgres runs a
    revoke by the owner, a member of it or a superuser as the owner, and leaves every other
    grantor's grant. CASCADE also takes each grant made through an option the owner gave
    the role: without it Postgres refuses the revoke."""
    bound, bound_s = transaction_bound(version_num)
    views = ", ".join(f"loom.{view}" for view in PG_VIEWS)
    return [
        f"ALTER ROLE {role} SET statement_timeout = '{STATEMENT_TIMEOUT_S}s'",
        f"ALTER ROLE {role} SET {bound} = '{bound_s}s'",
        *(f"REVOKE ALL ON {target} FROM {role} CASCADE" for target in targets),
        f"REVOKE ALL ON SCHEMA loom FROM {role} CASCADE",
        f"GRANT USAGE ON SCHEMA loom TO {role}",
        f"GRANT SELECT ON {views} TO {role}",
    ]


def role_spec_sql(role: str, limit: int, version_num: int, targets: Sequence[str]) -> list[str]:
    """What a role Loom owns holds, whatever it held before: its connection limit and
    `role_access_sql`. Sent under the advisory lock."""
    return [
        f"ALTER ROLE {role} CONNECTION LIMIT {limit}",
        *role_access_sql(role, version_num, targets),
    ]


def admin_role_sql(
    role: str, limit: int, version_num: int, targets: Sequence[str], *, exists: bool
) -> list[str]:
    """What an admin runs when Loom's own role may not set the role up: make it, or give
    the one that `exists` a password and set it as `role_spec_sql` does."""
    if exists:
        return [
            password_role_sql(role, "<password>"),
            *role_spec_sql(role, limit, version_num, targets),
        ]
    return [
        create_role_sql(role, "<password>", limit),
        *role_access_sql(role, version_num, targets),
    ]


def create_role_sql(role: str, verifier: str, limit: int) -> str:
    return (
        f"CREATE ROLE {role} LOGIN NOINHERIT CONNECTION LIMIT {limit} PASSWORD "
        f"{sql_string(verifier)}"
    )


def password_role_sql(role: str, verifier: str) -> str:
    return f"ALTER ROLE {role} PASSWORD {sql_string(verifier)}"


class Entry(NamedTuple):
    """A grant the setup checks:

    - an ACL entry, an owner's own aside, that names the surface role as grantee or grantor;
    - an entry on a surface relation to PUBLIC or by a grantor other than its owner;
    - a membership of the surface role, or a member that inherits it or may SET it, Loom's
      own role aside;
    - without a grantor, what Postgres records as no grant: an object the surface role owns,
      or an attribute of it."""

    object: str
    privilege: str
    grantee: str = ""
    grantor: str = ""
    # A grant by a role other than the object's owner that the grantor's revoke takes
    # nothing of: Postgres runs that revoke as the owner when the grantor is a superuser,
    # and as the grantor only when it holds the option of its own (for a column, in the
    # table's ACL either), else as a role it inherits the option from, if any.
    orphan: bool = False

    def line(self) -> str:
        if not self.grantor:
            return f"{self.object}: {self.privilege}"
        line = f"{self.object}: {self.privilege} to {self.grantee} granted by {self.grantor}"
        return f"{line}, which a revoke by its grantor leaves" if self.orphan else line


@dataclass(frozen=True)
class RoleState:
    """The role as Postgres's catalogs show it."""

    exists: bool
    limit: int = 0
    config: tuple[str, ...] = ()
    # Each entry `Entry` describes, the role's plain CONNECT on Loom's database aside: those
    # on the surface's relations alone when the role does not exist.
    entries: tuple[Entry, ...] = ()
    # Whether Loom's Postgres role holds the ADMIN option on it, as altering it takes (a
    # superuser holds it on every role).
    admin_option: bool = False


def seconds(value: str) -> float | None:
    """A duration setting's value in seconds (Postgres stores what was set: `30s`, `30000`
    in milliseconds, `1min`); None when unreadable."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(ms|s|min|h|d)?\s*", value)
    if not m:
        return None
    unit = {"ms": 0.001, None: 0.001, "s": 1, "min": 60, "h": 3600, "d": 86400}[m.group(2)]
    return float(m.group(1)) * unit


def bounds_problem(statement_timeout: str, transaction_bound: str) -> str:
    """Why a session's bounds, as Postgres reports them, are not the role's, or ''."""
    for name, value, most in (
        ("statement_timeout", statement_timeout, STATEMENT_TIMEOUT_S),
        ("the transaction bound", transaction_bound, TRANSACTION_TIMEOUT_S),
    ):
        found = seconds(value or "0")
        if not found or found > most:
            return f"{name} is {value or 'unset'}, not at most {most}s"
    return ""


def beyond(role: str, state: RoleState) -> list[Entry]:
    """The entries beyond the setup's: all but the role's USAGE on schema loom and SELECT on
    the three views, without the grant option, whoever granted them."""
    return [e for e in state.entries if e.grantee != role or (e.object, e.privilege) not in _WANTED]


def superuser_attribute(state: RoleState) -> list[Entry]:
    """The role's SUPERUSER attribute, as the one entry an admin removes before the setup
    sends the role a statement: the setup never removes it, and a Loom role that is not a
    superuser may not alter such a role."""
    return [e for e in state.entries if e.privilege == "SUPERUSER" and not e.grantor]


def role_problem(role: str, state: RoleState, limit: int, version_num: int) -> str:
    """Everything the setup refuses in the role, or '': each entry beyond the setup's, then
    that the role does not exist, or what it lacks, its limit and its bounds."""
    found = []
    if extra := sorted(e.line() for e in beyond(role, state)):
        found.append(f"beyond the setup's grants: {'; '.join(extra)}")
    if not state.exists:
        return "; ".join([*found, "it does not exist"])
    mine = [e for e in state.entries if e.grantee == role]
    held = {(e.object, e.privilege.removesuffix(_OPTION)) for e in mine}
    if missing := sorted(f"{p} on {o}" for o, p in _WANTED - held):
        found.append(f"it lacks {', '.join(missing)}")
    if state.limit != limit:
        found.append(
            f"its connection limit is {state.limit}, not LOOM_SQL_SURFACE_PG_CONNECTIONS {limit}"
        )
    config = dict(item.split("=", 1) for item in state.config if "=" in item)
    bound, bound_s = transaction_bound(version_num)
    for name, most in (("statement_timeout", STATEMENT_TIMEOUT_S), (bound, bound_s)):
        set_to = seconds(config.get(name, "0"))
        if not set_to or set_to > most:
            found.append(f"it sets {name} to {config.get(name, 'nothing')}, not at most {most}s")
    return "; ".join(found)


def admin_step(role: str, state: RoleState, left: Sequence[Entry]) -> str:
    """What an admin removes before `loom migrate` can open the surface on a role Loom owns,
    or '': `left`, the entries beyond the setup's that remain after its statements, of the
    role `state` holds before them."""
    if not left:
        return ""
    lines = sorted(e.line() for e in left)
    orphan = _ORPHAN_STEP if any(e.orphan for e in left) else ""
    if lines == sorted(e.line() for e in beyond(role, state)):
        return f"an admin removes every entry beyond the setup's grants{orphan}"
    return f"an admin removes {'; '.join(lines)}{orphan}"


def setup_problem(
    role: str,
    state: RoleState,
    *,
    member: str,
    superuser: bool,
    createrole: bool,
    unreachable: Sequence[str],
) -> tuple[str, str]:
    """Why Loom's Postgres role `member` may not set the role up as `loom migrate` does, and
    the grants an admin runs so that it may, or '' for each. A superuser may. A role with
    CREATEROLE may create the role, and alter it only with the ADMIN option on it, which
    Postgres gives such a role on the roles it creates. Postgres refuses its revokes on a
    relation they name that it neither owns nor holds a privilege on (`unreachable`)."""
    if superuser:
        return "", ""
    if not createrole:
        return "Loom's Postgres role cannot create roles", ""
    why, grants = [], []
    if state.exists and not state.admin_option:
        why.append("lacks the ADMIN option on the surface's role")
        grants.append(admin_option_sql(role, member))
    if unreachable:
        names = ", ".join(unreachable)
        why.append(f"may not revoke on {names}, which it neither owns nor holds a privilege on")
        grants.append(f"GRANT SELECT ON {names} TO {member}")
    if not why:
        return "", ""
    return f"Loom's Postgres role {' and '.join(why)}", "; ".join(grants)


def admin_option_sql(role: str, member: str) -> str:
    """The grant that lets `member`, holding CREATEROLE, alter the role: the ADMIN option
    alone, as Postgres grants it to the role that creates one, so `member` neither inherits
    the role's privileges nor may SET ROLE to it."""
    return f"GRANT {role} TO {member} WITH ADMIN OPTION, INHERIT FALSE, SET FALSE"


@dataclass(frozen=True)
class Link:
    """Where ClickHouse reaches Postgres for the collection."""

    host: str
    port: int
    database: str
    sslmode: str
    # The CA's PEM, '' when none is known.
    ca_pem: str


def dsn_parts(dsn: str) -> dict[str, str]:
    """host, port, dbname, sslmode and sslrootcert of a libpq DSN, URL or keywords; a
    list of hosts gives its first."""
    if "://" in dsn:
        parsed = urlsplit(dsn)
        first = urlsplit("//" + parsed.netloc.rsplit("@", 1)[-1].split(",")[0])
        parts = {
            "host": unquote(first.hostname or ""),
            "port": str(first.port or ""),
            "dbname": unquote(parsed.path.lstrip("/")),
        }
        parts.update({k: v[-1] for k, v in parse_qs(parsed.query).items()})
    else:
        found = re.findall(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|\S+)", dsn)
        parts = {k: v.strip("'") for k, v in found}
    parts["host"] = parts.get("host", "").split(",")[0]
    parts["port"] = parts.get("port", "").split(",")[0] or "5432"
    return parts


def link_problem(link: Link) -> str:
    """Why ClickHouse cannot be given this link, or ''."""
    if not link.host or not link.database:
        return "LOOM_PG_DSN names no host or database for ClickHouse to reach"
    if link.sslmode in VERIFYING and not link.ca_pem:
        return (
            f"LOOM_PG_DSN asks sslmode={link.sslmode} and names no CA file ClickHouse can be "
            "given: set LOOM_SQL_SURFACE_PG_CA_PEM"
        )
    return ""


def collection_keys(link: Link, role: str, password: str, pool_size: int) -> list[str]:
    """The collection's keys, values quoted: each table opens a connection for a read and
    closes it after, at most `pool_size` at once per table and replica."""
    keys = [
        f"host = {sql_string(link.host)}",
        f"port = {link.port}",
        f"database = {sql_string(link.database)}",
        f"user = {sql_string(role)}",
        f"password = {sql_string(password)}",
        "postgresql_connection_pool_auto_close_connection = 1",
        f"postgresql_connection_pool_size = {pool_size}",
        f"postgresql_connection_attempt_timeout = {CONNECT_TIMEOUT_S}",
    ]
    if link.sslmode:
        keys.append(f"sslmode = {sql_string(link.sslmode)}")
    if link.ca_pem:
        keys.append(f"sslrootcert_pem = {sql_string(link.ca_pem)}")
    return keys


def create_collection_sql(name: str, keys: Sequence[str]) -> str:
    return f"CREATE NAMED COLLECTION IF NOT EXISTS `{name}` AS {', '.join(keys)}"


def alter_collection_sql(name: str, keys: Sequence[str]) -> str:
    """The keys again, each set over its old value; a key `keys` leaves out keeps the value
    it had."""
    return f"ALTER NAMED COLLECTION `{name}` SET {', '.join(keys)}"


def pool_size(limit: int, replicas: int) -> int:
    """Each pool's share of the role's limit. Every replica builds a pool per table from the
    collection, and all of them together fit under the limit: a burst waits in ClickHouse's
    pool rather than past the limit, where Postgres refuses it. 0 when the limit cannot give
    each pool a connection."""
    return limit // (len(TABLES) * max(1, replicas))


def split_problem(limit: int, replicas: int) -> str:
    """Why the role's limit cannot give each pool of `replicas` replicas a connection, or
    ''."""
    if pool_size(limit, replicas):
        return ""
    pools = len(TABLES) * max(1, replicas)
    return (
        f"LOOM_SQL_SURFACE_PG_CONNECTIONS {limit} cannot give a connection to each of the "
        f"{pools} pools of {replicas} ClickHouse replica(s), one per table: raise it to at "
        f"least {pools} and run `loom migrate`"
    )


class Split(NamedTuple):
    """The replica count and the role's limit the tables' pools were split for."""

    replicas: int
    limit: int


def split_comment(split: Split) -> str:
    """The tables' COMMENT, which records `split` for `loom doctor` to check."""
    return f"pools split for replicas: {split.replicas} under limit: {split.limit}"


def split_for(comment: str) -> Split:
    """The split a table's COMMENT records, (0, 0) when it records none."""
    m = re.fullmatch(r"pools split for replicas: (\d+) under limit: (\d+)", comment)
    return Split(int(m.group(1)), int(m.group(2))) if m else Split(0, 0)


def overrun_problem(setting: int, split: Split, replicas: int) -> str:
    """Why the `replicas` that read the tables now could open more sessions than the limit
    their pools were split under, or ''. A `setting` that `loom migrate` would refuse comes
    first, then one that differs from the limit of the split."""
    if problem := split_problem(setting, replicas):
        return problem
    if not split.replicas:
        return "the source tables record no split, or differing ones: run `loom migrate`"
    if split.limit != setting:
        return (
            f"the source tables' pools were split under a limit of {split.limit}, not "
            f"LOOM_SQL_SURFACE_PG_CONNECTIONS {setting}: run `loom migrate`"
        )
    sessions = len(TABLES) * replicas * pool_size(setting, split.replicas)
    if sessions <= setting:
        return ""
    return (
        f"the source tables' pools were split for {split.replicas} replica(s) under the "
        f"role's limit of {setting}, and the {replicas} that read them could open {sessions} "
        "sessions, past it: run `loom migrate`"
    )


def table_sql(db: str, table: str, name: str, *, replace: bool, split: Split) -> str:
    """A PostgreSQL-engine table over its Postgres view. A table builds its connection pool
    from the collection when it is created, so a changed password needs it made again."""
    view, columns = TABLES[table]
    verb = "CREATE OR REPLACE TABLE" if replace else "CREATE TABLE IF NOT EXISTS"
    cols = ", ".join(f"{c} String" for c in columns)
    return (
        f"{verb} {db}.{table} ({cols}) "
        f"ENGINE = PostgreSQL(`{name}`, table = '{view}', schema = 'loom') "
        f"COMMENT {sql_string(split_comment(split))}"
    )


def engine_full(name: str, table: str) -> str:
    """A table's `engine_full` in system.tables as `table_sql` leaves it."""
    return f"PostgreSQL({name}, `table` = '{TABLES[table][0]}', schema = 'loom')"


def own_table(name: str, table: str, engine: str) -> bool:
    """Whether `engine` (an `engine_full`) is the one this deployment's table of that name
    carries: its collection, the Postgres view of its own name."""
    if table not in TABLES:
        return False
    normal = engine.replace("`", "").replace("\\'", "'")
    return normal == engine_full(name, table).replace("`", "")


def restricted_sql(db: str) -> str:
    """The restricted source under Postgres: the caller's rows of the Postgres view, which
    holds the directory's restricted namespaces and the code registry's restricted
    repositories."""
    return (
        f"CREATE OR REPLACE VIEW {db}.{RESTRICTED} "
        "DEFINER = CURRENT_USER SQL SECURITY DEFINER AS "
        f"SELECT org, namespace FROM {db}.{RESTRICTED_TABLE} "
        "WHERE user_name = (SELECT currentUser())"
    )


def scope_sql(db: str) -> str:
    return (
        f"CREATE OR REPLACE VIEW {db}.{SCOPE} DEFINER = CURRENT_USER SQL SECURITY DEFINER AS "
        f"SELECT user_name, org, namespace FROM {db}.{SCOPE_TABLE} "
        "WHERE user_name = (SELECT currentUser())"
    )


def closed_sql(db: str) -> list[str]:
    """Both views with no row, the scope view first: the other way round, a query between
    the two would read restricted namespaces through the scope still open."""
    head = "DEFINER = CURRENT_USER SQL SECURITY DEFINER AS"
    return [
        f"CREATE OR REPLACE VIEW {db}.{SCOPE} {head} {CLOSED_SCOPE}",
        f"CREATE OR REPLACE VIEW {db}.{RESTRICTED} {head} {CLOSED_RESTRICTED}",
    ]


@dataclass(frozen=True)
class Surface:
    """The two source views and the three tables as system.tables shows them: each view's
    `as_select` ('' when absent), and each table's `engine_full` and `comment`."""

    scope: str
    restricted: str
    tables: Mapping[str, str]
    comments: Mapping[str, str]

    @property
    def made(self) -> bool:
        """Whether the migration made the source views."""
        return bool(self.scope and self.restricted)

    def on_clickhouse(self) -> bool:
        """The scope view still reads ClickHouse's `loom.sql_access`."""
        return "sql_access" in self.scope and SCOPE_TABLE not in self.scope

    def closed(self) -> bool:
        return self.made and SCOPE_TABLE not in self.scope and not self.on_clickhouse()

    def split(self) -> Split:
        """The split the tables' pools were made for: (0, 0) unless all three record the
        same."""
        found = {split_for(self.comments.get(t, "")) for t in TABLES}
        return found.pop() if len(found) == 1 else Split(0, 0)

    def pointed(self, name: str) -> bool:
        """Both views read their tables, each of the three over this deployment's
        collection."""
        return (
            SCOPE_TABLE in self.scope
            and RESTRICTED_TABLE in self.restricted
            and all(own_table(name, t, self.tables.get(t, "")) for t in TABLES)
        )
