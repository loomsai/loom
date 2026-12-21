"""A code call that names no namespace is told which code namespaces its caller reads.

On a deployment that sets no default code namespace, a scoped token's call is refused by
the gate (400 IDENTITY_INCOMPLETE) and any other caller's by the handler (422
VALIDATION_FAILED). Both transports answer the same message and the same `namespaces`:
the entries of the org the call acts in that `code.repos` lists to the caller as
readable, sorted, at most `NAMESPACES_NAMED`. A caller that reads none is pointed to
`code.repos`, and the refusal of any other operation is unchanged. The names are read
within a rate limit of the caller's own, from the directory rows of that org's entries
alone; where they were not read the refusal carries no `namespaces`. The ops, the tokens,
the gate and the limiter are the real ones, the limiter on a clock the test moves;
ClickHouse is a fake that holds no grant.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.jwt import mint_token, verify_token
from server.code.api.models_repos import CodeReposInput
from server.code.app import repos as listing
from server.code.app.common import (
    NAMESPACES_NAMED,
    NoCodeNamespaceError,
    name_a_namespace,
    resolve_code_identity,
)
from server.code.app.index import repo_registry
from server.code.domain.index import repos
from server.core import fail_open, ratelimit
from server.core.errors import (
    IdentityIncompleteError,
    ValidationError,
    error_help_link,
    register_exception_handler,
)
from server.core.ratelimit import (
    DEFAULT_LIMITS,
    DEFAULT_ORG_LIMITS,
    CheckResult,
    Limit,
    Limiter,
    Slot,
)
from server.operations.base import Operation
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates, mcp_call, mcp_outcome
from server.transport import http as http_mod
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

ORG = "acme"
CODE_OP = "code.search"
SEARCH = {"query": "parse a record"}
# An op outside the code plane whose namespace is optional.
OTHER_OP = "agents.connected"
# The two refusals as they read with no name added.
SCOPED = (
    "scoped token requires org and namespace in the request body (the token's authority "
    "is per-namespace and cannot be applied without knowing which namespace the request "
    "targets)"
)
NO_DEFAULT = "no code namespace given and this deployment sets no default (LOOM_CODE_NAMESPACE)"
SEE_CODE_REPOS = "name the code namespace to read (code.repos lists them)"
# The listing's directory read, which only a refused call makes.
DIRECTORY_READ = "toString(join_policy) AS join_policy"
# The kind of the limiter slot a caller's lookups draw: one per caller, and one for the
# callers with no token.
SLOT = "code-namespace-hint"


class Draws(Limiter):
    """The limiter, with each draw recorded as (namespace or slot, op, org). Every tier
    argument passes through, so the transport's draw of a named call is made as well."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock=clock)
        self.draws: list[tuple[Any, str, str | None]] = []

    def check(self, namespace: Any, op_name: str, **tiers: Any) -> CheckResult:
        self.draws.append((namespace, op_name, tiers.get("org")))
        return super().check(namespace, op_name, **tiers)


def _entry(namespace: str, org: str = ORG, **fields: Any) -> repos.RepoConfig:
    return repo_config(
        org=org, namespace=namespace, repo=f"Acme/{namespace}", git_branch="main", **fields
    )


# Out of order, with a restricted entry and one of another org.
ENTRIES = [
    _entry("code-b"),
    _entry("code-a"),
    _entry("code-c"),
    _entry("code-sealed", classification="restricted"),
    _entry("code-z", org="elsewhere"),
]


