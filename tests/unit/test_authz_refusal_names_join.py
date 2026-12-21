"""A refusal on a repository namespace says how to join it, where a join could help.

Every code row is private and the join is the read, so a principal holding no grant on a
code namespace is one click from access — the refusal text must say so, and so must the
refusal of a member's own write on a repository that a scoped token's write claim or a
delegated token's claim reaches, which membership admits at any ceiling: a grant to a
scoped token's subject, or a delegated token's creator's join where it would make its
subject a member. A caller whose live grant there is below the role is a member already,
whose remedy is a raised grant; for a delegated token, the grant is its creator's. A
scoped token whose grant allows the role is refused by its own role, whose remedy is a
token minted with it. A join does not help a scoped token whose own role refuses any
other op, or a delegated token whose ceiling refuses any op but a member's write its
claim reaches. Their refusals say nothing of it, nor does a refusal on an ordinary
memory namespace or a restricted one. A role refusal on a repository or a memory
namespace also says how the role is held. Pure unit: the repo config and the grant
lookup are patched; no CH (the scoped-resolve path is CH-free by invariant and this pins
that it makes no read: the `plane` fixture fails a test that reached the fake CH
client)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace

import pytest

import server.auth.authz as authz
from server.auth import service_accounts
from server.auth.jwt import AuthInfo
from server.code.app import member_writes
from server.operations.base import Role, grant_rank

ORG = "clickhouse"
CODE_NS = "code-clickhouse"
MEMORY_NS = "team-notes"
# The hints a refusal on a repository ends with, word for word: the caller's own join, and
# a scoped token's, which cannot call namespace.join: a maintainer's grant to its subject.
JOIN = (
    " This is a repository namespace: join it with namespace.join and role viewer, or from the "
    "dashboard's Repositories page while no request waits on it, or call code.repos to see "
    "what you can join."
)
SCOPED_GRANT = (
    " This is a repository namespace: a maintainer of it can grant the token's subject viewer "
    "there with grants.create."
)
SCOPED_ADMIN_GRANT = (
    " This is a repository namespace: a maintainer of it can grant the token's subject admin "
    "there with grants.create."
)
SCOPED_HOW = "To hold it: a token minted with {role} on that namespace; a grant does not raise a scoped token."
# Where the token does not name the namespace, it never read the grant that caps a new one.
UNNAMED_HOW = (
    "To hold it: a token minted with {role} on that namespace (capped at any grant its "
    "subject holds there); a grant does not raise a scoped token."
)
NO_WRITE_HOW = (
    "To hold it: a token minted with {role} on that namespace and in its write claim; a grant "
    "does not raise a scoped token."
)
# A write that is not a member's own needs a maintainer's grant, which a reader's join does not give.
MAINTAINER_HINT = (
    " This is a repository namespace: ask the repository's maintainers for maintainer access "
    "with namespace.join and role admin, or from the dashboard's Repositories page while no "
    "request waits on any of its branches."
)
# A delegated token is admitted through its creator, whose join is the remedy: a reader's, or
# where only a maintainer's grant admits the call, a request for maintainer access.
CREATOR_JOIN = (
    "the account that created this token can join it with namespace.join and role viewer, or "
    "from the dashboard's Repositories page while no request waits on it."
)
CREATOR_ASK = (
    "the account that created this token can ask the repository's maintainers for maintainer "
    "access with namespace.join and role admin, or from the dashboard's Repositories page "
    "while no request waits on any of its branches."
)
# The grant read the plane fixture replaces, for a test that reads through inheritance.
_LOOKUP_GRANT = authz._lookup_grant
# A member's own write on a repository (`member_writes.CODE_MEMBER_WRITE_OPS`); each takes writer.
MEMBER_SET = SimpleNamespace(name="memory.set", required_role=Role.WRITER)
MEMBER_WRITES = pytest.mark.parametrize(
    "op",
    [
        SimpleNamespace(name=n, required_role=Role.WRITER)
        for n in sorted(member_writes.CODE_MEMBER_WRITE_OPS)
    ],
    ids=lambda op: op.name,
)


def _scoped(
    ns: str = "shared-notes", role: str = "writer", write: tuple[str, ...] = ()
) -> AuthInfo:
    return AuthInfo(
        subject="sa:indexer",
        org=ORG,
        namespaces=(ns,),
        roles=(),
        is_service_account=True,
        ns_roles=((ns, role),),
        write_namespaces=write,
    )


def _flat_viewer(namespace: str = "personal") -> AuthInfo:
    return AuthInfo(
        subject="someone@x",
        org=ORG,
        namespaces=(namespace,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`code-clickhouse` is the one configured repository; nobody holds a
    grant; nothing is restricted or closed (the org's classification snapshot, which the
    gate reads before refusing, lists no row); ClickHouse is unreachable on purpose, and a
    test that reached it fails at teardown, since the reads that catch the error only mark
    the refusal unverified."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch
    from server.identity.app import namespace_classification

    class _Cfg:
        org_readable = False
        classification = "standard"

    monkeypatch.setattr(
        repos,
        "config_entry",
        lambda org, ns: _Cfg() if (org, ns) == (ORG, CODE_NS) else None,
    )

    async def _no_grant(org, ns, subject):
        return None

    async def _not_restricted(org, ns):
        return False

    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())

    reads: list[None] = []

    def _no_ch():
        reads.append(None)
        raise AssertionError("authz refusal must not read ClickHouse")

    monkeypatch.setattr(ch, "get_client", _no_ch)
    yield
    assert not reads, "the gate read ClickHouse"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [
        # A bot's or an agent's scoped token: its subject holds no other token to join with.
        pytest.param(_scoped(), id="service-account"),
        # grants.create takes a person's spelling too, whatever the token's `sa` claim says.
        pytest.param(
            replace(_scoped(), subject="alice@example.com", is_service_account=False),
            id="person",
        ),
    ],
)
async def test_scoped_token_refused_on_a_repository_names_the_grant(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    """Refused a read of a repository its role map does not name, a scoped token is told of
    a maintainer's viewer grant to its subject, and admitted once its subject holds one."""
    granted = False

    async def _grant(*_a: object) -> Role | None:
        return Role.VIEWER if granted else None

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)
    msg = str(ei.value)
    assert f"cannot access '{ORG}/{CODE_NS}'" in msg
    assert msg.endswith(SCOPED_GRANT)
    granted = True
    await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [frozenset(), frozenset({CODE_NS})], ids=["open", "closed"])
