"""Single sign-on links under the Postgres authority (`server/auth/sso_links.py` over
`server/auth/pg_sso_links.py`): every read and write of `loom.sso_links` goes to Postgres
and sends ClickHouse no statement on it, a sign-in's reads carry its connection's or the
deployment IdP's view, a link or an unlink rewrites its rows in the transaction that moves
the orgs' grant generations, a link Postgres cannot store is refused before any statement,
each read, and each command whose statements join the links, refuses until the one-time
step of the boot has copied the table, and the step copies every row but one Postgres
cannot store. Under ClickHouse-only the statements are ClickHouse's and no Postgres
statement is sent. The Postgres statements run on a real Postgres in
tests/integration/test_sso_links_pg.py; here `pg` is faked."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server import boot
from server.auth import identity_index, org_connections, pg_sso_links, revocation, scim, sso_links
from server.cli import cell_scim
from server.core import cell_ch, governance_journal, grant_cache, mode_steps, pg
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.settings import settings

MOVED = "loom.sso_links"
ISSUER = "https://idp.example"


class _Recorder:
    """A ClickHouse client that records each statement and answers from `answers`, the
    first whose marker is in the statement; `strict` fails a statement on the moved table."""

    def __init__(self, *, strict: bool, answers: dict[str, Any] | None = None) -> None:
        self.statements: list[str] = []
        self.strict = strict
        self.answers = answers or {}

    def _note(self, sql: str) -> Any:
        self.statements.append(sql)
        if self.strict:
            assert MOVED not in sql, sql
        return next((v for k, v in self.answers.items() if k in sql), None)

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        found = self._note(sql)
        return found[0] if isinstance(found, list) and found else found

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        return list(self._note(sql) or [])

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self._note(f"INSERT INTO {table}")


class _Postgres:
    """`pg`'s statement functions and `grant_cache.writing`: each statement and its
    arguments recorded, answered from `answers`, the first whose marker is in it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.answers: dict[str, Any] = {"FROM loom.mode_step_passes": [{"step": sso_links.STEP}]}
        self.changed: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pg, "fetch", self.fetch)
        monkeypatch.setattr(grant_cache, "writing", self.writing)

    def _answer(self, sql: str, args: tuple[Any, ...]) -> Any:
        self.sent.append((sql, args))
        return next((v for k, v in self.answers.items() if k in sql), None)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return list(self._answer(sql, args) or [])

    async def execute(self, sql: str, *args: Any) -> str:
        found = self._answer(sql, args)
        return found if isinstance(found, str) else "INSERT 0 1"

    @contextlib.asynccontextmanager
    async def writing(self) -> AsyncIterator[grant_cache.Writing]:
        changes: list[Any] = []
        yield grant_cache.Writing(self, changes)
        self.changed += [c.org for c in changes]