class Served:
    """`code.search` and one op outside the code plane on both transports, over `entries`
    (a test may add to them), on a deployment with no default code namespace. The
    limiter is the process's own kind with full buckets, on `clock`; `refreshes` counts
    the registry refreshes a lookup starts with."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch = monkeypatch
        self.entries = list(ENTRIES)
        monkeypatch.setattr(repos, "configured_repos", lambda: list(self.entries))
        monkeypatch.setattr(settings, "code_self_service_enabled", False)
        monkeypatch.setattr(settings, "code_org", ORG)
        monkeypatch.setattr(settings, "code_namespace", "")
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(settings, "web_workers", 1)
        monkeypatch.setattr(settings, "ratelimit_shared", "off")
        # The mentor is off: a served call starts its profile read for the token, which
        # makes the listing's reads of its own (tests/unit/test_mentor_code_reach.py).
        monkeypatch.setattr(settings, "mentor_ttl_seconds", 0)
        self.ch = RecordingCH(strict=False)
        self.ch.install(monkeypatch)
        self.clock = ManualClock()
        self.limiter = Draws(self.clock)
        monkeypatch.setattr(ratelimit, "get_limiter", lambda: self.limiter)
        self.refreshes = 0
        refresh_db_repos = repo_registry.refresh_db_repos

        async def refresh(*args: Any, **kwargs: Any) -> Any:
            self.refreshes += 1
            return await refresh_db_repos(*args, **kwargs)

        monkeypatch.setattr(repo_registry, "refresh_db_repos", refresh)

        async def no_defaults(auth: Any, client_name: str | None = None) -> None:
            return None

        monkeypatch.setattr(mcp_call, "_caller_defaults", no_defaults)
        monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
        monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
        monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
        self.serve(OPERATIONS_BY_NAME[CODE_OP], OPERATIONS_BY_NAME[OTHER_OP])

    def serve(self, *ops: Operation) -> None:
        """Both transports over `ops`."""
        self._patch.setattr(http_mod, "ALL_OPERATIONS", list(ops))
        for op in ops:
            self._patch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
        app = FastAPI()
        register_exception_handler(app)
        app.include_router(http_mod.build_router())
        self.http = TestClient(app, raise_server_exceptions=False)

    def post(self, op: str, body: dict[str, Any], credential: str | None) -> Any:
        headers = {"Authorization": f"Bearer {credential}"} if credential else {}
        return self.http.post(f"/v1/{op}", json=body, headers=headers)

    def tool(self, op: str, body: dict[str, Any], credential: str | None) -> dict[str, Any]:
        params = {"name": OPERATIONS_BY_NAME[op].mcp_tool_name, "arguments": dict(body)}
        auth = verify_token(credential) if credential else None
        return asyncio.run(mcp_call._call_tool(1, params, auth=auth))

    def refused(
        self, kind: str, op: str, body: dict[str, Any], credential: str | None
    ) -> tuple[int | None, dict[str, Any]]:
        """One refused call on `kind`, read alike on both: HTTP's status and `detail`
        without the envelope's `category` and `retryable`, or the `status` MCP's
        `structuredContent` carries (None when it has none) and the rest of it."""
        if kind == "http":
            r = self.post(op, body, credential)
            detail = dict(r.json()["detail"])
            assert r.headers["link"] == error_help_link(detail["code"])
            assert "category" in detail and detail.pop("retryable") is False
            del detail["category"]
            return r.status_code, detail
        result = self.tool(op, body, credential)["result"]
        assert result["isError"] is True, result
        answer = dict(result["structuredContent"])
        if "message" in answer:  # the text block says it too
            assert result["content"][0]["text"] == f"{answer['code']}: {answer['message']}"
        return answer.pop("status", None), answer

    def lookups(self) -> tuple[int, int, int]:
        """How often the names were looked up so far: (draws of a lookup's slot,
        registry refreshes, directory reads)."""
        drawn = sum(
            1 for slot, _, _ in self.limiter.draws if isinstance(slot, Slot) and slot.kind == SLOT
        )
        return drawn, self.refreshes, len(self.ch.statements(DIRECTORY_READ))

    def size_code_buckets(self, limit: Limit) -> None:
        """Each `code` slot made from here on holds `limit`: a slot is sized at its
        class's namespace default, which no stored limit changes."""
        self._patch.setitem(DEFAULT_LIMITS, "code", limit)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Served:
    return Served(monkeypatch)


def scoped(*namespaces: str, org: str = ORG, subject: str = "sa:reader") -> str:
    """A token whose authority is per namespace: viewer on each of `namespaces`."""
    roles = dict.fromkeys(namespaces, "viewer")
    return mint_token(
        subject, org, namespaces=list(namespaces), roles=[], ns_roles=roles, ttl_seconds=300
    )


def flat(*namespaces: str, org: str = ORG, subject: str = "reader") -> str:
    """A token with one role for every namespace its claim names."""
    return mint_token(subject, org, namespaces=list(namespaces), roles=["viewer"], ttl_seconds=300)


