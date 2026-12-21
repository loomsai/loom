"""The first write into an unregistered namespace inserts the registry row
`namespace.register` would have written — owner = the person whose own token wrote (none
on a name in use, for a service account's or a delegated token, or for a token of another
org), kind by prefix, retention_days 0 — and nothing else: no ALTER, no TTL."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.app import namespace_autoregister as ar
from server.identity.store.namespace_census import STATE_TABLES
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]


class _RecordingCH:
    """Records every statement the path emits, whatever the method."""

    def __init__(self, existing: bool = False, fail: bool = False) -> None:
        self.existing = existing
        self.fail = fail
        self.statements: list[tuple[str, str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        if self.fail:
            raise RuntimeError("ch down")
        self.statements.append(("query_one", sql, params))
        return {"present": 1} if self.existing else None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.statements.append(("query_all", sql, params))
        return []

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.statements.append(("execute", sql, params))

    async def command(self, sql: str, *a: Any, **kw: Any) -> None:
        self.statements.append(("command", sql, None))

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.statements.append(("insert", table, None))
        self.inserts.append((table, rows))


class _Auth:
    def __init__(self, subject: str = "b5-memo-bench", org: str = "o") -> None:
        self.subject = subject
        self.org = org


def _principal(
    subject: str,
    org: str = "o",
    *,
    service_account: bool = False,
    creator: str = "",
    personal: bool = False,
    acting_for: bool = False,
    pinned: str = "",
) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=service_account,
        creator=creator,
        reads_as_creator=personal,
        impersonated_by="gateway" if acting_for else "",
        read_user_id=pinned,
    )


def _end_user(user: str) -> AuthInfo:
    """An end user's token, which its issuer signs: `user:<id>`, pinned to the user's rows."""
    return AuthInfo(
        subject=f"user:{user}",
        org="o",
        namespaces=(),
        roles=(Role.VIEWER,),
        is_service_account=False,
        impersonated_by="chat-app",
        read_scope="own_user",
        read_user_id=user,
    )


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    ar.forget_all()


def _texts(ch: _RecordingCH) -> str:
    return "\n".join(sql for _, sql, _ in ch.statements)


@pytest.mark.asyncio
async def test_first_write_inserts_the_register_row_with_no_ttl_side_effect() -> None:
    ch = _RecordingCH()
    harness = _principal("b5-memo-bench", "clickhouse")  # a person's own token
    inserted = await ar.ensure_registered(
        "clickhouse", "lme-e1-abc", auth=harness, op_name="memory.set", ch=ch
    )
    assert inserted is True
    tables = [t for t, _ in ch.inserts]
    # The owner row is the only write: no grant (an owner row is not
    # elevation — a shared writer subject would gain admin on every
    # namespace it touched and its wildcard-token searches would fan out
    # across all of them), no DDL.
    assert tables == ["loom.namespaces"]
    row = ch.inserts[0][1][0]
    assert row["owner_email"] == "b5-memo-bench"
    assert row["kind"] == "bench"
    assert row["retention_days"] == 0 and row["warm_days"] == 0
    assert row["active"] is True and row["visibility"] == "private"
    assert row["conversation_logging_enabled"] is False
    assert ar.AUTO_REGISTER_TAG in row["tags"] and "bench" in row["tags"]
    # The gate of the record: zero DDL from this path, of any shape. The in-use read
    # names the grants table; nothing else may.
    text = "\n".join(sql for _, sql, _ in ch.statements if "AS in_use" not in sql).upper()
    for forbidden in ("ALTER", "MODIFY TTL", "MATERIALIZE TTL", "TTL ", "NAMESPACE_GRANTS"):
        assert forbidden not in text, f"auto-register emitted {forbidden!r}"
    kinds = [k for k, _, _ in ch.statements]
    assert kinds == ["query_one", "query_one", "insert"]


@pytest.mark.asyncio
async def test_the_row_is_the_register_handlers_row() -> None:
    """Same builder, same defaults: what a bare write creates is what the
    form would have created for owner/kind/retention 0."""
    from datetime import datetime

    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app.namespace import registry_row

    ch = _RecordingCH()
    await ar.ensure_registered(
        "o", "team-kb", auth=_principal("alice"), op_name="memory.set", ch=ch
    )
    auto = ch.inserts[0][1][0]
    form = registry_row(
        NamespaceRegisterInput(org="o", namespace="team-kb", owner_email="alice"),
        None,
        datetime(2026, 1, 1),
    )
    for key in form:
        if key in ("description", "tags", "created_at", "updated_at"):
            continue
        assert auto[key] == form[key], key
    assert auto["kind"] == "memory"
    assert set(auto) == set(form)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("lme-e1-abc", "bench"),
        ("bench-run-7", "bench"),
        ("code-acme", "memory"),
        ("team-kb", "memory"),
    ],
)
async def test_register_and_first_write_classify_a_fresh_name_alike(name: str, kind: str) -> None:
    """`namespace.register` with no kind and a bare first write land the same kind for a
    fresh name, so registering a bench corpus first does not keep it out of the gc and
    the bench traffic class. A code namespace is `code` only when the code plane says so."""
    from datetime import datetime

    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app.namespace import registry_row

    ch = _RecordingCH()
    await ar.ensure_registered("o", name, auth=_principal("alice"), op_name="memory.set", ch=ch)
    form = registry_row(
        NamespaceRegisterInput(org="o", namespace=name, owner_email="alice"),
        None,
        datetime(2026, 1, 1),
    )
    assert ch.inserts[0][1][0]["kind"] == form["kind"] == kind


def test_register_kind_explicit_or_stored_beats_the_name() -> None:
    from datetime import datetime

    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app.namespace import registry_row

    now = datetime(2026, 1, 1)
    explicit = NamespaceRegisterInput(org="o", namespace="lme-x", owner_email="a", kind="memory")
    assert registry_row(explicit, None, now)["kind"] == "memory"
    code = NamespaceRegisterInput(org="o", namespace="lme-x", owner_email="a", kind="code")
    stored = registry_row(code, None, now)
    assert stored["kind"] == "code"
    bare = NamespaceRegisterInput(org="o", namespace="lme-x", owner_email="a")
    assert registry_row(bare, stored, now)["kind"] == "code"


def test_owner_of_an_auto_registered_row_may_complete_its_registration() -> None:
    from server.identity.app.namespace import _is_auto_registered_owner

    auto_row = {"owner_email": "bob@x", "tags": [ar.AUTO_REGISTER_TAG, "bench"]}
    assert _is_auto_registered_owner(auto_row, "bob@x")
    assert not _is_auto_registered_owner(auto_row, "eve@x")
    assert not _is_auto_registered_owner(auto_row, "")
    # a row registered through the form keeps the admin-grant rule
    assert not _is_auto_registered_owner({"owner_email": "bob@x", "tags": []}, "bob@x")


class _InUseCH(_RecordingCH):
    """No registry row, but the name already holds state."""

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.statements.append(("query_one", sql, params))
        return {"in_use": 1} if "AS in_use" in sql else None


async def _first_write(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, ch: _RecordingCH | None = None
) -> dict[str, Any]:
    """The row the transport hook registers for a `memory.set` by `auth` into a name with no
    row (`ch` answers the reads; by default the name holds nothing). A token is granted
    nothing; a call without one, on a single-user server, is."""
    ch = ch or _RecordingCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    op = OPERATIONS_BY_NAME["memory.set"]
    assert await ar.maybe_autoregister(op, org="o", namespace="team", auth=auth)
    tables = [table for table, _ in ch.inserts]
    assert ("loom.namespace_grants" in tables) == (auth is None)
    [row] = next(rows for table, rows in ch.inserts if table == "loom.namespaces")
    return row


@pytest.mark.asyncio
async def test_a_persons_first_write_names_them_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    row = await _first_write(monkeypatch, _principal("alice"))
    assert (row["owner_email"], row["updated_at"]) == ("alice", ar.AUTO_ROW_VERSION)


@pytest.mark.asyncio
async def test_a_service_accounts_first_write_names_no_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom mint-token --subject qa-agent-bot` without `--user-token` is a service account
    made from no other token: no person uses it as their own, so nobody owns what it writes
    first."""
    row = await _first_write(monkeypatch, _principal("qa-agent-bot", service_account=True))
    assert (row["owner_email"], row["updated_at"]) == ("", ar.OWNERLESS_ROW_VERSION)
    assert row["description"] == "Auto-registered on first write (memory.set) by qa-agent-bot."


