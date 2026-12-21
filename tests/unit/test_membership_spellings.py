"""namespace.join, namespace.cancel_request and namespace.leave act on a person's rows under
any of their spellings: a login handle and the verified email the directory ties to it are
one person, as the gate counts them. Read back on clickhouse-local."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ORG, NS = "clickhouse", "team"
_ASKED = datetime(2026, 1, 2, 3, 4, 5)
_ANN = f"('{ORG}', '{NS}', 'ann', 'admin', '2026-01-01 00:00:00', 'ann', 1, 'active', NULL, NULL)"


def _wired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy: str, grants: str, caller: str
) -> tuple[Any, list[str]]:
    """`caller` acting on `team`, a memory namespace joined by `policy`, on clickhouse-local
    holding `grants` (the VALUES of an insert into loom.namespace_grants). The directory
    ties `alice`, in any case, to `alice@x.com`: an account that signed in through SSO.
    Beside the client, the subjects whose grant claims the calls take, in order."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_membership as ns
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("sso_links"),
        ddl("person_aliases"),
        ddl("namespace_grants"),
        "INSERT INTO loom.namespaces (org, namespace, kind, join_policy, active, created_at,"
        f" updated_at) VALUES ('{ORG}', '{NS}', 'memory', '{policy}', 1, now(), now())",
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, active,"
        f" created_at, updated_at) VALUES ('{ORG}', 'alice', 'alice', 'alice@x.com', 1, now(),"
        " now())",
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
        " granted_by, version, status, pending_role, pending_since) VALUES " + grants,
    )
    claims: list[str] = []

    def _claim(org: str, namespace: str, subject: str) -> Any:
        claims.append(subject)
        return nullcontext()

    async def _no_mail(*_a: object, **_k: object) -> None:
        return None

    for target in ("server.core.ch", "server.identity.app.namespace_membership"):
        monkeypatch.setattr(f"{target}.get_client", lambda: ch)
    monkeypatch.setattr(ns, "grant_change", _claim)
    monkeypatch.setattr(ns, "admins_change", lambda *_a: nullcontext())
    monkeypatch.setattr(ns, "tell_admins", _no_mail)
    monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: caller)
    return ch, claims


async def _rows(ch: Any, since: datetime) -> dict[str, dict[str, Any]]:
    """Every grant row by subject with every field, but the time and version a write
    stamps: `written` says the row is one this test's calls wrote, at or after `since`
    and above the seeded version. A time a call stamped (`pending_since`, `revoked_at`)
    reads as `"now"`."""
    out: dict[str, dict[str, Any]] = {}
    for r in await ch.query_all("SELECT * FROM loom.namespace_grants FINAL ORDER BY subject"):
        granted_at, version = r.pop("granted_at"), r.pop("version")
        assert (granted_at >= since) == (version > 1)
        for k in ("pending_since", "revoked_at"):
            if r[k] is not None and r[k] >= since:
                r[k] = "now"
        subject = r.pop("subject")
        out[subject] = {**r, "written": version > 1}
    return out


def _row(role: str, by: str, **kw: Any) -> dict[str, Any]:
    """A grant row as `_rows` reads it: active, no request, not revoked, seeded."""
    return {
        "org": ORG,
        "namespace": NS,
        "role": role,
        "granted_by": by,
        "revoked_at": None,
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "written": False,
        **kw,
    }


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


