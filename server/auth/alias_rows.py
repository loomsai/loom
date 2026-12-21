"""A person's aliases: extra addresses of the person row `server.auth.aliases` ties.

An org admin enters an alias for a person (`person.alias_add`) as `pending`: it admits
nothing until the person proves the address by signing in with it at the identity provider,
in a round trip of its own that signs nobody in (`server.auth.alias_proof`), which makes it
`verified`. A verified alias names the person as a verified email does
(`aliases.verified_tie`, `reader_identity.resolve_reader`), so an item's access list naming
the address admits the person, and a grant made to it is written under the person's handle
(`aliases.canonical_subject`). A removal writes `removed` and keeps the row, so an address
that was a person's stays known.

The rows live in the head of the memory authority, the store `aliases._rows` reads the
accounts from: `loom.person_aliases` in Postgres under the Postgres authority
(`pg_alias_rows`), its ClickHouse twin under ClickHouse-only. A row keeps its person (the
login handle) and its address lower-cased, so a read by either matches the stored value as it
is; an admission answers the person's handle as the account stores it (`admitted`). Every
function here branches on `pg.enabled()`, so a check reads aliases and accounts in one store.
A deployment that wrote aliases under ClickHouse-only carries them into Postgres at its first
boot under the Postgres authority (`copy_step`).

Every change of an org's aliases runs under the org's one alias lease (`claim_lease`), and a
claim runs the claim check (`check`) before it writes: an address another person holds as an
alias in any state but `removed`, that is another account's login handle (in any state) or
verified email, or that two persons claim in one call is refused `alias_taken`; a claim that
would give its person more than `knowledge_identity_alias_max_per_person` addresses is
refused `limit_reached`. The write commits before the lease is released, so the next holder
reads it.

A verified alias ties its person only while that person has an active account with a
verified email and no other account holds the address (`admitted`): a person deactivated
since admits by no alias, and an account that came to hold the address after the proof (a
sign-in at a mailbox the identity provider gave someone else) is never read as the person.
A removal reaches the alias whatever the state of its person's account (`remove`).
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any

from server.auth import machines, pg_alias_rows
from server.auth.oauth_store import token_id
from server.core import boot_copies, leases, mode_steps, pg
from server.core.ch import decision_reads, get_client, own_write_reads, sequential_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.core.errors import GrantBusyError, PreconditionFailedError, ValidationError
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.principals import account_address_refusal
from server.settings import ALIAS_MAX_SETTING, settings

# The migration whose build reads alias rows: aliases are written, and a proof starts, only
# once every live process runs it (`machines.fleet_at`); an older build admits by none.
ALIASES_MIGRATION = 314
TABLE = "loom.person_aliases"
COLUMNS = pg_alias_rows.COLUMNS
STEP = pg_alias_rows.STEP

ADMIN = "admin"
PENDING, VERIFIED, REMOVED = "pending", "verified", "removed"
# The refusals of a claim (`check`).
TAKEN, LIMIT = "alias_taken", "limit_reached"

# The org's alias lease: held for one change (a few statements), renewed while held.
LEASE_TTL_S = 30  # not a setting: a change of an org's aliases is a few statements
LEASE_WAIT_S = 10.0  # not a setting: a claim waits at most one other change's hold
BUSY = "another change to the org's aliases is running; retry shortly"
BUSY_RETRY_S = 5  # not a setting: about one other change's hold
# The registry rows one name may match in `_accounts_in_clickhouse`, each distinct (handle,
# email, active, verified) once: a handle's account and owned namespaces, and the accounts
# whose verified email it is.
ACCOUNTS_PER_NAME = 8  # not a setting: a bound on what one name matches, not a policy


@dataclass(frozen=True)
class AliasRow:
    org: str
    person: str
    address: str
    origin: str
    state: str
    entered_by: str
    proved_at: datetime | None
    version: int

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> AliasRow:
        return cls(
            org=str(row["org"]),
            person=str(row["person"]),
            address=str(row["address"]),
            origin=str(row["origin"]),
            state=str(row["state"]),
            entered_by=str(row.get("entered_by") or ""),
            proved_at=to_naive_utc(row.get("proved_at")),
            version=int(row["version"]),
        )

    @property
    def alias_id(self) -> str:
        return alias_id(self.org, self.person, self.address)


@dataclass(frozen=True)
class AliasClaim:
    """One alias a call asks to hold: `person` the login handle and `address`, both
    lower-cased as they are stored."""

    person: str
    address: str
    origin: str
    state: str
    entered_by: str = ""


def alias_id(org: str, person: str, address: str) -> str:
    """The id of the alias row of (org, person, address): a hash of its key, so no row
    stores it and an id names no other org's or person's row."""
    key = json.dumps([org, person.lower(), address.lower()])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def address_refusal(address: str) -> str | None:
    """Why `address` can be no alias, or None: an alias is an email address, a name and a
    domain with no space, and never a string no account address may spell
    (`account_address_refusal`)."""
    name, at, domain = address.rpartition("@")
    if not (at and name and domain) or any(c.isspace() for c in address):
        return "an alias is an email address"
    return account_address_refusal(address)


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live process reads alias rows."""
    await machines.require_fleet(get_client(), ALIASES_MIGRATION)