@pytest.mark.asyncio
async def test_the_write_that_registers_a_name_with_no_owner_is_told_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody but an admin of the namespace or of the org may then change its settings or
    decide who manages it, so the write's answer says so (`memory.set`'s advisories), for
    that namespace alone."""
    await _first_write(monkeypatch, _principal("qa-agent-bot", service_account=True))
    advisory = ar.ownerless_advisory("o", "team")
    assert advisory is not None and advisory.startswith("ownerless_namespace: ")
    assert "'team'" in advisory and "An admin of this namespace or of the org" in advisory
    assert ar.ownerless_advisory("o", "other") is None


@pytest.mark.asyncio
async def test_the_write_that_names_its_owner_is_told_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _first_write(monkeypatch, _principal("alice"))
    assert ar.ownerless_advisory("o", "team") is None


@pytest.mark.asyncio
async def test_memory_set_carries_the_ownerless_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
    from server.memory.app import write

    async def _inner(input: MemorySetInput, **_: object) -> MemorySetOutput:
        return MemorySetOutput(
            version=1, memory_id="m1", namespace=input.namespace, memory_key=input.memory_key
        )

    monkeypatch.setattr(write, "_handle_memory_set", _inner)
    await _first_write(monkeypatch, _principal("qa-agent-bot", service_account=True))
    inp = MemorySetInput(
        org="o", namespace="team", agent="a", memory_key="k", value="fact", classify=False
    )
    out = await write.handle_memory_set(inp)
    assert [a.split(":")[0] for a in out.advisories] == ["ownerless_namespace"]


class _GrantedCH(_RecordingCH):
    """No registry row, and a live grant on o/team: only the in-use statement's grant
    branch, with its live-grant condition and bound to that name, finds it."""

    granted = False

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.statements.append(("query_one", sql, params))
        branch = f"(SELECT 1 FROM loom.namespace_grants {STATE_TABLES['loom.namespace_grants']} "
        if "AS in_use" in sql and branch in sql and params == {"org": "o", "ns": "team"}:
            self.granted = True
            return {"in_use": 1}
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service_account", "personal"),
    [(True, False), (True, True), (False, False)],
    ids=["dashboard-token", "my-coding-agent-token", "child-token"],
)
async def test_a_delegated_tokens_first_write_names_no_owner(
    monkeypatch: pytest.MonkeyPatch, service_account: bool, personal: bool
) -> None:
    """A delegated token that can write has a service account's subject (`sa:<name>-<hex>`),
    so it names nobody before the grant through which the gate admitted it is read; the row
    names the token in its description."""
    token = _principal(
        "sa:ci-0a1b2c", service_account=service_account, creator="alice", personal=personal
    )
    ch = _GrantedCH()
    row = await _first_write(monkeypatch, token, ch)
    assert (row["owner_email"], row["updated_at"]) == ("", ar.OWNERLESS_ROW_VERSION)
    assert row["description"] == "Auto-registered on first write (memory.set) by sa:ci-0a1b2c."
    assert not ch.granted


@pytest.mark.asyncio
async def test_a_live_grant_on_the_name_takes_it_from_its_first_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grant a delegated token's creator holds on the name puts it in use, whoever
    `row_owner` would name: alice's own first write there names nobody."""
    ch = _GrantedCH()
    row = await _first_write(monkeypatch, _principal("alice"), ch)
    assert ch.granted
    assert (row["owner_email"], row["updated_at"]) == ("", ar.OWNERLESS_ROW_VERSION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        _principal("sa:x"),
        _principal("SA:X"),
        _principal("sa:deploy-bot:triage"),
        _principal("ana", pinned="u1"),
    ],
    ids=["sa-subject-user-token", "sa-subject-any-case", "agent-user-token", "pinned-to-a-user"],
)
async def test_a_token_no_person_writes_as_their_own_names_no_owner(
    monkeypatch: pytest.MonkeyPatch, token: AuthInfo
) -> None:
    """`loom mint-token --subject sa:x --user-token` carries no `sa` claim, but an `sa:`
    subject is never a person's; a token pinned to one end user's rows (`--read-user-id`)
    writes for that user, not as a person."""
    row = await _first_write(monkeypatch, token)
    assert (row["owner_email"], row["updated_at"]) == ("", ar.OWNERLESS_ROW_VERSION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("acted_for", "owner"),
    [
        ("alice", "alice"),
        ("sa:deploy-bot", ""),
        ("sa:deploy-bot:triage", ""),
        ("SA:Deploy-Bot", ""),
    ],
)
async def test_a_request_acting_for_a_subject_names_that_subject_unless_a_bot(
    monkeypatch: pytest.MonkeyPatch, acted_for: str, owner: str
) -> None:
    """A trusted caller's service account acting for alice (`X-Loom-On-Behalf-Of`) writes
    as alice, who owns the name. Acting for a bot or one of its agents, which the acted-for
    check admits, it names nobody."""
    token = _principal(acted_for, service_account=True, acting_for=True)
    row = await _first_write(monkeypatch, token)
    assert row["owner_email"] == owner


