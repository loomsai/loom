"""A person's verified aliases in the reads that name the person by them
(`aliases.verified_tie`, `aliases.canonical_subject`, `reader_identity.resolve_reader`), in
each store, and in none of the reads a grant is matched under; a pending alias proves
nothing, and an alias whose person is deactivated, or whose address another account holds,
ties nobody. The claim check's two statements and the copy's rows under Postgres."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import alias_rows, aliases, pg_alias_rows, pg_sso_links, reader_identity
from server.auth.alias_rows import PENDING, VERIFIED, AliasClaim
from server.core import mode_steps, pg
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ALIASES = [
    {"person": "lee", "address": "lee@old.example.com", "state": VERIFIED},
    {"person": "lee", "address": "lee@new.example.com", "state": PENDING},
]


@pytest.fixture(autouse=True)
def _no_cached_aliases() -> Iterator[None]:
    aliases._CACHE.clear()
    yield
    aliases._CACHE.clear()


def _account(
    owner: str, contact: str, *, active: bool = True, verified: bool = True
) -> dict[str, Any]:
    return {"owner_email": owner, "contact_email": contact, "active": active, "verified": verified}


def _tie(accounts: list[dict[str, Any]], sub: str) -> list[dict[str, Any]]:
    """The accounts tying `sub`: active, with a verified email, by handle or email."""
    return [
        {"owner_email": a["owner_email"], "contact_email": a["contact_email"]}
        for a in accounts
        if a["active"]
        and a["verified"]
        and sub.lower() in (a["owner_email"].lower(), a["contact_email"])
    ]


def _registry(accounts: list[dict[str, Any]]) -> Any:
    """The registry's answer to each statement as its WHERE reads: the accounts tying a
    subject (`aliases._rows`), with the verified aliases at its address, of it, or of a person
    those accounts are when the statement reads the alias rows too, or the accounts holding a
    set of names (`alias_rows._accounts_in_clickhouse`, in any state: by the login handle, or
    by the email when it is verified)."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "sub" in params:
            tie = _tie(accounts, params["sub"])
            if "loom.person_aliases" not in sql:
                return tie
            persons = {params["low"], *(t["owner_email"].lower() for t in tie)}
            return [{**t, "alias": 0} for t in tie] + [
                {"owner_email": a["person"], "contact_email": a["address"], "alias": 1}
                for a in ALIASES
                if a["state"] == VERIFIED
                and (a["address"] == params["low"] or a["person"] in persons)
            ]
        names, addresses = set(params["names"]), set(params["addresses"])
        return [
            a
            for a in accounts
            if a["owner_email"].lower() in names
            or (a["verified"] and a["contact_email"].lower() in addresses)
        ]

    return answer


def _directory(accounts: list[dict[str, Any]]) -> RecordingCH:
    return RecordingCH().on("FROM loom.namespaces", _registry(accounts))


LEE = _account("lee", "lee@example.com")


@pytest.mark.asyncio
async def test_a_verified_alias_names_its_person_in_the_accounts_statement() -> None:
    directory = _directory([LEE])
    assert await aliases.verified_tie("acme", "lee", ch=directory) == (
        ["lee", "lee@example.com", "lee@old.example.com"],
        True,
    )
    tie, admission = directory.calls
    arm = tie.sql.split("UNION ALL", 1)[1]
    assert "loom.person_aliases FINAL" in arm and "state = 'verified'" in arm
    # Matched as the rows keep them, lower-cased: at the subject's address, of the subject,
    # or of a person the accounts are.
    assert "address = {low:String} OR person = {low:String}" in arm
    assert "person IN (SELECT lowerUTF8(owner_email)" in arm
    # The accounts' and the subject's own, each holding at most the setting's upper bound.
    assert tie.params["low"] == "lee" and tie.params["limit"] == 9 * 50
    assert tie.sql.rstrip().endswith("LIMIT {limit:UInt32}")
    # Then the accounts of its person and of its address, in any state.
    assert admission.params["names"] == ["lee", "lee@old.example.com"]
    assert admission.params["addresses"] == ["lee@old.example.com"]