Token = Callable[..., str]
TRANSPORTS = pytest.mark.parametrize("kind", ["http", "mcp"])
TOKENS = pytest.mark.parametrize("token", [scoped, flat], ids=["scoped", "flat"])
# What each kind of token is answered: the gate's refusal, or the handler's.
ANSWERS: dict[Token, tuple[int, str, str]] = {
    scoped: (400, "IDENTITY_INCOMPLETE", SCOPED),
    flat: (422, "VALIDATION_FAILED", NO_DEFAULT),
}


@TRANSPORTS
@TOKENS
def test_the_refusal_names_the_code_namespaces_the_caller_reads(
    served: Served, kind: str, token: Token
) -> None:
    """Two of the org's entries are in the token's claim and one is not: the two are
    named, sorted, in the message and in the body, and the third is nowhere in it."""
    status, code, lead = ANSWERS[token]
    got, body = served.refused(kind, CODE_OP, SEARCH, token("code-b", "code-a", "notes"))
    assert got == status
    assert body == {
        "code": code,
        "message": f"{lead}; name one of the code namespaces you can read: code-a, code-b",
        "namespaces": ["code-a", "code-b"],
    }
    assert "code-c" not in json.dumps(body)


@TOKENS
def test_over_http_the_refusal_keeps_its_status_and_its_envelope(
    served: Served, token: Token
) -> None:
    status, code, lead = ANSWERS[token]
    r = served.post(CODE_OP, SEARCH, token("code-a"))
    assert r.status_code == status
    assert r.json() == {
        "detail": {
            "code": code,
            "message": f"{lead}; name one of the code namespaces you can read: code-a",
            "namespaces": ["code-a"],
            "category": "input",
            "retryable": False,
        }
    }


@TRANSPORTS
@pytest.mark.parametrize(
    ("token", "claim", "readable"),
    [
        (scoped, ("code-a",), ["code-a"]),
        (flat, ("code-a",), ["code-a"]),
        # A claim over every namespace reads the org's standard entries. The restricted
        # one needs a token that names it, and a grant.
        (flat, ("*",), ["code-a", "code-b", "code-c"]),
        (flat, ("*", "code-sealed"), ["code-a", "code-b", "code-c"]),
    ],
    ids=["scoped", "flat", "every namespace", "a restricted one named with no grant"],
)
def test_an_entry_the_caller_cannot_read_is_never_named(
    served: Served, kind: str, token: Token, claim: tuple[str, ...], readable: list[str]
) -> None:
    """Not the entry outside the claim, not a restricted one, not another org's."""
    _, body = served.refused(kind, CODE_OP, SEARCH, token(*claim))
    assert body["namespaces"] == readable
    said = json.dumps(body)
    for entry in served.entries:
        assert (entry.namespace in said) == (entry.namespace in readable), entry.namespace


@TOKENS
def test_the_names_are_the_entries_code_repos_lists_as_readable(
    served: Served, token: Token
) -> None:
    """With a directory row for each entry, `code.repos` lists the one outside the
    caller's claim request-only. The refusal names its readable rows and not that one."""
    rows = [
        {
            "org": e.org,
            "namespace": e.namespace,
            "visibility": "private",
            "requires_approval": False,
            "kind": "code",
            "join_policy": "open",
            "classification": e.classification,
        }
        for e in served.entries
    ]
    served.ch.on(DIRECTORY_READ, rows)
    credential = token("code-a", "code-b")
    with acting_as(verify_token(credential)):
        listed = asyncio.run(listing.handle_code_repos(CodeReposInput(org=ORG))).repos
    by_name = {r.namespace: r.readable for r in listed}
    assert by_name == {"code-a": True, "code-b": True, "code-c": False}
    _, body = served.refused("http", CODE_OP, SEARCH, credential)
    assert body["namespaces"] == ["code-a", "code-b"]


@TRANSPORTS
@TOKENS
def test_a_caller_that_reads_none_is_pointed_to_code_repos(
    served: Served, kind: str, token: Token
) -> None:
    """No name, and no other new word: the handler's refusal reads as it always did."""
    status, code, lead = ANSWERS[token]
    got, body = served.refused(kind, CODE_OP, SEARCH, token("notes"))
    assert got == status
    assert body == {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}", "namespaces": []}