@pytest.mark.asyncio
async def test_a_first_write_from_another_org_records_no_owner() -> None:
    ch = _RecordingCH()
    assert await ar.ensure_registered(
        "o", "team", auth=_principal("ann", "a"), op_name="memory.set", ch=ch
    )
    [(_, [row])] = ch.inserts
    assert row["owner_email"] == "" and row["updated_at"] == ar.OWNERLESS_ROW_VERSION


@pytest.mark.asyncio
async def test_a_first_write_into_a_name_in_use_records_no_owner() -> None:
    from server.identity.app.namespace import _is_auto_registered_owner

    ch = _InUseCH()
    assert await ar.ensure_registered(
        "o", "legacy", auth=_principal("w"), op_name="memory.set", ch=ch
    )
    [(_, [row])] = ch.inserts
    assert row["owner_email"] == ""
    assert not _is_auto_registered_owner(row, "w")
    # A racing first write that found the name free wins under FINAL.
    assert row["updated_at"] < ar.AUTO_ROW_VERSION


@pytest.mark.asyncio
async def test_a_name_postgres_holds_memory_of_records_no_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import ledger_reads

    async def held(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(ledger_reads, "pg_holds_namespace", held)
    ch = _RecordingCH()
    assert await ar.ensure_registered(
        "o", "legacy", auth=_principal("w"), op_name="memory.set", ch=ch
    )
    [(_, [row])] = ch.inserts
    assert row["owner_email"] == ""


@pytest.mark.asyncio
async def test_rows_a_read_left_do_not_take_the_name_from_its_first_writer() -> None:
    from server.erasure.app import ledger_reads

    class _TracedCH(_RecordingCH):
        """In use when the statement reads any of `held`."""

        def __init__(self, held: set[str]) -> None:
            super().__init__()
            self.held = held

        async def query_one(self, sql: str, params: dict[str, Any] | None = None):
            self.statements.append(("query_one", sql, params))
            found = any(f"FROM {t} " in sql for t in self.held)
            return {"in_use": 1} if "AS in_use" in sql and found else None

    assert ar.READ_TRACES <= set(ledger_reads.namespace_tables())
    cases = ((set(ar.READ_TRACES), "w"), ({"loom.memory"}, ""), ({"loom.namespace_grants"}, ""))
    for held, owner in cases:
        ar.forget_all()
        ch = _TracedCH(held)
        assert await ar.ensure_registered(
            "o", "n", auth=_principal("w"), op_name="memory.set", ch=ch
        )
        [(_, [row])] = ch.inserts
        assert row["owner_email"] == owner


@pytest.mark.asyncio
async def test_existing_row_is_not_rewritten_and_is_cached() -> None:
    ch = _RecordingCH(existing=True)
    assert (
        await ar.ensure_registered("o", "n", auth=_principal("s"), op_name="memory.set", ch=ch)
        is False
    )
    assert ch.inserts == []
    assert (
        await ar.ensure_registered("o", "n", auth=_principal("s"), op_name="memory.set", ch=ch)
        is False
    )
    assert len(ch.statements) == 1, "the second call is a set lookup, no read"


@pytest.mark.asyncio
async def test_registry_failure_never_raises_and_does_not_cache() -> None:
    ch = _RecordingCH(fail=True)
    assert (
        await ar.ensure_registered("o", "n", auth=_principal("s"), op_name="memory.set", ch=ch)
        is False
    )
    assert ("o", "n") not in ar._known
    ch.fail = False
    assert (
        await ar.ensure_registered("o", "n", auth=_principal("s"), op_name="memory.set", ch=ch)
        is True
    )


def test_kind_follows_the_bench_prefix_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ar.classify_kind("lme-9f2a") == "bench"
    assert ar.classify_kind("mab-cr-7") == "bench"
    assert ar.classify_kind("ma-verbatim-3") == "bench"
    assert ar.classify_kind("ma-other") == "memory"
    assert ar.classify_kind("demo-full") == "memory"
    monkeypatch.setattr(settings, "namespace_bench_prefixes", "zz-")
    assert ar.classify_kind("lme-9f2a") == "memory" and ar.classify_kind("zz-1") == "bench"


def test_should_autoregister_is_write_shaped_and_skips_the_operator_planes() -> None:
    ops = OPERATIONS_BY_NAME
    assert ar.should_autoregister(ops["memory.set"], "o", "n")
    assert ar.should_autoregister(ops["memory.bulk_set"], "o", "n")
    assert ar.should_autoregister(ops["knowledge.add"], "o", "n")
    # reads never register
    assert not ar.should_autoregister(ops["memory.search"], "o", "n")
    assert not ar.should_autoregister(ops["memory.get"], "o", "n")
    # ops ON a namespace, an org admin's ops, the code plane and the operator planes
    # are skipped
    for name in (
        "extraction_policy.set",
        "extraction_policy.clear",
        "org.set_model_calls",
        "namespace.register",
        "namespace.delete",
        "code.reindex",
        "blacklist.add",
        "grants.create",
        "policy.set",
    ):
        assert not ar.should_autoregister(ops[name], "o", "n"), name
    # a missing or wildcard identity registers nothing
    for org, ns in ((None, "n"), ("o", None), ("-", "n"), ("o", "-"), ("o", "*"), ("", "n")):
        assert not ar.should_autoregister(ops["memory.set"], org, ns)


def test_disabled_by_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "namespace_autoregister_enabled", False)
    assert not ar.should_autoregister(OPERATIONS_BY_NAME["memory.set"], "o", "n")