@pytest.mark.asyncio
async def test_a_grant_is_matched_under_the_accounts_spellings_alone() -> None:
    """The reads a grant is matched under tie the accounts, as the gate's grant map does: a
    grant stored under an alias's address is the person's in none of them."""
    for read in (
        lambda ch: aliases.read_aliases("acme", "lee", ch),
        lambda ch: aliases.subject_aliases("acme", "lee", ch=ch),
        lambda ch: aliases.aliases_of("acme", "lee", ch=ch),
        lambda ch: aliases.verified_spellings("acme", "lee", ch=ch),
    ):
        aliases._CACHE.clear()
        directory = _directory([LEE])
        assert await read(directory) == ["lee", "lee@example.com"]
        (only,) = directory.calls
        assert "person_aliases" not in only.sql
    assert await aliases.verified_spellings(
        "acme", "lee@old.example.com", ch=_directory([LEE])
    ) == ["lee@old.example.com"]


@pytest.mark.asyncio
async def test_a_tie_with_no_alias_runs_one_statement() -> None:
    directory = _directory([_account("kim", "kim@example.com")])
    assert await aliases.verified_tie("acme", "kim@example.com", ch=directory) == (
        ["kim@example.com", "kim"],
        True,
    )
    assert await aliases.canonical_subject("acme", "kim@example.com", ch=directory) == "kim"
    assert await aliases.alias_holder("acme", "kim@example.com", ch=directory) is None
    assert len(directory.calls) == 3


@pytest.mark.asyncio
async def test_an_alias_answers_its_persons_handle_as_the_account_stores_it() -> None:
    """The row keeps the person lower-cased; the tie, and a grant made to the address, name
    the handle as stored, which a revocation by that exact spelling reaches."""
    directory = _directory([_account("Lee", "lee@example.com")])
    assert await aliases.verified_tie("acme", "lee@old.example.com", ch=directory) == (
        ["lee@old.example.com", "Lee"],
        True,
    )
    assert await aliases.canonical_subject("acme", "Lee@Old.example.com", ch=directory) == "Lee"
    assert await aliases.alias_holder("acme", "Lee@Old.example.com", ch=directory) == "Lee"


@pytest.mark.asyncio
async def test_a_pending_alias_ties_nothing() -> None:
    assert await aliases.verified_tie("acme", "lee@new.example.com", ch=_directory([])) == (
        ["lee@new.example.com"],
        False,
    )
    assert await aliases.alias_holder("acme", "lee@new.example.com", ch=_directory([LEE])) is None


@pytest.mark.asyncio
async def test_an_address_held_only_as_a_verified_alias_is_tied_to_its_person() -> None:
    assert await aliases.verified_tie("acme", "lee@old.example.com", ch=_directory([LEE])) == (
        ["lee@old.example.com", "lee"],
        True,
    )


@pytest.mark.asyncio
async def test_an_alias_of_a_deactivated_person_ties_nobody() -> None:
    gone = [_account("lee", "lee@example.com", active=False)]
    assert await aliases.verified_tie("acme", "lee@old.example.com", ch=_directory(gone)) == (
        ["lee@old.example.com"],
        False,
    )
    assert await aliases.verified_tie("acme", "lee", ch=_directory(gone)) == (["lee"], False)


@pytest.mark.parametrize(
    "holder",
    [
        _account("sso-new", "lee@old.example.com"),
        _account("sso-new", "lee@old.example.com", active=False),
        _account("lee@old.example.com", "", verified=False),
    ],
    ids=["verified-email", "deactivated-verified-email", "bare-handle"],
)
@pytest.mark.asyncio
async def test_an_account_that_holds_the_address_is_never_read_as_the_person(
    holder: dict[str, Any],
) -> None:
    """An account that came to hold the alias's address after the proof (a sign-in at a
    mailbox the provider reassigned) does not tie to the person, nor the person to it."""
    directory = _directory([LEE, holder])
    handle = holder["owner_email"]
    assert "lee" not in (await aliases.verified_tie("acme", handle, ch=directory))[0]
    assert "lee" not in (await aliases.verified_tie("acme", "lee@old.example.com", ch=directory))[0]
    assert "lee@old.example.com" not in (await aliases.verified_tie("acme", "lee", ch=directory))[0]
    assert await aliases.alias_holder("acme", "lee@old.example.com", ch=directory) is None


