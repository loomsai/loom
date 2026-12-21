"""`aliases.held_by_loom_principal`: whether an address names a Loom principal, so a
person erasure keeps the receipts and ledger rows naming it for a user erasure. Over real
tables in clickhouse-local.

True for an account whose handle the address is (verified or not, active or not), an
account whose verified contact email it is, a grant under it (revoked too), and a
request row of either ledger stream whose subject it is with no `impersonated_by` (a
user token's own read). False for an unverified contact email, a trusted caller's
acting-for row, a row of another kind, and an address nothing names. Every branch folds
with `lowerUTF8`, so a non-ASCII capital matches as the erasure predicates match it.

A defect these fail on: a Loom user's receipts deleted by a person erasure because the
check missed one kind of principal, or a non-user kept because a trusted caller's
acting-for row was counted.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import aliases
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "acme"


def _account(namespace: str, handle: str, contact: str, password_hash: str, active: int = 1) -> str:
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', '{namespace}', '{handle}', '{contact}', '{password_hash}', {active},"
        " now(), now())"
    )


def _grant(namespace: str, subject: str, *, revoked: bool = False) -> str:
    revoked_at = "now()" if revoked else "NULL"
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, revoked_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{subject}', 'reader', 'active', now(), 'admin',"
        f" {revoked_at}, 1)"
    )


def _event(table: str, subject: str, *, impersonated_by: str = "", kind: str = "request") -> str:
    operation = "memory.ask.consistency" if kind == "verdict" else "memory.search"
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, operation, subject,"
        f" impersonated_by, kind) VALUES ('{ORG}', 'n', '-', '{operation}', '{subject}',"
        f" '{impersonated_by}', '{kind}')"
    )


SETUP = (
    ddl("namespaces"),
    ddl("sso_links"),
    ddl("namespace_grants"),
    ddl("agent_events"),
    ddl("agent_events_private"),
    # A password account whose handle is its address, linked by nobody.
    _account("p1", "p1@example.com", "", "argon2-hash"),
    # An auto-registered owner row: the token subject as handle, no contact email.
    _account("p2-notes", "p2@example.com", "", ""),
    # A deactivated account.
    _account("gone", "gone@example.com", "", "", active=0),
    # An SSO account: its contact email is verified.
    _account("u-sso", "u-sso", "sso@example.com", ""),
    # A password account linked to its contact email.
    _account("linked", "linked", "linked@example.com", "argon2-hash"),
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    f" VALUES ('linked@example.com', '{ORG}', 'linked', 1, 'op', now(), 1)",
    # A self-signup that typed someone else's address: unverified.
    _account("mallory", "mallory", "victim@example.com", "argon2-hash"),
    # Grants only, live and revoked.
    _grant("team", "grantee@example.com"),
    _grant("team", "revoked@example.com", revoked=True),
    # A user token's own reads, one in each stream.
    _event("agent_events", "token@example.com"),
    _event("agent_events_private", "marked@example.com"),
    # A trusted caller acting for a non-user, and the deferred verdict of that call.
    _event("agent_events", "named@example.com", impersonated_by="tc"),
    _event("agent_events", "named@example.com", kind="verdict"),
    # A non-ASCII capital in every branch.
    _account("upper", "ÄBC@example.com", "", "argon2-hash"),
    _grant("team", "ÖG@example.com"),
    _event("agent_events", "ÜR@example.com"),
    # Several rows naming one address.
    _account("many-1", "many@example.com", "", ""),
    _account("many-2", "many@example.com", "", ""),
    _grant("team", "many@example.com"),
    _event("agent_events", "many@example.com"),
)


@pytest.fixture
def ch() -> LocalCH:
    return LocalCH(*SETUP)


@pytest.mark.parametrize(
    "email",
    [
        "p1@example.com",
        "P1@Example.COM",
        "p2@example.com",
        "gone@example.com",
        "sso@example.com",
        "linked@example.com",
        "grantee@example.com",
        "revoked@example.com",
        "token@example.com",
        "marked@example.com",
        "äbc@example.com",
        "ög@example.com",
        "ür@example.com",
    ],
)
async def test_a_loom_principal_is_held(ch: LocalCH, email: str) -> None:
    assert await aliases.held_by_loom_principal(ORG, email, ch=ch) is True


@pytest.mark.parametrize(
    "email",
    ["victim@example.com", "named@example.com", "nobody@example.com"],
)
async def test_a_person_no_principal_holds_is_not(ch: LocalCH, email: str) -> None:
    assert await aliases.held_by_loom_principal(ORG, email, ch=ch) is False


async def test_another_orgs_rows_hold_nothing(ch: LocalCH) -> None:
    assert await aliases.held_by_loom_principal("other", "p1@example.com", ch=ch) is False


async def test_many_matching_rows_answer_one_row(ch: LocalCH) -> None:
    seen: list[Any] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            seen.append(rows)
            return rows

    assert await aliases.held_by_loom_principal(ORG, "many@example.com", ch=_Counting(*SETUP))
    assert [len(rows) for rows in seen] == [1]


async def test_an_unreadable_store_raises() -> None:
    class _Down:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            raise RuntimeError("store down")

    with pytest.raises(RuntimeError):
        await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=_Down())


async def test_the_read_takes_the_ddl_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A false answer reads the org's whole ledger, so the read deadline would fail it on a
    large org and the step would retry forever."""
    from server.core import ch as ch_mod

    seen: list[float] = []

    class _Timed:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            seen.append(ch_mod.class_timeout_s("read"))
            return []

    monkeypatch.setattr(ch_mod.settings, "ch_timeout_read_s", 30)
    monkeypatch.setattr(ch_mod.settings, "ch_timeout_ddl_s", 900)
    assert await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=_Timed()) is False
    assert seen == [900]


