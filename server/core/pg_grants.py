"""Namespace grants under the Postgres authority: `loom.namespace_grants` is a Postgres
head. The first boot of this build copies the ClickHouse table of the same name into it, as
the next boot or `loom reconcile` does again after a Postgres restore to before the copy
ended. The ClickHouse rows stay frozen: no grant read or write reaches them but the copy and
a user erasure; a statement over every table with an `org` column (org deletion, the org
name probe, the held-bytes count) still sees them (rolling-upgrades rule 496 in
docs/architecture/rolling-upgrades.md).

Every write is one `grant_cache.writing` transaction: the rows, each versioned by Postgres
under its row lock above the row it replaces, then the org's `grants` generation and its
policy, so every process drops the grant maps the write made stale and a memory write
admitted under the old grants starts over. A row is written whole, as an insert replaces it
in ClickHouse: a column it leaves out takes the table's default. A writer that versions its
rows below now, so that a writer's change made after its read outranks them, writes them at
their own versions instead (`write_versioned`).

The SQL fragments of `server.core.grant_sql` read the same here but for the ones spelled
below (`RANK`, `rank_sql`): `LIVE_GRANT` is plain SQL. ClickHouse-only deployments never
send these statements: each caller branches on `pg.enabled()`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import grant_cache, mode_steps, pg
from server.core.errors import ValidationError, caller_text
from server.core.logging_config import log_value

log = logging.getLogger(__name__)

TABLE = "loom.namespace_grants"
# The upgrade's one-time step that fills the head (`copy_step`).
STEP = "head_copied:namespace_grants"

# Every column of the ClickHouse table, in its order; the Postgres table has the same ones
# (tests/unit/test_pg_grants.py checks both).
NAMES = (
    "org",
    "namespace",
    "subject",
    "role",
    "granted_at",
    "granted_by",
    "revoked_at",
    "version",
    "status",
    "pending_role",
    "pending_since",
)
# The columns a writer sets; Postgres sets `version` but for a versioned write.
_WRITTEN = tuple(c for c in NAMES if c != "version")
_TIMES = frozenset({"granted_at", "revoked_at", "pending_since"})
_KEY = ("org", "namespace", "subject")
# What a writer leaves out takes the ClickHouse table's default.
_DEFAULTS: dict[str, Any] = {
    "role": "",
    "granted_by": "",
    "revoked_at": None,
    "status": "active",
    "pending_role": None,
    "pending_since": None,
}
_VERSION_MAX = 2**63 - 1  # not a setting: the largest version a bigint column stores
# Nanoseconds since the epoch on the Postgres clock, as the writers' `time.time_ns()`.
_NOW_NS = "(extract(epoch FROM clock_timestamp()) * 1000000000)::bigint"


def rank_sql(column: str) -> str:
    """`grant_sql.grant_rank_sql` in Postgres: the highest grant role in `column` first."""
    return f"CASE {column} WHEN 'admin' THEN 3 WHEN 'writer' THEN 2 WHEN 'viewer' THEN 1 ELSE 0 END"


RANK = rank_sql("role")


# `grant_sql.VERIFIED_EMAIL_SQL` on the heads: whether the registry row aliased `n` holds its
# `contact_email` verified, an SSO account's (no password) or one linked in
# `loom.sso_links`, read on the links' primary key.
VERIFIED_EMAIL = (
    "(n.password_hash = '' OR EXISTS (SELECT 1 FROM loom.sso_links AS l"
    " WHERE l.org = n.org AND l.namespace = n.namespace"
    " AND l.email = n.contact_email AND l.linked))"
)


def head_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """A grant row as a writer builds it for ClickHouse, as the head's values: every column
    but `version`, a left-out one at its default, times aware UTC in whole seconds. A column
    the table lacks or text Postgres cannot store is refused (ValidationError), before
    anything is written."""
    out: dict[str, Any] = {**_DEFAULTS, "granted_at": datetime.now(UTC)}
    for column, value in row.items():
        if column not in NAMES:
            raise ValidationError(f"loom.namespace_grants has no column {column!r}")
        if pg.unstorable(value):
            raise ValidationError(
                f"{column} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )
        if column != "version":
            out[column] = value
    for column in _TIMES:
        out[column] = _time(column, out[column])
    for column in ("role", "granted_by", "status"):
        out[column] = str(out[column] or _DEFAULTS[column])
    if not all(out.get(c) for c in _KEY):
        raise ValidationError("a grant row names its org, namespace and subject")
    return {c: out[c] for c in _WRITTEN}


def _time(column: str, value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValidationError(f"{column} is not a time")
    return utc(value)


def utc(value: datetime) -> datetime:
    """A time as the head compares it: aware UTC, in whole seconds (a naive one is UTC)."""
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).replace(microsecond=0)


# -- reads --------------------------------------------------------------------------------


async def exists(where: str, *args: Any) -> bool:
    """Whether a head row matches `where` (its arguments `$1`...), its arguments read as
    `pg.fetch_rows` reads them."""
    if pg.unstorable(args):
        return False
    sql = f"SELECT EXISTS (SELECT 1 FROM loom.namespace_grants WHERE {where})"
    return bool(await pg.fetchval(sql, *args))


async def count(where: str, *args: Any) -> int:
    """How many head rows match `where`, its arguments read as `pg.fetch_rows` reads them."""
    if pg.unstorable(args):
        return 0
    sql = f"SELECT count(*) FROM loom.namespace_grants WHERE {where}"
    return int(await pg.fetchval(sql, *args))


async def granted_namespaces(org: str, subjects: Sequence[str]) -> list[str]:
    """The namespaces of `org` where one of `subjects`, in any case, holds a row, in name
    order. Both sides fold ASCII letters alone, as ClickHouse's lower() does."""
    found = await pg.fetch_rows(
        "SELECT DISTINCT namespace FROM loom.namespace_grants WHERE org = $1"
        ' AND lower(subject) = ANY(SELECT lower(s COLLATE "C") FROM unnest($2::text[]) AS s)'
        " ORDER BY namespace",
        org,
        list(subjects),
    )
    return [str(r["namespace"]) for r in found]