@pytest.mark.asyncio
async def test_a_request_the_join_files_on_the_email_row_is_withdrawn_by_the_handle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An operator granted `alice@x.com` viewer; signed in as `alice`, she asks for writer.
    The join writes the request onto that row, and her cancel clears it there, so it
    leaves the admins' bell."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceCancelRequestInput, NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, ('{ORG}', '{NS}', 'alice@x.com', 'viewer', '2026-01-01 00:00:00', 'ops', 1,"
        " 'active', NULL, NULL)",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="writer")
    )
    assert (joined.role, joined.status, joined.requested_role) == ("viewer", "pending", "writer")
    assert await _rows(ch, since) == {
        "alice@x.com": _row(
            "viewer", "alice@x.com", pending_role="writer", pending_since="now", written=True
        ),
        "ann": _row("admin", "ann"),
    }

    out = await ns.handle_namespace_cancel_request(
        NamespaceCancelRequestInput(org=ORG, namespace=NS)
    )
    assert (out.cancelled, out.cleared_role) == (True, "writer")
    assert await _rows(ch, since) == {
        "alice@x.com": _row("viewer", "alice@x.com", written=True),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice@x.com", "alice@x.com"]


@pytest.mark.asyncio
async def test_a_grant_the_join_activates_on_the_email_row_is_left_by_the_handle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Her writer request waits under `alice@x.com`; signed in as `alice`, a viewer join on
    the open namespace makes that row an active viewer grant with the request kept, and
    her leave revokes it there."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput, NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "open",
        f"{_ANN}, ('{ORG}', '{NS}', 'alice@x.com', 'writer', '{_ASKED}', 'alice@x.com', 1,"
        f" 'pending', NULL, '{_ASKED}')",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="viewer")
    )
    assert (joined.role, joined.status, joined.requested_role) == ("viewer", "active", "writer")
    assert (await _rows(ch, since))["alice@x.com"] == _row(
        "viewer", "alice@x.com", pending_role="writer", pending_since=_ASKED, written=True
    )

    out = await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
    assert out.left is True
    assert await _rows(ch, since) == {
        "alice@x.com": _row("viewer", "alice@x.com", revoked_at="now", written=True),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice@x.com", "alice@x.com"]


@pytest.mark.asyncio
async def test_the_join_takes_the_callers_own_spelling_in_any_case_and_the_leave_takes_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `Alice`, she holds viewer under `alice` and under `Alice@x.com`. Her
    writer request lands on `alice`, her own spelling in another case, though
    `Alice@x.com` sorts first; her leave revokes both rows, each under its own claim, since
    the gate admits her by either."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput, NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}"
        + "".join(
            f", ('{ORG}', '{NS}', '{s}', 'viewer', '2026-01-01 00:00:00', 'ops', 1, 'active',"
            " NULL, NULL)"
            for s in ("alice", "Alice@x.com")
        ),
        "Alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="writer")
    )
    assert (joined.status, joined.requested_role) == ("pending", "writer")
    assert await _rows(ch, since) == {
        "Alice@x.com": _row("viewer", "ops"),
        "alice": _row("viewer", "alice", pending_role="writer", pending_since="now", written=True),
        "ann": _row("admin", "ann"),
    }

    out = await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
    assert out.left is True
    assert await _rows(ch, since) == {
        "Alice@x.com": _row("viewer", "ops", revoked_at="now", written=True),
        "alice": _row("viewer", "alice", revoked_at="now", written=True),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice", "alice", "Alice@x.com"]


def _seed(subject: str, role: str, status: str = "active", pending_role: str = "") -> str:
    """One seeded grant row's VALUES, granted by `ops`: a request on it, or a pending row
    (a request with no grant beside it), is dated `_ASKED`."""
    if status == "pending":
        asked = f"NULL, '{_ASKED}'"
    else:
        asked = f"'{pending_role}', '{_ASKED}'" if pending_role else "NULL, NULL"
    return (
        f"('{ORG}', '{NS}', '{subject}', '{role}', '2026-01-01 00:00:00', 'ops', 1,"
        f" '{status}', {asked})"
    )


@pytest.mark.asyncio
async def test_a_join_for_less_than_a_grant_held_under_another_spelling_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`, she holds admin under `alice@x.com`, and a writer request of
    hers waits under `alice`. A viewer join reads the admin grant as well as the row it
    would write, the request's, which holds more than she asks for: it changes nothing,
    and answers with the request still waiting."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "open",
        f"{_seed('alice@x.com', 'admin')}, {_seed('alice', 'writer', 'pending')}",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="viewer")
    )
    assert (joined.joined, joined.role, joined.status, joined.requested_role) == (
        False,
        "admin",
        "active",
        "writer",
    )
    assert await _rows(ch, since) == {
        "alice": _row("writer", "ops", status="pending", pending_since=_ASKED),
        "alice@x.com": _row("admin", "ops"),
    }
    assert claims == ["alice"]


@pytest.mark.asyncio
async def test_a_join_for_a_role_a_request_under_another_spelling_waits_on_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`, she holds viewer under `alice@x.com`, and her writer request
    waits under `alice`. Asking for writer again files nothing and emails no one: the
    join decides over every row of hers, not only the one it would write."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice@x.com', 'viewer')}, {_seed('alice', 'writer', 'pending')}",
        "alice",
    )
    mailed: list[dict[str, Any]] = []

    async def _mail(*_a: object, **k: Any) -> None:
        mailed.append(k)

    monkeypatch.setattr(ns, "tell_admins", _mail)
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="writer")
    )
    assert (
        joined.joined,
        joined.role,
        joined.status,
        joined.requested_role,
        joined.pending_admins,
    ) == (False, "viewer", "pending", "writer", ["ann"])
    assert await _rows(ch, since) == {
        "alice": _row("writer", "ops", status="pending", pending_since=_ASKED),
        "alice@x.com": _row("viewer", "ops"),
        "ann": _row("admin", "ann"),
    }
    assert (mailed, claims) == ([], ["alice"])


