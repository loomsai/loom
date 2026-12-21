"""Password accounts carried over to single sign-on.

Self-signup never verifies the email it is given, so an SSO sign-in does not
reach a password account on an email match alone: whoever typed the address
first would own the real person's sign-in. It does once the account is linked
here, by its owner proving the password once from an SSO sign-in, or by an
operator vouching for the domain (`loom sso adopt`). The account keeps its
subject, grants and namespaces; no new one is made.

An org's own sign-in connection (`server.auth.org_connections`) reaches only its org's
accounts: its reads here name the org. Its links carry its issuer, and the accounts it
made carry `ORG_SSO_TAG`. Under the Postgres authority the deployment's own IdP reads
past those links and accounts, and past every row of an org with a serving connection
(`reach`), so what an org's IdP wrote never captures nor blocks another org's sign-in.
ClickHouse alone has no connections, and its reads leave nothing out (`scope`).

Under the Postgres authority the links are rows of the Postgres table
(`server.auth.pg_sso_links`, schemas/pg_migrations/120_sso_links.sql), read beside the
registry's head in one statement and copied from ClickHouse at the upgrade's boot
(`copy_step`); ClickHouse-only keeps the ClickHouse table.
"""

from __future__ import annotations

import re
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.auth import aliases, pg_sso_links
from server.core import boot_copies, governance_journal, grant_cache, mode_steps, pg, pg_registry
from server.core.ch import get_client
from server.core.versions import next_version

TABLE = "loom.sso_links"
# Marks an account an org's sign-in connection made (beside `jit.JIT_TAG`).
ORG_SSO_TAG = "org-sso"


class Scope(NamedTuple):
    """What one sign-in's ClickHouse reads of accounts and links add to their WHERE, and the
    params."""

    rows: str
    links: str
    params: dict[str, Any]


def scope(org: str, *, platform_org: str = "") -> Scope:
    """`reach` for the ClickHouse-only statements: a connection of `org` reads `org`'s
    accounts and links alone; with `org` '' the deployment's own IdP reads every org's,
    within `platform_org` alone when a sign-in under `oidc_jit_org_mode=personal` names the
    org it signs in to. ClickHouse alone has no connections, so it leaves nothing else out."""
    if org:
        return Scope(" AND org = {org:String}", " AND org = {org:String}", {"org": org})
    if not platform_org:
        return Scope("", "", {})
    within = " AND org = {platform_org:String}"
    return Scope(within, within, {"platform_org": platform_org})


async def reach(org: str, *, platform_org: str = "") -> pg_sso_links.Reach:
    """What one sign-in's Postgres reads see: a connection of `org` reads `org`'s accounts
    and links alone. With `org` '' the deployment's own IdP reads its view: no account an
    org's connection made, no link one made (an issuer neither '' nor its own), and no row
    of an org with a serving connection; within `platform_org` alone when a sign-in under
    `oidc_jit_org_mode=personal` names the org it signs in to."""
    from server.auth import org_connections

    if org:
        return pg_sso_links.Reach(org=org)
    closed = tuple(sorted(await org_connections.closed_orgs()))
    return _own_idp_view(org=platform_org, closed=closed)


def _own_idp_view(*, org: str = "", closed: tuple[str, ...] = ()) -> pg_sso_links.Reach:
    """What the deployment's own IdP reads, in `org` alone when named: no account an org's
    connection made, no link one made, and no account or link of the `closed` orgs."""
    from server.settings import settings

    own = settings.oidc_issuer.rstrip("/")
    return pg_sso_links.Reach(
        org=org, env=True, tag=ORG_SSO_TAG, closed=closed, issuers=("", own, f"{own}/")
    )


# Active password accounts naming an email and not linked to it.
_UNLINKED = f"""
    SELECT org, namespace, owner_email, contact_email, created_at, password_hash
    FROM loom.namespaces FINAL
    WHERE active = 1 AND password_hash != '' AND {{where}}{{rows}}
      AND (contact_email, org, namespace) NOT IN (
          SELECT email, org, namespace FROM {TABLE} FINAL WHERE linked = 1{{links}}
      )
    ORDER BY contact_email, org, namespace
"""