@pytest.mark.asyncio
async def test_hook_requires_a_subject_or_a_single_user_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call without a token registers on a server with sign-in off and another
    identity provider, or does not on a single-user server, or when a token without a
    subject registers."""
    calls: list[tuple[str, str, Any, str]] = []

    async def _fake(org, ns, *, auth, op_name, ch=None):
        calls.append((org, ns, auth, op_name))
        return True

    monkeypatch.setattr(ar, "ensure_registered", _fake)
    monkeypatch.setattr(settings, "auth_required", False)
    op = OPERATIONS_BY_NAME["memory.set"]
    bob = _Auth("bob")
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    assert await ar.maybe_autoregister(op, org="o", namespace="n", auth=None) is False
    assert await ar.maybe_autoregister(op, org="o", namespace="n", auth=_Auth("")) is False
    assert await ar.maybe_autoregister(op, org="o", namespace="n", auth=bob) is True
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    assert await ar.maybe_autoregister(op, org="o", namespace="n", auth=None) is True
    # The principal goes along: the row's owner is read from it only when a row is written.
    assert calls == [("o", "n", bob, "memory.set"), ("o", "n", None, "memory.set")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("single_user", "owner", "writer"),
    [("you", "you", "you"), ("", "", "a call without a token")],
)
async def test_a_single_user_servers_first_write_without_a_token_registers(
    monkeypatch: pytest.MonkeyPatch, single_user: str, owner: str, writer: str
) -> None:
    """Fails when a write without a token on a single-user server leaves its namespace out
    of the registry (and so out of every listing), names an owner other than the single
    user on a server only this machine reaches, or names one where others reach it, or
    leaves the single user unable to manage the namespace (restore into it, change its
    settings) for want of the admin grant `namespace.register` would have written."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr("server.auth.single_user.single_user_subject", lambda: single_user)
    ch = _RecordingCH()
    row = await _first_write(monkeypatch, None, ch)  # type: ignore[arg-type]
    assert row["owner_email"] == owner
    assert row["description"] == f"Auto-registered on first write (memory.set) by {writer}."
    [grant] = next(rows for table, rows in ch.inserts if table == "loom.namespace_grants")
    assert (grant["subject"], grant["role"], grant["namespace"]) == ("you", "admin", "team")
    assert ar.ownerless_advisory("o", "team") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "registers"), [("single-user", True), ("gateway", False)])
