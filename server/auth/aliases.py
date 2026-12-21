"""One person is one principal.

A human reaches loom under two subjects: the login token names the
account's `owner_email` (the login handle), while grants written by
operators, bootstrap scripts and invitations name the person's email — the
same row's `contact_email`. An exact-subject grant read would refuse a
person granted under one spelling when they arrive under the other, and
list the same human twice as a namespace's readers.

`subject_aliases(org, subject)` returns the subject and every spelling the
directory ties to the same account: the row whose `owner_email` is the
subject gives its `contact_email`, the row whose `contact_email` is the
subject gives its `owner_email`. Only rows whose email is verified take part
(`VERIFIED_EMAIL_SQL`): an SSO account's, or one linked to the address. A
self-signup email is unverified, so it admits nothing: a grant written under an
address before its owner signs in is not handed to whoever typed it first.
Service-account subjects (`sa:` prefix) and wildcards have no aliases. The
gate's grant map (`server.core.grant_cache`) and the `grants.list` fold
(`server.identity.store.grants`) read the same tie in SQL. Where reaching
further fails closed, an unverified pair still ties: the grant map reads it
to cap a claim, never to admit one, and a revocation (`spellings`) reaches it.

A person's verified aliases (`server.auth.alias_rows`: an address an org admin entered
and the person proved by signing in with it) name the person as a verified email does,
while the person's account is active with a verified email and no other account holds
the address. `verified_tie` and `canonical_subject` read them in the statement that reads
the accounts, from the store the accounts come from (`_verified_rows`), and the mirrored
reader holds them too (`server.auth.reader_identity`), so an access list naming one admits
the person, and a grant made to one is written under the person's login handle, even one
that is itself an email. Every read that admits by a grant ties the accounts alone
(`subject_aliases`, `aliases_of`, `verified_spellings`), as the grant map does, so a grant
stored under the address before its proof admits the person nowhere; a revocation of the
person (`verified_tie`) still reaches it.

Reads are cached per (org, subject) for `grant_cache_ttl_seconds` from the read's
start, the bound other processes see a grant change within: the auth context, the
login widening and the restricted gate each ask once per request. A change to a
row's spellings calls `invalidate`, and a link or an unlink of an email
`invalidate_org`; each clears this process's entries only.
`canonical_subject`, which picks the subject a grant is written under, reads
the directory itself.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any

from server.auth.fail_closed import note_unreadable
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.logging_config import log_value
from server.core.principals import account_address_refusal, has_aliases
from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.settings.catalog import alias_max_cap

log = logging.getLogger("loom.auth.aliases")

# (org, subject) -> the spellings tied to it, kept grant_cache_ttl_seconds from read start.
_CACHE: TtlCache[tuple[str, str], tuple[str, ...]] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.aliases", maxsize=10_000
)
# Bumped by each invalidation of an org: a read in flight across one is not kept.
_GENERATION: dict[str, int] = {}


def lowered(subjects: Iterable[str]) -> list[str]:
    """`subjects` in lower case, in order and once each: a stored subject matches a
    person's spelling in any case."""
    return list(dict.fromkeys(s.lower() for s in subjects))