@pytest.fixture(autouse=True)
def _steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test finds the step's record itself, and posts no row to the router's index."""
    monkeypatch.setattr(mode_steps, "_passed", set())

    async def unlinked(email: str, org: str) -> None:
        pass

    monkeypatch.setattr(identity_index, "unlinked", unlinked)


@pytest.fixture
def no_postgres(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    """ClickHouse-only, with a recorder as the client: a Postgres statement fails the test."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    for name in ("fetch", "fetchrow", "fetchval", "execute", "transaction"):
        monkeypatch.setattr(pg, name, refuse)
    ch = _Recorder(strict=False, answers={"max(version)": {"v": 7}})
    monkeypatch.setattr(sso_links, "get_client", lambda: ch)
    monkeypatch.setattr(grant_cache, "announced", lambda _org: contextlib.nullcontext())
    return ch


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    """The Postgres authority, with a strict ClickHouse recorder as the client."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER + "/")
    monkeypatch.setattr(sso_links, "get_client", lambda: _Recorder(strict=True))

    async def closed() -> frozenset[str]:
        return frozenset({"zeta", "beta"})

    monkeypatch.setattr(org_connections, "closed_orgs", closed)
    fake = _Postgres()
    fake.install(monkeypatch)
    return fake


def _sent(postgres: _Postgres, marker: str) -> list[tuple[str, tuple[Any, ...]]]:
    return [(sql, args) for sql, args in postgres.sent if marker in sql]


async def test_with_clickhouse_alone_every_statement_is_clickhouses(no_postgres: _Recorder) -> None:
    await sso_links.reaching("A@x.io")
    await sso_links.linked("a@x.io")
    await sso_links.unlinked_accounts("a@x.io")
    await sso_links.unlinked_in_domain("x.io")
    await sso_links.reached_by_sso(["a@x.io"])
    await sso_links.forget_account("acme", "alice", "op")
    await sso_links.unlink("a@x.io", [("acme", "alice")], "op")
    assert all(MOVED in sql for sql in no_postgres.statements[:6]), no_postgres.statements
    assert no_postgres.statements[-1] == f"INSERT INTO {MOVED}"


async def test_a_sign_in_reads_the_heads_in_its_view(postgres: _Postgres) -> None:
    await sso_links.reaching(" A@x.io ", org="acme")
    ((sql, args),) = _sent(postgres, "FROM loom.namespaces AS n")
    assert "loom.sso_links" in sql and args == ("a@x.io", "acme")
    postgres.sent.clear()
    # The deployment's IdP: no account a connection made, no row of an org whose connection
    # serves, no link of another issuer, within the org a personal sign-in names.
    await sso_links.reaching("a@x.io", platform_org="acme")
    ((sql, args),) = _sent(postgres, "FROM loom.namespaces AS n")
    assert "NOT ($3::text = ANY(n.tags))" in sql and "l.issuer = ANY($5::text[])" in sql
    assert args == ("a@x.io", "acme", "org-sso", ["beta", "zeta"], ["", ISSUER, ISSUER + "/"])
    postgres.sent.clear()
    await sso_links.unlinked_accounts("a@x.io")
    await sso_links.reached_by_sso(["a@x.io", "bad\x00@x.io"])
    unlinked, reached = (args for _sql, args in _sent(postgres, "loom."))
    assert unlinked[:2] == ("a@x.io", "org-sso")
    assert reached[0] == ["a@x.io"]  # no row holds text Postgres cannot store


async def test_the_adopt_reason_reads_the_orgs_whose_connection_serves_too(
    postgres: _Postgres,
) -> None:
    # Turning a connection off brings its org's rows back into the deployment IdP's view, so
    # both of the read's branches count them; what a connection made stays out.
    postgres.answers["FROM loom.sso_links AS l"] = [
        {"email": "a@x.io", "org": "zeta"},
        {"email": "b@x.io", "org": "zeta"},
        {"email": "b@x.io", "org": "acme"},
    ]
    reached = await sso_links.reached_by_sso(["a@x.io", "b@x.io"])
    ((sql, args),) = _sent(postgres, "FROM loom.sso_links AS l")
    assert "NOT ($2::text = ANY(n.tags))" in sql and "l.issuer = ANY($4::text[])" in sql
    assert args == (["a@x.io", "b@x.io"], "org-sso", [], ["", ISSUER, ISSUER + "/"])
    # Only zeta's connection reaches a@ while it serves; the deployment's IdP reaches b@.
    assert reached == {"a@x.io": False, "b@x.io": True}


async def test_the_operators_reads_go_to_postgres(postgres: _Postgres) -> None:
    postgres.answers["FROM loom.sso_links WHERE email = $1"] = [{"org": "acme", "namespace": "a"}]
    assert await sso_links.linked(" A@x.io") == [("acme", "a")]
    await sso_links.unlinked_in_domain("@X.io", "acme")
    (sql, args) = _sent(postgres, "right(n.contact_email")[0]
    assert args == ("@x.io", "acme") and "NOT EXISTS (SELECT 1 FROM loom.sso_links" in sql


async def test_an_unlink_rewrites_the_rows_and_moves_the_generations(
    postgres: _Postgres,
) -> None:
    accounts = [("beta", "bob"), ("acme", "alice"), ("acme", "alice")]
    await sso_links.unlink("A@x.io", accounts, "op")
    ((sql, args),) = _sent(postgres, "INSERT INTO loom.sso_links")
    assert "ON CONFLICT (org, namespace, email) DO UPDATE" in sql
    assert args == (["acme", "beta"], ["alice", "bob"], "a@x.io", False, "op", "", "")
    assert postgres.changed == ["acme", "beta"]


async def test_a_view_with_closed_orgs_leaves_out_their_links_and_accounts_alike(
    postgres: _Postgres,
) -> None:
    # `reached` reads links apart from their accounts, so it must leave out the same orgs in
    # both of its branches; the sign-in reads get the same filter from `where()`.
    reach = await sso_links.reach("")
    await pg_sso_links.reaching("a@x.io", reach)
    await pg_sso_links.unlinked("a@x.io", reach)
    await pg_sso_links.reached(["a@x.io"], reach)
    sent = _sent(postgres, "FROM loom.namespaces AS n")
    assert len(sent) == 3
    for sql, args in sent:
        assert "n.org <> ALL($3::text[])" in sql and "l.org <> ALL($3::text[])" in sql, sql
        assert args[2] == ["beta", "zeta"]


async def test_a_connections_view_reads_its_orgs_links_alone(postgres: _Postgres) -> None:
    await pg_sso_links.reached(["a@x.io"], pg_sso_links.Reach(org="acme"))
    ((sql, args),) = _sent(postgres, "FROM loom.sso_links AS l")
    assert "n.org = $2" in sql and "l.org = $2" in sql and args == (["a@x.io"], "acme")


async def test_an_import_counts_and_lands_only_the_links_postgres_can_store(
    postgres: _Postgres, caplog: pytest.LogCaptureFixture
) -> None:
    from server.cli import instance_import

    link = {
        "org": "src",
        "namespace": "alice",
        "linked": 1,
        "linked_by": "self",
        "linked_at": "2026-01-01T12:00:00",
        "hosted_domain": "",
        "issuer": "",
    }
    counted: list[str] = []
    run = SimpleNamespace(
        by_source={
            ("src", "alice"): SimpleNamespace(
                target_org="acme", target="alice", account=True, source="alice"
            )
        },
        bundle=SimpleNamespace(
            records=lambda _section: iter(
                [{**link, "email": "a@x.io"}, {**link, "email": "b\x00@x.io"}]
            )
        ),
        revoked=set(),
        actor="op",
        next_version=lambda: 1,
        count=lambda _d, what: counted.append(what),
    )
    await instance_import._links(run)  # type: ignore[arg-type]
    assert counted == ["sso_links"]  # the receipt counts what landed
    ((_sql, args),) = _sent(postgres, "INSERT INTO loom.sso_links")
    assert args[:4] == (["a@x.io"], ["acme"], ["alice"], [True])
    assert postgres.changed == ["acme"]
    assert "not imported" in caplog.text


async def test_a_release_unlinks_the_account_in_one_statement(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = pg_sso_links._LINKED_TO
    postgres.answers[linked] = [
        {"email": e, "org": "acme", "namespace": "alice", "linked": True}
        for e in ("a@x.io", "b@x.io")
    ]
    recorded: list[governance_journal.Change] = []

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        recorded.extend(changes)
        return []

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "postgres")
    monkeypatch.setattr(governance_journal, "record", record)
    await sso_links.forget_account("acme", "alice", "op")
    # The links it drops are read under their locks first, and those rows are what its
    # record compares: no second read.
    (locked, (sql, args)) = _sent(postgres, "loom.sso_links")
    assert locked == (pg_sso_links._LINKED_TO, ("acme", "alice"))
    assert sql == pg_sso_links._FORGET and args == ("acme", "alice", "op")
    assert postgres.changed == ["acme"]
    (change,) = recorded
    assert change.effect == "restrictive"
    assert [row["key"]["email"] for row in change.body["rows"]] == ["a@x.io", "b@x.io"]
    # No link to drop: no update, and the org's generations stay.
    postgres.sent.clear()
    postgres.answers[linked] = []
    await sso_links.forget_account("acme", "bob", "op")
    assert not _sent(postgres, "UPDATE loom.sso_links") and postgres.changed == ["acme"]


async def test_a_link_postgres_cannot_store_is_refused_before_any_statement(
    postgres: _Postgres,
) -> None:
    with pytest.raises(ValidationError):
        await pg_sso_links.write("a@x.io", [("acme", "a\x00")], "op", linked=True)
    with pytest.raises(ValidationError):
        await pg_sso_links.write("a@x.io", [("acme", "a" * pg.KEY_MAX_BYTES)], "op", linked=True)
    assert _sent(postgres, "INSERT") == [] and postgres.changed == []


async def test_each_read_refuses_until_the_copy_has_passed(postgres: _Postgres) -> None:
    postgres.answers["FROM loom.mode_step_passes"] = []
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        await sso_links.reaching("a@x.io")
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        await pg_sso_links.write("a@x.io", [("acme", "a")], "op", linked=True)
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        await pg_sso_links.linked_since("acme", "alice", 1_700_000_000, 36)
    assert _sent(postgres, "loom.sso_links") == [] and postgres.changed == []


async def test_the_link_time_read_joins_the_heads_and_is_sent_whatever_text_it_names(
    postgres: _Postgres,
) -> None:
    """A row of the link-time read refuses a token, so no answer stands in for the read:
    the statement is sent with text Postgres cannot store too, where it fails."""
    postgres.answers["AS newer"] = [{"newer": 1}]
    since = (1_700_000_000, 36)
    assert await pg_sso_links.linked_since("acme", "alice", *since) is True
    assert await pg_sso_links.linked_since("acme", "ali\x00ce", *since) is True
    first, second = _sent(postgres, "AS newer")
    assert first == (pg_sso_links._LINKED_SINCE, ("acme", "alice", *since))
    assert second[1][1] == "ali\x00ce"
    sql = pg_sso_links._LINKED_SINCE
    assert "FROM loom.namespaces AS n" in sql and "FROM loom.sso_links AS l" in sql
    # A link is matched to the address its account names, and to no address asked for.
    assert "l.email = n.contact_email" in sql and sql.count("l.email") == 1
    postgres.answers["AS newer"] = []
    assert await pg_sso_links.linked_since("acme", "alice", *since) is False


async def _copied() -> None:
    return None


async def _never(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("read past the refusal")


async def test_the_scim_census_refuses_until_the_links_are_copied(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its owner and contacts read every link as absent before the copy, and refuse each
    person whose email only a link verifies."""
    postgres.answers["FROM loom.mode_step_passes"] = []
    monkeypatch.setattr(cell_scim, "required", lambda *_: True)
    monkeypatch.setattr(revocation, "require_copied", _copied)
    monkeypatch.setattr(scim, "require_copied", _copied)
    monkeypatch.setattr(cell_scim, "_identity", _never)
    client = _Recorder(strict=True)
    monkeypatch.setattr(cell_scim.ch, "get_client", lambda: client)
    with pytest.raises(cell_ch.Refused, match=sso_links.STEP):
        await cell_scim.check(client, None, {}, (None, None), seconds=5.0)
    assert [a for sql, a in postgres.sent if "mode_step_passes" in sql] == [([sso_links.STEP],)]
    assert client.statements == []