@TRANSPORTS
def test_an_operation_outside_the_code_plane_is_refused_as_before(
    served: Served, kind: str
) -> None:
    """The gate's refusal of a scoped token that names no namespace on any other op: the
    whole answer, byte for byte."""
    credential = scoped("code-a", "code-b")
    if kind == "http":
        r = served.post(OTHER_OP, {"org": ORG}, credential)
        detail = {"code": "IDENTITY_INCOMPLETE", "message": SCOPED}
        detail |= {"category": "input", "retryable": False}
        assert r.status_code == 400
        assert r.content == json.dumps({"detail": detail}, separators=(",", ":")).encode()
        assert r.headers["link"] == error_help_link("IDENTITY_INCOMPLETE")
    else:
        assert served.tool(OTHER_OP, {"org": ORG}, credential) == {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": f"IDENTITY_INCOMPLETE: {SCOPED}"}],
                "isError": True,
                "structuredContent": {
                    "code": "IDENTITY_INCOMPLETE",
                    "message": SCOPED,
                    "status": 400,
                },
            },
        }
    assert not served.ch.statements(DIRECTORY_READ)


@TRANSPORTS
def test_the_code_planes_refusal_from_another_ops_handler_names_none(
    served: Served, kind: str
) -> None:
    """Only a code op is told the names: the same refusal leaving the handler of any other
    op is answered as raised, with no `namespaces`, and nothing is read for it."""
    other = OPERATIONS_BY_NAME[OTHER_OP]

    async def refusing(inp: Any) -> Any:
        raise NoCodeNamespaceError(ORG)

    served.serve(dataclasses.replace(other, handler=refusing))
    status, body = served.refused(kind, OTHER_OP, {"org": ORG}, flat("code-a", "code-b"))
    assert status == 422
    assert body == {"code": "VALIDATION_FAILED", "message": f"{NO_DEFAULT}; {SEE_CODE_REPOS}"}
    assert not served.ch.statements(DIRECTORY_READ)


@TRANSPORTS
@TOKENS
def test_a_token_of_another_org_learns_no_name(served: Served, kind: str, token: Token) -> None:
    """It may not act in the org at all, which the gate answers before any namespace."""
    body = {**SEARCH, "org": ORG}
    _, answer = served.refused(kind, CODE_OP, body, token("code-a", org="elsewhere"))
    assert answer["code"] == "AUTH_INSUFFICIENT"
    assert "code-" not in json.dumps(answer)


