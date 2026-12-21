"""A restricted repository the caller may not read answers the MCP screen as a name that
does not exist, as the listings and the join do (`join_policy.listed_when_restricted`).

The screen resolves a code or tracker tool's `namespace` against every configured
repository. One the caller is not told of must change none of its answers: named
exactly, by its repository, its short name or any other near spelling, the call gets the
answer it would get if the repository were not configured, suggestions included. A
restricted repository whose rule resolves to approval is listed to everyone, and one with
an active directory row where the caller holds a grant or a request is listed to the
caller (`code.repos`), so those keep the refusal that names it.
The real gate (`check_authorized`) decides what the caller reads, and its refusal, which
HTTP answers with, words a restricted namespace the claim does not name as a missing one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.operations.base import Role
from server.transport import namespace_resolve as nr
from server.transport.mcp_auth import _screen_tool_call
from tests.unit.code_fixtures import repo_config

ORG = "acme"
HIDDEN = "code-secret"
HIDDEN_AT_COMMIT = "code-secret-c559a8421ac4"
SHOWN = "code-app"
READ_TOOL, WRITE_TOOL = "loom_code_search", "loom_code_refresh"


def _entry(namespace: str, repo: str, classification: str = "standard") -> Any:
    return repo_config(
        org=ORG,
        namespace=namespace,
        repo=repo,
        git_branch="main",
        classification=classification,
        org_readable=False,
    )


def _row(join_policy: str, visibility: str = "private", kind: str = "code") -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": HIDDEN,
        "active": True,
        "kind": kind,
        "join_policy": join_policy,
        "visibility": visibility,
        "requires_approval": False,
        "classification": "restricted",
    }


class _World:
    """The configured entries, the directory rows and the grants the screen reads."""

    def __init__(self) -> None:
        self.entries = {
            SHOWN: _entry(SHOWN, "acme/app"),
            HIDDEN: _entry(HIDDEN, "acme/secret", "restricted"),
            HIDDEN_AT_COMMIT: _entry(HIDDEN_AT_COMMIT, "acme/secret", "restricted"),
        }
        self.rows: dict[str, dict[str, Any]] = {}
        self.grants: dict[tuple[str, str], Role] = {}
        self.requests: set[tuple[str, str]] = set()  # pending rows
        self.trackers: dict[str, Any] = {}
        self.row_reads: list[str] = []
        self.standing_reads: list[str] = []

    def without_the_repository(self) -> None:
        for ns in (HIDDEN, HIDDEN_AT_COMMIT):
            self.entries.pop(ns)
        self.rows.clear()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import server.tracker.domain.namespaces as tracker_ns
    from server.auth import aliases, authz
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.identity.app import namespace_classification, registration
    from server.identity.store import grants as grants_repo

    w = _World()

    async def namespace_row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        w.row_reads.append(namespace)
        return w.rows.get(namespace) if org == ORG else None

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        return w.grants.get((namespace, subject)) if org == ORG else None

    async def stored_spellings(
        org: str, namespace: str, spellings: list[str], **_k: Any
    ) -> list[str]:
        w.standing_reads.append(namespace)
        live = {*w.grants, *w.requests}
        return [s for s in spellings if (namespace, s) in live] if org == ORG else []

    monkeypatch.setattr(repos, "configured_repos", lambda: list(w.entries.values()))
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: w.entries.get(ns))
    monkeypatch.setattr(tracker_ns, "configured_namespaces", lambda: list(w.trackers.values()))
    monkeypatch.setattr(
        namespace_classification, "restricted_set", AsyncMock(return_value=frozenset())
    )
    # The snapshot the stubbed read would note: no row's rule is closed unless a test says so.
    monkeypatch.setattr(namespace_classification, "_closed", {ORG: frozenset()})
    monkeypatch.setattr(repo_registry, "registered", AsyncMock(return_value=False))
    monkeypatch.setattr(registration, "namespace_row", namespace_row)
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    monkeypatch.setattr(aliases, "verified_spellings", AsyncMock(side_effect=lambda o, s: [s]))
    monkeypatch.setattr(grants_repo, "stored_spellings", stored_spellings)
    return w


def _member(*namespaces: str) -> AuthInfo:
    """An org member whose token names `namespaces` (its own by default)."""
    return AuthInfo(
        subject="bob",
        org=ORG,
        namespaces=namespaces or ("personal-bob",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _org_wide() -> AuthInfo:
    return replace(_member(), namespaces=("*",))


def _dispatch(
    name: str, auth: AuthInfo, tool: str = READ_TOOL, *, code_scope: str = ""
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, str] | None]:
    """The screen's answer, the arguments it dispatches with and the resolution it noted
    (`RESOLVED`), with the client's `X-Loom-Code-Scope` header when given."""
    from server.code.domain.scope import reset_code_scope, set_code_scope

    args = {"org": ORG, "namespace": name, "query": "q"}
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }

    async def screen() -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        return await _screen_tool_call(req, auth), nr.RESOLVED.get()

    scope = set_code_scope(code_scope or None)
    try:
        answer, resolved = asyncio.run(screen())
    finally:
        reset_code_scope(scope)
    return answer, args, resolved


