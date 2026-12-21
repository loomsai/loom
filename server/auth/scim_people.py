"""Bounded active-person decisions for a cell's complete admission ancestry.

A decision is for one org (the sign-in's, the token's or the request's) and reads the
cell's SCIM users and, under the Postgres authority, that org's own (`revocation.scim_org`),
never another org's: an inactive or deleted user in either refuses. Where provisioning is
required, an email counts as provisioned by the cell's active user, or by the org's own
active user while the org holds a live SCIM token (`org_scim_tokens`): an org without one
keeps needing the cell's users, and once its tokens are all revoked its active users admit
nobody while its inactive ones still refuse.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from server.auth import (
    grant_claims,
    org_scim_tokens,
    pg_machines,
    pg_scim,
    pg_sso_links,
    revocation,
)
from server.core import cell, ch, pg, pg_grants, pg_registry
from server.core.datetimes import as_aware_utc
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.scim_tokens import tokens
from server.settings import settings

MAX_ITEMS = 1024  # not a setting: security work per complete decision
MAX_BYTES = 65536  # not a setting: input, parameters and transferred identity data
SCIM_DECISION_S = 30.0  # not a setting: even an unbounded generic read must finish here


class _Refused(Exception):
    """The complete identity graph cannot qualify within its supported size."""


def _now() -> float:
    return time.monotonic()


def _encoded(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _roots(
    subject: str, verified_email: str, also: tuple[str, ...], org: str, home: str = ""
) -> tuple[str, ...]:
    if not isinstance(also, (list, tuple)) or len(also) >= MAX_ITEMS:
        raise _Refused
    size = 0
    for value in (subject, verified_email, org, home, *also):
        if not isinstance(value, str) or len(value) > MAX_BYTES or "\x00" in value:
            raise _Refused
        size += len(value.encode())
        if size > MAX_BYTES:
            raise _Refused
    if any(not value.strip() for value in also):
        raise _Refused
    if _encoded((subject, verified_email, also, org, home)) > MAX_BYTES:
        raise _Refused
    return tuple(sorted(set(also) - {subject}))


def _decision_seconds() -> float:
    configured = float(settings.ch_timeout_read_s)
    return (
        min(SCIM_DECISION_S, configured)
        if math.isfinite(configured) and configured > 0
        else SCIM_DECISION_S
    )


def link_margin_seconds() -> int:
    """Seconds from a link's second during which a token counts as issued before it.

    One second, since a link's time and an issue time are compared in whole seconds.
    `revocation.CLOCK_SKEW_S`, for the skew between the clock that stamps an issue time
    and the one that stamps a link: two servers', and under the Postgres authority a
    server's and Postgres's, whose clock stamps a link. `grant_claims.LANDS_WITHIN_S`,
    since a link is stamped when its write starts and another process reads it once the
    write has landed, inside the bound of the account claim it is stamped under. Then
    the longest a decision read before that still answers on a process that did not
    write the link, which mints a token from that answer: `grant_cache_ttl_seconds` for
    an answer the process keeps, or the decision's own deadline for a read in flight. A
    life that is not finite keeps an answer for good: refused."""
    kept = max(float(settings.grant_cache_ttl_seconds), _decision_seconds())
    if not math.isfinite(kept):
        raise _Refused
    landed = math.ceil(grant_claims.LANDS_WITHIN_S)
    return 1 + revocation.CLOCK_SKEW_S + landed + math.ceil(kept)


def requires_provisioning() -> bool:
    return bool(settings.cell and tokens(settings.scim_token) and cell.mode() == "enforced")


async def refuses_subject(
    subject: str,
    *,
    org: str,
    verified_email: str = "",
    also: tuple[str, ...] = (),
    home: str = "",
    issued_at: int | None = None,
) -> bool:
    """Whether provisioning refuses `subject`, or one of the roots in `also`, in `org`.

    `home` is the org of the token that carries the names. In that org, and for a token
    of no one org, a name is `org`'s account of that name. In any other org a name (no
    `@`, no `sa:`) is the account `home` holds under it: `org` admits it only through one
    owner of its own active accounts that holds, verified, an address that account holds
    verified, and only while every address of both owners qualifies. An account of `org`
    that only shares the name admits no one. An address is decided by the same rule in
    every org, with the account and the SCIM users of `org`.

    `issued_at` is the issue time of that token. An org other than `home` admits a name
    only on a token issued after the newest link of the password accounts of the name's
    person in `home` and that link's margin (`_Decision.linked_since`), and refuses a
    name on a token with no issue time.

    `verified_email` is the address a sign-in, a token issue or a refresh verified for
    `subject`. Where `org` holds an account under `subject`, an active account of its
    owner must name that address: a session whose account names another is refused."""
    from server.auth import authz, login, scim

    try:
        extra = _roots(subject, verified_email, also, org, home)
    except (UnicodeError, _Refused):
        return True
    if home == org or home in cell.ORG_FREE or org in cell.ORG_FREE:
        home = ""
    if issued_at is not None and type(issued_at) is not int:  # a bool is no issue time
        return True
    email = scim.normalized(verified_email)
    required = requires_provisioning()
    if not required:
        for address in {scim.normalized(s) for s in (subject, email, *extra) if "@" in s}:
            if await scim.remembered_deactivated(address, org):
                return True
        return False
    # authz's memo reads the org at [3], the token's org at [4] and the subject last. The
    # issue time decides in another org alone: None there is a token with none.
    issued = issued_at if home else 0
    key = (
        "scim_people",
        cell.deployment_id(),
        settings.cell,
        org,
        home,
        issued,
        email,
        extra,
        subject,
    )

    async def read(primary: str) -> bool:
        seconds = _decision_seconds()
        decision = _Decision(
            org,
            primary,
            email,
            _now() + seconds,
            home=home,
            issued_at=issued_at,
            asks_address=True,
        )
        try:
            async with asyncio.timeout(seconds):
                # A short answer admits: the link-time read refuses on a row it finds.
                with ch.own_write_reads(), ch.decision_reads(), ch.query_tag("auth.scim_people"):
                    return await decision.refuses((primary, *extra))
        except _Refused:
            return True
        except Exception as e:  # an unchecked identity never admits a person
            raise login.SignInUnavailable from e

    return await authz._remembered(key, read)


# `owner`, `holder` and `contacts` on the registry's and the links' heads: a length counts
# bytes and lower() folds ASCII letters alone, as ClickHouse's do.
_OWNER = pg_registry.folded("n.owner_email")
_CONTACT = pg_registry.folded("n.contact_email")
_PG_OWNER = f"""SELECT DISTINCT
    CASE WHEN octet_length({_OWNER}) <= $3::bigint THEN {_OWNER} ELSE '' END AS owner,
    octet_length({_OWNER}) > $3::bigint AS oversized