@TRANSPORTS
def test_with_auth_off_every_entry_of_the_org_is_named_as_code_repos_lists_them(
    served: Served, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    status, body = served.refused(kind, CODE_OP, SEARCH, None)
    assert (status, body["code"]) == (422, "VALIDATION_FAILED")
    assert body["namespaces"] == ["code-a", "code-b", "code-c", "code-sealed"]


@TRANSPORTS
@TOKENS
def test_a_long_list_names_the_first_twenty_and_counts_the_rest(
    served: Served, kind: str, token: Token
) -> None:
    names = [f"code-r{i:02d}" for i in range(NAMESPACES_NAMED + 3)]
    served.entries.extend(_entry(n) for n in reversed(names))
    _, body = served.refused(kind, CODE_OP, SEARCH, token(*names))
    assert body["namespaces"] == names[:NAMESPACES_NAMED]
    assert body["message"].endswith(
        f"you can read: {', '.join(names[:NAMESPACES_NAMED])} and 3 more; code.repos lists them"
    )
    assert not any(n in body["message"] for n in names[NAMESPACES_NAMED:])


def test_twenty_names_are_all_named_and_the_next_is_counted() -> None:
    names = [f"code-{i:02d}" for i in range(NAMESPACES_NAMED + 1)]
    assert NAMESPACES_NAMED == 20
    assert name_a_namespace(names[:-1]) == (
        f"name one of the code namespaces you can read: {', '.join(names[:-1])}"
    )
    assert name_a_namespace(names) == (
        f"{name_a_namespace(names[:-1])} and 1 more; code.repos lists them"
    )
    assert name_a_namespace([]) == name_a_namespace() == SEE_CODE_REPOS


@TRANSPORTS
@TOKENS
def test_the_names_are_read_only_once_a_call_is_refused(
    served: Served, kind: str, token: Token, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that names its namespace is served without the listing's reads; the same
    caller's call that names none makes them once."""
    op = OPERATIONS_BY_NAME[CODE_OP]
    asked: list[str] = []
    read = listing.readable_namespaces

    async def counted(auth: Any, org: str) -> list[str]:
        asked.append(org)
        return await read(auth, org)

    async def answered(inp: Any) -> Any:  # the handler, up to where it reads its index
        resolve_code_identity(inp.org, inp.namespace)
        return op.output_model(results=[], route="hybrid")

    monkeypatch.setattr(listing, "readable_namespaces", counted)
    served.serve(dataclasses.replace(op, handler=answered))
    credential = token("code-a")
    named = {**SEARCH, "namespace": "code-a"}
    if kind == "http":
        assert served.post(CODE_OP, named, credential).status_code == 200
    else:
        assert served.tool(CODE_OP, named, credential)["result"]["isError"] is False
    assert asked == [] and not served.ch.statements(DIRECTORY_READ)
    served.refused(kind, CODE_OP, SEARCH, credential)
    assert asked == [ORG] and len(served.ch.statements(DIRECTORY_READ)) == 1


@TRANSPORTS
@TOKENS
def test_names_that_cannot_be_read_leave_the_refusal_pointing_to_code_repos(
    served: Served, kind: str, token: Token, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry not read yet answers the listing 503. The caller named no namespace
    either way, so it is still told to name one. Which ones it reads is not known: the
    refusal carries no `namespaces`, where an empty list would say it reads none."""
    status, code, lead = ANSWERS[token]

    def unread() -> list[Any]:
        raise repos.RegistryUnread("the self-service repository registry is not read yet")

    monkeypatch.setattr(repos, "configured_repos", unread)
    got, body = served.refused(kind, CODE_OP, SEARCH, token("code-a"))
    assert got == status
    assert body == {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}"}


@pytest.mark.parametrize(
    ("op", "org", "code_org"),
    [
        # It takes no namespace, so naming one is no remedy.
        ("code.repo.remote_branches", ORG, ORG),
        # The call acts in no org, where no entry is the caller's to read.
        (CODE_OP, "*", ""),
    ],
    ids=["an op that takes no namespace", "a call in no org"],
)
def test_a_code_refusal_that_naming_a_namespace_would_not_lift_is_left_as_it_was(
    served: Served, monkeypatch: pytest.MonkeyPatch, op: str, org: str, code_org: str
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", nothing)
    monkeypatch.setattr(settings, "code_org", code_org)
    auth = principal(org=org, namespaces=("code-a",), ns_roles=(("code-a", "viewer"),))
    operation = OPERATIONS_BY_NAME[op]
    target = gates.authz_target(operation, org="", namespace="", auth=auth)
    with pytest.raises(IdentityIncompleteError) as e:
        asyncio.run(gates.authorize(operation, auth, target, transport="http"))
    assert e.value.to_detail() == {"code": "IDENTITY_INCOMPLETE", "message": SCOPED}
    assert not served.ch.statements(DIRECTORY_READ)


def test_the_handlers_refusal_names_none_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside a transport nobody reads the caller's namespaces: the refusal is a
    VALIDATION_FAILED in the words it had, and carries no `namespaces`. Built with the
    names that were read, it lists them, an empty list when the caller reads none. A call
    with no org is refused as it was, and takes no list."""
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "")
    with pytest.raises(NoCodeNamespaceError) as e:
        resolve_code_identity("", "")
    assert isinstance(e.value, ValidationError) and e.value.org == ORG
    assert (e.value.code, e.value.status_code) == ("VALIDATION_FAILED", 422)
    unread = {"code": "VALIDATION_FAILED", "message": f"{NO_DEFAULT}; {SEE_CODE_REPOS}"}
    assert e.value.to_detail() == NoCodeNamespaceError(ORG, None).to_detail() == unread
    assert NoCodeNamespaceError(ORG, []).to_detail() == unread | {"namespaces": []}
    assert resolve_code_identity("", "code-a") == (ORG, "code-a")
    monkeypatch.setattr(settings, "code_org", "")
    for namespace, missing in (("", "org and namespace"), ("code-a", "org")):
        with pytest.raises(ValidationError) as plain:
            resolve_code_identity("", namespace)
        assert not isinstance(plain.value, NoCodeNamespaceError)
        assert plain.value.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": (
                f"no code {missing} given and this deployment sets no default "
                f"(LOOM_CODE_ORG); {SEE_CODE_REPOS}"
            ),
        }