async def test_the_gate_registers_a_call_without_a_token_on_a_single_user_server_only(
    monkeypatch: pytest.MonkeyPatch, provider: str, registers: bool
) -> None:
    """Fails when the post-gate step both transports run (`gates.admitted`) skips a call
    without a token on a single-user server, or registers one with sign-in off under
    another identity provider."""
    from server.transport.gates import Target, admitted

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", provider)
    monkeypatch.setattr("server.auth.single_user.single_user_subject", lambda: "you")
    ch = _RecordingCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    target = Target(org="o", namespace="team", named_namespace="team", register_namespace="team")
    await admitted(OPERATIONS_BY_NAME["memory.set"], None, target, transport="http")
    assert any(table == "loom.namespaces" for table, _ in ch.inserts) is registers


@pytest.mark.asyncio
async def test_a_single_user_servers_write_under_a_bench_prefix_registers_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write without a token on a single-user server registers a bench
    namespace, which the namespace gc erases once idle, and which a token's first write
    under the same prefix still registers."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr("server.auth.single_user.single_user_subject", lambda: "you")
    op = OPERATIONS_BY_NAME["memory.set"]
    for auth, kind in ((None, "memory"), (_principal("alice"), "bench")):
        ar.forget_all()
        ch = _RecordingCH()
        monkeypatch.setattr("server.core.ch.get_client", lambda ch=ch: ch)
        assert await ar.maybe_autoregister(op, org="o", namespace="td-groceries", auth=auth)
        [row] = next(rows for table, rows in ch.inserts if table == "loom.namespaces")
        assert (row["kind"], "bench" in row["tags"]) == (kind, kind == "bench")