FROM loom.namespaces AS n
WHERE n.org = $1 AND n.active
  AND ({pg_registry.equals(_OWNER, "$2")}
       OR ({pg_registry.equals(_CONTACT, "$2")} AND {pg_grants.VERIFIED_EMAIL}))
LIMIT 2"""
_PG_HOLDER = f"""SELECT DISTINCT
    CASE WHEN octet_length({_OWNER}) <= $3::bigint THEN {_OWNER} ELSE '' END AS owner,
    octet_length({_OWNER}) > $3::bigint AS oversized
FROM loom.namespaces AS n
WHERE n.org = $1 AND n.active
  AND {pg_registry.equals_any(_CONTACT, "$2::text[]")} AND {pg_grants.VERIFIED_EMAIL}
LIMIT 2"""
_WITHIN = "count(*) <= $3::bigint AND coalesce(sum(octet_length(n.contact_email)), 0) <= $4::bigint"
_PG_CONTACTS = f"""SELECT count(*) AS account_count,
    coalesce(sum(octet_length(n.contact_email)), 0) AS account_bytes,
    CASE WHEN {_WITHIN} THEN array_agg(
        CASE WHEN octet_length(n.contact_email) <= $4::bigint THEN {_CONTACT} ELSE '' END)
    END AS emails,
    CASE WHEN {_WITHIN} THEN array_agg({pg_grants.VERIFIED_EMAIL}) END AS verified