def _screen(
    name: str, auth: AuthInfo, tool: str = READ_TOOL, *, code_scope: str = ""
) -> dict[str, Any] | None:
    return _dispatch(name, auth, tool, code_scope=code_scope)[0]


def _over_http(name: str, auth: AuthInfo) -> tuple[dict[str, Any], dict[str, str] | None]:
    """The arguments HTTP authorizes a code call with once a branch name is read
    (`gates.with_branch_name`), and the resolution it noted."""
    from server.transport import gates
    from server.transport.mcp_op import TOOLS_BY_NAME

    async def read() -> tuple[dict[str, Any], dict[str, str] | None]:
        op = TOOLS_BY_NAME[READ_TOOL]
        args = await gates.with_branch_name(op, {"org": ORG, "namespace": name}, auth)
        return args, nr.RESOLVED.get()

    return asyncio.run(read())


def _body(answer: dict[str, Any] | None) -> dict[str, Any]:
    assert answer is not None, "the call was dispatched"
    body: dict[str, Any] = answer["result"]["structuredContent"]
    return body


def _absent(
    world: _World, name: str, auth: AuthInfo, tool: str, *, code_scope: str = ""
) -> dict[str, Any] | None:
    """The answer `name` gets once the repository is not configured at all."""
    world.without_the_repository()
    return _screen(name, auth, tool, code_scope=code_scope)


HIDING_RULES: dict[str, Callable[[_World], None]] = {
    "open": lambda w: w.rows.update({HIDDEN: _row("open")}),
    "closed": lambda w: w.rows.update({HIDDEN: _row("closed")}),
    "inherit, public": lambda w: w.rows.update({HIDDEN: _row("inherit", visibility="public")}),
    "approval on a memory row": lambda w: w.rows.update({HIDDEN: _row("approval", kind="memory")}),
    "no directory row": lambda w: None,
}


@pytest.mark.parametrize("rule", HIDING_RULES)
@pytest.mark.parametrize("tool", [READ_TOOL, WRITE_TOOL])
def test_a_hidden_restricted_repository_answers_as_a_missing_name(
    world: _World, rule: str, tool: str
) -> None:
    HIDING_RULES[rule](world)
    hidden = _screen(HIDDEN, _member(), tool)
    assert hidden == _absent(world, HIDDEN, _member(), tool)
    body = _body(hidden)
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert HIDDEN not in body["did_you_mean"], "a suggestion names the hidden repository"


@pytest.mark.parametrize("tool", [READ_TOOL, WRITE_TOOL])
def test_an_org_wide_token_is_told_of_no_hidden_repository(world: _World, tool: str) -> None:
    """A `*` claim admits a name that does not exist, so only the gate's refusal sets a
    restricted name apart for it. The screen adds nothing: the answer is the unknown
    name's, and it suggests no restricted namespace, since a `*` claim names none."""
    world.rows[HIDDEN] = _row("open")
    body = _body(_screen(HIDDEN, _org_wide(), tool))
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert body["did_you_mean"] == [SHOWN]


@pytest.mark.parametrize(
    "name",
    [
        "secret",  # the repository's name
        "acme/secret",  # the repository
        "/Acme/Secret/",
        "CODE-SECRET",  # the namespace in another case
        "secret@main",  # a branch of it
        f"{HIDDEN}@main",
        "code-secret-c559a84",  # its index at a commit, by a shorter hash
        "code-secret-c559a8421ac4865ebfe66024be6cd43a6103a62b",
    ],
)
def test_a_near_name_of_a_hidden_repository_answers_as_a_missing_name(
    world: _World, name: str
) -> None:
    world.rows[HIDDEN] = _row("open")
    hidden = _screen(name, _member())
    assert hidden == _absent(world, name, _member(), READ_TOOL)
    body = _body(hidden)
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert body["did_you_mean"] == [SHOWN]
    assert f"{HIDDEN!r}" not in body["error"]


