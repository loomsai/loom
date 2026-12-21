"""Single sign-on links under the Postgres authority (`server.auth.sso_links`):
`loom.sso_links` holds a row per (org, namespace, email), rewritten in place by a link or an
unlink. A read that decides with an account and its links reads both heads, the namespace
registry's (`server.core.pg_registry`) and this one, in one statement. Copied from
ClickHouse at the upgrade's boot (`sso_links.copy_step`). Every function but the copy's
refuses until that step has passed (`mode_steps.ready`)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import governance_journal, grant_cache, mode_steps, pg, pg_grants
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import ValidationError
from server.core.pg_registry import equals, equals_any, folded

log = logging.getLogger(__name__)

# The upgrade's one-time step that fills the table (`sso_links.copy_step`).
STEP = "table_copied:sso_links"
COLUMNS = (
    "email",
    "org",
    "namespace",
    "linked",
    "linked_by",
    "linked_at",
    "hosted_domain",
    "issuer",
)
_INSERT = (
    f"INSERT INTO loom.sso_links ({', '.join(COLUMNS)}) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::boolean[], $5::text[], "
    "$6::timestamptz[], $7::text[], $8::text[])"
)
# The accounts' columns the sign-in reads return.
_ACCOUNT = "n.org, n.namespace, n.owner_email, n.contact_email, n.password_hash"


@dataclass(frozen=True)
class Reach:
    """Which accounts and links a read sees: those of `org` alone ('' for every org); with
    `env`, the deployment IdP's filters, which leave out the accounts tagged `tag` and the
    links of an issuer not in `issuers`; and, for its sign-ins (`sso_links.reach`), the
    accounts and links of the `closed` orgs. A link read beside its account (`_linked`) goes
    with the account."""

    org: str = ""
    env: bool = False
    tag: str = ""
    closed: tuple[str, ...] = ()
    issuers: tuple[str, ...] = ()

    def where(self, first: int) -> tuple[str, str, list[Any]]:
        """What a read adds to the WHERE of its accounts (`n`) and of its links (`l`), and
        the values of its placeholders, numbered from `$first`."""
        rows, links = "", ""
        values: list[Any] = []
        at = first
        if self.org:
            rows += f" AND n.org = ${at}"
            links += f" AND l.org = ${at}"
            values.append(self.org)
            at += 1
        if self.env:
            rows += f" AND NOT (${at}::text = ANY(n.tags)) AND n.org <> ALL(${at + 1}::text[])"
            links += f" AND l.org <> ALL(${at + 1}::text[]) AND l.issuer = ANY(${at + 2}::text[])"
            values += [self.tag, list(self.closed), list(self.issuers)]
        return rows, links, values


def _linked(links: str) -> str:
    """Whether account `n` is linked to its email, by a link `links` keeps."""
    return (
        "EXISTS (SELECT 1 FROM loom.sso_links AS l WHERE l.org = n.org"
        f" AND l.namespace = n.namespace AND l.email = n.contact_email AND l.linked{links})"
    )


async def reaching(email: str, reach: Reach) -> list[dict[str, Any]]:
    """The active accounts naming `email` that SSO reaches, passwordless or linked, in
    `reach`, in (org, namespace) order."""
    await mode_steps.ready(STEP)
    rows, links, values = reach.where(2)
    return await pg.fetch_rows(
        f"SELECT {_ACCOUNT} FROM loom.namespaces AS n "
        f"WHERE {equals('n.contact_email', '$1')} AND n.active{rows} "
        f"AND (n.password_hash = '' OR {_linked(links)}) ORDER BY n.org, n.namespace",
        email,
        *values,
    )


async def unlinked(email: str, reach: Reach) -> list[dict[str, Any]]:
    """The active password accounts naming `email` that no link `reach` keeps reaches, in
    `reach`, in (org, namespace) order."""
    await mode_steps.ready(STEP)
    rows, links, values = reach.where(2)
    return await pg.fetch_rows(
        f"SELECT {_ACCOUNT}, n.created_at FROM loom.namespaces AS n "
        f"WHERE {equals('n.contact_email', '$1')} AND n.active AND n.password_hash <> ''{rows} "
        f"AND NOT {_linked(links)} ORDER BY n.org, n.namespace",
        email,
        *values,
    )


async def unlinked_at(suffix: str, org: str) -> list[dict[str, Any]]:
    """The active password accounts whose email ends with `suffix`, in `org` ('' for every
    org), that no link reaches, by email, org and namespace."""
    await mode_steps.ready(STEP)
    args: list[Any] = [suffix]
    within = ""
    if org:
        args.append(org)
        within = " AND n.org = $2"
    return await pg.fetch_rows(
        f"SELECT {_ACCOUNT}, n.created_at FROM loom.namespaces AS n "
        "WHERE right(n.contact_email, char_length($1)) = $1 AND n.active "
        f"AND n.password_hash <> ''{within} AND NOT {_linked('')} "
        'ORDER BY n.contact_email COLLATE "C", n.org, n.namespace',
        *args,
    )


async def reached(emails: Sequence[str], reach: Reach) -> set[tuple[str, str]]:
    """Each (email, org) where an SSO account or a link of the org names one of `emails`, in
    `reach`."""
    await mode_steps.ready(STEP)
    rows, links, values = reach.where(2)
    found = await pg.fetch_rows(
        "SELECT n.contact_email AS email, n.org FROM loom.namespaces AS n "
        "WHERE n.active AND n.password_hash = '' "
        f"AND {equals_any('n.contact_email', '$1::text[]')}{rows} "
        "UNION SELECT l.email, l.org FROM loom.sso_links AS l "
        f"WHERE l.linked AND l.email = ANY($1::text[]){links}",
        pg.storable(emails),
        *values,
    )
    return {(str(r["email"]), str(r["org"])) for r in found}


async def reader_rows(org: str, subject: str, owner: str) -> list[dict[str, Any]]:
    """`reader_identity.resolve_reader`'s accounts: the active verified accounts of `org`
    whose handle is `owner` or whose email is `subject`, in any case, each with its link's
    signed domain and issuer ('' with none), and the verified aliases of the person `owner`,
    lower-cased as the rows keep it (`pg_alias_rows`), each a row of its person with no
    password, domain or issuer; at most 129."""
    from server.auth import pg_alias_rows

    await mode_steps.ready(STEP)
    await mode_steps.ready(pg_alias_rows.STEP)
    return await pg.fetch_rows(
        "(SELECT n.namespace, n.owner_email, n.contact_email, n.password_hash, "
        "coalesce(l.hosted_domain, '') AS hosted_domain, coalesce(l.issuer, '') AS issuer "
        "FROM loom.namespaces AS n LEFT JOIN loom.sso_links AS l ON l.org = n.org "
        "AND l.namespace = n.namespace AND l.email = n.contact_email AND l.linked "
        f"WHERE n.org = $1 AND n.active AND n.contact_email <> '' AND {pg_grants.VERIFIED_EMAIL} "
        f"AND ({equals(folded('n.owner_email'), folded('$3::text'))} "
        f"OR {equals(folded('n.contact_email'), folded('$2::text'))}) LIMIT 129) "
        "UNION ALL (SELECT '' AS namespace, a.person, a.address, '', '', '' "
        "FROM loom.person_aliases AS a WHERE a.org = $1 AND a.state = 'verified' "
        "AND a.person = $4 LIMIT 129) LIMIT 129",
        org,
        subject,
        owner,
        owner.lower(),
    )


# The second of a link `l` plus $4, past $3: whole seconds, as ClickHouse's toUnixTimestamp.
_SINCE = " AND floor(extract(epoch FROM l.linked_at))::bigint + $4::bigint > $3::bigint"
_LINKED_SINCE = (
    "SELECT 1 AS newer FROM loom.namespaces AS n "
    f"WHERE n.org = $1 AND {equals(folded('n.owner_email'), '$2')} AND n.active "
    f"AND n.password_hash <> '' AND {_linked(_SINCE)} LIMIT 1"
)


async def linked_since(org: str, owner: str, issued: int, margin: int) -> bool:
    """`scim_people._Decision.linked_since` on the heads: whether an active password
    account of `owner` (lower-cased) in `org` holds a live link to the address it names
    whose second, plus `margin`, is past `issued`. A row refuses a token, so the statement
    is always sent (`pg.fetch`): text Postgres cannot store fails the read, where
    `pg.fetch_rows` would answer no link."""
    await mode_steps.ready(STEP)
    return bool(await pg.fetch(_LINKED_SINCE, org, owner, issued, margin))


async def linked(email: str) -> list[tuple[str, str]]:
    """The (org, namespace) accounts linked to `email`."""
    await mode_steps.ready(STEP)
    rows = await pg.fetch_rows(
        "SELECT org, namespace FROM loom.sso_links WHERE email = $1 AND linked", email
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


_LINKED_TO = "SELECT * FROM loom.sso_links WHERE org = $1 AND namespace = $2 AND linked FOR UPDATE"
_FORGET = (
    "UPDATE loom.sso_links SET linked = false, linked_by = $3, linked_at = clock_timestamp() "
    "WHERE org = $1 AND namespace = $2 AND linked"
)


async def forget(org: str, namespace: str, by: str) -> None:
    """Unlink every email linked to (org, namespace) in one statement, journalled in its
    transaction, moving the org's grant generations there when it unlinked one."""
    await mode_steps.ready(STEP)
    if pg.unstorable(by):
        raise ValidationError("a link holds text Postgres cannot store")
    if pg.unstorable_key((org, namespace)):
        return  # no row holds such a key
    async with grant_cache.writing() as w:
        # The rows the update changes, locked, are the stored rows its records compare.
        held = [dict(r) for r in await w.conn.fetch(_LINKED_TO, org, namespace)]
        if not held:
            return
        await governance_journal.governed_write(
            "loom.sso_links",
            held,
            lambda: w.conn.execute(_FORGET, org, namespace, by),
            stored=held,
            sets={"linked": False, "linked_by": by},
            pg_conn=w.conn,
        )
        w.changing(org)