@pytest.mark.asyncio
async def test_an_unverified_email_of_another_account_leaves_the_alias_tied() -> None:
    typed = _account("kim", "lee@old.example.com", verified=False)
    tied, _ = await aliases.verified_tie("acme", "lee", ch=_directory([LEE, typed]))
    assert "lee@old.example.com" in tied


def _postgres(monkeypatch: pytest.MonkeyPatch, tie: list[dict[str, Any]]) -> list[Any]:
    """Postgres answering the tie's statement with `tie` and an alias of `lée` at
    lee@old.example.com wherever a statement reads the alias rows alone; the statements."""

    async def ready(step: str) -> None:
        return None

    fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append((sql, args))
        if "WITH tie AS" in sql:
            return tie
        if "loom.person_aliases" in sql:
            # The person as the row keeps it: lower-cased as `str.lower()` lowers it.
            return [{"person": "lée", "address": "lee@old.example.com"}]
        return [_account("LÉE", "lee@example.com")]

    monkeypatch.setattr(mode_steps, "ready", ready)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return fetched


@pytest.mark.asyncio
async def test_the_postgres_tie_reads_the_alias_head_in_its_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched = _postgres(
        monkeypatch, [{"owner_email": "lee", "contact_email": "lee@example.com", "alias": False}]
    )
    assert await aliases.verified_tie("acme", "Lee@Example.com") == (
        ["Lee@Example.com", "lee"],
        True,
    )
    ((sql, args),) = fetched
    tie, arm = sql.split("UNION ALL")
    assert "loom.namespaces AS n" in tie and "loom.person_aliases" not in tie
    assert "loom.person_aliases AS a" in arm and "a.state = 'verified'" in arm
    # Matched as the rows keep them, so the read uses the address index and the primary key.
    assert "a.address = $3 OR a.person = $3" in arm
    assert 'a.person IN (SELECT lower(owner_email COLLATE "C") FROM tie)' in arm
    assert args == ("acme", "Lee@Example.com", "lee@example.com", 9 * 50)
    # An alias the statement finds is admitted on the registry's head: the handle as stored.
    alias = {"owner_email": "lée", "contact_email": "lee@old.example.com", "alias": True}
    _postgres(monkeypatch, [alias])
    assert await aliases.canonical_subject("acme", "Lee@Old.example.com") == "LÉE"