@pytest.mark.parametrize("name", [HIDDEN, "secret"])
def test_a_code_scope_header_naming_a_hidden_repository_answers_as_a_missing_name(
    world: _World, name: str
) -> None:
    """Any client sets the header, so the scope it names is suggested only as a name the
    caller may be told of: a hidden repository's scope is echoed no more than a missing
    one's."""
    world.rows[HIDDEN] = _row("open")
    scope = f"{ORG}/{HIDDEN}"
    hidden = _screen(name, _member(), code_scope=scope)
    assert hidden == _absent(world, name, _member(), READ_TOOL, code_scope=scope)
    assert _body(hidden)["did_you_mean"] == [SHOWN]


def test_a_code_scope_header_naming_a_repository_the_caller_is_told_of_leads_the_fallback(
    world: _World,
) -> None:
    """Where no name is near the one given, the checkout's own repository is the first
    suggestion, ahead of the configured ones listed before it."""
    for ns in ("code-aa", "code-bb", "code-zeta"):
        world.entries[ns] = _entry(ns, f"acme/{ns}")
    body = _body(_screen("xyz-qqq", _member(), code_scope=f"{ORG}/code-zeta"))
    assert body["did_you_mean"][0] == "code-zeta"


def test_a_near_name_resolves_past_a_hidden_repository_to_one_the_caller_reads(
    world: _World,
) -> None:
    """The hidden repository's entry takes no part in which repository a name means."""
    world.rows[HIDDEN] = _row("open")
    world.entries["code-app-secret"] = _entry("code-app-secret", "acme/secret-app")
    world.entries[HIDDEN] = replace(world.entries[HIDDEN], repo="acme/secret-app")
    answer, args, resolved = _dispatch("secret-app", _member("code-app-secret"))
    assert answer is None, "the call runs on the one repository of that name the caller reads"
    assert args["namespace"] == "code-app-secret"
    assert resolved == {"from": "secret-app", "to": "code-app-secret"}


def _two_owners(world: _World) -> None:
    """`secret-app` names a hidden repository and, longer, a readable one of another
    owner: `match` tries the shorter first."""
    world.entries["code-secret-app"] = _entry("code-secret-app", "acme/secret-app", "restricted")
    world.entries["code-other-secret-app"] = _entry("code-other-secret-app", "other/secret-app")
    world.rows["code-secret-app"] = _row("open")


def _without_the_hidden_owner(world: _World) -> None:
    world.entries.pop("code-secret-app")
    world.rows.clear()


READER = "code-other-secret-app"


def test_a_branch_name_resolves_past_a_hidden_repository_over_mcp(world: _World) -> None:
    _two_owners(world)
    hidden = _dispatch("secret-app@main", _member(READER))
    _without_the_hidden_owner(world)
    assert hidden == _dispatch("secret-app@main", _member(READER))
    answer, args, resolved = hidden
    assert answer is None and args["namespace"] == READER
    assert resolved == {"from": "secret-app@main", "to": READER}


def test_a_branch_name_resolves_past_a_hidden_repository_over_http(world: _World) -> None:
    _two_owners(world)
    hidden = _over_http("secret-app@main", _member(READER))
    _without_the_hidden_owner(world)
    assert hidden == _over_http("secret-app@main", _member(READER))
    assert hidden == (
        {"org": ORG, "namespace": READER},
        {"from": "secret-app@main", "to": READER},
    )


HIDDEN_OWNER = "code-secret-app"