async def test_scoped_token_capped_on_a_repository_it_names_names_the_grant(
    plane, monkeypatch: pytest.MonkeyPatch, closed: frozenset[str]
) -> None:
    """A scoped token whose role map names the repository, capped at a grant row that is not
    live (a pending request), is refused a read with the capped text and told of a
    maintainer's viewer grant to its subject, and admitted once its subject holds one. Its
    claim names the repository, so on a closed one too: the grant admits there."""
    from server.identity.app import namespace_classification

    monkeypatch.setitem(namespace_classification._closed, ORG, closed)
    held: str | None = None

    async def _cap(*_a: object) -> int:
        return grant_rank(held) if held else 0

    async def _inherits_none(*_a: object) -> None:
        return None

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits_none)
    auth = _scoped(CODE_NS, "viewer")
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"the reach of this token on '{ORG}/{CODE_NS}' goes no further than the grant held there, "
        f"which does not allow VIEWER.{SCOPED_GRANT}"
    )
    assert not getattr(ei.value, "unverified", False)
    held = "viewer"
    await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
async def test_scoped_token_refused_a_write_on_a_repository_is_not_told_to_join(plane) -> None:
    """The scoped-token branch itself (not the grant fall-through) refuses a WRITER
    check on a repository for an op other than a member's own write, and a join would not
    lift the token's own role."""
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(_scoped(), Role.WRITER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"scoped token: WRITER required on '{ORG}/{CODE_NS}'; token grants no access there. "
        f"{UNNAMED_HOW.format(role='WRITER')}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "cap", "said"),
    [
        pytest.param(_scoped(CODE_NS, "writer"), 0, "no access there.", id="grant-gone"),
        pytest.param(
            _scoped(CODE_NS, "viewer"),
            None,
            "VIEWER there. To hold it: a token minted with WRITER on that namespace.",
            id="no-grant-row",
        ),
    ],
)
@MEMBER_WRITES
async def test_a_scoped_token_s_member_write_on_a_repository_names_the_grant(
    plane,
    monkeypatch: pytest.MonkeyPatch,
    auth: AuthInfo,
    cap: int | None,
    said: str,
    op: SimpleNamespace,
) -> None:
    """A grant admits a repository member's own write (`member_writes`), so a scoped token's
    memory.set, memory.update or memory.delete on the repository it names is refused with a
    hint that names a maintainer's grant to its subject, and admitted once the subject holds
    one, through the transports' gate. Capped at a grant that is gone, it holds no access
    there whatever role it was minted with, and so would a token minted anew: only a token
    whose subject never held a grant there is told to mint one."""
    joined = False

    async def _cap(*_a: object) -> int | None:
        return grant_rank("viewer") if joined else cap

    async def _grant(*_a: object) -> Role | None:
        return Role.VIEWER if joined else None

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, op, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"scoped token: WRITER required on '{ORG}/{CODE_NS}'; token grants {said}{SCOPED_GRANT}"
    )

    joined = True
    await member_writes.authorize_op(auth, op, org=ORG, namespace=CODE_NS)
    assert member_writes.admitted_as_code_member()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "cap", "said"),
    [
        pytest.param(_scoped(), None, f"no access there. {UNNAMED_HOW}", id="unnamed"),
        pytest.param(
            _scoped(CODE_NS, "writer", write=("shared-notes",)),
            None,
            f"no write there. {NO_WRITE_HOW}",
            id="no-write-claim",
        ),
        pytest.param(
            _scoped(CODE_NS, "writer", write=("shared-notes",)),
            0,
            "no access there: its subject's grant is not live. To hold it: a token minted "
            "with {role} on that namespace and in its write claim, and a live grant.",
            id="no-write-claim-grant-gone",
        ),
    ],
)
async def test_a_scoped_token_that_may_not_write_a_repository_is_not_told_to_join(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, cap: int | None, said: str
) -> None:
    """The member-write join goes only to a token whose own write claim reaches the
    repository: a scoped token that names no repository, or whose write claim leaves this
    one out (with no grant row there, or one that is gone), is refused a member's write
    there with the scoped text. One whose role map names the repository is told its write
    claim leaves it out, and that it holds no write there; where its subject's grant row
    there is gone, that it holds no access there and needs a live grant there too, which
    is all a member's write asks of a grant."""

    async def _cap(*_a: object) -> int | None:
        return cap

    monkeypatch.setattr(authz, "claim_cap", _cap)
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"scoped token: WRITER required on '{ORG}/{CODE_NS}'; token grants "
        f"{said.format(role='WRITER')}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ceiling", "subject", "own_grant"),
    [
        pytest.param(Role.WRITER, "sa:bot", False, id="writer"),
        pytest.param(Role.VIEWER, "sa:bot", False, id="viewer"),
        pytest.param(Role.VIEWER, "ann", False, id="the-creator-s-own-subject"),
        pytest.param(Role.VIEWER, "sa:own", True, id="its-own-grant"),
    ],
)
@MEMBER_WRITES
async def test_a_delegated_token_s_member_write_on_a_repository_names_its_creator_s_join(
    plane,
    monkeypatch: pytest.MonkeyPatch,
    ceiling: Role,
    subject: str,
    own_grant: bool,
    op: SimpleNamespace,
) -> None:
    """Through the transports' gate, a delegated token's member write on a repository whose
    creator holds no grant there is told that its creator can join, even where its ceiling
    refuses the write, and is admitted once the creator has joined: the member rule admits a
    member's own write at any ceiling that reaches the repository, a viewer's included. Its
    grant read for the subject passes once the creator joins where the subject inherits the
    creator's grants, is the creator (a token minted from the person's own session), or
    holds a grant there of its own."""
    joined = False

    async def _grant(*_a: object, **_k: object) -> Role | None:
        return Role.VIEWER if joined else None

    async def _subject_grant(*_a: object, **_k: object) -> Role | None:
        return Role.VIEWER if joined or own_grant else None

    async def _none(*_a: object, **_k: object) -> None:
        return None

    async def _inherits(org: str, sub: str, **_k: object) -> str | None:
        return "ann" if sub == "sa:bot" else None

    monkeypatch.setattr(authz, "_creator_grant", _grant)
    monkeypatch.setattr(authz, "_check_creator", _none)
    monkeypatch.setattr(authz, "_lookup_grant", _subject_grant)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits)
    auth = AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=(CODE_NS,),
        roles=(ceiling,),
        is_service_account=subject.startswith("sa:"),
        creator="ann",
    )
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, op, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal {subject!r} cannot access '{ORG}/{CODE_NS}'. This is a repository namespace: "
        f"{CREATOR_JOIN}"
    )

    joined = True
    await member_writes.authorize_op(auth, op, org=ORG, namespace=CODE_NS)
    assert member_writes.admitted_as_code_member()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ceiling", "fails", "unverified"),
    [
        pytest.param(Role.VIEWER, "creator-grant", False, id="ceiling-creator-grant"),
        pytest.param(Role.VIEWER, "inheritance", False, id="ceiling-inheritance"),
        pytest.param(Role.VIEWER, "subject-grant", False, id="ceiling-subject-grant"),
        pytest.param(Role.WRITER, "inheritance", False, id="no-grant-inheritance"),
        # The creator's grant decides the call here: its failed read is the server's.
        pytest.param(Role.WRITER, "creator-grant", True, id="no-grant-creator-grant"),
    ],
)
async def test_a_read_only_the_wording_makes_leaves_a_refusal_verified(
    plane, monkeypatch: pytest.MonkeyPatch, ceiling: Role, fails: str, unverified: bool
) -> None:
    """A delegated token's member write refused by its ceiling, or by its creator's grant
    read as none, stays a verified refusal when a read made only for its hint fails; a
    failed read of the grant that decides the call marks it unverified."""
    from server.auth.fail_closed import note_unreadable

    subject_reads = 0

    async def _grant(*_a: object, **_k: object) -> None:
        if fails == "creator-grant":
            note_unreadable()

    async def _inherits(*_a: object, **_k: object) -> None:
        if fails == "inheritance":
            note_unreadable()

    async def _subject_grant(*_a: object, **_k: object) -> None:
        nonlocal subject_reads
        subject_reads += 1
        # The hint's read fails; the member rule's own read of the subject's grant lands.
        if fails == "subject-grant" and subject_reads == 1:
            note_unreadable()

    async def _none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(authz, "_creator_grant", _grant)
    monkeypatch.setattr(authz, "_check_creator", _none)
    monkeypatch.setattr(authz, "_lookup_grant", _subject_grant)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits)
    auth = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=(CODE_NS,),
        roles=(ceiling,),
        is_service_account=True,
        creator="ann",
    )
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert getattr(ei.value, "unverified", False) is unverified