# -- reads ----------------------------------------------------------------------------------


async def own(org: str, persons: Collection[str], *, ch: Any = None) -> list[AliasRow]:
    """The `pending` and `verified` aliases of `persons` (any spelling of a person: the rows
    store the login handle lower-cased), by person and address, under ClickHouse-only on `ch`
    when the caller passes its client. Read past another replica's write."""
    names = sorted({p.lower() for p in persons if p})
    if not names:
        return []
    if pg.enabled():
        rows = await pg_alias_rows.own(org, names)
    else:
        with own_write_reads():
            rows = await (ch or get_client()).query_all(
                f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL"
                " WHERE org = {org:String} AND state != 'removed'"
                " AND person IN {persons:Array(String)} ORDER BY person, address",
                params={"org": org, "persons": names},
            )
    return [AliasRow.of(r) for r in rows]


async def admitted(
    org: str, pairs: Collection[tuple[str, str]], ch: Any
) -> dict[tuple[str, str], str]:
    """The (person, address) pairs of verified aliases, of `pairs`, that tie their person,
    each with the person's login handle as the account stores it: those whose person has an
    active account with a verified email, and whose address no other account holds
    (`_holders`). One decision statement on the store `own` reads, on `ch` under
    ClickHouse-only, none for no pairs; raises when it cannot be read."""
    if not pairs:
        return {}
    addresses = sorted({address for _, address in pairs})
    persons = sorted({person.lower() for person, _ in pairs})
    if pg.enabled():
        accounts = await pg_alias_rows.accounts(None, org, addresses, persons)
    else:
        with decision_reads():
            accounts = await _accounts_in_clickhouse(ch, org, addresses, persons)
    active = {
        str(a["owner_email"]).lower(): str(a["owner_email"])
        for a in accounts
        if a["active"] and a["verified"]
    }
    holders = _holders(accounts, addresses)
    return {
        (person, address): active[person.lower()]
        for person, address in pairs
        if person.lower() in active and holders.get(address, set()) <= {person.lower()}
    }


async def addresses_of(org: str, names: Collection[str], ch: Any) -> list[str]:
    """The `names` (lower-cased) the claim check counts as held by a person they name: the
    login handle, in any state, and the verified email of an account whose handle is one of
    `names` (`_holders`), never an email no provider vouched for. One decision statement on
    the head of the memory authority, on `ch` under ClickHouse-only, read past another
    replica's write; raises when it cannot be read."""
    wanted = sorted(set(names))
    if not wanted:
        return []
    if pg.enabled():
        accounts = await pg_alias_rows.accounts(None, org, wanted)
    else:
        with own_write_reads(), decision_reads():
            accounts = await _accounts_in_clickhouse(ch, org, wanted)
    return sorted(a for a, owners in _holders(accounts, wanted).items() if owners & set(wanted))


async def _held_in_clickhouse(
    ch: Any, org: str, addresses: list[str], persons: list[str]
) -> list[dict[str, Any]]:
    """The org's alias rows, in every state, whose address is one of `addresses` or whose
    person is one of `persons`."""
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND (address IN {addresses:Array(String)} OR person IN {persons:Array(String)})",
        params={"org": org, "addresses": addresses, "persons": persons},
    )
    return rows


