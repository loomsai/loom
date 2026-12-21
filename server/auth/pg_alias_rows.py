"""A person's aliases under the Postgres authority (`server.auth.alias_rows`):
`loom.person_aliases` holds a row per (org, person, address), both lower-cased, rewritten in
place by a change at a higher version, so a read by person or by address uses the primary key
or `person_aliases_by_address`. A read that decides with an alias and an account reads both
heads, this one and the namespace registry's with its links (`server.core.pg_registry`,
`server.auth.pg_sso_links`), so no decision joins rows of two stores. Copied from ClickHouse
at the upgrade's boot (`alias_rows.copy_step`). Every function but the copy's refuses until
that step and the links' copy have passed (`mode_steps.ready`)."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from typing import Any

from server.auth import pg_sso_links
from server.core import mode_steps, pg, pg_grants
from server.core.datetimes import as_aware_utc
from server.core.pg_registry import folded_or_wide

log = logging.getLogger(__name__)

# The upgrade's one-time step that fills the table (`alias_rows.copy_step`).
STEP = "table_copied:person_aliases"
COLUMNS = ("org", "person", "address", "origin", "state", "entered_by", "proved_at", "version")
_INSERT = (
    f"INSERT INTO loom.person_aliases ({', '.join(COLUMNS)}) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], "
    "$6::text[], $7::timestamptz[], $8::bigint[])"
)
_SELECT = f"SELECT {', '.join(COLUMNS)} FROM loom.person_aliases"


async def _ready() -> None:
    await mode_steps.ready(STEP)
    await mode_steps.ready(pg_sso_links.STEP)


async def held(
    conn: Any, org: str, addresses: Collection[str], persons: Collection[str]
) -> list[dict[str, Any]]:
    """The org's rows, in every state, whose address is one of `addresses` or whose person
    is one of `persons` (both lower-cased), on `conn` when a transaction passes one."""
    await _ready()
    fetch = conn.fetch if conn is not None else pg.fetch
    rows = await fetch(
        f"{_SELECT} WHERE org = $1 AND (address = ANY($2::text[]) OR person = ANY($3::text[]))",
        org,
        pg.storable(sorted(addresses)),
        pg.storable(sorted(persons)),
    )
    return [dict(r) for r in rows]


async def accounts(
    conn: Any,
    org: str,
    addresses: Collection[str],
    persons: Collection[str] = (),
    *,
    any_email: bool = False,
) -> list[dict[str, Any]]:
    """The registry rows of `org`, in any state, whose login handle is one of `addresses` or
    `persons`, or whose verified email (any email with `any_email`) is one of `addresses`
    (all lower-cased), each distinct row once with whether it is active and whether its
    email is verified, on `conn` when a transaction passes one:
    `alias_rows._accounts_in_clickhouse`'s rows from the heads. Rows whose text is wider
    than its folding are read back too, for the caller to fold (`folded_or_wide`), so the
    read carries no bound."""
    await _ready()
    fetch = conn.fetch if conn is not None else pg.fetch
    verified = f"n.contact_email <> '' AND {pg_grants.VERIFIED_EMAIL}"
    emails = "n.contact_email <> ''" if any_email else verified
    rows = await fetch(
        f"SELECT DISTINCT n.owner_email, n.contact_email, n.active, {verified} AS verified"
        " FROM loom.namespaces AS n"
        f" WHERE n.org = $1 AND ({folded_or_wide('n.owner_email', 'ANY($2::text[])')}"
        f" OR ({emails} AND {folded_or_wide('n.contact_email', 'ANY($3::text[])')}))",
        org,
        pg.storable(sorted({*addresses, *persons})),
        pg.storable(sorted(addresses)),
    )
    return [dict(r) for r in rows]


async def upsert(conn: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Write `rows` on `conn`, each over the row its key holds when its version is higher."""
    await _ready()
    await conn.execute(
        _INSERT + " ON CONFLICT (org, person, address) DO UPDATE SET origin = EXCLUDED.origin,"
        " state = EXCLUDED.state, entered_by = EXCLUDED.entered_by,"
        " proved_at = EXCLUDED.proved_at, version = EXCLUDED.version"
        " WHERE loom.person_aliases.version < EXCLUDED.version",
        *_columns(rows),
    )


async def verified_for(org: str, spellings: Collection[str], limit: int) -> list[dict[str, Any]]:
    """The `verified` rows of `org` whose person or address is one of `spellings`
    (lower-cased), at most `limit`."""
    await _ready()
    names = pg.storable(sorted(spellings))
    if not names or pg.unstorable(org):
        return []
    rows = await pg.fetch(
        f"{_SELECT} WHERE org = $1 AND state = 'verified'"
        " AND (person = ANY($2::text[]) OR address = ANY($2::text[])) LIMIT $3",
        org,
        names,
        limit,
    )
    return [dict(r) for r in rows]


async def own(org: str, persons: Collection[str]) -> list[dict[str, Any]]:
    """The `pending` and `verified` rows of `org` whose person is one of `persons`
    (lower-cased), by person and address."""
    await _ready()
    rows = await pg.fetch(
        f"{_SELECT} WHERE org = $1 AND state <> 'removed' AND person = ANY($2::text[])"
        " ORDER BY person, address",
        org,
        pg.storable(sorted(persons)),
    )
    return [dict(r) for r in rows]


def storable(row: dict[str, Any]) -> bool:
    """Whether Postgres can store `row`'s text and index its key."""
    key = [str(row.get(c) or "") for c in ("org", "person", "address")]
    rest = [str(row.get(c) or "") for c in ("origin", "state", "entered_by")]
    return not pg.unstorable_key(key) and not pg.unstorable(rest)


def _columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    """`rows` as the arrays `_INSERT` unnests, in its column order."""
    out: list[list[Any]] = []
    for c in COLUMNS:
        if c == "proved_at":
            out.append([as_aware_utc(r["proved_at"]) if r.get("proved_at") else None for r in rows])
        elif c == "version":
            out.append([int(r["version"]) for r in rows])
        else:
            out.append([str(r.get(c) or "") for r in rows])
    return out


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------


async def copy_rows(conn: Any, page: Sequence[dict[str, Any]]) -> int:
    """Insert a page of ClickHouse's rows; a key Postgres holds already was written by the
    new build, so it is newer. A row holding text Postgres cannot store is left out and
    logged: a missing alias admits nobody. The rows inserted."""
    kept = []
    for r in page:
        if not storable(r):
            log.warning(
                "an alias of %r in org %r holds text or a key Postgres cannot store; not copied",
                r["person"],
                r["org"],
            )
            continue
        kept.append(r)
    if not kept:
        return 0
    status = await conn.execute(_INSERT + " ON CONFLICT DO NOTHING", *_columns(kept))
    return int(status.split()[-1])