def _grants_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grants table cannot be read: the gate's grant read notes it and finds none
    (`authz.grant_role_for`), and the standing read raises."""
    from server.auth import authz
    from server.auth.fail_closed import note_unreadable
    from server.identity.store import grants as grants_repo

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        note_unreadable()
        return None

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(grants_repo, "stored_spellings", AsyncMock(side_effect=OSError("down")))


def _rows_down(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.app import registration

    monkeypatch.setattr(registration, "namespace_row", AsyncMock(side_effect=OSError("down")))


FAILED_READS: dict[str, tuple[Callable[[pytest.MonkeyPatch], None], tuple[str, ...]]] = {
    # A grant holder whose token names the hidden repository: the gate's own read fails.
    "grant read": (_grants_down, (HIDDEN_OWNER, READER)),
    # A stranger, refused before any grant read: `kept_from`'s reads fail.
    "directory row": (_rows_down, (READER,)),
    "standing": (_grants_down, (READER,)),
}


@pytest.mark.parametrize("failed", FAILED_READS)
def test_a_branch_name_is_refused_as_the_servers_when_a_read_failed_over_mcp(
    world: _World, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    """A repository is passed over only on reads that all ran: where one failed, the name
    is refused as given and the refusal is the server's, never resolved elsewhere."""
    from server.transport import mcp_auth

    down, named = FAILED_READS[failed]
    _two_owners(world)
    world.rows[HIDDEN_OWNER] = _row("closed")
    world.grants[(HIDDEN_OWNER, "bob")] = Role.VIEWER
    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    down(monkeypatch)
    answer, args, resolved = _dispatch("secret-app@main", _member(*named))
    assert answer is not None and args["namespace"] == "secret-app@main" and resolved is None
    assert [k["server_fault"] for k in ledgered] == [True], "the refusal is the server's"


