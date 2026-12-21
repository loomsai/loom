"""The email-to-org index (docs/architecture/cells.md, "Platform sign-in"): which orgs a
person reaches by their email, in `loom_router.identity_orgs` (router migration 010).

A row holds an HMAC-SHA256 of the normalized email (NFKC, trimmed, lowercased) under a
key of LOOM_ROUTER_IDENTITY_LOOKUP_KEYS, never the email. A cell sends the email over its
authenticated channel and the router makes the key, so no cell holds one. Rows are written
under the newest key and read under every key, so a rotation adds a key, reconciles every
cell, checks that no row is left under the old key (`loom router identity check-key`) and
removes it from the setting.

The cells write rows only for the orgs placed on them: `add` raises a row's role and
verified flag and never lowers them, but with a reconcile pass's `t0` writes them as sent
to a row last seen before it; `remove` deletes. The first cell reads them all (`lookup`)
and creates personal orgs (`orgs.create_personal`); a later cell reads those of its own
orgs; an org's own cell asks `check` whether an email is the owner of a personal org or at
a domain the org verified. The reconcile begins with `t0` and finishes by deleting what its
pass did not see.

`loom_router.org_domains` (router migration 011) holds the mail domains orgs verified, one
org a domain: an org's own cell claims, lists and releases them (`domain_claim`, `domains`,
`domain_release`), and `lookup` answers the org of an email's domain beside its rows.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import mail_domains
from server.core.hashing import index_email
from server.core.listed_names import quoted_name
from server.router import directory, orgs
from server.settings import settings

ROLES = ("invited", "member", "owner")  # lowest first: an add keeps the higher
LOOKUP_MAX = 50  # not a setting: orgs a sign-in lists at most
ADD_MAX = 500  # not a setting: rows one add writes, a reconcile page
EMAIL_MAX_BYTES = 320  # not a setting: the longest address SMTP carries
# How far before a reconcile pass's start its `t0` lies: ten times the bound an account
# writer runs its add and its write within (`self_signup.CLAIM_TTL_S`), so a write that
# lands after the pass read its page keeps the row its add made.
RECONCILE_GRACE_S = 600  # not a setting: a correctness margin, not a capacity
# How long the owner row of a personal org that never got an account outlives the org's
# creation: its owner's first sign-in finishes within minutes, or comes back later. Past
# it, or once a newer lookup key is set, the reconcile deletes the row, which no cell can
# post again (no account names the email); the org stays, empty, and the person's next
# sign-in makes a new one.
UNCLAIMED_OWNER_S = 7 * 86400  # not a setting: how long the router keeps an unheld email

# ROLES as a SQL array, in which array_position ranks a role.
_ROLE_ARRAY = "ARRAY['invited', 'member', 'owner']"
# The higher of a row's role and an add's.
_HIGHER = (
    f"({_ROLE_ARRAY})[greatest(array_position({_ROLE_ARRAY}, i.role), "
    f"array_position({_ROLE_ARRAY}, excluded.role))]"
)


@dataclass(frozen=True)
class Entry:
    """One row an add posts."""

    email: str
    org: str
    role: str
    verified: bool


def keyring() -> dict[int, bytes]:
    """LOOM_ROUTER_IDENTITY_LOOKUP_KEYS: key id to key."""
    raw = settings.router_identity_lookup_keys.strip()
    entries = json.loads(raw) if raw else {}
    return {int(k): str(v).encode() for k, v in entries.items()}


def _keys() -> list[tuple[int, bytes]]:
    """Every key, newest first. With none set the router keeps no index: 503
    `IDENTITY_INDEX_OFF`, which a cell's reconcile takes as nothing to do."""
    keys = sorted(keyring().items(), reverse=True)
    if not keys:
        raise orgs.OrgRefused(
            "the router holds no identity lookup key (LOOM_ROUTER_IDENTITY_LOOKUP_KEYS)",
            status=503,
            code="IDENTITY_INDEX_OFF",
        )
    return keys