def _delegated(namespaces: tuple[str, ...] = (CODE_NS,), subject: str = "sa:bot") -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=namespaces,
        roles=(Role.VIEWER,),
        is_service_account=True,
        creator="ann",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "member_op"),
    [
        pytest.param(_delegated(), False, id="any-other-op"),
        pytest.param(_delegated(("personal",)), True, id="claim-leaves-it-out"),
        pytest.param(
            _delegated(subject="sa:child"), True, id="made-with-another-service-account-s-token"
        ),
    ],
)
async def test_a_delegated_token_s_ceiling_refusal_names_no_join_a_join_would_not_lift(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, member_op: bool
) -> None:
    """A viewer-ceiling delegated token whose creator holds no grant on the repository is
    refused with no join hint where the creator's join would admit nothing: an op other
    than a member's own write, which a join lifts no ceiling for; a member's write the
    token's claim does not reach; and a member's write by a service account made with
    another service account's token, which holds no grant there and inherits that
    account's grants, not its creator's."""

    async def _none(*_a: object, **_k: object) -> None:
        return None

    async def _inherits(org: str, subject: str, **_k: object) -> str:
        return "sa:parent" if subject == "sa:child" else "ann"

    monkeypatch.setattr(authz, "_creator_grant", _none)
    monkeypatch.setattr(authz, "_check_creator", _none)
    monkeypatch.setattr(authz, "_lookup_grant", _none)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits)
    with pytest.raises(PermissionError) as ei:
        if member_op:
            await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
        else:
            await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == f"principal {auth.subject!r} cannot access '{ORG}/{CODE_NS}'"