def refuse(
    email: str,
    accounts: Sequence[tuple[str, str]],
    by: str,
    *,
    hosted_domain: str = "",
    issuer: str = "",
) -> None:
    """ValidationError (422) for links holding text or a key Postgres cannot store. `write`
    runs it, and a governed write's caller runs it before `governed_write`."""
    if pg.unstorable([by, hosted_domain, issuer]) or any(
        pg.unstorable_key((org, namespace, email)) for org, namespace in accounts
    ):
        raise ValidationError("a link holds text or a key Postgres cannot store")


async def write(
    email: str,
    accounts: Sequence[tuple[str, str]],
    by: str,
    *,
    linked: bool,
    hosted_domain: str = "",
    issuer: str = "",
) -> None:
    """Link or unlink `email` to each of `accounts`, in place of the row each held, and move
    the accounts' orgs' grant generations in the same transaction: a link verifies an
    account's email, which ties it to its owner's grants."""
    await mode_steps.ready(STEP)
    refuse(email, accounts, by, hosted_domain=hosted_domain, issuer=issuer)
    keys = sorted(set(accounts))
    async with grant_cache.writing() as w:
        await w.conn.execute(
            "INSERT INTO loom.sso_links (org, namespace, email, linked, linked_by, linked_at, "
            "hosted_domain, issuer) SELECT a.org, a.namespace, $3, $4, $5, clock_timestamp(), "
            "$6, $7 FROM unnest($1::text[], $2::text[]) AS a(org, namespace) "
            "ON CONFLICT (org, namespace, email) DO UPDATE SET linked = EXCLUDED.linked, "
            "linked_by = EXCLUDED.linked_by, linked_at = EXCLUDED.linked_at, "
            "hosted_domain = EXCLUDED.hosted_domain, issuer = EXCLUDED.issuer",
            [org for org, _ in keys],
            [namespace for _, namespace in keys],
            email,
            linked,
            by,
            hosted_domain,
            issuer,
        )
        for org in sorted({org for org, _ in keys}):
            w.changing(org)