def email_keys(email: str) -> list[tuple[int, bytes]]:
    """The lookup key of `email` under every key, newest first."""
    raw = index_email(email).encode()
    return [(key_id, hmac.new(key, raw, hashlib.sha256).digest()) for key_id, key in _keys()]


def _all(email: str) -> list[bytes]:
    return [digest for _, digest in email_keys(email)]


async def _refuse_unplaced(conn: Any, cell_name: str, wanted: set[str], *, lock: bool) -> None:
    """409 ORG_NOT_PLACED unless every org of `wanted` is placed on cell `cell_name` and
    has a directory row not yet deleted. With `lock` the rows are held FOR SHARE, so an
    org's deleted post, which deletes its rows here, waits for the write."""
    found = await conn.fetch(
        "SELECT d.org FROM loom_router.org_directory d JOIN loom_router.placements p "
        "ON p.org = d.org WHERE d.org = ANY($1::text[]) AND p.cell = $2 "
        "AND d.state <> 'deleted' ORDER BY d.org" + (" FOR SHARE OF d" if lock else ""),
        sorted(wanted),
        cell_name,
    )
    if missing := wanted - {str(r["org"]) for r in found}:
        raise orgs.OrgRefused(
            f"org {quoted_name(min(missing))} is not placed on cell {cell_name!r}, or is deleted",
            status=409,
            code="ORG_NOT_PLACED",
        )


async def lookup(cell_name: str, presented: str, email: str) -> dict[str, Any]:
    """The active orgs `email` reaches (`orgs`): every cell's for the first cell, the shared
    host, and only its own for a later cell, which holds their accounts and grants already.
    At most LOOKUP_MAX, verified rows first, then by role, owner and member before invited.
    Each answers its display name, its highest role, whether any row is verified, its cell
    and the cell's host, and whether its name is legacy (it has no org host). Beside them,
    the active org that verified the email's domain (`domain`), in the same shape as a
    member's unverified row, on the same cells; None with none."""
    keys = _all(email)
    async with directory.session() as conn:
        caller = await orgs.calling_cell(conn, cell_name, presented)
        cell_filter = None if caller["is_first"] else cell_name
        rows = await conn.fetch(
            "SELECT i.org, d.display_name, d.legacy_name, p.cell, c.host, "
            f"max(array_position({_ROLE_ARRAY}, i.role)) AS rank, bool_or(i.verified) AS verified "
            "FROM loom_router.identity_orgs i "
            "JOIN loom_router.org_directory d ON d.org = i.org "
            "JOIN loom_router.placements p ON p.org = i.org "
            "JOIN loom_router.cells c ON c.cell = p.cell "
            "WHERE i.email_key = ANY($1::bytea[]) AND d.state = 'active' "
            "AND ($3::text IS NULL OR p.cell = $3) "
            "GROUP BY i.org, d.display_name, d.legacy_name, p.cell, c.host "
            "ORDER BY verified DESC, rank DESC, i.org LIMIT $2",
            keys,
            LOOKUP_MAX,
            cell_filter,
        )
        domain = await conn.fetchrow(
            "SELECT o.org, d.display_name, d.legacy_name, p.cell, c.host "
            "FROM loom_router.org_domains o "
            "JOIN loom_router.org_directory d ON d.org = o.org "
            "JOIN loom_router.placements p ON p.org = o.org "
            "JOIN loom_router.cells c ON c.cell = p.cell "
            "WHERE o.domain = $1 AND d.state = 'active' AND ($2::text IS NULL OR p.cell = $2)",
            mail_domains.of_email(email),
            cell_filter,
        )
    found = [_listed(r, ROLES[r["rank"] - 1], r["verified"]) for r in rows]
    return {"orgs": found, "domain": None if domain is None else _listed(domain, "member", False)}