@pytest.mark.asyncio
async def test_a_child_account_s_member_write_names_the_creator_s_join_through_its_parent(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service account made with another service account's token reads its grants
    through that account (`_lookup_grant`): where the parent holds a grant on the
    repository, the member rule admits the child's write once the token's creator joins,
    so its refusal says the creator can join."""
    joined = False

    async def _creator_grant(*_a: object, **_k: object) -> Role | None:
        return Role.VIEWER if joined else None

    async def _none(*_a: object, **_k: object) -> None:
        return None

    async def _grant_for(org: str, ns: str, subject: str) -> Role | None:
        return Role.VIEWER if subject == "sa:parent" else None

    async def _inherits(org: str, subject: str, **_k: object) -> str | None:
        return "sa:parent" if subject == "sa:child" else None

    monkeypatch.setattr(authz, "_creator_grant", _creator_grant)
    monkeypatch.setattr(authz, "_check_creator", _none)
    monkeypatch.setattr(authz, "_lookup_grant", _LOOKUP_GRANT)
    monkeypatch.setattr(authz, "grant_role_for", _grant_for)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits)
    auth = _delegated(subject="sa:child")
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal 'sa:child' cannot access '{ORG}/{CODE_NS}'. This is a repository namespace: "
        f"{CREATOR_JOIN}"
    )

    joined = True
    await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert member_writes.admitted_as_code_member()


@pytest.mark.asyncio
async def test_a_delegated_member_write_a_reader_join_would_not_admit_names_a_maintainer_join(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer-ceiling delegated token's member write where the creator's reader join would
    not make its subject a member (a service account made with another service account's
    token, holding no grant there): only a maintainer's grant admits the write, so the hint
    names role admin, and the write is admitted once the creator holds it."""
    creator_role: Role | None = None

    async def _creator_grant(*_a: object, **_k: object) -> Role | None:
        return creator_role

    async def _none(*_a: object, **_k: object) -> None:
        return None

    async def _inherits(org: str, subject: str, **_k: object) -> str:
        return "sa:parent"

    monkeypatch.setattr(authz, "_creator_grant", _creator_grant)
    monkeypatch.setattr(authz, "_check_creator", _none)
    monkeypatch.setattr(authz, "_lookup_grant", _none)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inherits)
    auth = AuthInfo(
        subject="sa:child",
        org=ORG,
        namespaces=(CODE_NS,),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="ann",
    )
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal 'sa:child' cannot access '{ORG}/{CODE_NS}'. This is a repository namespace: "
        f"{CREATOR_ASK}"
    )

    creator_role = Role.VIEWER
    with pytest.raises(PermissionError):
        await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
    assert not member_writes.admitted_as_code_member()

    creator_role = Role.ADMIN
    await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
async def test_a_delegated_read_on_a_repository_names_the_creator_s_reader_join(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated token's read of a repository whose creator holds no grant there: the
    creator's reader grant admits it, so the hint names role viewer."""
    creator_role: Role | None = None

    async def _creator_grant(*_a: object, **_k: object) -> Role | None:
        return creator_role

    async def _none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(authz, "_creator_grant", _creator_grant)
    monkeypatch.setattr(authz, "_check_creator", _none)
    auth = _delegated()
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal 'sa:bot' cannot access '{ORG}/{CODE_NS}'. This is a repository namespace: "
        f"{CREATOR_JOIN}"
    )

    creator_role = Role.VIEWER
    await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
async def test_a_scoped_token_s_member_write_on_a_memory_namespace_names_no_join(plane) -> None:
    """The member rule widens only a repository: on a memory namespace the refusal keeps
    the scoped text, with no join."""
    with pytest.raises(PermissionError) as ei:
        await member_writes.authorize_op(_scoped(), MEMBER_SET, org=ORG, namespace=MEMORY_NS)
    assert str(ei.value) == (
        f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants no access there. "
        f"{UNNAMED_HOW.format(role='WRITER')}"
    )