async def subject_aliases(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`subject` first, then the other spelling(s) the directory ties to it;
    the subject alone when the read fails or nothing is tied to it."""
    try:
        return await aliases_of(org, subject, ch=ch)
    except Exception:
        log.warning(
            "aliases: lookup failed for %s in %s; subject stands alone",
            log_value(repr(subject)),
            log_value(repr(org)),
            exc_info=True,
        )
        note_unreadable()
        return [subject]


async def aliases_of(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`subject_aliases`, cached the same way, raising when the directory cannot be read:
    for a caller that must not take a failed read for a subject nothing is tied to."""
    if not has_aliases(subject):
        return [subject] if subject else []
    key = (org, subject)
    hit = _CACHE.get(key)
    if hit is not None:
        return list(hit)
    started = time.monotonic()
    generation = _GENERATION.get(org, 0)
    out = await read_aliases(org, subject, ch)
    if _GENERATION.get(org, 0) == generation:  # else the directory changed while it ran
        _CACHE.put(key, tuple(out), started=started)
    return out


# The accounts one subject's tie reads: its handle's, and those whose verified email it is.
TIE_ROWS = 8  # not a setting: a bound on what one subject matches, not a policy


async def _rows(
    org: str,
    subject: str,
    ch: object | None,
    *,
    verified: bool = True,
    conn: Any = None,
    with_aliases: bool = False,
) -> list[dict[str, Any]]:
    """The accounts tying `subject` to another spelling, matched in any case:
    by a verified email only, unless `verified` is False. Under Postgres from the
    registry's and the links' heads, on `conn` when a Postgres transaction passes one.
    With `with_aliases`, the same statement answers the verified aliases at `subject`'s
    address, of `subject`, or of a person those accounts are, from the store the accounts
    come from, each with `alias` set (`owner_email` its person, `contact_email` its
    address): an alias ties only once `alias_rows.admitted` keeps it."""
    from server.core import pg

    if pg.enabled():
        rows = await _rows_in_postgres(
            org, subject, verified=verified, conn=conn, with_aliases=with_aliases
        )
    else:
        rows = await _rows_in_clickhouse(
            org, subject, ch, verified=verified, with_aliases=with_aliases
        )
    # A stored address that spells another subject ties nothing: it is that principal's name.
    return [
        r for r in rows if not account_address_refusal(str(r.get("contact_email") or "").strip())
    ]


async def _rows_in_clickhouse(
    org: str, subject: str, ch: object | None, *, verified: bool, with_aliases: bool = False
) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    client = ch or get_client()
    only_verified = f"AND {VERIFIED_EMAIL_SQL}" if verified else ""
    tie = f"""
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND ifNull(active, true) = true
          AND contact_email != '' {only_verified}
          AND (lower({{sub:String}}) = lower(owner_email)
               OR lower({{sub:String}}) = lower(contact_email))"""
    params: dict[str, Any] = {"org": org, "sub": subject}
    if not with_aliases:
        sql = f"SELECT owner_email, contact_email {tie} LIMIT {TIE_ROWS}"
    else:
        # The alias rows keep person and address lower-cased. After a bare UNION ALL the
        # LIMIT binds the alias branch: each person read holds at most the setting's bound.
        sql = f"""
        SELECT owner_email, contact_email, 0 AS alias {tie} LIMIT {TIE_ROWS}
        UNION ALL
        SELECT person, address, 1 FROM loom.person_aliases FINAL
        WHERE org = {{org:String}} AND state = 'verified'
          AND (address = {{low:String}} OR person = {{low:String}}
               OR person IN (SELECT lowerUTF8(owner_email) {tie}))
        LIMIT {{limit:UInt32}}
        """
        params |= {"low": subject.lower(), "limit": _alias_limit()}
    rows: list[dict[str, Any]] = await client.query_all(sql, params=params)  # type: ignore[attr-defined]
    return rows


async def _rows_in_postgres(
    org: str, subject: str, *, verified: bool, conn: Any = None, with_aliases: bool = False
) -> list[dict[str, Any]]:
    from server.auth import pg_alias_rows
    from server.core import mode_steps, pg, pg_grants
    from server.core.pg_registry import equals, folded

    only_verified = f"AND {pg_grants.VERIFIED_EMAIL}" if verified else ""
    tie = (
        "SELECT n.owner_email, n.contact_email FROM loom.namespaces AS n"
        f" WHERE n.org = $1 AND n.active AND n.contact_email <> '' {only_verified}"
        f" AND ({equals(folded('n.owner_email'), folded('$2::text'))}"
        f" OR {equals(folded('n.contact_email'), folded('$2::text'))}) LIMIT {TIE_ROWS}"
    )
    if pg.unstorable((org, subject)):
        return []
    fetch = conn.fetch if conn is not None else pg.fetch
    if not with_aliases:
        return [dict(r) for r in await fetch(tie, org, subject)]
    await mode_steps.ready(pg_alias_rows.STEP)
    sql = (
        f"WITH tie AS ({tie}) SELECT owner_email, contact_email, false AS alias FROM tie"
        " UNION ALL (SELECT a.person, a.address, true FROM loom.person_aliases AS a"
        " WHERE a.org = $1 AND a.state = 'verified' AND (a.address = $3 OR a.person = $3"
        f" OR a.person IN (SELECT {folded('owner_email')} FROM tie)) LIMIT $4)"
    )
    rows = [dict(r) for r in await fetch(sql, org, subject, subject.lower(), _alias_limit())]
    # `folded` lowers ASCII letters alone, as the tie matches, while a row keeps its person
    # as `str.lower()` lowers the handle: a handle with a capital beyond ASCII is read so.
    wide = sorted(
        {
            str(r["owner_email"]).lower()
            for r in rows
            if not r["alias"] and any(not c.isascii() and c.lower() != c for c in r["owner_email"])
        }
    )
    if wide:
        found = await pg_alias_rows.verified_for(org, wide, len(wide) * alias_max_cap())
        rows += [
            {"owner_email": r["person"], "contact_email": r["address"], "alias": True}
            for r in found
        ]
    return rows


def _alias_limit() -> int:
    """The verified aliases one tie can read: those of each account's person, of the
    subject and at its address, each holding at most the setting's upper bound."""
    return (TIE_ROWS + 1) * alias_max_cap()


async def read_aliases(org: str, subject: str, ch: object | None) -> list[str]:
    """`subject` and the spellings a verified email ties to it, read uncached;
    raises when the directory cannot be read (`subject_aliases` caches, and
    answers the subject alone on a failed read)."""
    return _tied(subject, await _rows(org, subject, ch))


def _tied(subject: str, rows: list[dict[str, Any]]) -> list[str]:
    out = [subject]
    for r in rows:
        for spelling in (str(r.get("owner_email") or ""), str(r.get("contact_email") or "")):
            if spelling and spelling.lower() not in {s.lower() for s in out}:
                out.append(spelling)
    return out


def invalidate(org: str, subjects: Iterable[str]) -> None:
    """Drop the cached reads of `org` that asked about, or found, one of
    `subjects`: a row naming them changed."""
    lowered = {s.lower() for s in subjects if s}
    _GENERATION[org] = _GENERATION.get(org, 0) + 1
    _CACHE.pop_where(
        lambda key, spellings: (
            key[0] == org and bool(lowered & {s.lower() for s in (key[1], *spellings)})
        )
    )


def invalidate_org(org: str) -> None:
    """Drop every cached read of `org`: a link or an unlink changed which of
    its accounts' emails are verified, and a link's owner may not be among
    the spellings a cached read found."""
    _GENERATION[org] = _GENERATION.get(org, 0) + 1
    _CACHE.pop_where(lambda key, _: key[0] == org)


async def spellings(
    org: str, subject: str, *, ch: object | None = None, conn: Any = None
) -> list[str]:
    """Every spelling of `subject` a change keyed by exact spelling must reach
    (a revocation): itself, an email's lower case, and each spelling the
    directory ties to it, as stored, an unverified email too: a revocation
    reaching further fails closed. Read uncached, as a decision statement (a short
    read leaves a spelling unreached), and raising when the directory cannot be
    read: never guess. Under Postgres a caller inside a transaction passes its
    connection (`conn`), so the read waits for no second pooled connection."""
    from server.core.ch import decision_reads, own_write_reads

    if not subject:
        return []
    out = [subject]
    if "@" in subject and subject.lower() != subject:
        out.append(subject.lower())  # how the directory keeps an address
    if not has_aliases(subject):
        return out
    with own_write_reads(), decision_reads():
        rows = await _rows(org, subject, ch, verified=False, conn=conn)
    for r in rows:
        for spelling in (str(r.get("owner_email") or ""), str(r.get("contact_email") or "")):
            if spelling and spelling not in out:
                out.append(spelling)
    return out


async def canonical_subject(org: str, subject: str, *, ch: object | None = None) -> str:
    """The login handle for a human spelling (the row's `owner_email`), so a
    new grant is written under the one subject every read folds onto; the
    spelling as given when the directory ties no verified account to it. A verified
    alias's address gives its person's handle even when that handle is itself an email:
    the gate's grant map reads no alias, so a grant kept under the address would admit
    nobody. Read uncached, so a link or release another process just made cannot strand
    the grant; a failed read raises rather than guess."""
    if "@" not in subject:
        return subject
    rows, held = await _verified_rows(org, subject, ch)
    return _alias_holder(subject, held) or next(
        (s for s in _tied(subject, rows + held) if "@" not in s), subject
    )


async def alias_holder(org: str, address: str, *, ch: object | None = None) -> str | None:
    """The login handle, as the account stores it, of the person holding `address` as a
    verified alias that ties them (`_verified_rows`); None when nobody does. Read past
    another process's write; raises when the directory cannot be read."""
    return _alias_holder(address, (await _verified_rows(org, address, ch))[1])


def _alias_holder(address: str, held: list[dict[str, Any]]) -> str | None:
    lowered = address.lower()
    return next((str(r["owner_email"]) for r in held if r["contact_email"] == lowered), None)


async def login_handle(org: str, subject: str, *, ch: object | None = None) -> str | None:
    """The login handle (`owner_email`) of the one account a verified email ties
    `subject` to, else `subject`; None when two accounts do. Lower-cased, so one person's
    tokens count once whatever their case. Read uncached; a failed read raises."""
    if "@" not in subject:
        return subject.lower()
    from server.core.ch import own_write_reads

    # A tie just made must count: one person read as two askers weakens the threshold.
    with own_write_reads():
        rows = await _rows(org, subject, ch)
    handles = {str(r["owner_email"]).lower() for r in rows if r.get("owner_email")}
    if len(handles) > 1:
        return None
    return next(iter(handles), subject.lower())


async def verified_spellings(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`read_aliases` read past a link or release another process just made: the
    subject alone when it has no aliases. Raises when the directory cannot be read."""
    return (await verified_tie(org, subject, ch=ch, with_aliases=False))[0]


async def verified_owner(org: str, subject: str, *, ch: object | None = None) -> str | None:
    """The login handle (`owner_email`), as stored, of the active account `subject` is by
    its handle or its verified email: one that is no email first, as `canonical_subject`
    picks, then the first in sort order; None when none is. Read past a link another
    process just made; raises when the directory cannot be read."""
    from server.core.ch import own_write_reads

    with own_write_reads():
        rows = await _rows(org, subject, ch)
    owners = (str(r["owner_email"]) for r in rows if r.get("owner_email"))
    return min(owners, key=lambda o: ("@" in o, o), default=None)


async def verified_tie(
    org: str, subject: str, *, ch: object | None = None, with_aliases: bool = True
) -> tuple[list[str], bool]:
    """`subject` and every spelling naming the same person, the verified aliases too
    (`_verified_rows`) unless `with_aliases` is False, and whether an active account is
    `subject` by its handle or its verified email (a login handle that is itself an email
    counts), or a person holds it as a verified alias. Read past a link or release another
    process just made; raises when the directory cannot be read."""
    rows, held = await _verified_rows(org, subject, ch, with_aliases=with_aliases)
    return _tied(subject, rows + held), bool(rows or held)


async def _verified_rows(
    org: str, subject: str, ch: object | None, *, with_aliases: bool = True
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The accounts a verified email ties `subject` to, and, with `with_aliases`, the
    verified aliases at its address, of it, or of a person those accounts are that tie
    their person (`alias_rows.admitted`), as account rows (`owner_email` the handle as the
    account stores it, `contact_email` the address): one statement, and a second only when
    it finds an alias. Decision statements, read past a link or release another process
    just made; none for a subject with no aliases. Raises when the directory cannot be
    read."""
    from server.auth import alias_rows
    from server.core.ch import decision_reads, get_client, own_write_reads

    if not has_aliases(subject):
        return [], []
    with own_write_reads(), decision_reads():
        rows = await _rows(org, subject, ch, with_aliases=with_aliases)
        found = list(
            dict.fromkeys(
                (str(r["owner_email"]), str(r["contact_email"])) for r in rows if r.get("alias")
            )
        )
        kept = await alias_rows.admitted(org, found, ch or get_client())
    accounts = [r for r in rows if not r.get("alias")]
    return accounts, [{"owner_email": kept[p], "contact_email": p[1]} for p in found if p in kept]


# `held_by_loom_principal`'s account and grant branches under the ClickHouse authority.
_CH_HEADS_HELD = f"""
            SELECT 1 FROM loom.namespaces FINAL
            WHERE org = {{org:String}}
              AND (lowerUTF8(owner_email) = {{e:String}}
                   OR (contact_email != '' AND lowerUTF8(contact_email) = {{e:String}}
                       AND {VERIFIED_EMAIL_SQL}))
            UNION ALL
            SELECT 1 FROM loom.namespace_grants FINAL
            WHERE org = {{org:String}} AND lowerUTF8(subject) = {{e:String}}
            UNION ALL"""


async def held_by_loom_principal(org: str, email: str, *, ch: object | None = None) -> bool:
    """Whether `email` names a Loom principal of `org`: an account whose login handle it is
    (verified or not, with or without a contact email, active or not), an account whose
    verified contact email it is, a grant written under it (any status, revoked
    included), or a ledger row of kind `request`, in either stream, whose subject it is
    with no `impersonated_by`: a bearer acting as itself, which an operator-minted user
    token with no grant and no account row leaves. A trusted caller acting for someone
    sets `impersonated_by` on every request row, so a person it only named never counts;
    a row of another kind (a deferred verdict) does not record it, so only request rows
    are read.

    A person erasure keeps every receipt and ledger row that names a Loom principal for a
    user erasure, so a doubt answers true: a departed user keeps a Loom user id. Each
    column is folded with `lowerUTF8` and compared with `email.lower()`, the fold the
    erasure predicates give the person's spellings. One statement, read uncached past
    other replicas' writes; under the Postgres authority the grants and the accounts with
    their links are read from their heads first (`pg_grants.subject_held`,
    `_account_held`), and the statement reads the ledger alone. Raises when any of it
    cannot be read, or before the grants' or the links' copy has passed."""
    from server.core import pg, pg_grants
    from server.core.ch import class_timeout_s, get_client, own_write_reads, statement_timeout
    from server.core.event_source import ALL_EVENTS

    e = email.lower()
    heads = _CH_HEADS_HELD
    if pg.enabled():
        # The ClickHouse grants and links stopped at their copies: a later one is the head's.
        if await pg_grants.subject_held(org, e) or await _account_held(org, e):
            return True
        heads = ""
    client = ch or get_client()
    # The outer SELECT carries the LIMIT: after a bare UNION ALL it binds its last branch.
    sql = f"""
        SELECT 1 AS held FROM ({heads}
            SELECT 1 FROM {ALL_EVENTS}
            WHERE org = {{org:String}} AND kind = 'request'
              AND lowerUTF8(subject) = {{e:String}} AND impersonated_by = ''
        )
        LIMIT 1
        """
    # No sort key orders the ledger by subject, so a false answer reads the org's whole
    # ledger: the DDL class's deadline, as an erasure's whole-org count takes.
    with own_write_reads(), statement_timeout(class_timeout_s("ddl")):
        rows = await client.query_all(sql, params={"org": org, "e": e})  # type: ignore[attr-defined]
    return bool(rows)


async def _account_held(org: str, lowered: str) -> bool:
    """`held_by_loom_principal`'s account branch on the registry's and the links' heads: an
    account of `org` whose handle, or whose verified contact email, is `lowered` in any
    case, folded as `str.lower()` folds it (`folded_or_wide`). Refuses until the links' copy
    has passed: a command run beside a booting server would find no link."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants
    from server.core.pg_registry import folded_or_wide

    await mode_steps.ready(pg_sso_links.STEP)
    rows = await pg.fetch_rows(
        f"SELECT n.owner_email, n.contact_email, {pg_grants.VERIFIED_EMAIL} AS verified"
        " FROM loom.namespaces AS n WHERE n.org = $1"
        f" AND ({folded_or_wide('n.owner_email', '$2')}"
        f" OR (n.contact_email <> '' AND {folded_or_wide('n.contact_email', '$2')}))",
        org,
        lowered,
    )
    return any(
        str(r["owner_email"]).lower() == lowered
        or (r["verified"] and str(r["contact_email"]).lower() == lowered)
        for r in rows
    )


__all__ = [
    "alias_holder",
    "aliases_of",
    "canonical_subject",
    "held_by_loom_principal",
    "invalidate",
    "invalidate_org",
    "login_handle",
    "read_aliases",
    "spellings",
    "subject_aliases",
    "verified_owner",
    "verified_spellings",
    "verified_tie",
]