@pytest.mark.asyncio
async def test_a_join_replaces_the_request_held_under_another_spelling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`: her admin request waits under `alice`, and she holds viewer
    under `alice@x.com`. Asking for writer replaces that request, as a second request
    replaces the first, rather than file one beside it on the viewer grant: one request is
    left for the admins to decide, and they are told of it. The answer names viewer, the
    role she keeps meanwhile, and `joined`, which a no-op and a request that leaves her no
    access do not."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', 'admin', 'pending')}, {_seed('alice@x.com', 'viewer')}",
        "alice",
    )
    mailed: list[dict[str, Any]] = []

    async def _mail(*_a: object, **k: Any) -> None:
        mailed.append(k)

    monkeypatch.setattr(ns, "tell_admins", _mail)
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="writer")
    )
    assert (
        joined.joined,
        joined.role,
        joined.status,
        joined.requested_role,
        joined.pending_admins,
    ) == (True, "viewer", "pending", "writer", ["ann"])
    assert await _rows(ch, since) == {
        "alice": _row("writer", "alice", status="pending", pending_since="now", written=True),
        "alice@x.com": _row("viewer", "ops"),
        "ann": _row("admin", "ann"),
    }
    assert [(m["requester"], m["role"]) for m in mailed] == [("alice", "writer")]
    assert claims == ["alice"]


@pytest.mark.asyncio
async def test_a_viewer_join_answers_the_request_still_waiting_under_another_spelling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice` on the open namespace: a viewer request of hers waits under
    `alice` and a writer request under `alice@x.com`. A viewer join makes `alice` an
    active viewer grant, and the answer names the writer request, which still waits."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "open",
        f"{_ANN}, {_seed('alice', 'viewer', 'pending')},"
        f" {_seed('alice@x.com', 'writer', 'pending')}",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(
        NamespaceJoinInput(org=ORG, namespace=NS, role="viewer")
    )
    assert (
        joined.joined,
        joined.role,
        joined.status,
        joined.requested_role,
        joined.pending_admins,
    ) == (True, "viewer", "active", "writer", ["ann"])
    assert await _rows(ch, since) == {
        "alice": _row("viewer", "alice", written=True),
        "alice@x.com": _row("writer", "ops", status="pending", pending_since=_ASKED),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice"]


@pytest.mark.asyncio
async def test_a_join_for_more_answers_the_highest_grant_held_beside_the_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`, she holds viewer with a writer request under `alice`, and
    writer under `alice@x.com`. Her admin request replaces the writer request on the
    `alice` row, and the answer names writer, the highest role she keeps meanwhile, not
    the viewer of the row written."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', 'viewer', pending_role='writer')},"
        f" {_seed('alice@x.com', 'writer')}",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(NamespaceJoinInput(org=ORG, namespace=NS, role="admin"))
    assert (joined.joined, joined.role, joined.status, joined.requested_role) == (
        True,
        "writer",
        "pending",
        "admin",
    )
    assert await _rows(ch, since) == {
        "alice": _row("viewer", "alice", pending_role="admin", pending_since="now", written=True),
        "alice@x.com": _row("writer", "ops"),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice"]


@pytest.mark.asyncio
async def test_a_join_for_more_files_it_on_the_highest_grant_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`, she holds viewer under `alice` and writer under
    `alice@x.com`. Her admin request is filed on the writer grant, and the answer names
    writer as the role she keeps meanwhile."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceJoinInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', 'viewer')}, {_seed('alice@x.com', 'writer')}",
        "alice",
    )
    since = _now()
    joined = await ns.handle_namespace_join(NamespaceJoinInput(org=ORG, namespace=NS, role="admin"))
    assert (joined.joined, joined.role, joined.status, joined.requested_role) == (
        True,
        "writer",
        "pending",
        "admin",
    )
    assert await _rows(ch, since) == {
        "alice": _row("viewer", "ops"),
        "alice@x.com": _row(
            "writer", "alice@x.com", pending_role="admin", pending_since="now", written=True
        ),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice@x.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "alice", "email"),
    [
        # The leave takes the grant under `alice`; the request under the email is no grant.
        ("namespace.leave", ("viewer", "active"), ("writer", "pending")),
        # The cancel takes the request under `alice`; the grant under the email asks nothing.
        ("namespace.cancel_request", ("writer", "pending"), ("viewer", "active")),
    ],
)
async def test_a_call_that_takes_one_row_under_the_callers_spelling_audits_it_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    op: str,
    alice: tuple[str, str],
    email: tuple[str, str],
) -> None:
    """Signed in as `alice`, with rows under `alice` and `alice@x.com`, a leave or a cancel
    that takes only the row under her own spelling writes no audit row of its own for
    it, since the op's audit row names it, and claims only that row."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceCancelRequestInput, NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', *alice)}, {_seed('alice@x.com', *email)}",
        "alice",
    )
    audited: list[tuple[str, Any]] = []

    async def _emit(event: str, **k: Any) -> str:
        audited.append((event, k["subject"]))
        return ""

    monkeypatch.setattr("server.observability.audit.emit", _emit)
    since = _now()
    if op == "namespace.leave":
        assert (await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))).left
    else:
        out = await ns.handle_namespace_cancel_request(
            NamespaceCancelRequestInput(org=ORG, namespace=NS)
        )
        assert out.cancelled
    (role, status), (other, its_status) = alice, email
    assert await _rows(ch, since) == {
        "alice": _row(role, "ops", status=status, revoked_at="now", written=True),
        "alice@x.com": _row(
            other,
            "ops",
            status=its_status,
            pending_since=_ASKED if its_status == "pending" else None,
        ),
        "ann": _row("admin", "ann"),
    }
    assert (audited, claims) == ([], ["alice"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "role", "status"),
    [("namespace.leave", "viewer", "active"), ("namespace.cancel_request", "writer", "pending")],
)
async def test_a_row_dropped_before_a_later_one_fails_has_its_own_audit_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str, role: str, status: str
) -> None:
    """Signed in as `Alice`, she holds a grant (for the leave) or a request (for the
    cancel) under `alice` and under `Alice@x.com`, whose claim stays busy. The call
    fails after the row under `alice` is dropped, and that row has an audit row of its
    own, as each row `grants.revoke` takes does: the op's own audit row is written only
    for a call that succeeds."""
    import server.identity.app.namespace_membership as ns
    from server.core.errors import GrantBusyError
    from server.identity.api.models import NamespaceCancelRequestInput, NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', role, status)}, {_seed('Alice@x.com', role, status)}",
        "Alice",
    )

    def _claim(org: str, namespace: str, subject: str) -> Any:
        claims.append(subject)
        if subject == "Alice@x.com":
            raise GrantBusyError("busy")
        return nullcontext()

    audited: list[tuple[str, Any]] = []

    async def _emit(event: str, **k: Any) -> str:
        audited.append((event, k["subject"]))
        return ""

    monkeypatch.setattr(ns, "grant_change", _claim)
    monkeypatch.setattr("server.observability.audit.emit", _emit)
    since = _now()
    with pytest.raises(GrantBusyError):
        if op == "namespace.leave":
            await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
        else:
            await ns.handle_namespace_cancel_request(
                NamespaceCancelRequestInput(org=ORG, namespace=NS)
            )
    asked = _ASKED if status == "pending" else None
    assert await _rows(ch, since) == {
        "Alice@x.com": _row(role, "ops", status=status, pending_since=asked),
        "alice": _row(role, "ops", status=status, revoked_at="now", written=True),
        "ann": _row("admin", "ann"),
    }
    assert audited == [(op, {"namespace": NS, "subject": "alice", "named": "Alice"})]
    assert claims == ["alice", "Alice@x.com"]


@pytest.mark.asyncio
async def test_a_leave_that_would_take_every_admin_row_is_refused_before_any(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """She is the namespace's only admin, under `alice` and under `alice@x.com`. Her leave
    would take both rows, so it is refused before either is revoked or claimed, as
    `grants.revoke` refuses."""
    import server.identity.app.namespace_membership as ns
    from server.core.errors import PreconditionFailedError
    from server.identity.api.models import NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_seed('alice', 'admin')}, {_seed('alice@x.com', 'admin')}",
        "alice",
    )
    since = _now()
    with pytest.raises(PreconditionFailedError, match="only admin"):
        await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
    assert await _rows(ch, since) == {
        "alice": _row("admin", "ops"),
        "alice@x.com": _row("admin", "ops"),
    }
    assert claims == []


@pytest.mark.asyncio
async def test_a_leave_refused_under_the_admins_claim_names_the_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `alice`, she holds admin under `alice@x.com` beside `ann`, who leaves
    while her leave waits on the admins' claim. Counted again under it, her grant is the
    last admin one, and the refusal names her as she signed in, as the one before the
    claims does."""
    from contextlib import asynccontextmanager

    import server.identity.app.namespace_membership as ns
    from server.core.errors import PreconditionFailedError
    from server.identity.api.models import NamespaceLeaveInput

    ch, claims = _wired(
        monkeypatch, tmp_path, "approval", f"{_ANN}, {_seed('alice@x.com', 'admin')}", "alice"
    )

    @asynccontextmanager
    async def _ann_leaves(*_a: Any) -> Any:
        await ch.execute(
            "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
            f" granted_by, revoked_at, version) VALUES ('{ORG}', '{NS}', 'ann', 'admin',"
            " now(), 'ann', now(), 2)"
        )
        yield

    monkeypatch.setattr(ns, "admins_change", _ann_leaves)
    with pytest.raises(PreconditionFailedError, match="^'alice' is the only admin"):
        await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
    assert claims == ["alice@x.com"]