@pytest.mark.asyncio
async def test_flat_viewer_refused_on_a_repository_names_the_join(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused a read of a repository its claim does not name, a flat token is told to join,
    and admitted once its subject holds the viewer grant the join gives."""
    joined = False

    async def _grant(*_a: object) -> Role | None:
        return Role.VIEWER if joined else None

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(_flat_viewer(), Role.VIEWER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal 'someone@x' cannot access '{ORG}/{CODE_NS}' (JWT namespaces + no grant).{JOIN}"
    )
    joined = True
    await authz.check_authorized(_flat_viewer(), Role.VIEWER, org=ORG, namespace=CODE_NS)


_UNCOVERED = f"principal 'someone@x' cannot access '{ORG}/{CODE_NS}' (JWT namespaces + no grant)."
_CAPPED_WRITE = (
    f"the reach of this token on '{ORG}/{CODE_NS}' goes no further than the grant held there, which "
    "does not allow WRITER. An admin of the namespace can raise the grant."
)
# A flat token that names the repository, whose write claim leaves it out.
_NO_WRITE_CLAIM = AuthInfo(
    subject="someone@x",
    org=ORG,
    namespaces=(CODE_NS,),
    write_namespaces=("personal",),
    roles=(Role.VIEWER,),
    is_service_account=False,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "member_op", "said", "reader_admits"),
    [
        pytest.param(
            _flat_viewer(), False, f"{_UNCOVERED}{MAINTAINER_HINT}", False, id="uncovered"
        ),
        pytest.param(
            _flat_viewer(),
            True,
            f"{_UNCOVERED}{JOIN}",
            True,
            id="uncovered-member-write",
        ),
        pytest.param(
            _flat_viewer(CODE_NS),
            True,
            f"{_CAPPED_WRITE}{JOIN}",
            True,
            id="capped-member-write",
        ),
        pytest.param(
            _NO_WRITE_CLAIM,
            True,
            f"{_CAPPED_WRITE}{MAINTAINER_HINT}",
            False,
            id="capped-member-write-outside-the-write-claim",
        ),
        pytest.param(
            AuthInfo(
                subject="someone@x",
                org=ORG,
                namespaces=("*",),
                roles=(Role.VIEWER,),
                is_service_account=False,
            ),
            True,
            "role WRITER required; principal has ['VIEWER'] (no per-namespace grant elevates). "
            f"To hold it: a grant from an admin of '{ORG}/{CODE_NS}', or a token minted with "
            "WRITER on it, which holds nothing while its subject has a pending request or a "
            f"revoked grant there.{JOIN}",
            True,
            id="covered-member-write",
        ),
    ],
)
async def test_a_write_on_a_repository_names_the_grant_that_admits_it(
    plane,
    monkeypatch: pytest.MonkeyPatch,
    auth: AuthInfo,
    member_op: bool,
    said: str,
    reader_admits: bool,
) -> None:
    """A reader's join admits a member's own write wherever the token itself may write there
    (`write_ceiling`): a primary flat token's role holds anywhere unless its write claim
    leaves the repository out. Any other write needs a maintainer's grant, so the refusal
    names a request for maintainer access. A reader's grant then admits the call exactly
    where the hint named the join, and a maintainer's grant where it named the request."""
    held: str | None = None

    async def _cap(auth: AuthInfo, org: str, ns: str) -> int | None:
        if CODE_NS not in auth.namespaces:
            return None
        return grant_rank(held) if held else 0

    async def _grant(*_a: object) -> Role | None:
        return Role[held.upper()] if held else None

    async def _call() -> None:
        if member_op:
            await member_writes.authorize_op(auth, MEMBER_SET, org=ORG, namespace=CODE_NS)
        else:
            await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=CODE_NS)

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    with pytest.raises(PermissionError) as ei:
        await _call()
    assert str(ei.value) == said

    held = "viewer"
    if reader_admits:
        await _call()
        assert member_writes.admitted_as_code_member()
    else:
        with pytest.raises(PermissionError):
            await _call()
        held = "admin"
        await _call()


@pytest.mark.asyncio
async def test_scoped_token_refused_on_a_memory_namespace_does_not(plane) -> None:
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(_scoped(), Role.VIEWER, org=ORG, namespace=MEMORY_NS)
    msg = str(ei.value)
    assert msg == (
        f"scoped token: VIEWER required on '{ORG}/{MEMORY_NS}'; token grants no access there. "
        f"{UNNAMED_HOW.format(role='VIEWER')}"
    )
    assert "Repositories" not in msg