def test_the_identity_reindex_refuses_until_the_links_are_copied(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would post each linked account unverified."""
    from server.cli import identity
    from server.identity.app import identity_reindex

    async def run(fn: Any) -> Any:
        return await fn(object())

    postgres.answers["FROM loom.mode_step_passes"] = []
    monkeypatch.setattr(identity_index, "on", lambda: True)
    monkeypatch.setattr(identity_reindex, "cell_orgs", _never)
    monkeypatch.setattr(identity, "run_connected", lambda fn, **_: asyncio.run(run(fn)))
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        identity._cmd_reindex(SimpleNamespace(org=""))  # type: ignore[arg-type]
    assert [a for sql, a in postgres.sent if "mode_step_passes" in sql] == [([sso_links.STEP],)]


async def test_with_clickhouse_alone_no_command_waits_for_the_links_copy(
    no_postgres: _Recorder,
) -> None:
    await sso_links.require_copied()
    assert no_postgres.statements == []


async def test_the_boot_copies_every_link_but_one_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    at = datetime(2026, 1, 1, 12, tzinfo=UTC)
    rows = [
        {
            "email": "a@x.io",
            "org": "acme",
            "namespace": "a",
            "linked": 1,
            "linked_by": "self",
            "linked_at": at.replace(tzinfo=None),
            "hosted_domain": "x.io",
            "issuer": ISSUER,
        },
        {
            "email": "b@x.io",
            "org": "acme",
            "namespace": "b\x00",
            "linked": 0,
            "linked_by": "op",
            "linked_at": at,
            "hosted_domain": "",
            "issuer": "",
        },
        {
            "email": "c@x.io",
            "org": "beta",
            "namespace": "c",
            "linked": 0,
            "linked_by": "op",
            "linked_at": at,
            "hosted_domain": "",
            "issuer": "",
        },
    ]
    read: list[Any] = []

    async def walk(ch: Any, table: str, key: Any, columns: Any, after: Any) -> Any:
        read.append((table, tuple(key), tuple(columns), after))
        return rows, None

    monkeypatch.setattr("server.core.boot_copies.walk", walk)
    assert boot.MODE_STEPS[sso_links.STEP] is boot._copy_sso_links
    step = boot.MODE_STEPS[sso_links.STEP](object(), Unfinished())
    assert step.clear is None
    page = await step.page(None)
    assert page.last is None and page.insert is not None
    conn = _Postgres()
    assert await page.insert(conn) == 1  # the status the insert answered
    assert read == [(MOVED, ("email", "org", "namespace"), pg_sso_links.COLUMNS, None)]
    ((sql, args),) = conn.sent
    assert sql.endswith("ON CONFLICT DO NOTHING")
    assert args[:4] == (["a@x.io", "c@x.io"], ["acme", "beta"], ["a", "c"], [True, False])
    assert args[5] == [at, at]
    assert "holds text or a key Postgres cannot store" in caplog.text