async def unlinked_accounts(
    email: str, *, org: str = "", platform_org: str = ""
) -> list[dict[str, Any]]:
    """The password accounts naming `email` that SSO does not reach yet: in `org` for its
    connection, else in the deployment IdP's view (`reach`), in `platform_org` alone
    when one is named."""
    email = email.strip().lower()
    if not email:  # accounts with no email are nobody's to link
        return []
    if pg.enabled():
        return await pg_sso_links.unlinked(email, await reach(org, platform_org=platform_org))
    seen = scope(org, platform_org=platform_org)
    return await get_client().query_all(
        _UNLINKED.format(where="contact_email = {email:String}", rows=seen.rows, links=seen.links),
        params={"email": email, **seen.params},
    )


async def unlinked_in_domain(domain: str, org: str = "") -> list[dict[str, Any]]:
    """Every password account at `domain` (in `org`, if given) no link reaches, for an
    operator's `loom sso adopt`."""
    suffix = "@" + domain.strip().lower().lstrip("@")
    if pg.enabled():
        return await pg_sso_links.unlinked_at(suffix, org)
    where = "endsWith(contact_email, {suffix:String})"
    if org:
        where += " AND org = {org:String}"
    return await get_client().query_all(
        _UNLINKED.format(where=where, rows="", links=""),
        params={"suffix": suffix, "org": org},
    )


async def reached_by_sso(emails: list[str]) -> dict[str, bool]:
    """Which of `emails` an SSO account or a link names, in every org, for `loom sso adopt`:
    each maps to True when the deployment's own IdP reaches one now, and to False when only
    orgs whose connection serves name it: that IdP reaches it again once the connection is
    turned off. Under Postgres it leaves out what an org's connection made, which that IdP
    never reaches."""
    if not emails:
        return {}
    if pg.enabled():
        from server.auth import org_connections

        closed = await org_connections.closed_orgs()
        reaches_now: dict[str, bool] = {}
        for email, org in await pg_sso_links.reached(emails, _own_idp_view()):
            reaches_now[email] = reaches_now.get(email, False) or org not in closed
        return reaches_now
    rows = await get_client().query_all(
        f"""
        SELECT contact_email AS email FROM loom.namespaces FINAL
        WHERE active = 1 AND password_hash = '' AND contact_email IN {{emails:Array(String)}}
        UNION DISTINCT
        SELECT email FROM {TABLE} FINAL
        WHERE linked = 1 AND email IN {{emails:Array(String)}}
        """,
        params={"emails": emails},
    )
    return dict.fromkeys((r["email"] for r in rows), True)


async def link(
    email: str, accounts: list[tuple[str, str]], linked_by: str, *, issuer: str = ""
) -> None:
    """Let an SSO sign-in with `email` reach each (org, namespace), and the grants
    stored under `email` admit it (the email is verified). `issuer`: the org connection's
    whose sign-in made the link; '' for the deployment's own IdP or an operator. Each org's
    verified row of the router's email-to-org index is posted first."""
    from server.auth import identity_index

    async with identity_index.bounded():
        for org in sorted({org for org, _ in accounts}):
            await identity_index.account_added(email, org, role="member", verified=True)
        await _write(email, accounts, linked_by, linked=1, issuer=issuer)


async def link_live(
    email: str, accounts: list[tuple[str, str]], linked_by: str, *, issuer: str = ""
) -> list[tuple[str, str]]:
    """`link` the accounts still active and naming `email`, each held as a
    release holds it: one released since it was found keeps no link for the
    next holder of its name. Returns those linked."""
    from server.auth.grant_claims import account_change

    async with AsyncExitStack() as held:
        for org, namespace in sorted(set(accounts)):
            await held.enter_async_context(account_change(org, namespace))
        if pg.enabled():
            stored = [a for a in accounts if not pg.unstorable(a)]  # the head holds no such name
            rows = await pg_registry.select(
                ("org", "namespace"),
                "active AND contact_email = $1 "
                "AND (org, namespace) IN (SELECT * FROM unnest($2::text[], $3::text[]))",
                email.strip().lower(),
                [org for org, _ in stored],
                [namespace for _, namespace in stored],
            )
        else:
            rows = await get_client().query_all(
                "SELECT org, namespace FROM loom.namespaces FINAL WHERE active = 1 "
                "AND contact_email = {email:String} "
                "AND (org, namespace) IN {accounts:Array(Tuple(String, String))}",
                params={"email": email.strip().lower(), "accounts": accounts},
            )
        found = {(r["org"], r["namespace"]) for r in rows}
        live = [a for a in accounts if a in found]
        await link(email, live, linked_by, issuer=issuer)
    return live