@pytest.mark.asyncio
async def test_flat_viewer_refused_on_a_memory_namespace_does_not(plane) -> None:
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(_flat_viewer(), Role.VIEWER, org=ORG, namespace=MEMORY_NS)
    assert "Repositories" not in str(ei.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "grant", "said"),
    [
        pytest.param(
            _flat_viewer(MEMORY_NS),
            None,
            "role WRITER required; principal has ['VIEWER'] (no per-namespace grant elevates). "
            f"To hold it: a grant from an admin of '{ORG}/{MEMORY_NS}', or a token minted with "
            "WRITER on it.",
            id="flat",
        ),
        pytest.param(
            _scoped(MEMORY_NS, "viewer"),
            None,
            f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants VIEWER there. "
            f"{SCOPED_HOW.format(role='WRITER')}",
            id="scoped",
        ),
        pytest.param(
            _flat_viewer(MEMORY_NS),
            "viewer",
            f"the reach of this token on '{ORG}/{MEMORY_NS}' goes no further than the grant held "
            "there, which does not allow WRITER. An admin of the namespace can raise the grant.",
            id="capped",
        ),
        pytest.param(
            _scoped(MEMORY_NS, "viewer"),
            "writer",
            # The grant allows the role: the token's own role is what refuses.
            f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants VIEWER there. "
            f"{SCOPED_HOW.format(role='WRITER')}",
            id="scoped_with_a_grant",
        ),
        pytest.param(
            _scoped(MEMORY_NS, "writer", write=("other",)),
            "admin",
            f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants no write there. "
            f"{NO_WRITE_HOW.format(role='WRITER')}",
            id="no_write_claim_with_a_grant",
        ),
        pytest.param(
            _scoped(MEMORY_NS, "writer", write=("other",)),
            "",  # a grant row that is not live ranks no role
            f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants no access there: "
            "its subject's grant is not live. To hold it: a token minted with WRITER on that "
            "namespace and in its write claim, and a grant that allows WRITER.",
            id="no_write_claim_with_a_grant_gone",
        ),
        pytest.param(
            _scoped(MEMORY_NS, "writer", write=("other",)),
            "viewer",
            f"scoped token: WRITER required on '{ORG}/{MEMORY_NS}'; token grants no write there. "
            "To hold it: a token minted with WRITER on that namespace and in its write claim, "
            "and a grant that allows WRITER.",
            id="no_write_claim_with_a_lower_grant",
        ),
    ],
)
async def test_each_namespace_role_refusal_says_how_to_hold_the_role(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, grant: str | None, said: str
) -> None:
    """A refusal that ends at the role leaves the caller to find the remedy by failing
    again. A grant never lifts a scoped token above its own role, so offering one there
    would send the caller to ask for a change that admits nothing: where the subject's
    grant is below the role or not live, the scoped refusal names both limits, as either
    may be the lower, and where it allows the role, only the token's own role. A
    token whose write claim leaves the namespace out is told that claim refuses it and,
    as a token minted anew is capped at the grant there too, that it needs a grant that
    allows the role where its grant is below it, or, where its grant row is not live,
    that it holds no access there and needs one."""

    async def _cap(auth: AuthInfo, org: str, namespace: str) -> int | None:
        return None if grant is None else grant_rank(grant)

    monkeypatch.setattr(authz, "claim_cap", _cap)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=MEMORY_NS)
    assert str(ei.value) == said


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [MEMORY_NS, CODE_NS])
@pytest.mark.parametrize("claimed", [False, True], ids=["unclaimed", "capped"])
async def test_a_member_below_the_role_is_told_to_raise_the_grant_not_to_join(
    plane, monkeypatch: pytest.MonkeyPatch, namespace: str, claimed: bool
) -> None:
    """A viewer asking for WRITER holds a grant there: the refusal says the grant does not
    allow it and who can raise it, an unclaimed caller's naming VIEWER, and on a repository
    it does not say to join: they are a member already, whose remedy is a raised grant."""

    async def _cap(auth: AuthInfo, org: str, ns: str) -> int | None:
        return grant_rank("viewer") if claimed else None

    async def _viewer(*_a: object) -> Role:
        return Role.VIEWER

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(authz, "_lookup_grant", _viewer)
    # Unclaimed: the token names another namespace, so no claim covers this one.
    auth = _flat_viewer(namespace if claimed else "personal")
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=namespace)
    if claimed:
        said = (
            f"the reach of this token on '{ORG}/{namespace}' goes no further than the grant held "
            "there, which does not allow WRITER. An admin of the namespace can raise the grant."
        )
    else:
        said = (
            f"principal 'someone@x' has VIEWER on '{ORG}/{namespace}' through a grant, which "
            "does not allow WRITER. An admin of the namespace can raise the grant."
        )
    assert str(ei.value) == said


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "said"),
    [
        pytest.param(
            AuthInfo(
                subject="someone@x",
                org=ORG,
                namespaces=("*",),
                roles=(Role.VIEWER,),
                is_service_account=False,
            ),
            # A token minted naming the namespace would be capped at the grant: raising it
            # is the remedy.
            f"principal 'someone@x' has VIEWER on '{ORG}/{CODE_NS}' through a grant, which does "
            "not allow WRITER. An admin of the namespace can raise the grant.",
            id="covered",
        ),
        pytest.param(
            _scoped(CODE_NS, "viewer"),
            f"the reach of this token on '{ORG}/{CODE_NS}' goes no further than the grant held "
            "there, which does not allow WRITER. To hold it, the grant held there and the "
            "token's own role must both allow WRITER.",
            id="scoped",
        ),
        pytest.param(
            AuthInfo(
                subject="sa:bot",
                org=ORG,
                namespaces=(CODE_NS,),
                roles=(Role.WRITER,),
                is_service_account=True,
                creator="ann",
            ),
            f"the account that created this token holds VIEWER on '{ORG}/{CODE_NS}', which "
            "does not allow WRITER. An admin of the namespace can raise the grant.",
            id="delegated",
        ),
        pytest.param(
            AuthInfo(
                subject="sa:bot",
                org=ORG,
                namespaces=("personal",),
                roles=(Role.WRITER,),
                is_service_account=True,
                creator="ann",
            ),
            f"principal 'sa:bot' cannot access '{ORG}/{CODE_NS}'",
            id="delegated_ceiling",
        ),
    ],
)
async def test_a_repository_member_is_never_told_to_join(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, said: str
) -> None:
    """A refusal of a caller who holds a grant on the repository (or whose token's
    creator does) leaves out the join hint: they are a member already, whose remedy is a
    raised grant. So does one whose token's claim leaves the repository out, which a join
    would not reach."""

    async def _cap(auth: AuthInfo, org: str, ns: str) -> int | None:
        return grant_rank("viewer") if auth.ns_roles else None

    async def _viewer(*_a: object) -> Role:
        return Role.VIEWER

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(authz, "_lookup_grant", _viewer)
    monkeypatch.setattr(authz, "_creator_grant", _viewer)

    async def _creator_stands(*_a: object, **_k: object) -> None:
        return None

    # The creator's account is active in the org; only their grant is in question.
    monkeypatch.setattr(authz, "_check_creator", _creator_stands)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == said