def _listed(row: Any, role: str, verified: bool) -> dict[str, Any]:
    return {
        "org": row["org"],
        "display_name": row["display_name"],
        "legacy_name": row["legacy_name"],
        "role": role,
        "verified": verified,
        "cell": row["cell"],
        "host": row["host"],
    }


def _merged(entries: list[Entry]) -> list[tuple[bytes, int, str, str, bool]]:
    """`entries` under the newest key, one per (email, org) with its highest role and any
    verified flag: one statement may not write a row twice."""
    merged: dict[tuple[bytes, str], tuple[int, str, bool]] = {}
    for e in entries:
        key_id, digest = email_keys(e.email)[0]
        held = merged.get((digest, e.org))
        role, verified = e.role, e.verified
        if held is not None:
            role = max(role, held[1], key=ROLES.index)
            verified = verified or held[2]
        merged[(digest, e.org)] = (key_id, role, verified)
    return [(d, k, org, role, v) for (d, org), (k, role, v) in sorted(merged.items())]


async def add(
    cell_name: str, presented: str, entries: list[Entry], t0: datetime | None = None
) -> int:
    """Write `entries`, every org placed on the calling cell. A row's role and verified
    flag only rise, but with `t0` (a reconcile pass's) a row last seen before `t0` takes
    them as sent. Every row written is seen now. The rows written."""
    rows = _merged(entries)
    async with directory.session() as conn, conn.transaction():
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {e.org for e in entries}, lock=True)
        stale = "$6::timestamptz IS NOT NULL AND i.seen_at < $6"
        written = await conn.fetch(
            "INSERT INTO loom_router.identity_orgs AS i (email_key, key_id, org, role, verified) "
            "SELECT * FROM unnest($1::bytea[], $2::smallint[], $3::text[], $4::text[], "
            "$5::boolean[]) ON CONFLICT (email_key, org) DO UPDATE SET "
            f"role = CASE WHEN {stale} THEN excluded.role ELSE {_HIGHER} END, "
            f"verified = CASE WHEN {stale} THEN excluded.verified "
            "ELSE i.verified OR excluded.verified END, seen_at = now() RETURNING i.org",
            [r[0] for r in rows],
            [r[1] for r in rows],
            [r[2] for r in rows],
            [r[3] for r in rows],
            [r[4] for r in rows],
            t0,
        )
    return len(written)


async def remove(cell_name: str, presented: str, email: str, org: str) -> int:
    """Delete `email`'s row of `org`, under every key, for the org's cell. The rows
    deleted."""
    keys = _all(email)
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        status = await conn.execute(
            "DELETE FROM loom_router.identity_orgs WHERE email_key = ANY($1::bytea[]) AND org = $2",
            keys,
            org,
        )
    return int(status.split()[-1])


async def check(cell_name: str, presented: str, email: str, org: str) -> list[str]:
    """What admits `email` to `org`, placed on the calling cell, that the router knows of:
    `owner` when it holds the owner row of a personal org (origin `jit`), `domain` when the
    org verified its domain. The org's cell decides which it takes. A member or an invited
    row never answers."""
    keys = _all(email)
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        row = await conn.fetchrow(
            "SELECT EXISTS (SELECT 1 FROM loom_router.identity_orgs i "
            "JOIN loom_router.org_directory d ON d.org = i.org WHERE i.email_key = "
            "ANY($1::bytea[]) AND i.org = $2 AND i.role = 'owner' AND d.origin = 'jit') "
            "AS owner, EXISTS (SELECT 1 FROM loom_router.org_domains "
            "WHERE domain = $3 AND org = $2) AS domain",
            keys,
            org,
            mail_domains.of_email(email),
        )
    return [admission for admission in ("owner", "domain") if row[admission]]


