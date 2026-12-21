"""A person's email aliases on the deployment's store, through the real HTTP router in this
process: an org admin enters an alias `pending`, which admits nothing until the person
proves it (`alias_rows.prove`, as the proof's callback calls it; the browser round trip is
`tests/unit/test_alias_proof.py`'s), after which the reads that name the person
(`aliases.verified_tie`) and the mirrored reader (`reader_identity.resolve_reader`) hold it,
while the gate's grant reads keep the accounts' spellings, and a removal takes it back
everywhere. Two concurrent entries of one address store one alias. An address another
account is, or another person holds, is refused; an alias stops tying once its person is
deactivated or another account comes to hold its address; an admin of another org, and
another person of this one, are answered as for an alias nobody entered; a user erasure
leaves no alias row of the user. The file runs under each memory authority; the cases of
the Postgres authority's head (`server/auth/pg_alias_rows.py`) alone skip elsewhere."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import alias_rows, aliases, reader_identity
from server.core import pg
from server.core.ch import own_write_reads, set_query_tag
from tests.integration import _in_process
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

ISSUER = "https://idp.example"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The store client and the real operations, gates and handlers on a server that
    requires a token, in this process."""
    from fastapi import FastAPI

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    set_query_tag("test.person_aliases")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = FastAPI()
        app.include_router(http_transport.build_router())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield ch, client
    set_current_auth(None)