# The Postgres grant head: (org, subject) of each row, of any status.
_HEAD = (
    (ORG, "Head@Example.com"),
    (ORG, "ÄH@example.com"),
    ("other", "elsewhere@example.com"),
)
# The registry's head with the links': (org, handle, contact email, verified) of each
# account. The ClickHouse links stopped at their copy: `linked` was unlinked since and
# `late` linked since, and `mallory`'s contact email was never verified.
_ACCOUNTS = (
    (ORG, "p1@example.com", "", False),
    (ORG, "u-sso", "sso@example.com", True),
    (ORG, "linked", "linked@example.com", False),
    (ORG, "late", "late@example.com", True),
    (ORG, "mallory", "victim@example.com", False),
    (ORG, "ÄBC@example.com", "", False),
)


@pytest.fixture
def pg_head(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres as the authority, its grant head holding `_HEAD` and its registry and links
    `_ACCOUNTS`, answering each statement as Postgres does (lower() on a "C" column folds
    ASCII letters alone, and a text with another character is read back); the statements
    sent, in order."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants

    sent: list[str] = []
    ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

    def read_back(text: str, lowered: str) -> bool:
        return text.translate(ascii_lower) == lowered or not text.isascii()

    async def fetch_rows(sql: str, org: str, lowered: str) -> list[dict[str, Any]]:
        sent.append(sql)
        if "loom.namespace_grants" in sql:
            return [{"subject": s} for o, s in _HEAD if o == org and read_back(s, lowered)]
        assert "FROM loom.namespaces AS n" in sql and "loom.sso_links" in sql
        return [
            {"owner_email": handle, "contact_email": contact, "verified": verified}
            for o, handle, contact, verified in _ACCOUNTS
            if o == org
            and (read_back(handle, lowered) or (contact and read_back(contact, lowered)))
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    return sent


@pytest.mark.parametrize("email", ["head@example.com", "HEAD@example.com", "äh@example.com"])
async def test_postgres_reads_a_grant_from_the_head_alone(
    ch: LocalCH, pg_head: list[str], email: str
) -> None:
    """A grant written after the head's copy is in Postgres alone: it holds the address,
    and no statement is sent to ClickHouse."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    assert await aliases.held_by_loom_principal(ORG, email, ch=_Counting(*SETUP)) is True
    assert sent == [] and len(pg_head) == 1


async def test_postgres_leaves_the_frozen_clickhouse_grants_out(
    ch: LocalCH, pg_head: list[str]
) -> None:
    """The ClickHouse grants stopped at the head's copy: a row only they hold holds nothing,
    while the directory and the ledger still count."""
    assert await aliases.held_by_loom_principal(ORG, "grantee@example.com", ch=ch) is False
    assert await aliases.held_by_loom_principal(ORG, "elsewhere@example.com", ch=ch) is False
    assert await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=ch) is True
    assert await aliases.held_by_loom_principal(ORG, "token@example.com", ch=ch) is True


@pytest.mark.parametrize(
    "email,held",
    [
        ("p1@example.com", True),
        ("sso@example.com", True),
        ("late@example.com", True),
        ("äbc@example.com", True),
        ("linked@example.com", False),
        ("victim@example.com", False),
    ],
)
async def test_postgres_reads_the_accounts_and_their_links_from_the_heads(
    pg_head: list[str], email: str, held: bool
) -> None:
    """A link made or dropped after the copy is in Postgres alone, so the frozen ClickHouse
    links verify nothing, and ClickHouse is asked for the ledger alone."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    assert await aliases.held_by_loom_principal(ORG, email, ch=_Counting(*SETUP)) is held
    assert len(pg_head) == 2
    assert all("loom.namespaces" not in sql and "loom.sso_links" not in sql for sql in sent)


async def test_postgres_refuses_before_the_links_copy_has_passed(
    pg_head: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command run beside a booting server would find no link, and count a person whose
    email only a link verifies as no Loom principal."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg_grants

    async def open_steps(steps: Any) -> list[str]:
        return list(steps)

    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP})
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    with pytest.raises(mode_steps.StepOpen, match=pg_sso_links.STEP):
        await aliases.held_by_loom_principal(ORG, "late@example.com")
    assert len(pg_head) == 1  # the grants head alone


async def test_postgres_refuses_before_the_grants_copy_has_passed(
    pg_head: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boot copies the grants after the links: a command run beside a boot stopped
    between the two would miss a grant not copied yet, and count its holder as no Loom
    principal. Once the step is recorded the check reads the head."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg_grants

    still_open = [pg_grants.STEP]

    async def open_steps(steps: Any) -> list[str]:
        return [s for s in steps if s in still_open]

    monkeypatch.setattr(mode_steps, "_passed", {pg_sso_links.STEP})
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    with pytest.raises(mode_steps.StepOpen, match=pg_grants.STEP):
        await aliases.held_by_loom_principal(ORG, "head@example.com")
    assert pg_head == []
    still_open.clear()
    assert await aliases.held_by_loom_principal(ORG, "head@example.com") is True
    assert len(pg_head) == 1


async def test_postgres_an_unreadable_head_raises(
    ch: LocalCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants

    async def down(*_: Any) -> Any:
        raise RuntimeError("head down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", down)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    with pytest.raises(RuntimeError, match="head down"):
        await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=ch)