def hosted_domain(claim: object) -> str:
    """A signed DNS domain, normalized for exact permission matching."""
    if not isinstance(claim, str) or not claim or len(claim) > 253:
        return ""
    domain = claim.lower()
    labels = domain.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        return ""
    return domain


async def _passwordless(
    org: str, owner: str, email: str, names: list[str] | None = None
) -> list[str]:
    """The active passwordless accounts of `org` that `owner` holds under `email`, of
    `names` alone when given."""
    if pg.enabled():
        where = (
            f"org = $1 AND {pg_registry.exactly('owner_email', '$2')} AND contact_email = $3"
            " AND active AND password_hash = ''"
        )
        args: list[Any] = [org, owner, email]
        if names is not None:
            where += " AND namespace = ANY($4::text[])"
            args.append(names)
        rows = await pg_registry.select(("namespace",), where, *args)
    else:
        query = (
            "SELECT namespace FROM loom.namespaces FINAL WHERE org = {org:String} "
            "AND owner_email = {owner:String} AND contact_email = {email:String} "
            "AND active = 1 AND password_hash = ''"
        )
        params: dict[str, Any] = {"org": org, "owner": owner, "email": email}
        if names is not None:
            query += " AND namespace IN {names:Array(String)}"
            params["names"] = names
        rows = await get_client().query_all(query, params=params)
    return sorted({str(r["namespace"]) for r in rows})


async def attest_domain(email: str, org: str, owner: str, claims: dict[str, Any]) -> None:
    """Record verified sign-in evidence only while the same passwordless owner holds it."""
    from server.auth.grant_claims import account_change
    from server.core.ch import own_write_reads

    address = email.strip().lower()
    with own_write_reads():
        names = await _passwordless(org, owner, address)
        if not names:
            return
        async with AsyncExitStack() as held:
            for namespace in names:
                await held.enter_async_context(account_change(org, namespace))
            held_names = await _passwordless(org, owner, address, names)
            if not held_names:
                return
            issuer = claims.get("iss")
            await _write(
                email,
                [(org, namespace) for namespace in held_names],
                owner,
                linked=1,
                hosted_domain=hosted_domain(claims.get("hd")),
                issuer=issuer if isinstance(issuer, str) else "",
                ch=get_client(),
            )


async def linked(email: str) -> list[tuple[str, str]]:
    """The (org, namespace) accounts linked to `email`."""
    if pg.enabled():
        return await pg_sso_links.linked(email.strip().lower())
    rows = await get_client().query_all(
        f"SELECT org, namespace FROM {TABLE} FINAL WHERE email = {{email:String}} AND linked = 1",
        params={"email": email.strip().lower()},
    )
    return [(r["org"], r["namespace"]) for r in rows]


async def forget_account(org: str, namespace: str, by: str, *, ch: Any = None) -> None:
    """Drop every link to (org, namespace): it was released, and a next holder
    of the name is not the person who linked it."""
    if pg.enabled():
        from server.auth.authz import identity_write

        try:
            with identity_write(org):
                await pg_sso_links.forget(org, namespace, by)
        finally:
            aliases.invalidate_org(org)
        return
    ch = ch or get_client()
    rows = await ch.query_all(
        f"SELECT email FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND linked = 1",
        params={"org": org, "ns": namespace},
    )
    for r in rows:
        await _write(r["email"], [(org, namespace)], by, linked=0, ch=ch)


async def reaching(email: str, *, org: str = "", platform_org: str = "") -> list[tuple[str, str]]:
    """The active accounts SSO reaches: passwordless or linked, still naming the email; in
    `org` for its connection, else in the deployment IdP's view (`reach`), in
    `platform_org` alone when one is named."""
    email = email.strip().lower()
    if pg.enabled():
        rows = await pg_sso_links.reaching(email, await reach(org, platform_org=platform_org))
        return [(r["org"], r["namespace"]) for r in rows]
    seen = scope(org, platform_org=platform_org)
    rows = await get_client().query_all(
        f"""
        SELECT org, namespace FROM loom.namespaces FINAL
        WHERE contact_email = {{email:String}} AND active = 1{seen.rows}
          AND (password_hash = '' OR (org, namespace) IN (
              SELECT org, namespace FROM {TABLE} FINAL
              WHERE email = {{email:String}} AND linked = 1{seen.links}
          ))
        """,
        params={"email": email, **seen.params},
    )
    return [(r["org"], r["namespace"]) for r in rows]