async def _accounts_in_clickhouse(
    ch: Any,
    org: str,
    addresses: list[str],
    persons: Collection[str] = (),
    *,
    any_email: bool = False,
) -> list[dict[str, Any]]:
    """The registry rows of `org`, in any state, whose login handle is one of `addresses`
    or `persons`, or whose verified email (any email with `any_email`) is one of
    `addresses`, each distinct row once with whether it is active and whether its email is
    verified: what holds each address (`_holders`) and which persons have an active account
    (`admitted`). At most `ACCOUNTS_PER_NAME` rows a name: a fuller answer raises, since a
    holder left out would admit wrongly."""
    names = sorted({*addresses, *persons})
    limit = len(names) * ACCOUNTS_PER_NAME
    verified = f"contact_email != '' AND {VERIFIED_EMAIL_SQL}"
    emails = "contact_email != ''" if any_email else verified
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT DISTINCT owner_email, contact_email, ifNull(active, true) AS active,
               {verified} AS verified
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}}
          AND (lowerUTF8(owner_email) IN {{names:Array(String)}}
               OR ({emails} AND lowerUTF8(contact_email) IN {{addresses:Array(String)}}))
        LIMIT {{limit:UInt32}}
        """,
        params={"org": org, "names": names, "addresses": addresses, "limit": limit + 1},
    )
    if len(rows) > limit:
        raise RuntimeError("more registry rows match the names than their holders' bound")
    return rows


async def _read_for_check(
    org: str, addresses: Collection[str], persons: Collection[str]
) -> tuple[list[AliasRow], list[dict[str, Any]]]:
    """The claim check's two statements: the alias rows of the addresses and of the persons,
    in every state, and the accounts each address is the handle or the verified email of.
    Both from the head of the memory authority, read past every write another replica
    committed."""
    addrs, names = sorted(addresses), sorted({p.lower() for p in persons})
    if pg.enabled():
        async with pg.transaction() as conn:
            stored = await pg_alias_rows.held(conn, org, addrs, names)
            accounts = await pg_alias_rows.accounts(conn, org, addrs)
    else:
        ch = get_client()
        with sequential_reads(), decision_reads():
            stored = await _held_in_clickhouse(ch, org, addrs, names)
            accounts = await _accounts_in_clickhouse(ch, org, addrs)
    return [AliasRow.of(r) for r in stored], accounts


async def _stored(org: str, addresses: Collection[str], persons: Collection[str]) -> list[AliasRow]:
    """The claim check's first statement alone: the alias rows of the addresses and of the
    persons, in every state, read past every write another replica committed."""
    addrs, names = sorted(addresses), sorted({p.lower() for p in persons})
    if pg.enabled():
        rows = await pg_alias_rows.held(None, org, addrs, names)
    else:
        with sequential_reads(), decision_reads():
            rows = await _held_in_clickhouse(get_client(), org, addrs, names)
    return [AliasRow.of(r) for r in rows]


# -- the claim check --------------------------------------------------------------------------


def _holders(
    accounts: Sequence[Mapping[str, Any]], addresses: Collection[str]
) -> dict[str, set[str]]:
    """The lower-cased login handles of the accounts holding each of `addresses`: an account
    holds its login handle, in any state, and its verified email (the accounts
    `aliases.held_by_loom_principal` reads)."""
    wanted = set(addresses)
    out: dict[str, set[str]] = {}
    for r in accounts:
        owner = str(r.get("owner_email") or "").lower()
        if not owner:
            continue
        held = {owner, str(r.get("contact_email") or "").lower()} if r.get("verified") else {owner}
        for address in held & wanted:
            out.setdefault(address, set()).add(owner)
    return out


def judge(
    claims: Sequence[AliasClaim],
    stored: Sequence[AliasRow],
    accounts: Sequence[Mapping[str, Any]],
    removals: Collection[tuple[str, str]],
    limit: int,
) -> list[str | None]:
    """The refusal of each claim (`TAKEN`, `LIMIT`), None for one that passes. An address two
    persons claim in the call is refused for every claim of it, so the outcome never rests on
    which came first. A claim is refused `TAKEN` when another person holds its address as an
    alias not `removed`, or another account holds it (`_holders`). Then, in claim order, a
    claim new to its person is refused `LIMIT` when the person's addresses not `removed`,
    less the (person, address) pairs `removals` names, plus the claims passed before it,
    already number `limit`."""
    claimed: dict[str, set[str]] = {}
    for c in claims:
        claimed.setdefault(c.address, set()).add(c.person.lower())
    taken = _holders(accounts, claimed)
    held: dict[str, set[str]] = {}
    for r in stored:
        if r.state != REMOVED:
            taken.setdefault(r.address, set()).add(r.person.lower())
            held.setdefault(r.person.lower(), set()).add(r.address)
    for person, address in removals:
        held.get(person.lower(), set()).discard(address.lower())
    out: list[str | None] = []
    for c in claims:
        person = c.person.lower()
        if (claimed[c.address] | taken.get(c.address, set())) - {person}:
            out.append(TAKEN)
            continue
        mine = held.setdefault(person, set())
        if c.address not in mine and len(mine) >= limit:
            out.append(LIMIT)
            continue
        mine.add(c.address)
        out.append(None)
    return out


async def check(
    org: str, claims: Sequence[AliasClaim], removals: Collection[tuple[str, str]] = ()
) -> tuple[list[AliasClaim], int]:
    """The claims that pass the claim check (`judge`), in order, and the count refused, in two
    statements however many claims. The caller holds the org's alias lease (`claim_lease`)
    from this check to its write."""
    stored, accounts = await _read_for_check(
        org, {c.address for c in claims}, {c.person for c in claims}
    )
    verdicts = judge(
        claims, stored, accounts, removals, settings.knowledge_identity_alias_max_per_person
    )
    passed = [c for c, why in zip(claims, verdicts, strict=True) if why is None]
    return passed, len(claims) - len(passed)


def refusal(why: str) -> PreconditionFailedError | ValidationError:
    """The error a one-alias claim refused `why` raises; neither names another person."""
    if why == TAKEN:
        return PreconditionFailedError(
            "another person holds this address; remove the alias from the other person first",
            reason=TAKEN,
        )
    limit = settings.knowledge_identity_alias_max_per_person
    return ValidationError(
        f"a person holds at most {limit} aliases ({ALIAS_MAX_SETTING}); remove one first",
        reason=LIMIT,
        setting=ALIAS_MAX_SETTING,
    )


# -- writes ---------------------------------------------------------------------------------


def _lease_name(org: str) -> str:
    """The org's alias lease, named by a hash of the org, so no address or org name reaches a
    lease row or key."""
    return "person-alias:" + token_id(org)


@asynccontextmanager
async def claim_lease(org: str) -> AsyncIterator[None]:
    """Hold the org's one alias lease for the block. 503 `GRANT_BUSY` when another change
    holds it past `LEASE_WAIT_S`."""
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(
                leases.cluster_lease(_lease_name(org), ttl_s=LEASE_TTL_S, wait_s=LEASE_WAIT_S)
            )
        except leases.LeaseBusy as e:
            raise GrantBusyError(BUSY, retry_after_s=BUSY_RETRY_S) from e
        yield


def _next(row: AliasRow | None, **change: Any) -> dict[str, Any]:
    """`change` applied to `row` at a version above it: under the lease no other writer
    lands between the read and this write."""
    version = max(time.time_ns(), (row.version + 1) if row else 0)
    return {**change, "version": version}


async def write(rows: Sequence[AliasRow]) -> None:
    """Store `rows`, committed before this returns: every read that names a person by an
    alias reads the rows uncached, so the next one finds the change."""
    if not rows:
        return
    values = [asdict(r) for r in rows]
    if pg.enabled():
        async with pg.transaction() as conn:
            await pg_alias_rows.upsert(conn, values)
    else:
        await get_client().insert(TABLE, values, settings=committed_insert_settings())


def _row_of(stored: Sequence[AliasRow], person: str, address: str) -> AliasRow | None:
    person = person.lower()
    return next((r for r in stored if r.person == person and r.address == address), None)


async def claim(
    org: str, person: str, address: str, *, entered_by: str = ""
) -> tuple[AliasRow, bool]:
    """Enter `address` as a pending alias of `person` (the login handle, stored lower-cased)
    for an org admin, after the claim check, under the org's alias lease; the row as stored,
    and whether this call wrote it.
    An address the person holds already, `pending` or `verified`, is left as it is, so such
    a claim takes no lease and writes no row; only a proof verifies an alias (`prove`).
    Raises the check's refusal (`refusal`) and 503 `GRANT_BUSY`."""
    person, address = person.lower(), address.lower()
    known = _row_of(await own(org, [person]), person, address)
    if known is not None:
        return known, False
    await require_fleet()
    wanted = AliasClaim(person, address, ADMIN, PENDING, entered_by)
    async with claim_lease(org):
        stored, accounts = await _read_for_check(org, {address}, {person})
        row = _row_of(stored, person, address)
        if row is not None and row.state != REMOVED:
            return row, False  # another change entered it after the read above
        limit = settings.knowledge_identity_alias_max_per_person
        why = judge([wanted], stored, accounts, (), limit)[0]
        if why is not None:
            raise refusal(why)
        stamp = _next(row, state=PENDING, origin=ADMIN, entered_by=entered_by, proved_at=None)
        new = AliasRow(org=org, person=person, address=address, **stamp)
        await write([new])
    return new, True