@pytest.mark.asyncio
@pytest.mark.parametrize(("own", "offered"), [("viewer", False), ("admin", True)])
async def test_a_scoped_token_with_no_live_grant_is_told_of_a_grant_only_if_its_role_reaches(
    plane, monkeypatch: pytest.MonkeyPatch, own: str, offered: bool
) -> None:
    """A scoped token whose subject's grant on the repository is gone holds nothing there.
    A maintainer's grant helps only when the token's own role reaches the op: a grant gives
    it at most the lower of the two."""
    cap = 0

    async def _cap(*_a: object) -> int:
        return cap

    monkeypatch.setattr(authz, "claim_cap", _cap)
    auth = _scoped(CODE_NS, own)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.ADMIN, org=ORG, namespace=CODE_NS)
    capped = (
        f"the reach of this token on '{ORG}/{CODE_NS}' goes no further than the grant held there, "
        "which does not allow ADMIN. To hold it, the grant held there and the token's own "
        "role must both allow ADMIN."
    )
    assert str(ei.value) == capped + (SCOPED_ADMIN_GRANT if offered else "")
    # The admin grant the hint names admits the call exactly where the hint was offered.
    cap = grant_rank("admin")
    if offered:
        await authz.check_authorized(auth, Role.ADMIN, org=ORG, namespace=CODE_NS)
    else:
        with pytest.raises(PermissionError):
            await authz.check_authorized(auth, Role.ADMIN, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [MEMORY_NS, CODE_NS])