async def _post(client: httpx.AsyncClient, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def _account(
    ch: Any, org: str, handle: str, email: str, *, active: bool = True, password_hash: str = ""
) -> None:
    """An SSO account, active unless `active` is False: the identity provider verified its
    email. With a `password_hash`, a password account no link vouches for: its email is one
    its owner typed."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": f"home-{handle}",
                "owner_email": handle,
                "contact_email": email,
                "password_hash": password_hash,
                "description": "",
                "tags": [],
                "active": active,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def _admin(mint: Any, org: str) -> str:
    return mint(org=org, namespaces=["*"], roles=["org_admin"], subject="ops")


def _person(mint: Any, org: str, subject: str) -> str:
    """A person's own primary sign-in session."""
    return mint(
        org=org,
        namespaces=["*"],
        roles=["viewer"],
        subject=subject,
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )


async def _people(ch: Any, label: str) -> tuple[str, str, str]:
    """An org with two people, lee and kim; the org, lee's address domain and kim's email."""
    org, domain = unique_org(label), f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(ch, org, "lee", f"lee@{domain}")
    await _account(ch, org, "kim", f"kim@{domain}")
    return org, domain, f"kim@{domain}"


async def _proved(org: str, person: str, address: str) -> alias_rows.AliasRow:
    """`address` entered as `person`'s alias and proved."""
    row, _ = await alias_rows.claim(org, person, address, entered_by="ops")
    proved = await alias_rows.prove(org, person, row.alias_id, address)
    assert proved is not None and proved.state == alias_rows.VERIFIED
    return proved


async def _spellings(org: str, subject: str) -> list[str]:
    """`subject` and every spelling naming the same person, verified aliases too, read
    uncached (`aliases.verified_tie`), as another process's first read finds them."""
    return (await aliases.verified_tie(org, subject))[0]


async def test_a_verified_alias_admits_its_person_and_a_pending_one_nothing(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    ch, client = served
    org, domain, _ = await _people(ch, "alias-proof")
    old = f"Lee@Old-{domain}"
    added = await _post(
        client,
        _admin(mint_test_token, org),
        "person.alias_add",
        {"org": org, "person": f"lee@{domain}", "address": old},
    )
    assert added.status_code == 200, added.text[:500]
    answer = added.json()
    assert answer["person"] == "lee" and answer["changed"] is True
    assert (answer["alias"]["address"], answer["alias"]["state"]) == (old.lower(), "pending")
    alias_id = answer["alias"]["alias_id"]

    # Pending: no read ties it to lee, and the mirrored reader holds no such email.
    assert old.lower() not in await _spellings(org, "lee")
    assert await _spellings(org, old.lower()) == [old.lower()]
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old.lower() not in reader.emails

    # Entered again: unchanged, and still pending.
    again = await _post(
        client,
        _admin(mint_test_token, org),
        "person.alias_add",
        {"org": org, "person": "lee", "address": old.lower()},
    )
    assert again.status_code == 200 and again.json()["changed"] is False, again.text[:300]

    # Lee's own session gets a ticket for the proof, and the proof verifies it.
    ticket = await _post(
        client,
        _person(mint_test_token, org, "lee"),
        "person.alias_confirm",
        {"org": org, "alias_id": alias_id},
    )
    assert ticket.status_code == 200 and ticket.json()["ticket"], ticket.text[:300]
    proved = await alias_rows.prove(org, "lee", alias_id, old)
    assert proved is not None and proved.state == alias_rows.VERIFIED

    assert old.lower() in await _spellings(org, "lee")
    assert "lee" in await _spellings(org, old.lower())
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old.lower() in reader.emails
    assert f"old-{domain}" not in reader.domains  # an alias vouches for no domain
    via_alias = await reader_identity.resolve_reader(org, old.lower())
    assert via_alias is not None and via_alias.subject == "lee"

    removed = await _post(
        client,
        _admin(mint_test_token, org),
        "person.alias_remove",
        {"org": org, "person": "lee", "address": old},
    )
    assert removed.status_code == 200 and removed.json()["removed"] is True, removed.text[:300]
    assert old.lower() not in await _spellings(org, "lee")
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old.lower() not in reader.emails
    with own_write_reads():
        assert await alias_rows.own(org, ["lee"]) == []


async def test_two_concurrent_entries_of_one_address_store_one_alias(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """Both adds go through the org's alias lease: the second finds the first's row and
    writes none, so one answer changed something and one row is stored."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-race")
    admin = _admin(mint_test_token, org)
    body = {"org": org, "person": "lee", "address": f"lee@race-{domain}"}
    answers = await asyncio.gather(*(_post(client, admin, "person.alias_add", body) for _ in "ab"))
    assert [a.status_code for a in answers] == [200, 200], [a.text[:300] for a in answers]
    assert sorted(a.json()["changed"] for a in answers) == [False, True]
    with own_write_reads():
        assert [r.address for r in await alias_rows.own(org, ["lee"])] == [body["address"]]


async def test_a_grant_kept_under_an_address_before_its_proof_admits_the_person_nowhere(
    served: tuple[Any, httpx.AsyncClient],
) -> None:
    """The gate's two grant reads agree on an alias. A grant stored under an address before
    it became lee's verified alias stays the address's: neither the read a check takes with
    no cached map (`authz.check_authorized`) nor the cached grant map (`authz.CachedGate`)
    admits lee by it. A grant made to the address after the proof is written under lee's
    handle (`aliases.canonical_subject`) and admits lee in both."""
    from server.auth.authz import CachedGate, check_authorized
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    ch, _ = served
    org, domain, _ = await _people(ch, "alias-grant")
    old, tag = f"lee@old-{domain}", uuid.uuid4().hex[:6]
    before, after = f"before-{tag}", f"after-{tag}"
    await register_rows(ch, [_restricted(org, before), _restricted(org, after)])
    await grant_rows(ch, [_viewer(org, before, old)])
    await _proved(org, "lee", old)
    with own_write_reads():
        await grant_rows(ch, [_viewer(org, after, await aliases.canonical_subject(org, old))])
    lee = AuthInfo(
        subject="lee",
        org=org,
        namespaces=(before, after),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    for namespace, admitted in ((before, False), (after, True)):
        try:
            await check_authorized(lee, Role.VIEWER, org, namespace)
            checked = True
        except PermissionError:
            checked = False
        cached = await CachedGate(lee, org).admits(namespace, Role.VIEWER)
        assert (checked, cached) == (admitted, admitted), namespace


def _restricted(org: str, namespace: str) -> dict[str, Any]:
    """The registry row of a restricted namespace an operator holds."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    return {
        "org": org,
        "namespace": namespace,
        "owner_email": "ops",
        "description": "",
        "active": True,
        "visibility": "private",
        "classification": "restricted",
        "created_at": now,
        "updated_at": now,
    }


def _viewer(org: str, namespace: str, subject: str) -> dict[str, Any]:
    """An active viewer grant on `namespace` to `subject`, as stored."""
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": "viewer",
        "granted_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
        "granted_by": "ops",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }


async def test_an_address_another_account_is_or_another_person_holds_is_refused(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    ch, client = served
    org, domain, kims = await _people(ch, "alias-taken")
    admin = _admin(mint_test_token, org)
    # Kim's verified email, and kim's handle, are kim's.
    for address in (kims, "kim"):
        refused = await _post(
            client, admin, "person.alias_add", {"org": org, "person": "lee", "address": address}
        )
        assert refused.status_code in (409, 422), refused.text[:300]
    assert kims not in await _spellings(org, "lee")

    held = f"shared@{domain}"
    first = await _post(
        client, admin, "person.alias_add", {"org": org, "person": "kim", "address": held}
    )
    assert first.status_code == 200, first.text[:300]
    taken = await _post(
        client, admin, "person.alias_add", {"org": org, "person": "lee", "address": held}
    )
    assert taken.status_code == 409, taken.text[:300]
    assert taken.json()["detail"]["reason"] == "alias_taken"
    assert "kim" not in taken.text  # the refusal names no other person
    with own_write_reads():
        assert await alias_rows.own(org, ["lee"]) == []


async def test_person_alias_add_out_of_reach_answers_as_missing(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """Another org's admin entering an alias for this org's person is answered as for an org
    nobody uses, and nothing is stored."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-leak-add")
    other, nobody = unique_org("alias-leak-other"), unique_org("alias-leak-nobody")
    admin_b = _admin(mint_test_token, other)
    body = {"person": "lee", "address": f"lee@else-{domain}"}
    theirs = await _post(client, admin_b, "person.alias_add", {"org": org, **body})
    absent = await _post(client, admin_b, "person.alias_add", {"org": nobody, **body})
    assert theirs.status_code == absent.status_code and theirs.status_code >= 400
    assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")
    with own_write_reads():
        assert await alias_rows.own(org, ["lee"]) == []


async def test_person_alias_remove_out_of_reach_answers_as_missing(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """Another org's admin removing this org's alias is answered as for an org nobody uses,
    and the alias stays."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-leak-remove")
    address = f"lee@else-{domain}"
    await alias_rows.claim(org, "lee", address, entered_by="ops")
    other, nobody = unique_org("alias-leak-other"), unique_org("alias-leak-nobody")
    admin_b = _admin(mint_test_token, other)
    body = {"person": "lee", "address": address}
    theirs = await _post(client, admin_b, "person.alias_remove", {"org": org, **body})
    absent = await _post(client, admin_b, "person.alias_remove", {"org": nobody, **body})
    assert theirs.status_code == absent.status_code and theirs.status_code >= 400
    assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")
    with own_write_reads():
        assert [r.address for r in await alias_rows.own(org, ["lee"])] == [address]


async def test_person_alias_confirm_out_of_reach_answers_as_missing(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """Another person of the org naming lee's pending alias is answered as for an id nobody
    holds, and a person of another org as for an org nobody uses; lee's own session gets
    the ticket."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-leak-confirm")
    row, _ = await alias_rows.claim(org, "lee", f"lee@else-{domain}", entered_by="ops")
    kim = _person(mint_test_token, org, "kim")
    theirs = await _post(
        client, kim, "person.alias_confirm", {"org": org, "alias_id": row.alias_id}
    )
    absent = await _post(
        client, kim, "person.alias_confirm", {"org": org, "alias_id": uuid.uuid4().hex}
    )
    assert theirs.status_code == absent.status_code == 404, theirs.text[:300]
    assert theirs.json()["detail"] == absent.json()["detail"]
    assert "ticket" not in theirs.json()

    other, nobody = unique_org("alias-leak-other"), unique_org("alias-leak-nobody")
    elsewhere = _person(mint_test_token, other, "lee")
    theirs = await _post(
        client, elsewhere, "person.alias_confirm", {"org": org, "alias_id": row.alias_id}
    )
    absent = await _post(
        client, elsewhere, "person.alias_confirm", {"org": nobody, "alias_id": row.alias_id}
    )
    assert theirs.status_code == absent.status_code and theirs.status_code >= 400
    assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")

    own = await _post(
        client,
        _person(mint_test_token, org, "lee"),
        "person.alias_confirm",
        {"org": org, "alias_id": row.alias_id},
    )
    assert own.status_code == 200 and own.json()["ticket"], own.text[:300]


async def _erasure_rows(org: str, domain: str) -> tuple[str, str]:
    """Kim's pending alias, which lee entered as an org admin and the erasure keeps without
    lee's name, and lee's verified, pending and removed ones; kim's address and lee's
    verified one."""
    kept, _ = await alias_rows.claim(org, "kim", f"kim@else-{domain}", entered_by="Lee")
    gone = await _proved(org, "lee", f"lee@else-{domain}")
    await alias_rows.claim(org, "lee", f"lee@old-{domain}")
    await alias_rows.remove(org, "lee", f"lee@old-{domain}")
    return kept.address, gone.address


@pytest.mark.skipif(pg.enabled(), reason="ClickHouse-only: the alias rows are its table's")
async def test_a_user_erasure_leaves_no_alias_row_of_the_user(
    served: tuple[Any, httpx.AsyncClient],
) -> None:
    from server.erasure.app import saga_steps

    ch, _ = served
    org, domain, _ = await _people(ch, "alias-erasure")
    kept, gone = await _erasure_rows(org, domain)
    # Each version of the user's two rows, the removed one too, and kim's row lee entered.
    assert await dict(saga_steps.USER_STEPS)["person_aliases.delete"](org, "lee") >= 3
    with own_write_reads():
        left = await alias_rows.own(org, ["lee", "kim"])
    assert [(r.address, r.entered_by) for r in left] == [(kept, "")]
    stored = await ch.query_one(
        "SELECT count() AS n FROM loom.person_aliases"
        " WHERE org = {org:String} AND lowerUTF8(person) = 'lee'",
        params={"org": org},
    )
    assert stored is not None and stored["n"] == 0
    assert gone not in await _spellings(org, "lee")


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's alias head")
async def test_a_user_erasure_deletes_the_users_rows_of_the_postgres_head(
    served: tuple[Any, httpx.AsyncClient],
) -> None:
    from server.erasure.app import saga_steps

    ch, _ = served
    org, domain, _ = await _people(ch, "alias-erasure-pg")
    kept, gone = await _erasure_rows(org, domain)
    steps = dict(saga_steps.USER_STEPS)
    # Lee's two rows deleted, and kim's row lee entered rewritten without lee's name.
    assert await steps["pg_person_aliases.delete"](org, "lee") == 3
    # No build wrote the ClickHouse table under the Postgres authority.
    assert await steps["person_aliases.delete"](org, "lee") == 0
    left = await alias_rows.own(org, ["lee", "kim"])
    assert [(r.address, r.entered_by) for r in left] == [(kept, "")]
    remaining = await pg.fetch(
        "SELECT person FROM loom.person_aliases WHERE org = $1 AND lower(person) = 'lee'", org
    )
    assert remaining == []
    assert gone not in await _spellings(org, "lee")


async def test_a_user_erasure_leaves_another_persons_alias_at_an_email_it_only_typed(
    served: tuple[Any, httpx.AsyncClient],
) -> None:
    """mal signed up naming kim's alias as an email no provider vouched for: the claim check
    never counted it as mal's, so mal's erasure deletes no alias of kim's."""
    from server.erasure.app import saga_steps

    ch, _ = served
    org, domain, _ = await _people(ch, "alias-erasure-typed")
    typed = f"kim@else-{domain}"
    await _account(ch, org, "mal", typed, password_hash="argon2-hash")
    await _proved(org, "kim", typed)
    step = "pg_person_aliases.delete" if pg.enabled() else "person_aliases.delete"
    assert await dict(saga_steps.USER_STEPS)[step](org, "mal") == 0
    with own_write_reads():
        left = await alias_rows.own(org, ["kim"])
    assert [(r.address, r.state) for r in left] == [(typed, alias_rows.VERIFIED)]


# -- an alias that ties nobody ---------------------------------------------------------------


async def test_an_alias_of_a_deactivated_person_ties_nobody(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """A person deactivated after the proof admits by no alias, and a grant made to the
    address is written under the address, not under the departed person."""
    ch, _ = served
    org, domain, _ = await _people(ch, "alias-departed")
    old = f"lee@old-{domain}"
    await _proved(org, "lee", old)
    assert "lee" in await _spellings(org, old)
    await _account(ch, org, "lee", f"lee@{domain}", active=False)
    assert await _spellings(org, old) == [old]
    assert old not in await _spellings(org, "lee")
    with own_write_reads():
        assert await aliases.canonical_subject(org, old) == old
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is None or old not in reader.emails


async def test_an_alias_of_a_person_who_left_comes_off_and_goes_to_another(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """A person deactivated after the proof still holds the address until an admin removes
    it, naming them by their email, after which the address can be another person's."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-left")
    shared = f"team@{domain}"
    await _proved(org, "lee", shared)
    await _account(ch, org, "lee", f"lee@{domain}", active=False)
    admin = _admin(mint_test_token, org)
    to_kim = {"org": org, "person": "kim", "address": shared}
    taken = await _post(client, admin, "person.alias_add", to_kim)
    assert taken.status_code == 409, taken.text[:300]
    removed = await _post(
        client,
        admin,
        "person.alias_remove",
        {"org": org, "person": f"lee@{domain}", "address": shared},
    )
    assert removed.status_code == 200 and removed.json()["removed"] is True, removed.text[:300]
    added = await _post(client, admin, "person.alias_add", to_kim)
    assert added.status_code == 200, added.text[:300]
    assert (added.json()["person"], added.json()["alias"]["state"]) == ("kim", "pending")


async def test_an_account_that_comes_to_hold_a_verified_alias_is_never_the_person(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """An account made at the address after the proof (a sign-in at a mailbox the identity
    provider gave someone else) reads under its own spellings alone: none of the person's
    grants, and the person loses the alias's reach."""
    ch, _ = served
    org, domain, _ = await _people(ch, "alias-reassigned")
    old = f"lee@old-{domain}"
    await _proved(org, "lee", old)
    await _account(ch, org, "u-new", old)
    assert await _spellings(org, "u-new") == ["u-new", old]
    assert "lee" not in await _spellings(org, old)
    assert old not in await _spellings(org, "lee")
    with own_write_reads():
        assert await aliases.canonical_subject(org, old) == "u-new"
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old not in reader.emails


# -- the Postgres authority's head ----------------------------------------------------------


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's alias head")
async def test_an_address_linked_in_the_postgres_links_head_is_refused(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any
) -> None:
    """The claim check reads the links' head: an address linked to kim's password account
    there after the boot copies is kim's verified email, so lee cannot hold it."""
    from server.auth import sso_links

    ch, client = served
    org, domain, _ = await _people(ch, "alias-pg-linked")
    linked = f"kim@linked-{domain}"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": "work-kim",
                "owner_email": "kim",
                "contact_email": linked,
                "password_hash": "x" * 60,
                "description": "",
                "tags": [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    await sso_links.link(linked, [(org, "work-kim")], "test")
    refused = await _post(
        client,
        _admin(mint_test_token, org),
        "person.alias_add",
        {"org": org, "person": "lee", "address": linked},
    )
    assert refused.status_code == 409, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "alias_taken"
    assert await alias_rows.own(org, ["lee"]) == []


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's alias head")
async def test_a_verified_alias_is_read_from_the_postgres_head_and_a_removal_ends_it(
    served: tuple[Any, httpx.AsyncClient], mint_test_token: Any, ch_client: Any
) -> None:
    """The alias is read back from the head with no ClickHouse row, and once
    `person.alias_remove` answers, another process's first read admits by it nowhere. The
    suite's own client looks for the row: a statement of the server's on the moved table
    fails the run (`conftest._moved_tables_left_alone`)."""
    ch, client = served
    org, domain, _ = await _people(ch, "alias-pg-head")
    old = f"lee@old-{domain}"
    await _proved(org, "lee", old)
    stored = ch_client.query(
        "SELECT count() FROM loom.person_aliases WHERE org = {org:String}",
        parameters={"org": org},
    )
    assert stored.result_rows == [(0,)]
    assert old in await _spellings(org, "lee") and "lee" in await _spellings(org, old)
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old in reader.emails

    removed = await _post(
        client,
        _admin(mint_test_token, org),
        "person.alias_remove",
        {"org": org, "person": "lee", "address": old},
    )
    assert removed.status_code == 200 and removed.json()["removed"] is True, removed.text[:300]
    assert old not in await _spellings(org, "lee")
    assert await _spellings(org, old) == [old]
    reader = await reader_identity.resolve_reader(org, "lee")
    assert reader is not None and old not in reader.emails