@pytest.mark.parametrize("failed", FAILED_READS)
def test_a_near_name_is_answered_as_the_servers_when_a_read_failed(
    world: _World, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    """The screen tries no other name past one a failed read hid: the unknown name's
    answer, the server's."""
    from server.transport import mcp_auth

    down, named = FAILED_READS[failed]
    _two_owners(world)
    world.rows[HIDDEN_OWNER] = _row("closed")
    world.grants[(HIDDEN_OWNER, "bob")] = Role.VIEWER
    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    down(monkeypatch)
    answer, args, resolved = _dispatch("secret-app", _member(*named))
    assert _body(answer)["code"] == nr.UNKNOWN_NAMESPACE
    assert args["namespace"] == "secret-app" and resolved is None
    assert [k["server_fault"] for k in ledgered] == [True], "the refusal is the server's"


@pytest.mark.parametrize("failed", FAILED_READS)
def test_a_branch_name_is_refused_as_the_servers_when_a_read_failed_over_http(
    world: _World, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    down, named = FAILED_READS[failed]
    _two_owners(world)
    world.rows[HIDDEN_OWNER] = _row("closed")
    world.grants[(HIDDEN_OWNER, "bob")] = Role.VIEWER
    down(monkeypatch)
    with pytest.raises(PermissionError) as refused:
        _over_http("secret-app@main", _member(*named))
    assert getattr(refused.value, "unverified", False), "the refusal is the server's"


@pytest.mark.parametrize("failed", ["directory row", "standing"])
def test_a_branch_name_no_other_repository_takes_answers_as_a_missing_one_when_a_read_failed(
    world: _World, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    """A stranger, whose `kept_from` read of the directory row or of their rows would
    fail: with no other repository of the name, kept from it or told of it, the answer
    is the one a missing name gets, so no read decides it and none that fails can change
    it."""
    from server.transport import mcp_auth

    down, named = FAILED_READS[failed]
    world.rows[HIDDEN] = _row("closed")
    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    down(monkeypatch)
    hidden = _dispatch("secret@main", _member(*named)), _over_http("secret@main", _member(*named))
    world.without_the_repository()
    absent = _dispatch("secret@main", _member(*named)), _over_http("secret@main", _member(*named))
    assert hidden == absent
    assert _body(hidden[0][0])["code"] == nr.UNKNOWN_NAMESPACE
    assert [k["server_fault"] for k in ledgered] == [False, False]


TOLD_OF: dict[str, Callable[[_World], None]] = {
    "approval": lambda w: w.rows.update({HIDDEN_OWNER: _row("approval")}),
    "grant holder": lambda w: w.grants.update({(HIDDEN_OWNER, "bob"): Role.VIEWER}),
    "requester": lambda w: w.requests.add((HIDDEN_OWNER, "bob")),
}


@pytest.mark.parametrize("told", TOLD_OF)
def test_a_branch_name_does_not_pass_over_a_repository_the_caller_is_told_of(
    world: _World, told: str
) -> None:
    """`code.repos` lists it to the caller, so the name means it, on both transports: the
    caller reads none of its branches, so the name is refused as given."""
    _two_owners(world)
    world.rows[HIDDEN_OWNER] = _row("closed")
    TOLD_OF[told](world)
    answer, args, resolved = _dispatch("secret-app@main", _member(READER))
    assert _body(answer)["namespace"] == "secret-app@main"
    assert args["namespace"] == "secret-app@main" and resolved is None
    assert _over_http("secret-app@main", _member(READER)) == (
        {"org": ORG, "namespace": "secret-app@main"},
        None,
    )


def test_a_reader_resolves_a_branch_name_with_no_directory_or_standing_read(
    world: _World,
) -> None:
    _two_owners(world)
    world.grants[(HIDDEN_OWNER, "bob")] = Role.VIEWER
    answer, args, _ = _dispatch("secret-app@main", _member(HIDDEN_OWNER))
    assert answer is None and args["namespace"] == HIDDEN_OWNER
    assert _over_http("secret-app@main", _member(HIDDEN_OWNER))[0]["namespace"] == HIDDEN_OWNER
    assert world.row_reads == [] and world.standing_reads == []


TRACKER = "tracker-secret"


def _restricted_tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tracker namespace whose directory row is restricted while its source does not
    flag it: the row keeps the classification after the flag leaves the configuration."""
    from server.identity.app import namespace_classification
    from server.tracker.domain.namespaces import TrackerNamespace

    world.trackers[TRACKER] = TrackerNamespace(org=ORG, namespace=TRACKER, restricted=False)
    world.rows[TRACKER] = _row("open", kind="tracker") | {"namespace": TRACKER}
    snapshot = frozenset({TRACKER})
    monkeypatch.setattr(
        namespace_classification, "restricted_set", AsyncMock(return_value=snapshot)
    )
    monkeypatch.setitem(namespace_classification._cache, ORG, (float("inf"), snapshot))


def _without_the_tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.app import namespace_classification

    world.trackers.clear()
    world.rows.pop(TRACKER)
    monkeypatch.setattr(
        namespace_classification, "restricted_set", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setitem(namespace_classification._cache, ORG, (float("inf"), frozenset()))


@pytest.mark.parametrize("name", [TRACKER, "tracker-secrt"], ids=["given", "near miss"])
def test_a_tracker_namespace_restricted_by_its_row_answers_as_a_missing_name(
    world: _World, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Given, it is kept from the caller; near it, it is not suggested."""
    _restricted_tracker(world, monkeypatch)
    hidden = _screen(name, _member(), "loom_tracker_item")
    _without_the_tracker(world, monkeypatch)
    assert hidden == _screen(name, _member(), "loom_tracker_item")
    body = _body(hidden)
    assert body["code"] == nr.UNKNOWN_NAMESPACE and TRACKER not in body["did_you_mean"]


@pytest.mark.parametrize(
    "row",
    [
        _row("approval"),
        _row("inherit"),
        _row("inherit", visibility="public") | {"requires_approval": True},
    ],
    ids=["approval", "inherit, private", "inherit, public, requires approval"],
)
@pytest.mark.parametrize("name", [HIDDEN, "secret", "acme/secret"])
def test_a_restricted_repository_listed_for_approval_keeps_the_refusal_that_names_it(
    world: _World, row: dict[str, Any], name: str
) -> None:
    world.rows[HIDDEN] = row
    body = _body(_screen(name, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == HIDDEN
    assert body["reason"] == "NO_REPO_ACCESS"


def test_a_grant_holder_whose_token_does_not_name_it_keeps_the_refusal_that_names_it(
    world: _World,
) -> None:
    """The listing shows a repository to its members; their token must name it to read."""
    world.rows[HIDDEN] = _row("closed")
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    body = _body(_screen(HIDDEN, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == HIDDEN


def test_a_requester_keeps_the_refusal_that_names_it(world: _World) -> None:
    """`code.repos` lists a repository to a caller with a pending request there, as the
    join reads that request as theirs."""
    world.rows[HIDDEN] = _row("closed")
    world.requests.add((HIDDEN, "bob"))
    body = _body(_screen(HIDDEN, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == HIDDEN


@pytest.mark.parametrize("row", [None, _row("closed") | {"active": False}], ids=["none", "deleted"])
def test_a_grant_holder_is_told_of_no_repository_without_an_active_directory_row(
    world: _World, row: dict[str, Any] | None
) -> None:
    """`code.repos` lists nothing whose directory row is missing or deleted, and the join
    answers it as a missing name, whoever holds a grant there."""
    if row is not None:
        world.rows[HIDDEN] = row
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    hidden = _screen(HIDDEN, _member())
    assert hidden == _absent(world, HIDDEN, _member(), READ_TOOL)


def test_a_caller_who_reads_it_is_dispatched(world: _World) -> None:
    world.rows[HIDDEN] = _row("closed")
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    assert _screen(HIDDEN, _member(HIDDEN)) is None
    assert world.row_reads == []


def test_before_the_registry_is_read_the_name_is_refused_as_given(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which code names exist is not known yet: every name gets the refusal of the name
    given, so a configured name and a missing one are answered alike."""
    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "registry_unread", lambda: True)
    world.rows[HIDDEN] = _row("open")
    hidden = _body(_screen(HIDDEN, _member()))
    absent = _body(_screen("code-nothere", _member()))
    assert hidden["code"] == absent["code"] == "AUTH_INSUFFICIENT"
    assert hidden["error"] == absent["error"].replace("code-nothere", HIDDEN)


def test_a_name_resolved_to_a_readable_repository_reads_no_directory_row(world: _World) -> None:
    world.rows[HIDDEN] = _row("open")
    assert _screen("app", _member(SHOWN)) is None
    assert world.row_reads == []


def test_a_standard_repository_the_caller_cannot_read_reads_no_directory_row(
    world: _World,
) -> None:
    body = _body(_screen(SHOWN, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == SHOWN
    assert world.row_reads == []


def test_a_directory_row_that_cannot_be_read_hides_the_repository(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import registration
    from server.transport import mcp_auth

    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(side_effect=OSError("down")))
    hidden = _screen(HIDDEN, _member())
    assert [k["server_fault"] for k in ledgered] == [True], "the refusal is the server's"
    assert hidden == _absent(world, HIDDEN, _member(), READ_TOOL)


def test_a_standing_that_cannot_be_read_hides_the_repository(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.store import grants as grants_repo
    from server.transport import mcp_auth

    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    world.rows[HIDDEN] = _row("closed")
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    monkeypatch.setattr(grants_repo, "stored_spellings", AsyncMock(side_effect=OSError("down")))
    hidden = _screen(HIDDEN, _member())
    assert [k["server_fault"] for k in ledgered] == [True], "the refusal is the server's"
    assert hidden == _absent(world, HIDDEN, _member(), READ_TOOL)


def _no_creator_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz

    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    monkeypatch.setattr(authz, "_creator_grant", AsyncMock(return_value=None))


TOKENS = {
    "member": _member(),
    "service account": replace(_member(), subject="sa:bot", is_service_account=True),
    "end user": replace(_member(), subject="user:42"),
    "scoped token": replace(_member(), ns_roles=(("personal-bob", "admin"),)),
    "delegated token": replace(_member(), creator="ann@example.com", parents=("parent",)),
}


@pytest.mark.parametrize("token", TOKENS)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER], ids=["read", "write"])
def test_the_gate_refuses_a_restricted_namespace_the_claim_does_not_name_as_a_missing_one(
    world: _World, monkeypatch: pytest.MonkeyPatch, token: str, role: Role
) -> None:
    """HTTP answers a refused call with the gate's message (403 `detail.message`): a token
    whose claim does not name the restricted namespace gets the words a name that does not
    exist gets."""
    from server.auth.authz import check_authorized

    _no_creator_checks(monkeypatch)
    world.rows[HIDDEN] = _row("open")

    async def check(name: str) -> None:
        await check_authorized(TOKENS[token], role, ORG, name)

    def refusal(name: str) -> tuple[str, str]:
        with pytest.raises(PermissionError) as refused:
            asyncio.run(check(name))
        return type(refused.value).__name__, str(refused.value).replace(name, "<namespace>")

    assert refusal(HIDDEN) == refusal("code-nothere")


@pytest.mark.parametrize("claim", [HIDDEN, "*"])
def test_the_gate_refuses_a_restricted_namespace_the_claim_covers_in_the_generic_words(
    world: _World, monkeypatch: pytest.MonkeyPatch, claim: str
) -> None:
    """A claim that covers the namespace is admitted to a name that does not exist, so the
    missing name's words would only misstate why it was refused."""
    from server.auth.authz import check_authorized

    _no_creator_checks(monkeypatch)
    world.rows[HIDDEN] = _row("open")

    async def check() -> None:
        await check_authorized(_member(claim), Role.VIEWER, ORG, HIDDEN)

    with pytest.raises(PermissionError) as refused:
        asyncio.run(check())
    assert str(refused.value) == f"principal 'bob' cannot access '{ORG}/{HIDDEN}'"


def _closed_shown(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The standard repository's directory row says closed, as the snapshot notes."""
    from server.identity.app import namespace_classification

    world.rows[SHOWN] = {**_row("closed"), "namespace": SHOWN, "classification": "standard"}
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset({SHOWN}))


@pytest.mark.parametrize("tool", [READ_TOOL, WRITE_TOOL])
def test_a_closed_repository_answers_a_stranger_as_a_missing_name(
    world: _World, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """`namespace.join` and `code.repos` answer a closed repository as an absent name to a
    caller with no grant or request there, and so does the screen: its own name, the
    repository's short name (`nr.match`) and a missing name's suggestions."""
    _closed_shown(world, monkeypatch)
    said = {n: _screen(n, _member(), tool) for n in (SHOWN, "app", "ap")}
    world.entries.pop(SHOWN)
    world.rows.clear()
    assert said == {n: _screen(n, _member(), tool) for n in said}
    closed, near = said[SHOWN], said["ap"]
    assert _body(closed)["code"] == nr.UNKNOWN_NAMESPACE
    assert SHOWN not in _body(near)["did_you_mean"]


@pytest.mark.parametrize("standing", ["grant", "request"])
def test_a_closed_repository_keeps_the_refusal_that_names_it_for_its_member_and_requester(
    world: _World, monkeypatch: pytest.MonkeyPatch, standing: str
) -> None:
    _closed_shown(world, monkeypatch)
    if standing == "grant":
        world.grants[(SHOWN, "bob")] = Role.VIEWER
    else:
        world.requests.add((SHOWN, "bob"))
    body = _body(_screen(SHOWN, _member(), WRITE_TOOL))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == SHOWN


@pytest.mark.parametrize("holder", ["ann@example.com", "bob"], ids=["creator", "token"])
def test_a_closed_repository_keeps_the_refusal_that_names_it_for_a_delegated_token(
    world: _World, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    """`code.repos` lists a closed repository to a delegated token where its creator or the
    token's own subject holds a row (so a leave reaches the token's own), and so does the
    screen."""
    _closed_shown(world, monkeypatch)
    _no_creator_checks(monkeypatch)
    world.grants[(SHOWN, holder)] = Role.VIEWER
    body = _body(_screen(SHOWN, TOKENS["delegated token"], WRITE_TOOL))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == SHOWN


def test_a_closed_repository_the_token_names_keeps_the_refusal_that_names_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scoped token minted naming a closed repository knows the name: with its subject's
    grant there revoked (the claim capped at none), it gets the gate's refusal, which names
    the grant its subject needs, as HTTP answers it."""
    from server.auth import authz

    _closed_shown(world, monkeypatch)
    monkeypatch.setattr(authz, "claim_cap", AsyncMock(return_value=0))
    scoped = replace(_member(SHOWN), ns_roles=((SHOWN, "viewer"),))
    body = _body(_screen(SHOWN, scoped, READ_TOOL))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == SHOWN


def _beside_a_readable_owner(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """`app` names the closed repository and, longer, a readable one of another owner."""
    _closed_shown(world, monkeypatch)
    world.entries["code-other-app"] = _entry("code-other-app", "other/app")


def _without_the_closed_owner(world: _World) -> None:
    world.entries.pop(SHOWN)
    world.rows.clear()


def test_a_branch_name_resolves_past_a_closed_repository_over_mcp(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _beside_a_readable_owner(world, monkeypatch)
    closed = _dispatch("app@main", _member("code-other-app"))
    _without_the_closed_owner(world)
    assert closed == _dispatch("app@main", _member("code-other-app"))
    answer, args, _ = closed
    assert answer is None and args["namespace"] == "code-other-app"


def test_a_branch_name_resolves_past_a_closed_repository_over_http(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _beside_a_readable_owner(world, monkeypatch)
    closed = _over_http("app@main", _member("code-other-app"))
    _without_the_closed_owner(world)
    assert closed == _over_http("app@main", _member("code-other-app"))
    assert closed[0] == {"org": ORG, "namespace": "code-other-app"}