def test_the_listing_decides_the_names_and_keeps_to_one_org(served: Served) -> None:
    """A token over every org reads each org's standard entries; the names a refusal
    gives are those of the org the call acts in."""
    auth = principal("viewer", org="*", namespaces=("*",))
    assert asyncio.run(listing.readable_namespaces(auth, ORG)) == ["code-a", "code-b", "code-c"]
    assert asyncio.run(listing.readable_namespaces(auth, "elsewhere")) == ["code-z"]
    assert asyncio.run(listing.readable_namespaces(auth, "nowhere")) == []


# The directory keys of each org's entries, in the order they are configured.
KEYS = {
    ORG: [(ORG, "code-b"), (ORG, "code-a"), (ORG, "code-c"), (ORG, "code-sealed")],
    "elsewhere": [("elsewhere", "code-z")],
    "nowhere": [],
}


@pytest.mark.parametrize("org", KEYS)
def test_the_directory_is_read_for_the_entries_of_one_org_only(served: Served, org: str) -> None:
    """Two orgs have entries and the token reaches both. Reading one org's names sends
    that org's entries as the `keys` of the directory read and of every other statement
    that takes keys, and no parameter of any statement holds another org or its entry.
    An org with no entry is read with no statement."""
    auth = principal("viewer", org="*", namespaces=("*",))
    names = asyncio.run(listing.readable_namespaces(auth, org))
    assert names == sorted(ns for _, ns in KEYS[org] if ns != "code-sealed")
    if not KEYS[org]:
        assert served.ch.calls == []
        return
    (read,) = served.ch.statements(DIRECTORY_READ)
    assert read.params["keys"] == KEYS[org]
    keyed = [s.params["keys"] for s in served.ch.calls if "keys" in s.params]
    assert len(keyed) > 1 and all(keys == KEYS[org] for keys in keyed)
    sent = repr([s.params for s in served.ch.calls])
    for other in KEYS.keys() - {org}:
        assert other not in sent and not any(ns in sent for _, ns in KEYS[other])


@TRANSPORTS
@TOKENS
def test_a_refusal_reads_the_directory_for_the_calls_org_only(
    served: Served, kind: str, token: Token
) -> None:
    """The refused call acts in one org: it is told that org's names, and the one
    directory read it makes names that org's entries alone."""
    _, body = served.refused(kind, CODE_OP, SEARCH, token("code-a", "code-b"))
    assert body["namespaces"] == ["code-a", "code-b"]
    (read,) = served.ch.statements(DIRECTORY_READ)
    assert read.params["keys"] == KEYS[ORG]
    sent = repr([s.params for s in served.ch.calls])
    assert "elsewhere" not in sent and "code-z" not in sent


# ------------------------------------------------------------------ the lookup's budget


def _slot(credential: str | None) -> Slot:
    """The limiter slot the lookups of `credential`'s caller draw: its token's org claim
    and subject, or the one slot of the callers with no token."""
    if not credential:
        return Slot(SLOT)
    auth = verify_token(credential)
    return Slot(SLOT, auth.org, auth.subject)


def _unread(token: Token) -> tuple[int, dict[str, Any]]:
    """What `token`'s kind is answered where the names were not read: its status and
    the whole body, which points to `code.repos` and carries no `namespaces`."""
    status, code, lead = ANSWERS[token]
    return status, {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}"}