@pytest.mark.asyncio
async def test_a_handle_lower_cased_beyond_ascii_finds_its_aliases_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres folds the tie's handles as it matches them, ASCII letters alone; a handle
    `str.lower()` lowers further has its aliases read so lowered."""
    fetched = _postgres(
        monkeypatch, [{"owner_email": "LÉE", "contact_email": "lee@example.com", "alias": False}]
    )
    assert await aliases.verified_tie("acme", "lee@example.com") == (
        ["lee@example.com", "LÉE", "lee@old.example.com"],
        True,
    )
    _, (aliases_sql, alias_args), (accounts, account_args) = fetched
    assert "person = ANY($2::text[]) OR address = ANY($2::text[])" in aliases_sql
    assert alias_args == ("acme", ["lée"], 50)
    # The admission's accounts come from the registry's head, in any state.
    assert "loom.namespaces" in accounts and "n.active AND" not in accounts
    assert account_args == ("acme", ["lee@old.example.com", "lée"], ["lee@old.example.com"])


# -- the mirrored reader ----------------------------------------------------------------------


@pytest.fixture
def oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader_identity.settings, "oidc_issuer", "https://idp.example/")
    monkeypatch.setattr(reader_identity.settings, "oauth_login_provider", "oidc")


def _reader_account(**changes: str) -> dict[str, str]:
    return {
        "namespace": "home",
        "owner_email": "lee",
        "contact_email": "lee@example.com",
        "password_hash": "",
        "hosted_domain": "example.com",
        "issuer": "https://idp.example",
        **changes,
    }


def _alias(person: str, address: str) -> dict[str, str]:
    """A verified alias as the reader's statement returns it: a row of its person with no
    namespace, password, domain or issuer."""
    return {
        "namespace": "",
        "owner_email": person,
        "contact_email": address,
        "password_hash": "",
        "hosted_domain": "",
        "issuer": "",
    }


def _reader_ch(rows: list[dict[str, str]], accounts: list[dict[str, Any]]) -> RecordingCH:
    """The reader's statement answering `rows`, and the admission's account read
    answering `accounts`."""
    ch = RecordingCH()
    ch.on("UNION ALL", rows)
    ch.on("FROM loom.namespaces", _registry(accounts))
    return ch


@pytest.mark.asyncio
async def test_a_reader_holds_a_verified_alias_as_an_email_with_no_domain(oidc: None) -> None:
    ch = _reader_ch([_reader_account(), _alias("lee", "lee@old.example.com")], [LEE])
    actual = await reader_identity.resolve_reader("acme", "lee", ch=ch)
    assert actual == reader_identity.ReaderIdentity(
        "lee", frozenset({"lee@example.com", "lee@old.example.com"}), frozenset({"example.com"})
    )
    reader, admission = ch.calls
    arm = reader.sql.split("UNION ALL", 1)[1]
    assert "loom.person_aliases FINAL" in arm and "state = 'verified'" in arm
    # The person matched as the row keeps it, lower-cased, on the table's key; an alias's
    # address gives its person through the canonical subject.
    assert "AND person = {person:String}" in arm and "address" not in arm.split("WHERE")[1]
    assert reader.params["person"] == "lee" and "address" not in reader.params
    # The outer SELECT bounds both arms.
    assert reader.sql.rstrip().endswith("LIMIT 129")
    assert admission.params["addresses"] == ["lee@old.example.com"]


@pytest.mark.asyncio
async def test_a_reader_named_by_an_alias_reads_as_its_person(oidc: None) -> None:
    """The canonical subject gives an alias's address its person, whose aliases the reader's
    statement reads by that person alone."""
    ch = RecordingCH()
    ch.on(
        "0 AS alias", [{"owner_email": "lee", "contact_email": "lee@old.example.com", "alias": 1}]
    )
    ch.on("UNION ALL", [_reader_account(), _alias("lee", "lee@old.example.com")])
    ch.on("FROM loom.namespaces", _registry([LEE]))
    actual = await reader_identity.resolve_reader("acme", "Lee@Old.example.com", ch=ch)
    assert actual == reader_identity.ReaderIdentity(
        "lee", frozenset({"lee@example.com", "lee@old.example.com"}), frozenset({"example.com"})
    )
    (reader,) = [c for c in ch.calls if "hosted_domain" in c.sql]
    assert reader.params["person"] == "lee"


@pytest.mark.asyncio
async def test_a_reader_with_no_alias_runs_one_statement(oidc: None) -> None:
    ch = _reader_ch([_reader_account()], [LEE])
    assert await reader_identity.resolve_reader("acme", "lee", ch=ch) is not None
    assert len(ch.calls) == 1


@pytest.mark.parametrize(
    "accounts",
    [
        [_account("lee", "lee@example.com", active=False)],
        [LEE, _account("sso-new", "lee@old.example.com")],
    ],
    ids=["deactivated-person", "address-held-by-another-account"],
)
@pytest.mark.asyncio
async def test_a_reader_holds_no_alias_that_ties_nobody(
    oidc: None, accounts: list[dict[str, Any]]
) -> None:
    ch = _reader_ch([_reader_account(), _alias("lee", "lee@old.example.com")], accounts)
    reader = await reader_identity.resolve_reader("acme", "lee", ch=ch)
    assert reader is not None and reader.emails == {"lee@example.com"}


@pytest.mark.asyncio
async def test_an_alias_another_person_holds_makes_no_reader(oidc: None) -> None:
    ch = _reader_ch(
        [_reader_account(), _alias("kim", "lee@old.example.com")],
        [LEE, _account("kim", "kim@example.com")],
    )
    assert await reader_identity.resolve_reader("acme", "lee", ch=ch) is None


@pytest.mark.asyncio
async def test_the_postgres_reader_statement_reads_the_alias_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready: list[str] = []

    async def mark(step: str) -> None:
        ready.append(step)

    fetch_rows = AsyncMock(return_value=[])
    monkeypatch.setattr(mode_steps, "ready", mark)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    assert await pg_sso_links.reader_rows("acme", "Lee@Old.example.com", "lee") == []
    sql, *args = fetch_rows.call_args.args
    accounts, arm = sql.split("UNION ALL")
    assert "loom.namespaces" in accounts and "loom.person_aliases" not in accounts
    assert "loom.person_aliases AS a" in arm and "a.state = 'verified'" in arm
    # The alias arm matches the lowered owner as the rows keep it.
    assert "AND a.person = $4 LIMIT" in arm and "a.address" not in arm.split("WHERE")[1]
    assert args == ["acme", "Lee@Old.example.com", "lee", "lee"]
    assert pg_alias_rows.STEP in ready and pg_sso_links.STEP in ready


# -- the claim check and the copy under Postgres ---------------------------------------------


class _Conn:
    """A Postgres connection that records each statement and answers it by its table."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return next(rows for table, rows in self.answers.items() if table in sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return f"INSERT 0 {len(args[0])}"


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> _Conn:
    async def ready(step: str) -> None:
        return None

    conn = _Conn(
        {
            "loom.person_aliases": [
                {
                    "org": "acme",
                    "person": "kim",
                    "address": "a7@example.com",
                    "origin": "admin",
                    "state": VERIFIED,
                    "entered_by": "op",
                    "proved_at": None,
                    "version": 1,
                }
            ],
            "loom.namespaces": [_account("ray", "a9@example.com")],
        }
    )

    @asynccontextmanager
    async def transaction() -> Any:
        yield conn

    monkeypatch.setattr(mode_steps, "ready", ready)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    return conn