async def _handles(org: str, person: str) -> set[str]:
    """`person` and the login handles of the org's accounts, in any state, whose handle or
    email it is, lower-cased: whom a removal may name. Read past another replica's write."""
    name = person.lower()
    if pg.enabled():
        accounts = await pg_alias_rows.accounts(None, org, [name], any_email=True)
    else:
        with own_write_reads():
            accounts = await _accounts_in_clickhouse(get_client(), org, [name], any_email=True)
    return {name} | {
        str(a["owner_email"]).lower()
        for a in accounts
        if name in (str(a["owner_email"]).lower(), str(a["contact_email"] or "").lower())
    }


def _live_of(stored: Sequence[AliasRow], persons: Collection[str], address: str) -> AliasRow | None:
    """The alias at `address` not `removed` whose person is one of `persons` (lower-cased)."""
    return next(
        (r for r in stored if r.address == address and r.state != REMOVED and r.person in persons),
        None,
    )


async def remove(org: str, person: str, address: str) -> AliasRow | None:
    """Write `removed` over the alias at `address` of `person`, their login handle or an
    email of their account, in any state: an alias of a person deactivated since, or whose
    email is no longer verified, still comes off, so its address can go to someone else. It
    runs under the org's alias lease, so a proof that read the alias pending finds it
    removed, and keeps who entered it (the op's audit row names the remover); the row as
    stored, None when the person held no such alias."""
    address = address.lower()
    persons = await _handles(org, person)
    if _live_of(await own(org, persons), persons, address) is None:
        return None
    await require_fleet()
    async with claim_lease(org):
        row = _live_of(await _stored(org, {address}, persons), persons, address)
        if row is None:
            return None
        new = replace(row, **_next(row, state=REMOVED))
        await write([new])
    return new