@TRANSPORTS
@TOKENS
def test_the_names_are_read_within_the_callers_budget(
    served: Served, kind: str, token: Token
) -> None:
    """The caller's slot holds two lookups. Each draws it once, refreshes the registry
    once and reads the directory once. The third refused call finds the slot empty: it
    reads nothing and is answered the refusal with the pointer and no `namespaces`.
    Another caller is still told its names, and the first one again once its slot has
    refilled."""
    status, code, lead = ANSWERS[token]
    caller = token("code-a", "code-b")
    other = token("code-c", subject="sa:another" if token is scoped else "another")
    served.size_code_buckets(Limit(capacity=2, rate=1.0))
    told = {
        "code": code,
        "message": f"{lead}; name one of the code namespaces you can read: code-a, code-b",
        "namespaces": ["code-a", "code-b"],
    }
    for n in (1, 2):
        assert served.refused(kind, CODE_OP, SEARCH, caller) == (status, told)
        assert served.lookups() == (n, n, n)
    assert served.refused(kind, CODE_OP, SEARCH, caller) == _unread(token)
    assert served.lookups() == (3, 2, 2)
    assert served.refused(kind, CODE_OP, SEARCH, other)[1]["namespaces"] == ["code-c"]
    assert served.lookups() == (4, 3, 3)
    assert served.refused(kind, CODE_OP, SEARCH, caller) == _unread(token)
    served.clock.advance(1.0)
    assert served.refused(kind, CODE_OP, SEARCH, caller) == (status, told)
    assert served.lookups() == (6, 4, 4)


@TRANSPORTS
@TOKENS
def test_a_caller_that_reads_none_spends_its_budget_too(
    served: Served, kind: str, token: Token
) -> None:
    """The budget is drawn before anything is read, whatever the lookup would find. A
    caller that reads no code namespace is told so, with an empty list, until its slot
    is empty. After that nothing is read for it, and the refusal no longer says what it
    reads."""
    status, code, lead = ANSWERS[token]
    caller = token("notes")
    served.size_code_buckets(Limit(capacity=2, rate=1.0))
    none = {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}", "namespaces": []}
    for n in (1, 2):
        assert served.refused(kind, CODE_OP, SEARCH, caller) == (status, none)
        assert served.lookups() == (n, n, n)
    assert served.refused(kind, CODE_OP, SEARCH, caller) == _unread(token)
    assert served.lookups() == (3, 2, 2)


@TRANSPORTS
@TOKENS
def test_only_a_refused_code_call_draws_the_slot_and_draws_it_once(
    served: Served, kind: str, token: Token
) -> None:
    """A call that names its namespace, and another op's refusal, look nothing up. The
    refused code call draws its caller's slot once: code.repos' buckets, in the org the
    call acts in."""
    op = OPERATIONS_BY_NAME[CODE_OP]

    async def answered(inp: Any) -> Any:  # the handler, up to where it reads its index
        resolve_code_identity(inp.org, inp.namespace)
        return op.output_model(results=[], route="hybrid")

    served.serve(dataclasses.replace(op, handler=answered), OPERATIONS_BY_NAME[OTHER_OP])
    credential = token("code-a")
    named = {**SEARCH, "namespace": "code-a"}
    if kind == "http":
        assert served.post(CODE_OP, named, credential).status_code == 200
    else:
        assert served.tool(CODE_OP, named, credential)["result"]["isError"] is False
    served.refused(kind, OTHER_OP, {"org": ORG}, scoped("code-a"))
    assert served.lookups() == (0, 0, 0)
    served.refused(kind, CODE_OP, SEARCH, credential)
    assert served.lookups() == (1, 1, 1)
    assert served.limiter.draws[-1] == (_slot(credential), "code.repos", ORG)