FROM loom.namespaces AS n
WHERE n.org = $1 AND {pg_registry.equals(_OWNER, "$2")} AND n.active"""


@dataclass
class _Decision:
    org: str
    primary: str
    verified_email: str
    deadline: float
    home: str = ""  # the org of the token, where it is a concrete org other than `org`
    issued_at: int | None = None  # the issue time of that token
    # Set by `refuses_subject`: the account under the primary subject must name
    # `verified_email`.
    asks_address: bool = False
    visiting: set[str] = field(default_factory=set)
    completed: set[str] = field(default_factory=set)
    emails: set[str] = field(default_factory=set)
    edges: int = 0
    accounts: int = 0
    transferred: int = 0
    # Whether the org holds a live SCIM token of its own, read once, when first needed.
    holds: bool | None = None

    def remaining(self) -> float:
        seconds = self.deadline - _now()
        if seconds <= 0:
            raise TimeoutError
        configured = ch.class_timeout_s("read")
        return min(seconds, configured) if math.isfinite(configured) and configured > 0 else seconds

    def transferred_bytes(self, count: int) -> None:
        self.transferred += count
        if self.transferred > MAX_BYTES:
            raise _Refused

    def bounded(self, params: dict[str, Any]) -> None:
        """Refuse a read whose parameters pass their supported size."""
        if _encoded(params) > MAX_BYTES:
            raise _Refused

    async def query(self, sql: str, params: dict[str, Any], *, many: bool = False) -> Any:
        self.bounded(params)
        with ch.statement_timeout(self.remaining()):
            client = ch.get_client()
            if many:
                return await client.query_all(sql, params=params)
            return await client.query_one(sql, params=params)

    async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
        """Keep the shared ancestry reader within this decision's query bounds."""
        return await self.query(sql, params)

    async def refuses(self, roots: tuple[str, ...]) -> bool:
        for root in roots:
            if not root.strip():
                return True
            stack = [(root, False)]
            while stack:
                self.remaining()
                subject, leaving = stack.pop()
                if leaving:
                    self.visiting.remove(subject)
                    self.completed.add(subject)
                    continue
                if subject in self.visiting:
                    return True
                if subject in self.completed:
                    continue
                if len(self.visiting) + len(self.completed) >= MAX_ITEMS:
                    raise _Refused
                self.visiting.add(subject)
                stack.append((subject, True))
                if subject.lower().startswith("sa:"):
                    ancestors = await self.ancestors(subject)
                    self.edges += len(ancestors)
                    if self.edges > MAX_ITEMS:
                        raise _Refused
                    stack.extend((ancestor, False) for ancestor in reversed(ancestors))
                elif await self.person_refused(subject):
                    return True
        return False

    async def ancestors(self, subject: str) -> list[str]:
        from server.auth import service_accounts

        name = subject.lower().removeprefix("sa:").partition(":")[0]
        if not name:
            raise _Refused
        if pg.enabled():
            active = await pg_machines.active(name)
        else:
            bot = await self.query(
                "SELECT active FROM loom.machine_identities FINAL WHERE name = {name:String} "
                "LIMIT 1",
                {"name": name},
            )
            active = None if bot is None else bool(bot["active"])
        if active is not None:
            if not active:
                raise _Refused
            return []
        row = await service_accounts._creator_row(
            self.home or self.org,
            subject,
            ch=self,
            max_items=MAX_ITEMS - self.edges,
            max_bytes=MAX_BYTES - self.transferred,
        )
        if row is None or row["revoked_at"] is not None:
            raise _Refused
        expires_at = row.get("expires_at")
        if expires_at is not None and as_aware_utc(expires_at).timestamp() <= time.time():
            raise _Refused
        if int(row["lineage_count"]) > MAX_ITEMS - self.edges:
            raise _Refused
        self.transferred_bytes(int(row["subject_bytes"]))
        creator = row["created_by"]
        lineage = row["lineage"]
        if any(not isinstance(s, str) or not s.strip() or "\x00" in s for s in (creator, *lineage)):
            raise _Refused
        return [creator, *lineage]

    async def account_emails(self, subject: str) -> tuple[set[str], set[str]]:
        from server.auth import scim

        folded = scim.normalized(subject)
        mandatory = {folded} if "@" in folded else set()
        witnesses = set(mandatory)
        if subject == self.primary and self.verified_email:
            mandatory.add(self.verified_email)
            witnesses.add(self.verified_email)
        if self.org not in ("", "*", "-"):
            if self.home and "@" not in folded:
                await self.elsewhere(folded, mandatory, witnesses)
            else:
                named: set[str] = set()
                owner = await self.account(self.org, folded, named, witnesses)
                # A session keeps the address it verified only while the account under
                # its subject names it; the provisioning census sets no `asks_address`.
                if self.asks_address and subject == self.primary and self.verified_email:
                    if owner is not None and self.verified_email not in named:
                        raise _Refused
                mandatory.update(named)
        self.emails.update(mandatory | witnesses)
        if len(self.emails) > MAX_ITEMS:
            raise _Refused
        return mandatory, witnesses

    async def owner(self, org: str, subject: str) -> str | None:
        params = {"org": org, "sub": subject, "bytes": MAX_BYTES - self.transferred}
        if pg.enabled():
            self.bounded(params)
            rows = await pg.fetch_rows(_PG_OWNER, org, subject, params["bytes"])
        else:
            rows = await self.query(
                f"""SELECT DISTINCT
                    if(length(lower(owner_email)) <= {{bytes:UInt32}}, lower(owner_email), '')
                        AS owner,
                    length(lower(owner_email)) > {{bytes:UInt32}} AS oversized
                FROM loom.namespaces FINAL
                WHERE org = {{org:String}} AND ifNull(active, true) = true
                  AND (lower(owner_email) = {{sub:String}}
                    OR (lower(contact_email) = {{sub:String}} AND {VERIFIED_EMAIL_SQL}))
                LIMIT 2""",
                params,
                many=True,
            )
        return self._sole_owner(rows)

    def _sole_owner(self, rows: list[dict[str, Any]]) -> str | None:
        """The owner of an owner read's rows: None with no row, refused with two rows,
        an oversized owner or an empty one."""
        if len(rows) > 1 or any(r["oversized"] for r in rows):
            raise _Refused
        if not rows:
            return None
        owner = str(rows[0]["owner"])
        if not owner:
            raise _Refused
        self.transferred_bytes(len(owner.encode()))
        return owner

    async def contacts(
        self, org: str, owner: str, mandatory: set[str], witnesses: set[str]
    ) -> None:
        from server.auth import scim

        params = {
            "org": org,
            "owner": owner,
            "items": MAX_ITEMS - self.accounts,
            "bytes": MAX_BYTES - self.transferred,
        }
        if pg.enabled():
            self.bounded(params)
            rows = await pg.fetch_rows(_PG_CONTACTS, org, owner, params["items"], params["bytes"])
            found = rows[0] if rows else {}
            row: dict[str, Any] = {
                "account_count": found.get("account_count") or 0,
                "account_bytes": found.get("account_bytes") or 0,
                "accounts": list(
                    zip(found.get("emails") or [], found.get("verified") or [], strict=True)
                ),
            }
        else:
            row = await self.query(
                f"""SELECT count() AS account_count, sum(length(contact_email)) AS account_bytes,
                    if(account_count <= {{items:UInt32}} AND account_bytes <= {{bytes:UInt32}},
                       groupArray({MAX_ITEMS + 1})((
                         if(length(contact_email) <= {{bytes:UInt32}}, lower(contact_email), ''),
                         {VERIFIED_EMAIL_SQL})), []) AS accounts
                FROM loom.namespaces FINAL
                WHERE org = {{org:String}} AND lower(owner_email) = {{owner:String}}
                  AND ifNull(active, true) = true
                LIMIT 1""",
                params,
            )
        self.accounts += int(row["account_count"])
        if self.accounts > MAX_ITEMS:
            raise _Refused
        self.transferred_bytes(int(row["account_bytes"]))
        for email, verified in row["accounts"]:
            email = scim.normalized(email)
            if email:
                mandatory.add(email)
                if verified:
                    witnesses.add(email)

    async def account(
        self, org: str, subject: str, mandatory: set[str], witnesses: set[str]
    ) -> str | None:
        """Add the addresses of the owner `org` holds under `subject`: all of them to
        `mandatory`, the verified ones and an owner that is itself an address to both.
        Returns that owner, None where `org` holds no account under `subject`."""
        owner = await self.owner(org, subject)
        if owner is not None:
            if "@" in owner:
                mandatory.add(owner)
                witnesses.add(owner)
            await self.contacts(org, owner, mandatory, witnesses)
        return owner

    async def elsewhere(self, name: str, mandatory: set[str], witnesses: set[str]) -> None:
        """A name of the token's org asked in another: the account the token's org holds
        under it, and the one owner of `self.org` that holds, verified, an address that
        account holds verified. The addresses of both are mandatory; the witnesses are
        those of the owner in `self.org`. With no such owner, on a token with no issue
        time and on one issued before the account's newest link there is no witness."""
        own: set[str] = set()
        verified: set[str] = set()
        owner = await self.account(self.home, name, own, verified)
        if owner is None or not verified:
            return
        holder = await self.holder(sorted(verified))
        if holder is None:
            return
        if self.issued_at is None or await self.linked_since(owner):
            return
        mandatory.update(own)
        if "@" in holder:
            mandatory.add(holder)
            witnesses.add(holder)
        await self.contacts(self.org, holder, mandatory, witnesses)

    async def holder(self, addresses: list[str]) -> str | None:
        """The one owner among the active accounts of `self.org` that holds one of
        `addresses` verified; None with no such owner, refused with two."""
        params = {"org": self.org, "addresses": addresses, "bytes": MAX_BYTES - self.transferred}
        if pg.enabled():
            self.bounded(params)
            rows = await pg.fetch_rows(_PG_HOLDER, self.org, addresses, params["bytes"])
        else:
            rows = await self.query(
                f"""SELECT DISTINCT
                    if(length(lower(owner_email)) <= {{bytes:UInt32}}, lower(owner_email), '')
                        AS owner,
                    length(lower(owner_email)) > {{bytes:UInt32}} AS oversized
                FROM loom.namespaces FINAL
                WHERE org = {{org:String}} AND ifNull(active, true) = true
                  AND lower(contact_email) IN {{addresses:Array(String)}}
                  AND {VERIFIED_EMAIL_SQL}
                LIMIT 2""",
                params,
                many=True,
            )
        return self._sole_owner(rows)

    async def linked_since(self, owner: str) -> bool:
        """Whether the token was issued before the newest live link of an active
        password account of `owner` in the token's org, or inside that link's margin
        (`link_margin_seconds`).

        A link changes the address an account holds verified, and a token carries no
        address, so another org admits the person only on a token issued after every
        such link. A link counts by the match that verifies its account: its address is
        the one the account names, as both are stored. A passwordless account is
        verified without a link and its rows do not count."""
        params: dict[str, Any] = {
            "org": self.home,
            "owner": owner,
            "issued": self.issued_at,
            "margin": link_margin_seconds(),
        }
        if pg.enabled():
            self.bounded(params)
            return await pg_sso_links.linked_since(**params)
        row = await self.query(
            """SELECT 1 AS newer FROM loom.sso_links FINAL
            WHERE org = {org:String} AND linked = 1
              AND toUnixTimestamp(linked_at) + {margin:UInt32} > {issued:Int64}
              AND (org, namespace, email) IN (
                  SELECT org, namespace, contact_email FROM loom.namespaces FINAL
                  WHERE org = {org:String} AND lower(owner_email) = {owner:String}
                    AND ifNull(active, true) = true AND password_hash != '')
            LIMIT 1""",
            params,
        )
        return row is not None

    async def person_refused(self, subject: str) -> bool:
        from server.auth import scim

        mandatory, witnesses = await self.account_emails(subject)
        if not witnesses:
            return True
        scope = revocation.scim_org(self.org)
        by_id = {scim.user_id(email): email for email in mandatory}
        own_ids = {scim.user_id(email, scope): email for email in mandatory} if scope else {}
        found, own_found = set(), set()
        for row in await self.scim_rows(list(by_id), scope, list(own_ids)):
            if not row["active"] or row["deleted"]:
                return True
            if row.get("org"):
                own_found.add(own_ids[row["id"]])
            else:
                found.add(by_id[row["id"]])
        missing = mandatory - found
        if missing & own_found and await self.holds_token():
            missing -= own_found
        if not missing:
            return False
        ids = [scim.user_id(email) for email in witnesses]
        own: list[str] = []
        if scope and await self.holds_token():
            own = [scim.user_id(email, scope) for email in witnesses]
        qualified = await self.qualified(ids, sorted(witnesses), sorted(missing), scope, own)
        return not missing.issubset(qualified)

    async def holds_token(self) -> bool:
        """Whether the decision's org holds a live SCIM token of its own, read once a
        decision."""
        if self.holds is None:
            self.holds = await org_scim_tokens.holds_token(revocation.scim_org(self.org))
        return self.holds

    async def scim_rows(
        self, ids: list[str], org: str = "", org_ids: Sequence[str] = ()
    ) -> list[Any]:
        """The id, `active` and `deleted` of the cell's SCIM users `ids`, and with `org` the
        org, id, `active` and `deleted` of its own users `org_ids` too."""
        if pg.enabled():
            if org:
                self.bounded({"ids": ids, "org": org, "org_ids": org_ids})
                return await pg_scim.states_in(ids, org, org_ids, 2 * MAX_ITEMS)
            self.bounded({"ids": ids})
            return await pg_scim.states(ids, MAX_ITEMS)
        rows: list[Any] = await self.query(
            """SELECT id, active, deleted FROM loom.scim_users FINAL
               WHERE id IN {ids:Array(String)} LIMIT 1024""",
            {"ids": ids},
            many=True,
        )
        return rows

    async def qualified(
        self,
        ids: list[str],
        witnesses: list[str],
        missing: list[str],
        org: str = "",
        org_ids: Sequence[str] = (),
    ) -> set[str]:
        """The addresses of `missing` among the work entries of the cell's live SCIM users
        `ids`, and of `org`'s own live users `org_ids`, whose email is one of
        `witnesses`."""
        params = {"ids": ids, "witnesses": witnesses, "missing": missing}
        if pg.enabled():
            if org_ids:
                self.bounded({**params, "org": org, "org_ids": org_ids})
                return await pg_scim.work_addresses_in(
                    ids, org, org_ids, witnesses, missing, MAX_ITEMS + 1
                )
            self.bounded(params)
            return await pg_scim.work_addresses_among(ids, witnesses, missing, MAX_ITEMS + 1)
        row = await self.query(
            """SELECT groupUniqArray(1025)(address) AS qualified FROM (
                SELECT arrayJoin(arrayIntersect(work_addresses, {missing:Array(String)})) AS address
                FROM loom.scim_users FINAL WHERE id IN {ids:Array(String)}
                  AND active = 1 AND deleted = 0 AND email IN {witnesses:Array(String)}
            ) LIMIT 1""",
            params,
        )
        return set(row["qualified"])