async def prove(org: str, person: str, wanted: str, email: str) -> AliasRow | None:
    """Verify the pending alias `wanted` (its id) of `person`, whom the identity provider just
    vouched for as `email`, after the claim check, under the org's alias lease; the row as
    stored, None when the alias is no longer pending for the person or `email` is not its
    address (compared in any case). Raises the check's refusal and 503 `GRANT_BUSY`, leaving
    it pending."""
    mine = [r for r in await own(org, [person]) if r.alias_id == wanted]
    if not mine or mine[0].state != PENDING or mine[0].address != email.strip().lower():
        return None
    address = mine[0].address
    async with claim_lease(org):
        stored, accounts = await _read_for_check(org, {address}, {person})
        row = _row_of(stored, person, address)
        if row is None or row.state != PENDING:
            return None
        claimed = AliasClaim(row.person, address, row.origin, VERIFIED)
        limit = settings.knowledge_identity_alias_max_per_person
        why = judge([claimed], stored, accounts, (), limit)[0]
        if why is not None:
            raise refusal(why)
        new = replace(row, **_next(row, state=VERIFIED, proved_at=naive_utc_now_ms()))
        await write([new])
    return new


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies every alias row from ClickHouse into Postgres, a page at
    a time in key order from the last key copied (`boot_copies.walk`). It leaves out no
    erasure's scope: a saga still open runs `pg_person_aliases.delete` on the head when it
    resumes. It clears nothing: no build reads the ClickHouse rows under the Postgres
    authority."""

    async def page(after: str | None) -> mode_steps.Page:
        rows, last = await boot_copies.walk(ch, TABLE, ("org", "person", "address"), COLUMNS, after)
        return mode_steps.Page(lambda conn: pg_alias_rows.copy_rows(conn, rows), last)

    return mode_steps.Step(page)