@pytest.mark.asyncio
async def test_a_cancel_clears_the_request_under_each_spelling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Signed in as `Alice`: a writer request on her viewer grant under `alice`, and an
    admin request with no grant beside it under `Alice@x.com`. Her cancel clears both,
    each under its own claim, and answers with the one under her own spelling."""
    import server.identity.app.namespace_membership as ns
    from server.identity.api.models import NamespaceCancelRequestInput

    ch, claims = _wired(
        monkeypatch,
        tmp_path,
        "approval",
        f"{_ANN}, {_seed('alice', 'viewer', pending_role='writer')},"
        f" {_seed('Alice@x.com', 'admin', 'pending')}",
        "Alice",
    )
    since = _now()
    out = await ns.handle_namespace_cancel_request(
        NamespaceCancelRequestInput(org=ORG, namespace=NS)
    )
    assert (out.cancelled, out.cleared_role) == (True, "writer")
    assert await _rows(ch, since) == {
        "Alice@x.com": _row("admin", "ops", status="pending", revoked_at="now", written=True),
        "alice": _row("viewer", "ops", written=True),
        "ann": _row("admin", "ann"),
    }
    assert claims == ["alice", "Alice@x.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["join", "leave", "cancel"])
async def test_the_callers_rows_are_read_past_a_write_another_replica_just_made(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A join or an admin grant served by one replica, then a leave, a cancel or another
    join served by another: the reads of the rows the caller holds, and the leave's count
    of the admins, read with sequential consistency, as the reads under a grant's claim
    do, so they find the row just written. The caller holds one row under `alice`: an
    admin grant, or for the cancel a request."""
    import server.identity.app.namespace_membership as ns
    from server.core.ch import sequential_reads_var
    from server.identity.api.models import (
        NamespaceCancelRequestInput,
        NamespaceJoinInput,
        NamespaceLeaveInput,
    )
    from server.identity.domain.grants import GrantState
    from server.identity.store import grants as grants_repo
    from tests.unit.join_fake import directory_row, wire_join

    wire_join(monkeypatch, directory_row(kind="memory"))
    sequential: list[bool] = []
    row = {"role": "admin", "status": "active", "granted_by": "ann"}
    if op == "cancel":
        row = {"role": "writer", "status": "pending", "granted_by": "alice"}

    async def _stored(*_a: Any, **_k: Any) -> list[str]:
        sequential.append(sequential_reads_var.get())
        return ["alice"]

    async def _held(*_a: Any, **_k: Any) -> GrantState:
        sequential.append(sequential_reads_var.get())
        return GrantState.from_row(row)

    async def _two_admins(*_a: Any, **_k: Any) -> int:
        sequential.append(sequential_reads_var.get())
        return 2

    monkeypatch.setattr(grants_repo, "stored_spellings", _stored)
    monkeypatch.setattr(grants_repo, "find_any_grant", _held)
    monkeypatch.setattr(grants_repo, "find_active_grant", _held)
    monkeypatch.setattr(grants_repo, "count_active_admins", _two_admins)
    if op == "join":
        await ns.handle_namespace_join(NamespaceJoinInput(org=ORG, namespace=NS, role="viewer"))
    elif op == "leave":
        await ns.handle_namespace_leave(NamespaceLeaveInput(org=ORG, namespace=NS))
    else:
        await ns.handle_namespace_cancel_request(NamespaceCancelRequestInput(org=ORG, namespace=NS))
    assert sequential and all(sequential)