async def subject_held(org: str, lowered: str) -> bool:
    """Whether a row of `org`, of any status, is written under `lowered` (a lower-cased
    spelling) in any case, folded as `str.lower()` folds it, a non-ASCII letter included
    (`folded_or_wide`). Refuses until the head's copy has passed: a command run beside a
    booting server would miss a grant not copied yet."""
    from server.core.pg_registry import folded_or_wide

    await mode_steps.ready(STEP)
    found = await pg.fetch_rows(
        "SELECT subject FROM loom.namespace_grants WHERE org = $1"
        f" AND {folded_or_wide('subject', '$2')}",
        org,
        lowered,
    )
    return any(str(r["subject"]).lower() == lowered for r in found)


# -- writes -------------------------------------------------------------------------------

_VALUES = ", ".join(f"${i}" for i in range(1, len(_WRITTEN) + 1))
_VERSION_ARG = f"${len(_WRITTEN) + 1}"
_INSERT = f"INSERT INTO loom.namespace_grants AS g ({', '.join(_WRITTEN)}, version) VALUES "
_REPLACE = "ON CONFLICT (org, namespace, subject) DO UPDATE SET " + ", ".join(
    f"{c} = EXCLUDED.{c}" for c in _WRITTEN if c not in _KEY
)
_UPSERT = (
    f"{_INSERT}({_VALUES}, {_NOW_NS}) {_REPLACE}, "
    "version = GREATEST(g.version + 1, EXCLUDED.version) RETURNING subject"
)
# A row at the version its writer gave it, over a stored row of a lower version only, as
# ReplacingMergeTree keeps the highest; no row comes back when the stored one is newer.
_UPSERT_VERSIONED = (
    f"{_INSERT}({_VALUES}, {_VERSION_ARG}) {_REPLACE}, version = EXCLUDED.version "
    "WHERE g.version < EXCLUDED.version RETURNING subject"
)
# An erasure's rewrite: over a stored row, one version above it and never the clock, so
# the version still dates the row's last write by a writer. A row the head lacks is new.
_UPSERT_KEPT_DATE = (
    f"{_INSERT}({_VALUES}, {_NOW_NS}) {_REPLACE}, version = g.version + 1 RETURNING subject"
)
# The copy's: a row already in the head is left as it is.
_COPY = (
    f"{_INSERT}({_VALUES}, {_VERSION_ARG}) "
    "ON CONFLICT (org, namespace, subject) DO NOTHING RETURNING subject"
)


def refuse(grants: Sequence[Mapping[str, Any]], *, versioned: bool = False) -> None:
    """ValidationError (422) for a row `put` would refuse. A governed write's caller runs it
    before `governed_write`."""
    for grant in grants:
        head_values(grant)
        if versioned:
            _version(grant)