# -- `loom instance export` and `loom instance import` -------------------------------------


async def export_rows(orgs: list[str]) -> AsyncIterator[dict[str, Any]]:
    """The live links of `orgs`, with ClickHouse's columns but its version, `linked` 1 and
    `linked_at` naive UTC, as a ClickHouse export writes them."""
    await mode_steps.ready(STEP)
    async with pg.transaction() as conn:
        async for r in conn.cursor(
            "SELECT email, org, namespace, 1 AS linked, linked_by, linked_at, hosted_domain, "
            "issuer FROM loom.sso_links WHERE org = ANY($1::text[]) AND linked "
            "ORDER BY org, namespace, email",
            pg.storable(orgs),
        ):
            yield {**dict(r), "linked_at": to_naive_utc(r["linked_at"])}


async def held(orgs: list[str]) -> set[tuple[str, str, str]]:
    """The (email, org, namespace) of every link of `orgs`, unlinked ones too."""
    await mode_steps.ready(STEP)
    rows = await pg.fetch(
        "SELECT email, org, namespace FROM loom.sso_links WHERE org = ANY($1::text[])",
        pg.storable(orgs),
    )
    return {(str(r["email"]), str(r["org"]), str(r["namespace"])) for r in rows}


async def insert_new(rows: Sequence[dict[str, Any]]) -> None:
    """Insert the links `loom instance import` lands (bundle rows: `linked_at` ISO text)
    only where its key holds no row, and move their orgs' grant generations. The caller
    keeps only the rows `storable` passes: one Postgres cannot store aborts the insert."""
    await mode_steps.ready(STEP)
    if not rows:
        return
    async with grant_cache.writing() as w:
        await w.conn.execute(
            _INSERT + " ON CONFLICT DO NOTHING",
            *_columns(rows, lambda at: as_aware_utc(datetime.fromisoformat(str(at)))),
        )
        for org in sorted({str(r["org"]) for r in rows}):
            w.changing(org)