@pytest.mark.parametrize("creator_holds", [None, Role.VIEWER], ids=["no_grant", "viewer"])
async def test_a_delegated_refusal_on_a_restricted_namespace_stays_generic(
    plane, monkeypatch: pytest.MonkeyPatch, namespace: str, creator_holds: Role | None
) -> None:
    """Past the restricted gate, a creator's lower grant or none is not named, and a
    restricted repository is not offered a join: a restricted namespace's refusal says
    only that the caller cannot access it."""

    async def _restricted(org: str, ns: str) -> bool:
        return True

    async def _passes(*_a: object, **_k: object) -> None:
        return None

    async def _creator(*_a: object) -> Role | None:
        return creator_holds

    monkeypatch.setattr(authz, "may_be_restricted", _restricted)
    monkeypatch.setattr(authz, "_check_restricted", _passes)
    monkeypatch.setattr(authz, "_check_creator", _passes)
    monkeypatch.setattr(authz, "_creator_grant", _creator)
    auth = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=(namespace,),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="ann",
    )
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=namespace)
    assert str(ei.value) == f"principal 'sa:bot' cannot access '{ORG}/{namespace}'"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "said"),
    [
        pytest.param(
            _flat_viewer(CODE_NS),
            f"the reach of this token on '{ORG}/{CODE_NS}' goes no further than the grant held "
            "there, which does not allow WRITER. An admin of the namespace can raise the "
            f"grant.{MAINTAINER_HINT}",
            id="capped",
        ),
        pytest.param(
            AuthInfo(
                subject="someone@x",
                org=ORG,
                namespaces=("*",),
                roles=(Role.VIEWER,),
                is_service_account=False,
            ),
            "role WRITER required; principal has ['VIEWER'] (no per-namespace grant elevates). "
            f"To hold it: a grant from an admin of '{ORG}/{CODE_NS}', or a token minted with "
            "WRITER on it, which holds nothing while its subject has a pending request or a "
            f"revoked grant there.{MAINTAINER_HINT}",
            id="covered",
        ),
        pytest.param(
            AuthInfo(
                subject="sa:bot",
                org=ORG,
                namespaces=(CODE_NS,),
                roles=(Role.WRITER,),
                is_service_account=True,
                creator="ann",
            ),
            f"principal 'sa:bot' cannot access '{ORG}/{CODE_NS}'. This is a repository namespace: "
            f"{CREATOR_ASK}",
            id="delegated",
        ),
    ],
)
async def test_a_caller_with_no_grant_on_a_repository_is_told_to_join(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, said: str
) -> None:
    """With no grant on the repository (a capped claim's grant gone, a `*` claim, a
    delegated token's creator), a write that is not a member's own is admitted by a
    maintainer's grant, which a reader's join does not give, so the refusal names a request
    for maintainer access; a delegated token is admitted through its creator, so the hint
    names the creator. A token minted naming the namespace holds nothing while its
    subject has a pending request or a revoked grant there. The maintainer's grant (the
    creator's, for a delegated token) then admits the call."""
    held: Role | None = None

    async def _cap(auth: AuthInfo, org: str, ns: str) -> int | None:
        if auth.namespaces != (CODE_NS,):
            return None
        return grant_rank(held.name.lower()) if held else 0

    async def _grant(*_a: object) -> Role | None:
        return held

    async def _creator_stands(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(authz, "claim_cap", _cap)
    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    monkeypatch.setattr(authz, "_creator_grant", _grant)
    monkeypatch.setattr(authz, "_check_creator", _creator_stands)
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == said
    held = Role.ADMIN
    await authz.check_authorized(auth, Role.WRITER, org=ORG, namespace=CODE_NS)


@pytest.mark.asyncio
async def test_an_end_user_refused_on_a_repository_is_not_told_to_join(plane) -> None:
    """An end user's grant comes from an admin: the join ops are not open to it."""
    auth = AuthInfo(
        subject="user:42", org=ORG, namespaces=(), roles=(Role.VIEWER,), is_service_account=False
    )
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=CODE_NS)
    assert str(ei.value) == (
        f"principal 'user:42' cannot access '{ORG}/{CODE_NS}' (JWT namespaces + no grant)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "maps"),
    [
        # A token minted with the service-account claim for a person's subject.
        pytest.param("alice", {"alice": "viewer"}, id="sa-claim"),
        # A service account that holds no grant there and reads through its creator's.
        pytest.param("sa:bot", {"ann": "viewer"}, id="inherits"),
    ],
)
async def test_a_refusal_below_the_role_reads_no_grant(
    plane, monkeypatch: pytest.MonkeyPatch, subject: str, maps: dict[str, str]
) -> None:
    """A listing's gate refuses each namespace where the grant is below the role; the
    refusal's text is the same whoever holds the grant, so it reads nothing more."""
    import server.core.grant_cache as grant_cache

    reads: list[tuple[object, ...]] = []

    async def _read(*a: object) -> None:
        reads.append(a)

    class _Map:
        def __init__(self, role: str | None) -> None:
            self.role = role

        def rank(self, namespace: str) -> int | None:
            return grant_rank(self.role) if self.role else None

    async def _map(org: str, of: str) -> _Map:
        return _Map(maps.get(of))

    async def _creator(org: str, sa_subject: str, **_k: object) -> str | None:
        reads.append(("inheriting_creator", sa_subject))
        return "ann" if sa_subject == "sa:bot" else None

    monkeypatch.setattr(authz, "grant_role_for", _read)
    monkeypatch.setattr(authz, "_lookup_grant", _read)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _creator)
    auth = AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("personal",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    assert not await authz.CachedGate(auth, ORG).admits(MEMORY_NS, Role.WRITER)
    # The listing's gate reads only the inheritance, for a subject with no map of its own.
    assert reads == ([("inheriting_creator", "sa:bot")] if subject == "sa:bot" else [])
    reads.clear()
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(
            auth, Role.WRITER, org=ORG, namespace=MEMORY_NS, known_grant=Role.VIEWER
        )
    assert reads == []
    assert str(ei.value) == (
        f"principal {subject!r} has VIEWER on '{ORG}/{MEMORY_NS}' through a grant, which does "
        "not allow WRITER. An admin of the namespace can raise the grant."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [
        pytest.param(_flat_viewer(), id="flat"),
        pytest.param(_scoped(), id="scoped"),
        pytest.param(_delegated(("personal",)), id="delegated"),
    ],
)
@pytest.mark.parametrize("closed", [frozenset({CODE_NS}), None], ids=["closed", "rule-unread"])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER])
async def test_a_closed_repository_is_refused_as_a_name_that_does_not_exist(
    plane,
    monkeypatch: pytest.MonkeyPatch,
    auth: AuthInfo,
    closed: frozenset[str] | None,
    role: Role,
) -> None:
    """A closed repository takes no join, and to a caller with no grant or request there
    `namespace.join` and `code.repos` answer it as an absent name, so its refusal reads as
    one's, with no join hint. Where the org's classification snapshot is not held, the rule
    is unknown, and the refusal gives no hint either."""
    from server.identity.app import namespace_classification

    async def _none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(authz, "_creator_grant", _none)
    monkeypatch.setattr(authz, "_check_creator", _none)
    if closed is None:
        monkeypatch.delitem(namespace_classification._closed, ORG)
    else:
        monkeypatch.setitem(namespace_classification._closed, ORG, closed)

    async def refusal(namespace: str) -> str:
        with pytest.raises(PermissionError) as ei:
            await authz.check_authorized(auth, role, org=ORG, namespace=namespace)
        return str(ei.value).replace(namespace, "<ns>")

    assert await refusal(CODE_NS) == await refusal("code-nowhere")


@pytest.mark.asyncio
async def test_the_gate_reads_the_closed_rule_before_it_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the gate's own classification read, unpatched: an open repository's refusal
    keeps the join hint, and a closed one's reads as a missing name's."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch
    from server.identity.app import namespace_classification

    closed_ns = "code-closed"

    class _Cfg:
        org_readable = False
        classification = "standard"

    class _Snapshot:
        async def query_all(self, sql: str, params: dict[str, object] | None = None):
            assert "join_policy = 'closed'" in sql and params == {"org": ORG}, sql
            return [{"namespace": closed_ns, "restricted": False, "closed": True}]

    async def _no_grant(*_a: object) -> None:
        return None

    monkeypatch.setattr(namespace_classification, "_cache", {})
    monkeypatch.setattr(namespace_classification, "_closed", {})
    monkeypatch.setattr(ch, "get_client", _Snapshot)
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: _Cfg() if ns != "code-nowhere" else None
    )
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)

    async def refusal(namespace: str) -> str:
        with pytest.raises(PermissionError) as ei:
            await authz.check_authorized(_flat_viewer(), Role.VIEWER, org=ORG, namespace=namespace)
        return str(ei.value).replace(namespace, "<ns>")

    assert await refusal(CODE_NS) == f"{_UNCOVERED}{JOIN}".replace(CODE_NS, "<ns>")
    assert await refusal(closed_ns) == await refusal("code-nowhere")