async def put(
    w: grant_cache.Writing,
    grants: Sequence[Mapping[str, Any]],
    *,
    versioned: bool = False,
    keep_date: bool = False,
) -> int:
    """Write `grants` whole in the `writing` transaction `w`, in key order (the lock order),
    each recording its change; how many it wrote. Postgres versions each above the row it
    replaces, so the last write of a row under its lock wins; with `versioned` each keeps
    its own `version` and replaces only a row of a lower one. With `keep_date` (an
    erasure's rewrite) each takes one version above the row it replaces whatever the clock
    says, so the version still dates the row's last write by a writer, which the check
    after a Postgres failover reads (`steps_pg._ACCESS_WRITES`)."""
    upsert = _UPSERT_KEPT_DATE if keep_date else _UPSERT
    # Every row checked before the first is sent.
    heads = sorted(
        ((head_values(g), _version(g) if versioned else None) for g in grants),
        key=lambda pair: tuple(pair[0][c] for c in _KEY),
    )
    written: dict[str, list[str]] = {}
    for head, version in heads:
        if version is None:
            landed = await w.conn.fetchval(upsert, *head.values())
        else:
            landed = await w.conn.fetchval(_UPSERT_VERSIONED, *head.values(), version)
        if landed is not None:
            written.setdefault(head["org"], []).append(head["subject"])
    for org in sorted(written):
        w.changing(org, written[org])
    return sum(len(subjects) for subjects in written.values())


async def write(grants: Sequence[Mapping[str, Any]], *, keep_date: bool = False) -> None:
    """Write grant rows whole, in one transaction that moves each org's grants generation;
    `keep_date` as `put` reads it."""
    if not grants:
        return
    async with grant_cache.writing() as w:
        await put(w, grants, keep_date=keep_date)


async def write_versioned(grants: Sequence[Mapping[str, Any]]) -> int:
    """`write` for a writer that versions a row below now, so that a writer's change made
    after its read outranks it, as it does in ClickHouse: each row at its own `version`,
    over a stored row of a lower one only. An erasure's rewrite (`keep_date`) takes one
    above its row and does not. How many it wrote."""
    if not grants:
        return 0
    async with grant_cache.writing() as w:
        return await put(w, grants, versioned=True)


def _version(grant: Mapping[str, Any]) -> int:
    version = int(grant.get("version") or 0)
    if not 0 <= version <= _VERSION_MAX:
        raise ValidationError(f"grant version {version} is past what Postgres stores")
    return version


async def delete_subject(w: grant_cache.Writing, org: str, subject: str) -> int:
    """Delete every row naming `subject` in `org` in the `writing` transaction `w` (a user
    erasure, once their grants are revoked); how many."""
    gone = await w.conn.fetch(
        "DELETE FROM loom.namespace_grants WHERE org = $1 AND subject = $2 RETURNING namespace",
        org,
        subject,
    )
    if gone:
        w.changing(org, [subject])
    return len(gone)


# -- the boot's copy ----------------------------------------------------------------------

_COPY_PAGE = 1000  # not a setting: rows a page of the copy reads and inserts


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies ClickHouse's grant rows into the head, revoked and
    pending ones too, a page at a time in key order (`server.core.mode_steps`), at the first
    boot of this build. A row already copied is left as it is. The ClickHouse rows stay,
    frozen, so that a Postgres restored to before the copy ended, whose record of it is
    gone, copies them again (`loom reconcile`); a user erasure deletes its user's rows there
    as it does in the head (`steps_principals.delete_grant_rows_of_user`)."""

    async def page(after: Any) -> mode_steps.Page:
        # The cursor holds the key as JSON text, escaped: a jsonb value holds no NUL, and
        # the subject of a row the copy skips may.
        org, namespace, subject = json.loads(after) if after else ("", "", "")
        found = await ch.query_all(
            "SELECT * FROM loom.namespace_grants FINAL "
            "WHERE (org, namespace, subject) > ({org:String}, {ns:String}, {sub:String}) "
            "ORDER BY org, namespace, subject LIMIT {n:UInt32}",
            params={"org": org, "ns": namespace, "sub": subject, "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)
        last = json.dumps([str(found[-1][c]) for c in _KEY])

        async def insert(conn: Any) -> int:
            return await _copy_page(conn, found)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


async def _copy_page(conn: Any, found: list[dict[str, Any]]) -> int:
    copied = 0
    for source in found:
        where = "/".join(str(source[c]) for c in _KEY)
        if pg.unstorable([source[c] for c in _KEY]):
            # The access it gave is lost: closed.
            log.warning("the grant copy skips %s: Postgres cannot store its key", log_value(where))
            continue
        clean = {c: source.get(c) for c in _WRITTEN}
        if pg.unstorable(clean["granted_by"]):
            clean["granted_by"] = ""
            log.warning("the grant copy stored %s with no issuer", log_value(where))
        try:
            head = head_values(clean)
            version = _version(source)
        except ValidationError as e:
            raise ValidationError(f"loom.namespace_grants {where}: {caller_text(e)}") from e
        got = await conn.fetchval(_COPY, *head.values(), version)
        copied += got is not None
    return copied