async def unlink(email: str, accounts: list[tuple[str, str]], linked_by: str) -> None:
    """Stop SSO sign-ins with `email` reaching `accounts`, and the grants stored
    under `email` admitting them. Each org's row of the router's email-to-org index is
    lowered to unverified after."""
    from server.auth import identity_index

    await _write(email, accounts, linked_by, linked=0)
    for org in sorted({org for org, _ in accounts}):
        await identity_index.unlinked(email.strip().lower(), org)


async def _write(
    email: str,
    accounts: list[tuple[str, str]],
    by: str,
    *,
    linked: int,
    ch: Any = None,
    hosted_domain: str = "",
    issuer: str = "",
) -> None:
    """Write the link rows through `ch`; the grant watermark goes through the
    default client (`grant_cache.changed`), as every grant write's does."""
    from server.auth.authz import identity_write

    if not accounts:
        return
    orgs = sorted({org for org, _ in accounts})
    if pg.enabled():
        address = email.strip().lower()
        # Before governed_write records a narrowing that never commits.
        pg_sso_links.refuse(address, accounts, by, hosted_domain=hosted_domain, issuer=issuer)
        written = [
            {
                "email": address,
                "org": org,
                "namespace": namespace,
                "linked": bool(linked),
                "hosted_domain": hosted_domain,
                "issuer": issuer,
                "linked_by": by,
            }
            for org, namespace in accounts
        ]

        async def write_head() -> None:
            with identity_write(*orgs):
                await pg_sso_links.write(
                    address,
                    accounts,
                    by,
                    linked=bool(linked),
                    hosted_domain=hosted_domain,
                    issuer=issuer,
                )

        try:
            await governance_journal.governed_write(TABLE, written, write_head)
        finally:
            for org in orgs:
                aliases.invalidate_org(org)
        return
    ch = ch or get_client()
    # Past the email's newest link row, whichever replica's clock wrote it: under
    # FINAL a later unlink with a lower version would be lost.
    version = await next_version(ch, TABLE, {"email": email.strip().lower()})
    now = datetime.now(UTC)
    # A link verifies the account's email, which ties it to the owner's grants
    # (`server.auth.aliases`): an unlink must not leave a cached tie admitting,
    # even when its reply is lost after the row landed.
    async with AsyncExitStack() as announced:
        for org in orgs:
            await announced.enter_async_context(grant_cache.announced(org))
        try:
            rows = [
                {
                    "email": email.strip().lower(),
                    "org": org,
                    "namespace": namespace,
                    "linked": linked,
                    "hosted_domain": hosted_domain,
                    "issuer": issuer,
                    "linked_by": by,
                    "linked_at": now,
                    "version": version,
                }
                for org, namespace in accounts
            ]

            async def write() -> None:
                with identity_write(*orgs):
                    await ch.insert(TABLE, rows)

            await governance_journal.governed_write(TABLE, rows, write)
        finally:
            for org in orgs:
                aliases.invalidate_org(org)


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------

STEP = pg_sso_links.STEP


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies every link from ClickHouse into Postgres, a page at a
    time in key order from the last key copied (`boot_copies.walk`). Unlinked rows come too:
    `loom instance import` leaves a link the target ever held as the target's. It leaves out
    no erasure's scope, since no erasure step reaches a link, and it clears nothing: no
    build reads the ClickHouse rows under the Postgres authority, and they stay as the step
    found them."""

    async def page(after: str | None) -> mode_steps.Page:
        rows, last = await boot_copies.walk(
            ch, TABLE, ("email", "org", "namespace"), pg_sso_links.COLUMNS, after
        )
        return mode_steps.Page(lambda conn: pg_sso_links.copy_rows(conn, rows), last)

    return mode_steps.Step(page)


async def require_copied() -> None:
    """Under the Postgres authority, raise mode_steps.StepOpen until the upgrade's copy of
    the links has passed: a command whose statements join them would read every linked
    account's email as unverified. Nothing under ClickHouse-only."""
    if pg.enabled():
        await mode_steps.require_passed(STEP)