@pytest.mark.asyncio
async def test_a_check_under_postgres_runs_two_statements_on_one_connection(
    monkeypatch: pytest.MonkeyPatch, postgres: _Conn
) -> None:
    monkeypatch.setattr(settings, "knowledge_identity_alias_max_per_person", 50)
    claims = [AliasClaim("lee", f"a{i}@example.com", "admin", PENDING) for i in range(1000)]
    passed, refused = await alias_rows.check("acme", claims)
    assert len(postgres.calls) == 2
    assert refused == 1000 - 50 and len(passed) == 50
    assert {c.address for c in passed}.isdisjoint({"a7@example.com", "a9@example.com"})
    (held, held_args), (accounts, _) = postgres.calls
    assert "loom.person_aliases" in held and "state" not in held.split("WHERE")[1]
    assert len(held_args[1]) == 1000 and held_args[2] == ["lee"]
    assert "loom.namespaces" in accounts


@pytest.mark.asyncio
async def test_the_copy_inserts_what_postgres_can_store_and_keeps_newer_rows(
    postgres: _Conn,
) -> None:
    row = postgres.answers["loom.person_aliases"][0]
    page = [row, {**row, "address": "bad\x00@example.com"}]
    assert await pg_alias_rows.copy_rows(postgres, page) == 1
    ((sql, args),) = postgres.calls
    assert sql.endswith("ON CONFLICT DO NOTHING")
    assert args[2] == ["a7@example.com"]
