"""An account's email is another spelling of its owner only once it is verified, on
clickhouse-local against the real tables: an SSO account's (no password; the identity
provider vouched for it), or a password account linked to it in `loom.sso_links`. A
self-signup email is unverified, so whoever typed someone else's address first holds
none of the grants written under it: not at the gate, not in the alias reads, not in
`grants.list`'s fold."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.auth import aliases, sso_links
from server.core import grant_cache
from server.identity.store import grants
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.claim_cap,  # the grant map reads real rows here
]

ORG = "acme"


def _account(namespace: str, email: str, password_hash: str, active: int = 1) -> str:
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', '{namespace}', '{namespace}', '{email}', '{password_hash}', {active},"
        " now(), now())"
    )


def _grant(namespace: str, subject: str) -> str:
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, version) VALUES"
        f" ('{ORG}', '{namespace}', '{subject}', 'writer', 'active', now(), 'admin', 1)"
    )


SETUP = (
    ddl("namespaces"),
    ddl("sso_links"),
    ddl("person_aliases"),
    ddl("namespace_grants"),
    # Self-signed up under another person's address: unverified.
    _account("mallory", "bob@corp.example", "argon2-hash"),
    # An SSO account: the identity provider verified its email.
    _account("u-carol", "carol@corp.example", ""),
    # Their personal namespaces: an owner's second row, naming no email.
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,"
    f" active, created_at, updated_at) VALUES ('{ORG}', 'personal-u-carol', 'u-carol', '', '',"
    f" 1, now(), now()), ('{ORG}', 'personal-dave', 'dave', '', '', 1, now(), now())",
    # A password account linked to its email.
    _account("dave", "dave@corp.example", "argon2-hash"),
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    f" VALUES ('dave@corp.example', '{ORG}', 'dave', 1, 'op', now(), 1)",
    # A password account linked to its email, then unlinked: unverified again.
    _account("erin", "erin@corp.example", "argon2-hash"),
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    f" VALUES ('erin@corp.example', '{ORG}', 'erin', 1, 'op', now(), 1),"
    f" ('erin@corp.example', '{ORG}', 'erin', 0, 'op', now(), 2)",
    # A deactivated SSO account.
    _account("u-frank", "frank@corp.example", "", active=0),
    # Each address granted before its person signed in, and each handle on team-x.
    *(
        _grant(ns, f"{who}@corp.example")
        for ns in ("team-x", "team-y")
        for who in ("bob", "carol", "dave")
    ),
    *(_grant("team-y", f"{who}@corp.example") for who in ("erin", "frank")),
    *(_grant("team-x", handle) for handle in ("mallory", "u-carol", "dave")),
    _grant("team-z", "mallory"),
    # Granted under the address as typed, before the account was linked.
    _grant("team-w", "Dave@Corp.example"),
    # Carol's address, verified as u-carol's, typed by a self-signup account too,
    # which holds a grant of its own on team-u, where Carol holds none.
    _account("mallory3", "carol@corp.example", "argon2-hash"),
    _grant("team-u", "mallory3"),
    # On team-v the address's own row was revoked, and mallory holds one of her own.
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_at,"
    f" granted_by, revoked_at, version) VALUES ('{ORG}', 'team-v', 'bob@corp.example',"
    " 'writer', 'active', now(), 'admin', now(), 1)",
    _grant("team-v", "mallory"),
)


# An SSO account whose login handle is its address.
_GINA = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
    " password_hash, active, created_at, updated_at) VALUES"
    f" ('{ORG}', 'gina', 'gina@corp.example', 'gina@corp.example', '', 1, now(), now())"
)


class _CH(LocalCH):
    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture(autouse=True)
def _no_cached_aliases() -> Iterator[None]:
    aliases._CACHE.clear()
    yield
    aliases._CACHE.clear()


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH(*SETUP)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "spellings"),
    [
        ("mallory", ["mallory"]),
        ("bob@corp.example", ["bob@corp.example"]),
        ("u-carol", ["u-carol", "carol@corp.example"]),
        ("dave", ["dave", "dave@corp.example"]),
        ("erin", ["erin"]),
        ("u-frank", ["u-frank"]),  # deactivated: no spelling admits
    ],
)
async def test_only_a_verified_email_is_a_spelling(
    ch: _CH, subject: str, spellings: list[str]
) -> None:
    assert await aliases.read_aliases(ORG, subject, ch) == spellings


@pytest.mark.asyncio
async def test_a_revocation_still_reaches_an_unverified_email(ch: _CH) -> None:
    # Reaching further fails closed: revoking the address ends the account it signs in to.
    assert await aliases.spellings(ORG, "bob@corp.example") == ["bob@corp.example", "mallory"]
    assert await aliases.spellings(ORG, "mallory") == ["mallory", "bob@corp.example"]


@pytest.mark.asyncio
async def test_a_grant_to_the_address_is_written_under_it_until_it_is_verified(ch: _CH) -> None:
    assert await aliases.canonical_subject(ORG, "bob@corp.example", ch=ch) == "bob@corp.example"
    assert await aliases.canonical_subject(ORG, "carol@corp.example", ch=ch) == "u-carol"
    assert await aliases.canonical_subject(ORG, "dave@corp.example", ch=ch) == "dave"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "ranks"),
    [
        # The address's grants cap a claim there (one in a token minted
        # before this read), never admit one.
        ("mallory", {"team-x": 2, "team-y": 0, "team-z": 2, "team-v": 2}),
        # Nor does the squatter's own grant admit the address.
        ("bob@corp.example", {"team-x": 2, "team-y": 2, "team-z": 0, "team-v": 0}),
        ("u-carol", {"team-x": 2, "team-y": 2}),
        ("dave", {"team-x": 2, "team-y": 2, "team-w": 2}),  # team-w: in any case
        ("erin", {"team-y": 0}),  # unlinked
        ("u-frank", {"team-y": 0}),  # deactivated
    ],
)
async def test_the_gate_admits_a_grant_under_a_verified_email_only(
    ch: _CH, subject: str, ranks: dict[str, int]
) -> None:
    assert (await grant_cache._read(ORG, subject)).ranks == ranks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "held", "unheld"),
    [
        ("mallory", {"mallory"}, {"bob@corp.example"}),  # its own email, unverified
        ("bob@corp.example", {"bob@corp.example"}, {"mallory"}),  # typed by a squatter
        # Verified as u-carol's, and typed by mallory3 too.
        ("carol@corp.example", {"carol@corp.example", "u-carol"}, {"mallory3"}),
        ("u-carol", {"u-carol", "carol@corp.example"}, set()),
        ("dave", {"dave", "dave@corp.example"}, set()),  # linked
        ("erin", {"erin"}, {"erin@corp.example"}),  # unlinked
        ("u-frank", {"u-frank"}, {"frank@corp.example"}),  # deactivated
    ],
)
async def test_the_grant_read_holds_the_subject_first_and_verified_pairs_only(
    ch: _CH, subject: str, held: set[str], unheld: set[str]
) -> None:
    """What the acted-for check reads: `held` starts with the subject and carries only
    verified, active pairs; an unverified one is only in `spellings`."""
    got = await grant_cache._read(ORG, subject)
    assert got.held[0] == subject
    assert set(got.held) == held
    assert unheld <= got.spellings and not unheld & set(got.held)


# The revocation key of the end user `user:u-1@acme.example` of another org, and the
# subject of a personal token named `ci@corp.example`.
_USER_KEY = "globex/user:u-1@acme.example"
_TOKEN = "sa:ci@corp.example-0a1b2c"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [_USER_KEY, _TOKEN])
async def test_a_stored_address_that_spells_a_subject_key_is_no_spelling(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """An SSO account's stored address that spells an end user's revocation key or a
    service account's subject is left out by the alias reads and by the spellings the
    grant read holds."""
    client = _CH(*SETUP, _account("u-rae", key, ""), _grant("team-x", key))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    assert await aliases.verified_spellings(ORG, "u-rae") == ["u-rae"]
    assert await aliases.spellings(ORG, "u-rae") == ["u-rae"]
    assert await aliases.spellings(ORG, key) == [key]
    assert await aliases.verified_owner(ORG, key) is None
    got = await grant_cache._read(ORG, "u-rae")
    assert got.held[0] == "u-rae" and set(got.held) == {"u-rae"}
    # The ranks and the spellings an invalidation reads are as the statement answers.
    assert got.ranks == {"team-x": 2} and key in got.spellings
    # An address that spells no key ties its owner in both reads.
    assert await aliases.verified_spellings(ORG, "u-carol") == ["u-carol", "carol@corp.example"]
    assert set((await grant_cache._read(ORG, "u-carol")).held) == {"u-carol", "carol@corp.example"}


def test_the_sso_pages_statement_finds_the_addresses_the_rule_refuses() -> None:
    """The statement the SSO page gives an operator finds exactly the stored addresses
    the rule the readers apply refuses."""
    import re

    from server.core.principals import account_address_refusal
    from tests.unit.clickhouse_local import run

    page = (Path(__file__).resolve().parents[2] / "docs/operations/sso.md").read_text()
    blocks = [b for b in re.findall(r"```sql\n(.*?)```", page, re.S) if "splitByChar('/'" in b]
    assert len(blocks) == 1, "the page holds one statement that finds these addresses"
    stored = [
        "lee@corp.example",
        "first/last@corp.example",
        "everyone@corp.example",
        "users:lee@corp.example",
        _USER_KEY,
        "Globex/User:u-1@acme.example",
        "user:u-1@acme.example",
        "USER:u-1@acme.example",
        "a/group:eng@x.example",
        "Group:eng@x.example",
        "agent:x@y.example",
        "a/b/agent:x@y.example",
        "lee\x00@corp.example",
        "lee@corp.example/everyone",
        "lee@corp.example/Everyone",
        _TOKEN,
        "SA:ci@corp.example-0a1b2c",
        "acme/sa:ci@corp.example",
        "sam:ci@corp.example",
    ]
    # Every second account has a password: the link takes it, and a release the others.
    accounts = [
        _account(f"u-{i}", address.replace("\x00", "\\0"), "argon2-hash" if i % 2 else "")
        for i, address in enumerate(stored)
    ]
    rows = run([ddl("namespaces"), *accounts], blocks[0].strip().rstrip(";"))
    found = {str(r["contact_email"]) for r in rows}
    assert found == {address for address in stored if account_address_refusal(address)}
    assert len(found) == 13
    assert {(r["org"], r["owner_email"], int(r["has_password"])) for r in rows} == {
        (ORG, f"u-{i}", i % 2) for i, address in enumerate(stored) if address in found
    }


@pytest.mark.asyncio
async def test_a_link_or_an_unlink_drops_the_cached_ties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = KeptCH(tmp_path, *SETUP, ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(sso_links, "get_client", lambda: kept)
    assert await aliases.subject_aliases(ORG, "dave", ch=kept) == ["dave", "dave@corp.example"]
    assert await aliases.subject_aliases(ORG, "erin", ch=kept) == ["erin"]

    await sso_links.unlink("dave@corp.example", [(ORG, "dave")], "op")
    await sso_links.link("erin@corp.example", [(ORG, "erin")], "op")

    # Read again, not from the cache: the unlink unties, the link ties.
    assert await aliases.subject_aliases(ORG, "dave", ch=kept) == ["dave"]
    assert await aliases.subject_aliases(ORG, "erin", ch=kept) == ["erin", "erin@corp.example"]
    # And every other process drops the org's grant maps at its next poll.
    marks = await kept.query_all(
        "SELECT sum(changes) AS n FROM loom.acl_versions WHERE org = {org:String}",
        {"org": ORG},
    )
    assert marks[0]["n"] == 2


class _LostReply(KeptCH):
    """Writes a link row, then loses the reply."""

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        await super().insert(table, rows, settings)
        if table == "loom.sso_links":
            raise TimeoutError("reply lost")


@pytest.mark.asyncio
async def test_an_unlink_whose_reply_is_lost_still_drops_the_cached_ties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _LostReply(tmp_path, *SETUP, ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(sso_links, "get_client", lambda: kept)
    assert await aliases.subject_aliases(ORG, "dave", ch=kept) == ["dave", "dave@corp.example"]

    with pytest.raises(TimeoutError):
        await sso_links.unlink("dave@corp.example", [(ORG, "dave")], "op")

    assert (ORG, "dave") not in aliases._CACHE
    assert await aliases.subject_aliases(ORG, "dave", ch=kept) == ["dave"]
    marks = await kept.query_all(
        "SELECT sum(changes) AS n FROM loom.acl_versions WHERE org = {org:String}",
        {"org": ORG},
    )
    assert marks[0]["n"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "held"),
    [
        ("bob@corp.example", False),  # named by mallory only, unverified
        ("carol@corp.example", True),  # u-carol's verified email
        ("Gina@Corp.example", True),  # an SSO account whose handle is the address
        ("frank@corp.example", False),  # its SSO account is deactivated
    ],
)
async def test_an_address_is_held_by_a_verified_account_or_a_handle_that_is_it(
    monkeypatch: pytest.MonkeyPatch, address: str, held: bool
) -> None:
    client = _CH(*SETUP, _GINA)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    assert (await aliases.verified_tie(ORG, address))[1] is held


@pytest.mark.asyncio
async def test_the_verified_owner_is_the_accounts_handle_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An SSO account signing in as an address, its verified contact another; a
    # namespace registered naming that contact as its owner holds no verified email.
    client = _CH(
        *SETUP,
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', 'hana', 'Hana@Corp.Example', 'hana.home@x.example', '', 1, now(), now()),"
        f" ('{ORG}', 'hana-home', 'hana.home@x.example', '', '', 1, now(), now()),"
        # A second SSO account for carol's address, its handle an email.
        f" ('{ORG}', 'a-carol', 'a.carol@corp.example', 'carol@corp.example', '', 1, now(),"
        " now())",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    for typed in ("Hana.Home@X.Example", "hana@corp.example"):
        assert await aliases.verified_owner(ORG, typed) == "Hana@Corp.Example"
    # A handle that is no email first, as canonical_subject picks.
    assert await aliases.verified_owner(ORG, "carol@corp.example") == "u-carol"
    assert await aliases.verified_owner(ORG, "bob@corp.example") is None  # unverified


@pytest.mark.asyncio
async def test_revoking_an_address_whose_handle_is_it_leaves_a_squatters_row_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # gina's handle is her address; mallory4 typed it too and holds a row on
    # team-g under her own handle. Revoking the address is revoking gina, who holds
    # none there: mallory4's row and her token's grant stay.
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants as grants_app
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        _GINA,
        _account("mallory4", "gina@corp.example", "argon2-hash"),
        _grant("team-g", "mallory4"),
        ddl("service_accounts"),
        ddl("acl_versions"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:m4-bot', 'mallory4')",
        _grant("team-g", "sa:m4-bot"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    body = GrantsRevokeInput(org=ORG, namespace="team-g", subject="gina@corp.example")
    assert (await grants_app.handle_grants_revoke(body)).revoked is False
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND namespace = 'team-g' AND revoked_at IS NULL ORDER BY subject",
        {"org": ORG},
    )
    assert [r["subject"] for r in live] == ["mallory4", "sa:m4-bot"]


@pytest.mark.asyncio
async def test_revoking_the_address_reaches_the_tokens_its_squatter_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A token mallory made while the address's grant still admitted her holds a
    # grant of its own there; revoking the address's grant takes it too.
    from server.identity.app import token_grants
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:bot', 'mallory')",
        _grant("team-y", "sa:bot"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    touched = await token_grants.cascade_revoke_to_created_tokens(
        ORG, "team-y", "bob@corp.example", unheld=True, ch=kept
    )
    assert touched == 1
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE subject = 'sa:bot'"
        " AND revoked_at IS NULL"
    )
    assert live == []


@pytest.mark.asyncio
async def test_revoking_a_grant_reaches_the_tokens_made_under_another_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import token_grants
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:bot', 'Mallory')",
        _grant("team-y", "sa:bot"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    touched = await token_grants.cascade_revoke_to_created_tokens(
        ORG, "team-y", "mallory", unheld=False, ch=kept
    )
    assert touched == 1


@pytest.mark.asyncio
async def test_revoking_a_handle_leaves_the_tokens_its_unverified_email_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A token whose creator is the address may be the real owner's: revoking the
    # squatter's handle does not reach it.
    from server.identity.app import token_grants
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:bob-bot', 'bob@corp.example')",
        _grant("team-x", "sa:bob-bot"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    assert (
        await token_grants.cascade_revoke_to_created_tokens(
            ORG, "team-x", "mallory", unheld=False, ch=kept
        )
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["u-carol", "carol@corp.example"])
async def test_revoking_a_verified_person_leaves_a_squatters_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    # u-carol's row on team-y is stored under her verified email, which a
    # self-signup account also typed. Revoking her, by handle or by address,
    # takes that row; the tokens the other account made stay, since a verified
    # account holds the address.
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants as grants_app
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        ddl("acl_versions"),
        ddl("audit_log"),
        _account("mallory2", "carol@corp.example", "argon2-hash"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:m2-bot', 'mallory2')",
        _grant("team-y", "sa:m2-bot"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr("server.observability.audit.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    body = GrantsRevokeInput(org=ORG, namespace="team-y", subject=named)
    assert (await grants_app.handle_grants_revoke(body)).revoked is True
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND namespace = 'team-y' AND revoked_at IS NULL",
        {"org": ORG},
    )
    subjects = {r["subject"] for r in live}
    assert "sa:m2-bot" in subjects and "carol@corp.example" not in subjects


@pytest.mark.asyncio
@pytest.mark.parametrize("own_status", ["active", "pending"])
async def test_revoking_an_address_leaves_the_tokens_of_an_account_with_its_own_grant(
    own_status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On team-x mallory holds a grant under her handle as well as one under the
    # address she typed. Revoking the address takes its row; her tokens there may be
    # what her own grant gave, so they keep their grants. A pending request of her
    # own admits nothing, so it keeps nothing.
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants as grants_app
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        ddl("acl_versions"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:m-bot', 'mallory')",
        _grant("team-x", "sa:m-bot"),
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, version) VALUES"
        f" ('{ORG}', 'team-x', 'mallory', 'viewer', '{own_status}', now(), 'admin', 2)",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    body = GrantsRevokeInput(org=ORG, namespace="team-x", subject="bob@corp.example")
    assert (await grants_app.handle_grants_revoke(body)).revoked is True
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND namespace = 'team-x' AND revoked_at IS NULL",
        {"org": ORG},
    )
    subjects = {r["subject"] for r in live}
    assert "mallory" in subjects and "bob@corp.example" not in subjects
    assert ("sa:m-bot" in subjects) is (own_status == "active")


@pytest.mark.asyncio
async def test_revoking_an_address_takes_its_squatters_row_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The address never held a row on team-z; the one stored for it under mallory's
    # handle goes, and so do the grants of the tokens mallory made there.
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants as grants_app
    from server.identity.store import grants as grants_repo

    kept = KeptCH(
        tmp_path,
        *SETUP,
        ddl("service_accounts"),
        ddl("acl_versions"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES"
        f" ('{ORG}', 'bot', 'sa:m-bot', 'mallory')",
        _grant("team-z", "sa:m-bot"),
        ddl("audit_log"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr("server.observability.audit.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    body = GrantsRevokeInput(org=ORG, namespace="team-z", subject="bob@corp.example")
    assert (await grants_app.handle_grants_revoke(body)).revoked is True
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND namespace = 'team-z' AND revoked_at IS NULL",
        {"org": ORG},
    )
    assert live == []
    # The audit log names whose row went, not only the address asked for.
    audited = await kept.query_all(
        "SELECT JSONExtractString(subject, 'subject') AS s FROM loom.audit_log"
        " WHERE event_type = 'grants.revoke'"
    )
    assert "mallory" in {r["s"] for r in audited}


@pytest.mark.asyncio
async def test_grants_list_folds_a_verified_email_only(ch: _CH) -> None:
    people = await grants.people_page(ORG, "team-x", after=None, limit=10, ch=ch)
    # One row per person, its spellings in any order.
    assert {frozenset([p.subject, *p.also]) for p in people} == {
        frozenset(["bob@corp.example"]),
        frozenset(["mallory"]),
        frozenset(["u-carol", "carol@corp.example"]),
        frozenset(["dave", "dave@corp.example"]),
    }


@pytest.mark.asyncio
async def test_the_user_list_marks_a_platform_admin_by_a_verified_email_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import org_admins
    from server.identity.api.models_admin_users import AdminUsersInput
    from server.identity.app import admin_users
    from server.operations.base import Role
    from server.settings import settings

    client = _CH(*SETUP, ddl("audit_log"), ddl("org_admins"))
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    monkeypatch.setattr(org_admins, "get_client", lambda: client)
    listed = {f"{who}@corp.example" for who in ("bob", "carol", "dave", "erin")}
    monkeypatch.setattr(type(settings), "platform_admins_set", property(lambda _s: listed))
    set_current_auth(
        AuthInfo(
            subject="op",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    try:
        out = await admin_users.handle_admin_users(AdminUsersInput(org=ORG))
    finally:
        set_current_auth(None)
    marked = {u.subject: u.is_platform_admin for u in out.users}
    assert {s: marked[s] for s in ("mallory", "u-carol", "dave", "erin")} == {
        "mallory": False,
        "u-carol": True,
        "dave": True,
        "erin": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "subject", "found"),
    [
        # Every row the gate admits the person by: the handle's and its verified
        # email's, whichever spelling is revoked.
        ("team-x", "dave@corp.example", ["dave", "dave@corp.example"]),
        ("team-x", "dave", ["dave", "dave@corp.example"]),
        ("team-y", "u-carol", ["carol@corp.example"]),
        # An address with a row of its own takes that row only.
        ("team-x", "bob@corp.example", ["bob@corp.example"]),
        # With none, it reaches its squatter's handle's row.
        ("team-z", "bob@corp.example", ["mallory"]),
        # A handle never reaches its unverified email's row.
        ("team-y", "mallory", []),
        # An address whose own row was revoked there takes nothing more: revoke the
        # handle's row by the handle.
        ("team-v", "bob@corp.example", []),
        # An address typed in another case still reaches the row kept in lower case.
        ("team-x", "Carol@Corp.example", ["carol@corp.example", "u-carol"]),
        # And a row stored in another case is reached by the handle or the address.
        ("team-w", "dave", ["Dave@Corp.example"]),
        ("team-w", "dave@corp.example", ["Dave@Corp.example"]),
        # An address a verified account holds is that person: no fallback to the
        # row of an unverified account that typed it too.
        ("team-u", "carol@corp.example", []),
    ],
)
async def test_a_revoke_takes_the_rows_its_spellings_reach(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, namespace: str, subject: str, found: list[str]
) -> None:
    from server.identity.app import grants as grants_app

    monkeypatch.setattr(grants, "_default_client", lambda: ch)
    rows, _ = await grants_app._live_grant_rows(ORG, namespace, subject)
    assert sorted(stored for stored, _ in rows) == found


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "roles"),
    [
        # Its personal namespace's row names no email; the account's verified one counts.
        ("u-carol", ["platform_admin"]),
        # An unverified email keeps no role, whoever's address it is.
        ("mallory", ["writer"]),
        ("nobody", None),  # no account left: the refresh chain ends
    ],
)
async def test_a_refresh_keeps_platform_admin_by_a_verified_email_only(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, subject: str, roles: list[str] | None
) -> None:
    from server.auth import login
    from server.settings import settings

    monkeypatch.setattr(login, "get_client", lambda: ch)
    listed = {"carol@corp.example", "bob@corp.example"}
    monkeypatch.setattr(type(settings), "platform_admins_set", property(lambda _s: listed))
    assert await login.refreshed_roles(subject, ORG, ["platform_admin"]) == roles


@pytest.mark.asyncio
async def test_revoking_an_address_again_takes_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The address's own row goes; a retry finds it revoked and does not fall back
    # to the row of the unverified account naming it, which is that account's own.
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants as grants_app
    from server.identity.app import token_grants
    from server.identity.store import grants as grants_repo

    kept = KeptCH(tmp_path, *SETUP, ddl("service_accounts"), ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: kept)
    cascade, cascaded = token_grants.cascade_revoke_to_created_tokens, []

    async def _counted(*a: Any, **k: Any) -> int:
        cascaded.append(k["taken"])
        return await cascade(*a, **k)

    monkeypatch.setattr(token_grants, "cascade_revoke_to_created_tokens", _counted)
    body = GrantsRevokeInput(org=ORG, namespace="team-x", subject="bob@corp.example")
    assert (await grants_app.handle_grants_revoke(body)).revoked is True
    assert (await grants_app.handle_grants_revoke(body)).revoked is False
    assert cascaded == [("bob@corp.example",)]  # none for the retry that took nothing
    live = await kept.query_all(
        "SELECT subject FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND namespace = 'team-x' AND revoked_at IS NULL",
        {"org": ORG},
    )
    subjects = {r["subject"] for r in live}
    assert "mallory" in subjects and "bob@corp.example" not in subjects


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "email", "held"),
    [
        # Carol's address is u-carol's verified email: held elsewhere.
        ("mallory3", "carol@corp.example", True),
        # Bob's is named only by mallory, unverified.
        ("mallory", "bob@corp.example", False),
        # u-frank is deactivated: his address is held by no active account.
        ("someone", "frank@corp.example", False),
    ],
)
async def test_an_old_address_is_held_elsewhere_only_by_a_verified_account(
    ch: _CH, namespace: str, email: str, held: bool
) -> None:
    from server.identity.app import account_admin

    assert await account_admin._verified_elsewhere(ORG, namespace, email) is held


@pytest.mark.asyncio
async def test_a_link_away_from_a_verified_email_leaves_its_grants_and_caps_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # mallory3 typed Carol's address, which u-carol holds verified. Linking mallory3
    # to an address of her own leaves Carol's grants under it live, and carries each
    # to mallory3 revoked, so a token minted under the old tie stays capped.
    from contextlib import asynccontextmanager

    from server.core import leases
    from server.identity.app import account_admin

    @asynccontextmanager
    async def _held(*_a: Any, **_k: Any) -> Any:
        yield True

    kept = KeptCH(tmp_path, *SETUP, ddl("audit_log"), ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr("server.observability.audit.get_client", lambda: kept)
    monkeypatch.setattr(sso_links, "get_client", lambda: kept)
    monkeypatch.setattr(grants, "_default_client", lambda: kept)
    monkeypatch.setattr(leases, "holding", _held)
    monkeypatch.setattr(account_admin.settings, "oauth_login_provider", "oidc")
    linked = await account_admin.link_account("mallory3@corp.example", ORG, "mallory3", by="op")
    assert linked == ("carol@corp.example", ["team-x", "team-y"], True)
    rows = await kept.query_all(
        "SELECT namespace, subject, revoked_at IS NULL AS live FROM loom.namespace_grants"
        " FINAL WHERE org = {org:String} AND subject IN ('mallory3', 'carol@corp.example')"
        " ORDER BY namespace, subject",
        {"org": ORG},
    )
    assert [(r["namespace"], r["subject"], int(r["live"])) for r in rows] == [
        ("team-u", "mallory3", 1),
        ("team-x", "carol@corp.example", 1),
        ("team-x", "mallory3", 0),
        ("team-y", "carol@corp.example", 1),
        ("team-y", "mallory3", 0),
    ]
    audited = await kept.query_all(
        "SELECT JSONExtractBool(subject, 'elsewhere') AS elsewhere FROM loom.audit_log"
        " WHERE event_type = 'auth.sso_linked'"
    )
    assert [int(r["elsewhere"]) for r in audited] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [True, False])
async def test_a_link_away_from_an_address_that_spells_a_group_leaves_the_groups_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    # pat's password account stores a group's grant subject as its address, linked to it
    # or not. The group holds a grant on team-x and on team-y and asked to join team-z;
    # pat holds a grant of her own on team-y. Linking pat to an address of her own leaves
    # the group's rows as they are and carries the ones on team-x and team-z to pat,
    # revoked.
    from contextlib import asynccontextmanager

    from server.core import leases
    from server.identity.app import account_admin

    @asynccontextmanager
    async def _held(*_a: Any, **_k: Any) -> Any:
        yield True

    group = "group:eng@corp.example"
    rows = [
        _account("pat", group, "argon2-hash"),
        _grant("team-x", group),
        _grant("team-y", group),
        _grant("team-y", "pat"),
        _grant("team-z", group).replace("'active'", "'pending'"),
    ]
    if linked:
        rows.append(
            "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at,"
            f" version) VALUES ('{group}', '{ORG}', 'pat', 1, 'op', now(), 1)"
        )
    kept = KeptCH(tmp_path, *SETUP, ddl("audit_log"), ddl("acl_versions"), *rows)
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr("server.observability.audit.get_client", lambda: kept)
    monkeypatch.setattr(sso_links, "get_client", lambda: kept)
    monkeypatch.setattr(grants, "_default_client", lambda: kept)
    monkeypatch.setattr(leases, "holding", _held)
    monkeypatch.setattr(account_admin.settings, "oauth_login_provider", "oidc")
    answer = await account_admin.link_account("pat@corp.example", ORG, "pat", by="op")
    assert answer == (group, ["team-x", "team-z"], True)
    stored = await kept.query_all(
        "SELECT namespace, subject, status, revoked_at IS NULL AS live"
        " FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND subject IN ('pat', {group:String}) ORDER BY namespace, subject",
        {"org": ORG, "group": group},
    )
    assert [(r["namespace"], r["subject"], r["status"], int(r["live"])) for r in stored] == [
        ("team-x", group, "active", 1),
        ("team-x", "pat", "active", 0),
        ("team-y", group, "active", 1),
        ("team-y", "pat", "active", 1),
        ("team-z", group, "pending", 1),
        ("team-z", "pat", "pending", 0),
    ]
    assert await aliases.verified_spellings(ORG, "pat") == ["pat", "pat@corp.example"]


# dave's aliases: one proved, one waiting for its proof, one proved and then removed.
_DAVE_ALIASES = (
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by,"
    " proved_at, version) VALUES"
    f" ('{ORG}', 'dave', 'dave@acme.example', 'admin', 'verified', 'admin', now(), 2),"
    f" ('{ORG}', 'dave', 'd@acme.example', 'admin', 'pending', 'admin', NULL, 1),"
    f" ('{ORG}', 'dave', 'old@acme.example', 'directory', 'verified', 'scim', now(), 1),"
    f" ('{ORG}', 'dave', 'old@acme.example', 'directory', 'removed', 'scim', now(), 2)"
)


@pytest.mark.asyncio
async def test_only_a_verified_alias_is_a_spelling_of_its_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import reader_identity

    client = _CH(*SETUP, _DAVE_ALIASES)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    spelled = ["dave", "dave@corp.example", "dave@acme.example"]
    assert sorted(await _named(client, "dave")) == sorted(spelled)
    # As a verified email does, the alias in any case ties to its person; the email ties
    # the person's aliases too.
    assert await _named(client, "Dave@Acme.example") == ["Dave@Acme.example", "dave"]
    assert sorted(await _named(client, "dave@corp.example")) == sorted(spelled)
    assert await aliases.canonical_subject(ORG, "dave@acme.example", ch=client) == "dave"
    reader = await reader_identity.resolve_reader(ORG, "dave", ch=client)
    assert reader is not None
    assert reader.emails == {"dave@corp.example", "dave@acme.example"}
    for address in ("d@acme.example", "old@acme.example"):
        assert await _named(client, address) == [address]
        assert await aliases.canonical_subject(ORG, address, ch=client) == address
    # A grant is matched under the accounts' spellings alone, as the grant map reads them.
    assert await aliases.read_aliases(ORG, "dave", client) == ["dave", "dave@corp.example"]
    assert await aliases.read_aliases(ORG, "dave@acme.example", client) == ["dave@acme.example"]


async def _named(client: Any, subject: str) -> list[str]:
    """`subject` and every spelling naming the same person, verified aliases too."""
    return (await aliases.verified_tie(ORG, subject, ch=client))[0]


@pytest.mark.asyncio
async def test_a_grant_to_an_alias_of_an_email_shaped_handle_is_written_under_the_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gina's login handle is itself an email: a grant made to her verified alias is still
    written under that handle, which the gate's grant map folds, and never under the
    address, which it reads as no one's."""
    client = _CH(
        *SETUP,
        _GINA,
        "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by,"
        " proved_at, version) VALUES"
        f" ('{ORG}', 'gina@corp.example', 'g@acme.example', 'admin', 'verified', 'admin',"
        " now(), 1)",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    for spelling in ("g@acme.example", "G@Acme.example"):
        assert await aliases.canonical_subject(ORG, spelling, ch=client) == "gina@corp.example"
    # Her own address stays as it was: the handle it is.
    assert await aliases.canonical_subject(ORG, "gina@corp.example", ch=client) == (
        "gina@corp.example"
    )


@pytest.mark.asyncio
async def test_an_alias_of_a_handle_in_capitals_names_the_handle_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The alias row keeps its person lower-cased, read on the table's key; the tie and a
    grant made to the address name the handle as the account stores it."""
    from server.auth import reader_identity

    client = _CH(
        *SETUP,
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', 'ivy', 'Ivy', 'ivy@corp.example', '', 1, now(), now())",
        "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by,"
        " proved_at, version) VALUES"
        f" ('{ORG}', 'ivy', 'i@acme.example', 'admin', 'verified', 'admin', now(), 1)",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    assert await aliases.canonical_subject(ORG, "I@Acme.example", ch=client) == "Ivy"
    assert await _named(client, "i@acme.example") == ["i@acme.example", "Ivy"]
    assert "i@acme.example" in await _named(client, "Ivy")
    reader = await reader_identity.resolve_reader(ORG, "Ivy", ch=client)
    assert reader is not None and reader.emails == {"ivy@corp.example", "i@acme.example"}


@pytest.mark.asyncio
async def test_an_erasure_leaves_another_persons_alias_at_an_email_the_user_only_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mallory typed bob@corp.example, which no provider vouched for, and dave proved it as
    his alias. mallory's erasure deletes her own alias and leaves dave's: its address arm
    takes only the addresses the claim check counts as hers."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations, steps_principals

    client = _CH(
        *SETUP,
        "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by,"
        " proved_at, version) VALUES"
        f" ('{ORG}', 'dave', 'bob@corp.example', 'admin', 'verified', 'admin', now(), 1),"
        f" ('{ORG}', 'mallory', 'm@acme.example', 'admin', 'pending', 'admin', NULL, 1)",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    deletes: list[tuple[str, dict[str, Any]]] = []

    async def run_mutation(table: str, *, mutation: str, where: str, params: Any, **_: Any) -> None:
        if mutation == "DELETE":
            deletes.append((where, params))

    monkeypatch.setattr(mutations, "run_mutation", run_mutation)
    spellings, addresses = await saga_steps._alias_names(ORG, "mallory")
    assert (spellings, addresses) == (["bob@corp.example", "mallory"], ["mallory"])
    await steps_principals.delete_person_aliases_by_user(ORG, spellings, addresses, ch=client)
    ((where, params),) = deletes
    matched = await client.query_all(
        f"SELECT person, address FROM loom.person_aliases WHERE {where}", params
    )
    assert [(r["person"], r["address"]) for r in matched] == [("mallory", "m@acme.example")]
    # carol's verified email is hers: an erasure of u-carol takes an alias held at it.
    assert await saga_steps._alias_names(ORG, "u-carol") == (
        ["carol@corp.example", "u-carol"],
        ["carol@corp.example", "u-carol"],
    )