@pytest.mark.asyncio
async def test_a_single_user_servers_failed_grant_registers_nothing_until_the_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the registration without a token writes its row before the single user's
    admin grant: a row whose grant then failed reads as registered, and the user never
    becomes its admin."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr("server.auth.single_user.single_user_subject", lambda: "you")

    class _GrantFailsOnce(_RecordingCH):
        failed = False

        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None
        ) -> None:
            if table == "loom.namespace_grants" and not self.failed:
                self.failed = True
                raise RuntimeError("grant insert failed")
            await super().insert(table, rows, settings)

    ch = _GrantFailsOnce()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    op = OPERATIONS_BY_NAME["memory.set"]
    assert not await ar.maybe_autoregister(op, org="o", namespace="team", auth=None)
    assert "loom.namespaces" not in {table for table, _ in ch.inserts}
    assert await ar.maybe_autoregister(op, org="o", namespace="team", auth=None)
    assert {"loom.namespace_grants", "loom.namespaces"} <= {table for table, _ in ch.inserts}


@pytest.mark.asyncio
async def test_a_single_user_servers_new_name_of_another_alphabet_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write without a token on a single-user server starts a namespace whose
    name breaks the rule, which a signed-in server refuses."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr("server.auth.single_user.single_user_subject", lambda: "you")
    ch = _RecordingCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    with pytest.raises(ar.NewNameRefused):
        await ar.maybe_autoregister(
            OPERATIONS_BY_NAME["memory.set"], org="o", namespace="Team", auth=None
        )
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_writer_of_another_org_owns_nothing_and_an_org_wide_one_may(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = await _first_write(monkeypatch, _principal("ann", "a"))
    ar.forget_all()
    org_wide = await _first_write(monkeypatch, _principal("ops", "*"))
    assert (other["owner_email"], org_wide["owner_email"]) == ("", "ops")


def test_both_transports_call_the_hook_after_authorization() -> None:
    """Both transports run the shared gate (`gates.authorize`, which runs
    `check_authorized` through `authorize_op`), then the namespace rate tier, then the
    post-gate step (`gates.admitted`), which is what calls the hook: a call the limiter
    refuses registers nothing."""
    tiers = {
        "server/transport/http.py": "_rate_limit(op, response, call, target)",
        "server/transport/mcp_call.py": "await _namespace_tier_refusal(call, traffic_class)",
    }
    for rel, tier in tiers.items():
        src = (ROOT / rel).read_text()
        assert "await gates.authorize(" in src, rel
        assert src.index(tier) < src.index("await gates.admitted("), rel
    gate = (ROOT / "server/transport/gates.py").read_text()
    authorize = gate.split("async def authorize(", 1)[1].split("\nasync def ", 1)[0]
    assert "await authorize_op(" in authorize and "await admitted(" not in authorize
    body = gate.split("async def admitted(", 1)[1]
    assert "maybe_autoregister(" in body
    assert body.index("note_restricted_access(") < body.index("maybe_autoregister(")


def test_a_retention_zero_row_changes_no_ttl_clause() -> None:
    """The reconcile worker recomposes table TTLs from registry rows with a
    non-zero retention; a row the hook writes carries 0 and is not even
    fetched."""
    from server.storage import retention_overrides as ro

    src = inspect.getsource(ro.fetch_namespace_overrides)
    assert "retention_days > 0 OR warm_days > 0" in src
    auto_row = {"org": "o", "namespace": "lme-x", "retention_days": 0, "warm_days": 0}
    with_row = ro._retention_clause(ro.TARGETS[0], global_days=0, namespace_overrides=[auto_row])
    without = ro._retention_clause(ro.TARGETS[0], global_days=0, namespace_overrides=[])
    assert with_row == without is None


def test_bench_kind_is_a_valid_register_kind() -> None:
    from server.identity.api.models import NamespaceRegisterInput

    inp = NamespaceRegisterInput(org="o", namespace="lme-1", owner_email="x", kind="bench")
    assert inp.kind == "bench"


@pytest.mark.asyncio
async def test_a_personal_collection_registers_on_its_first_write() -> None:
    from server.core.principals import personal_name

    ch = _RecordingCH()
    name = personal_name("o", "user:a")
    assert await ar.ensure_registered(
        "o", name, auth=_end_user("a"), op_name="knowledge.upsert", ch=ch
    )
    [(table, [row])] = ch.inserts
    assert (table, row["namespace"], row["kind"], row["owner_email"]) == (
        "loom.namespaces",
        name,
        "personal",
        "user:a",
    )