def storable(row: dict[str, Any]) -> bool:
    """Whether Postgres can store `row`'s text and index its key."""
    key = [str(row.get(c) or "") for c in ("org", "namespace", "email")]
    rest = [str(row.get(c) or "") for c in ("linked_by", "hosted_domain", "issuer")]
    return not pg.unstorable_key(key) and not pg.unstorable(rest)


def _columns(rows: Sequence[dict[str, Any]], at: Callable[[Any], datetime]) -> list[list[Any]]:
    """`rows` as the arrays `_INSERT` unnests, in its column order, `linked_at` read by `at`."""
    out: list[list[Any]] = []
    for c in COLUMNS:
        if c == "linked":
            out.append([bool(r["linked"]) for r in rows])
        elif c == "linked_at":
            out.append([at(r["linked_at"]) for r in rows])
        else:
            out.append([str(r.get(c) or "") for r in rows])
    return out


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------


async def copy_rows(conn: Any, page: Sequence[dict[str, Any]]) -> int:
    """Insert a page of ClickHouse's rows; a key Postgres holds already was written by the
    new build, so it is newer. A row holding text Postgres cannot store is left out and
    logged: a missing link reaches no account and verifies none. The rows inserted."""
    kept = []
    for r in page:
        if not storable(r):
            log.warning(
                "the link of %r to %r of org %r holds text or a key Postgres cannot store; "
                "not copied",
                r["email"],
                r["namespace"],
                r["org"],
            )
            continue
        kept.append(r)
    if not kept:
        return 0
    status = await conn.execute(_INSERT + " ON CONFLICT DO NOTHING", *_columns(kept, as_aware_utc))
    return int(status.split()[-1])