@TRANSPORTS
@TOKENS
def test_a_limiter_that_fails_leaves_the_names_unread(
    served: Served, kind: str, token: Token, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget cannot be drawn, so nothing is read: the refusal points to `code.repos`
    and carries no `namespaces`, and the failure is counted with the rate limiter's."""

    class Broken:
        def check(self, *args: Any, **kwargs: Any) -> CheckResult:
            raise RuntimeError("the limiter's table cannot be read")

        def check_caller(self, *args: Any, **kwargs: Any) -> None:
            return None  # the early charge draws nothing, so only the names' draw fails

    monkeypatch.setattr(ratelimit, "get_limiter", lambda: Broken())
    noted = fail_open.counts().get("rate_limit", 0)
    assert served.refused(kind, CODE_OP, SEARCH, token("code-a")) == _unread(token)
    assert served.lookups() == (0, 0, 0)
    assert fail_open.counts()["rate_limit"] == noted + 1


@TRANSPORTS
def test_with_auth_off_the_callers_of_an_org_share_one_slot(
    served: Served, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No token, so no caller: the lookups draw the one slot kept for such callers."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    served.size_code_buckets(Limit(capacity=1, rate=1.0))
    _, body = served.refused(kind, CODE_OP, SEARCH, None)
    assert body["namespaces"] == ["code-a", "code-b", "code-c", "code-sealed"]
    assert served.refused(kind, CODE_OP, SEARCH, None) == _unread(flat)
    assert served.lookups() == (2, 1, 1)
    assert served.limiter.draws[-2:] == [(Slot(SLOT), "code.repos", ORG)] * 2


def test_the_budget_is_code_repos_buckets_on_a_slot_per_subject(served: Served) -> None:
    """What a lookup draws, with the limits as they ship: the `code` class's bucket on a
    slot of the caller's own, and the bucket of the org the call acts in, which the
    org's other code calls share. One caller's slot does not spend another's; callers
    with no token share one. No namespace's bucket is drawn."""
    limiter = served.limiter
    reader = principal(subject="sa:reader", org=ORG)
    another = principal(subject="sa:another", org=ORG)
    assert DEFAULT_LIMITS["code"] == Limit(capacity=60, rate=10)
    assert DEFAULT_ORG_LIMITS["code"] == Limit(capacity=180, rate=30)
    assert gates.code_names_rate_limit(reader, ORG) is True
    assert limiter.draws == [(Slot(SLOT, ORG, "sa:reader"), "code.repos", ORG)]
    slot = limiter._slot_buckets[(ORG, SLOT, ORG, "sa:reader", "code")]
    shared = limiter._org_buckets[(ORG, "code")]
    assert (slot.capacity, slot.rate, slot.tokens) == (60, 10, 59)
    assert (shared.capacity, shared.rate, shared.tokens) == (180, 30, 179)
    # The slot's burst, then nothing until it refills: one lookup a tenth of a second.
    assert all(gates.code_names_rate_limit(reader, ORG) for _ in range(59))
    assert gates.code_names_rate_limit(reader, ORG) is False
    assert gates.code_names_rate_limit(another, ORG) is True
    served.clock.advance(0.1)
    assert gates.code_names_rate_limit(reader, ORG) is True
    assert gates.code_names_rate_limit(reader, ORG) is False
    assert gates.code_names_rate_limit(None, ORG) is True
    assert limiter.draws[-1] == (Slot(SLOT), "code.repos", ORG)
    assert (ORG, SLOT, "", "", "code") in limiter._slot_buckets
    assert limiter._ns_buckets == {}


def test_every_lookup_counts_against_the_orgs_shared_code_bucket(served: Served) -> None:
    """With the org's `code` bucket empty no caller of that org has its names read,
    whatever its own slot holds; a call that acts in another org is not held by it."""
    served.limiter.set_org_limit(ORG, "code", Limit(capacity=1, rate=0.0))
    reader = principal(subject="sa:reader", org="*")
    another = principal(subject="sa:another", org="*")
    assert gates.code_names_rate_limit(reader, ORG) is True
    assert gates.code_names_rate_limit(another, ORG) is False
    assert gates.code_names_rate_limit(another, "elsewhere") is True


def test_calls_that_name_a_namespace_spend_no_callers_lookup_slot(served: Served) -> None:
    """A call that names a namespace draws that namespace's `code` bucket, whatever the
    name, and a lookup draws its caller's slot: with a namespace's bucket empty, a
    refusal still carries the names its caller reads."""
    reader = flat("code-a")
    every = flat("*", subject="another")
    named = {**SEARCH, "org": ORG, "namespace": "code-namespace-hint:reader"}
    statuses = [served.post(CODE_OP, named, every).status_code for _ in range(61)]
    assert 429 not in statuses[:60] and statuses[60] == 429
    status, body = served.refused("http", CODE_OP, SEARCH, reader)
    assert status == 422 and body["namespaces"] == ["code-a"]