async def domain_claim(cell_name: str, presented: str, org: str, domain: str) -> datetime:
    """Record that `org`, placed on the calling cell, verified normalized `domain`: 409
    `DOMAIN_CLAIMED` when another org holds it, writing nothing; the same org's claim only
    moves its time. The time it was verified."""
    async with directory.session() as conn, conn.transaction():
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=True)
        verified_at: datetime | None = await conn.fetchval(
            "INSERT INTO loom_router.org_domains AS o (domain, org) VALUES ($1, $2) "
            "ON CONFLICT (domain) DO UPDATE SET verified_at = now() WHERE o.org = excluded.org "
            "RETURNING o.verified_at",
            domain,
            org,
        )
    if verified_at is None:
        raise orgs.OrgRefused(f"another org verified {domain!r}", status=409, code="DOMAIN_CLAIMED")
    return verified_at


async def domains(cell_name: str, presented: str, org: str) -> list[dict[str, str]]:
    """The domains `org`, placed on the calling cell, verified, by name, each with when."""
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        rows = await conn.fetch(
            "SELECT domain, verified_at FROM loom_router.org_domains WHERE org = $1 "
            "ORDER BY domain",
            org,
        )
    return [{"domain": r["domain"], "verified_at": r["verified_at"].isoformat()} for r in rows]


async def domain_release(cell_name: str, presented: str, org: str, domain: str) -> int:
    """Delete `org`'s claim of `domain`, for the org's cell. The rows deleted."""
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        status = await conn.execute(
            "DELETE FROM loom_router.org_domains WHERE domain = $1 AND org = $2", domain, org
        )
    return int(status.split()[-1])


async def personal_org(
    cell_name: str, presented: str, email: str, refusal: Callable[[directory.Cell], str]
) -> dict[str, Any]:
    """`email`'s personal org, made on first ask (`orgs.create_personal`), on a cell that
    `refusal` lets place new orgs."""
    keys = email_keys(email)
    return await orgs.create_personal(
        cell_name,
        presented,
        keys=[digest for _, digest in keys],
        write_key=keys[0],
        refusal=refusal,
    )


async def reconcile_begin(cell_name: str, presented: str, org: str) -> datetime:
    """A reconcile pass's `t0` for `org`: the directory's now, less RECONCILE_GRACE_S.
    Refused first when the router keeps no index, before the pass reads any account."""
    _keys()
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        t0: datetime = await conn.fetchval(
            "SELECT now() - make_interval(secs => $1)", RECONCILE_GRACE_S
        )
    return t0


async def reconcile_finish(
    cell_name: str, presented: str, org: str, t0: datetime, *, keep_owner: bool
) -> int:
    """Delete `org`'s rows last seen before `t0`, which its pass did not see, but with
    `keep_owner` (the org's loom.namespaces holds no row, active or not) the owner row of a
    personal org, which admits that owner's first sign-in, while it is under the newest key
    and younger than UNCLAIMED_OWNER_S. The rows deleted."""
    newest = _keys()[0][0]
    async with directory.session() as conn:
        await orgs.calling_cell(conn, cell_name, presented)
        await _refuse_unplaced(conn, cell_name, {org}, lock=False)
        status = await conn.execute(
            "DELETE FROM loom_router.identity_orgs i WHERE i.org = $1 AND i.seen_at < $2 "
            "AND NOT ($3 AND i.role = 'owner' AND i.key_id = $4 "
            "AND i.created_at > now() - make_interval(secs => $5) AND EXISTS (SELECT 1 FROM "
            "loom_router.org_directory d WHERE d.org = i.org AND d.origin = 'jit'))",
            org,
            t0,
            keep_owner,
            newest,
            UNCLAIMED_OWNER_S,
        )
    return int(status.split()[-1])


async def rows_under(key_id: int) -> int:
    """The rows written under key `key_id`, for `loom router identity check-key`."""
    async with directory.session() as conn:
        count: int = await conn.fetchval(
            "SELECT count(*) FROM loom_router.identity_orgs WHERE key_id = $1", key_id
        )
    return count
