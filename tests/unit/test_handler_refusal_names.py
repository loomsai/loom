# ruff: noqa: F811 — the `rules` and `preview` fixtures are imported and named in signatures
"""A role refusal an operation words itself names the org and namespace of the check that
refused as one quoted name, a namespace alone and the caller each as a quoted name, and a
pair or a name that cannot be listed as `(name not shown)`: on HTTP and MCP and through
`loom_op`. A call that names a namespace longer than a call may send is refused for the
length before its handler runs, by the field's name. The error line (`args.error`) of the ledger row of such a call shows a
placeholder where a name stood, and a row that keeps no error line keeps none; a row the
gate placed keeps `from_namespace` by the ledger's identifier rule. The index refusal over
MCP writes the token's subject the same way. The code fan-out lists the namespaces it
refused between brackets, or gives their count. A text that wrote a plain name between
quotes reads the same. A text that names an org alone writes it as a quoted name, and the
`loom_op` refusal of a key it does not read lists its keys as quoted names, or names none
when they cannot be listed together.

`memory.copy_to`, `memory.cross_promote` and `procedure.fork` run behind the real router,
the real MCP tool call and the real `/mcp` endpoint (`tests.unit.nesting_transports`),
with the transports' role gate stubbed: each handler's own check refuses. The token is
`alice` of org `o`, reading namespace `n`; nobody holds a grant and nothing is
restricted.

Three converted texts have no case here and are held by the source guard
(`tests/unit/test_refusal_name_ratchet.py`): the write refusal of a `collection.create`
that names its collection, which follows the name check, so no name outside the namespace
alphabet reaches it, and whose words for a plain name `tests/unit/test_sharing.py` pins;
`grants.share_agent` for a restricted namespace, whose namespace is the agent's own; and
the scope `server/memory/app/code_grounding.py` logs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import server.auth.authz as authz
import server.auth.bearer as bearer_mod
import server.code.app.member_writes as member_writes
from server.assistant.app import runtime
from server.auth import delegation, grant_claims, local_orgs, tenancy
from server.auth.jwt import AuthInfo
from server.code.app import coverage_watch, repo_admin, search_fanout
from server.code.app.index import maintainers
from server.core import instances, org_names, scan_slots, tenant_slots
from server.core.errors import (
    AuthInsufficientError,
    GrantBusyError,
    LoomServerError,
    OrgNameRetiredError,
    OrgNotFoundError,
    OrgSuspendedError,
    RateLimitedError,
    ValidationError,
    WrongCellError,
    register_exception_handler,
)
from server.core.listed_names import NAME_NOT_SHOWN, quoted_name, quoted_scope
from server.erasure.app import speaker_preview, speaker_saga
from server.identity.api.models_collections import CollectionCreateInput, CollectionMoveInput
from server.identity.api.models_org import OrgUpdateInput
from server.identity.api.models_skills import SkillUsageInput
from server.identity.app import (
    collections,
    conversation_logging,
    namespace_membership,
    org_admin,
    registration,
    skill_usage,
    token_grants,
)
from server.identity.app import namespace as namespace_app
from server.identity.app import orgs as org_ops
from server.identity.store import namespaces as namespaces_repo
from server.insights.app import admin_routes
from server.knowledge.app import conversations
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.app import verify
from server.observability.event_args import bounded_error
from server.operations import registry
from server.operations.base import Operation, Role
from server.router import directory as router_directory
from server.router import identity as router_identity
from server.router import orgs as router_orgs
from server.settings import settings
from server.transport import access_refusal, mcp_op
from server.transport import mcp as mcp_mod
from tests.unit import test_copy_rule_ops as rule_ops
from tests.unit import test_copy_rule_preview as rule_preview
from tests.unit.nesting_transports import Transports, probe, wire
from tests.unit.principals import acting_as, principal
from tests.unit.test_copy_rule_ops import rules  # noqa: F401 — fixture reuse
from tests.unit.test_copy_rule_preview import preview  # noqa: F401 — fixture reuse

# `_AUTHORIZE_OP` is the role gate `wire` stubs, which the index refusal's case puts back;
# `_REST` is what a name with a line break or a quote mark ends with, and `_SPAN` what a
# ledger row holds where a quoted span stood.
from tests.unit.test_refusal_scope_names import (
    _AUTHORIZE_OP,
    _MCP_TAIL,
    _REST,
    _SPAN,
    _holds_no_run_of,
    _holds_nothing_unseen,
    _Named,
    _Out,
    _refused_for_its_length,
    _row_of_a_length_refusal,
)

ORG = "o"
# A pair of 2,044 characters is the longest plain one an answer lists, so `past-bound` is
# past the bound only as a pair with the org. `invisible` holds a Hangul filler and a
# variation selector, which render as nothing.
_NAMES = {
    "plain": "team-alpha",
    "line-break": f"a\nb{_REST}",
    "apostrophe": f"a'b{_REST}",
    "both-marks": f"a'b\"c{_REST}",
    "invisible": "team\u3164al\ufe0fpha",
    "past-bound": "x" * 2_043,
    "long": "x" * 100_000,
}
_UNLISTED = ("long", "past-bound")
_ALL = pytest.mark.parametrize("name_id", sorted(_NAMES))
# Each text is built with a line break, with both quote marks, with characters that render
# as nothing and with a pair past the bound, so a text that writes the name another way
# fails on one of them.
_EACH = pytest.mark.parametrize("name_id", ["line-break", "both-marks", "invisible", "past-bound"])

ALICE = AuthInfo(
    subject="alice", org=ORG, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
)


def _copy(source: str, target: str) -> dict[str, Any]:
    return {"from_org": ORG, "from_namespace": source, "memory_key": "k", "to_namespace": target}


# Each refusal of a handler's own check: the op, the call that names `name` where the
# check refuses, and the words before and after the scope.
_CALLS: dict[str, tuple[str, Callable[[str], dict[str, Any]], str, str]] = {
    "copy-source": (
        "memory.copy_to",
        lambda name: _copy(name, "n"),
        "'alice' cannot read ",
        "; cannot copy from it",
    ),
    "copy-target": (
        "memory.copy_to",
        lambda name: _copy("n", name),
        "'alice' is not a writer of ",
        "; cannot copy into it",
    ),
    "cross-promote": (
        "memory.cross_promote",
        lambda name: {
            "from_org": ORG,
            "from_namespace": name,
            "from_memory_id": "00000000-0000-0000-0000-000000000001",
            "to_namespace": "n",
        },
        "'alice' is not an admin of ",
        "; cannot cross-promote",
    ),
    "fork": (
        "procedure.fork",
        lambda name: {"org": ORG, "namespace": "n", "from_namespace": name, "memory_key": "k"},
        "'alice' cannot read ",
        "; cannot fork from it",
    ),
}
_EVERY_CALL = pytest.mark.parametrize("call", sorted(_CALLS))
# The field in which each call sends the name its handler's check refuses.
_FIELD = {
    "copy-source": "from_namespace",
    "copy-target": "to_namespace",
    "cross-promote": "from_namespace",
    "fork": "from_namespace",
}


def _row_line(message: str, *names: str) -> str:
    """The error line a ledger row keeps of `message`, which holds none of `names`: not
    whole, not eight characters of one in a row, and not what follows a quote mark."""
    line = bounded_error(message)[1]
    assert _holds_nothing_unseen(line), line
    for name in names:
        assert name not in line and _holds_no_run_of(line, name, 8), line
    assert _REST not in line and '"' not in line and "\\" not in line, line
    return line


def _names_it(message: str, written: str, *names: str) -> str:
    """`message` holds `written`, the form the rule gives the names a case sent, and
    nothing a reader cannot see; its ledger line holds none of the names."""
    assert written in message, message
    assert _holds_nothing_unseen(message), message
    return _row_line(message, *names)


@pytest.fixture(autouse=True)
def plane(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign-in is required, no repository is configured, nobody holds a grant and nothing
    is restricted or closed."""
    import server.code.domain.index.repos as repos
    from server.identity.app import namespace_classification

    async def _no_grant(_org: str, _ns: str, _subject: str) -> None:
        return None

    async def _not_restricted(_org: str, _ns: str) -> bool:
        return False

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: None)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())
    monkeypatch.setitem(namespace_classification._closed, rule_ops.ORG, frozenset())


class _Env:
    """The three ops and a code read behind both transports, with each ledger row kept."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.rows: list[Any] = []

        async def _run(_inp: Any) -> _Out:
            return _Out()

        self.code = probe("code.refusal_probe", _Named, _Out, _run, writes=False)
        self.ops: dict[str, Operation] = {
            name: registry.OPERATIONS_BY_NAME[name] for name, *_ in _CALLS.values()
        }
        self.wired: Transports = wire(monkeypatch, [*self.ops.values(), self.code], self.rows)
        register_exception_handler(self.wired.app)
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, self.code.name, self.code)
        # No handler reaches a store: each refuses first.
        monkeypatch.setattr("server.core.ch.get_client", lambda: object())

    def carry(self, token: AuthInfo) -> None:
        """Every later call carries `token`."""
        self.wired.auth = token
        self.monkeypatch.setattr(bearer_mod, "authenticate_token", _answers(token))
        self.monkeypatch.setattr(mcp_mod, "_verify_bearer", _answers(token))

    def over_http(self, call: str, name: str) -> Any:
        op, arguments, _, _ = _CALLS[call]
        return self.wired.post(self.ops[op], arguments(name))

    def over_mcp(self, call: str, name: str, how: str = "call") -> dict[str, Any]:
        """The tool call's JSON-RPC `result`: as the dispatcher runs it (`call`), through
        `/mcp` by the op's own tool (`frames`) or through `loom_op`."""
        op, arguments, _, _ = _CALLS[call]
        if how == "call":
            return self.wired.call(self.ops[op], arguments(name))
        answer = self.wired.frames(
            self.ops[op], arguments(name), batch=False, loom_op=how == "loom_op"
        )
        return answer.json()["result"]  # type: ignore[no-any-return]


def _answers(token: AuthInfo) -> Any:
    async def _verify(*_a: Any, **_k: Any) -> AuthInfo:
        return token

    return _verify


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> _Env:
    return _Env(monkeypatch)


# ------------------------------------------------------------------ the three handlers


@_ALL
@_EVERY_CALL
def test_a_handlers_role_refusal_names_the_scope_quoted_or_not_shown(
    env: _Env, call: str, name_id: str
) -> None:
    """Fails when the 403 of a handler's own role check names the scope bare, repeats a
    line break, a quote mark or a character that renders as nothing of it, or repeats any
    part of a scope that cannot be listed."""
    name = _NAMES[name_id]
    _, _, before, after = _CALLS[call]
    refused = env.over_http(call, name)
    if _refused_for_its_length(name, refused, field=_FIELD[call]):
        assert len(refused.content) < 2_000
        return
    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert detail["message"] == f"{before}{quoted_scope(ORG, name)}{after}"
    assert _holds_nothing_unseen(detail["message"])


def test_a_plain_scope_gains_only_the_quotes(env: _Env) -> None:
    """Fails when a word of the fork refusal changes: a plain name stands whole between
    the quotes and a line break is written as its escape."""
    plain = env.over_http("fork", "team-alpha").json()["detail"]["message"]
    assert plain == "'alice' cannot read 'o/team-alpha'; cannot fork from it"
    broken = env.over_http("fork", _NAMES["line-break"]).json()["detail"]["message"]
    assert broken == "'alice' cannot read 'o/a\\nb-rest-of-the-name'; cannot fork from it"


@_ALL
@_EVERY_CALL
def test_a_handlers_role_refusal_over_mcp_names_the_scope_the_same_way(
    env: _Env, call: str, name_id: str
) -> None:
    """Fails when the MCP refusal of a handler's own role check differs from the HTTP
    message after its `AUTH_INSUFFICIENT: ` lead, or is larger than a refusal for a scope
    that cannot be listed. A namespace longer than a call may send is refused over HTTP
    for its length; the tool call run past `/mcp` reaches the handler, whose check hides
    the scope."""
    name = _NAMES[name_id]
    refused = env.over_http(call, name)
    result = env.over_mcp(call, name)
    body = result["structuredContent"]
    assert result["isError"] is True and body["code"] == "AUTH_INSUFFICIENT"
    if _refused_for_its_length(name, refused, field=_FIELD[call]):
        _, _, before, after = _CALLS[call]
        assert body["message"] == f"{before}{NAME_NOT_SHOWN}{after}"
        assert len(json.dumps(result)) < 2_000
        return
    over_http = refused.json()["detail"]["message"]
    assert body["message"] == over_http
    assert quoted_scope(ORG, name) in over_http and _holds_nothing_unseen(over_http)
    assert result["content"][0]["text"].removesuffix(_MCP_TAIL) == f"AUTH_INSUFFICIENT: {over_http}"


@_ALL
@pytest.mark.parametrize("how", ["frames", "loom_op"])
def test_a_fork_refused_through_the_mcp_endpoint_names_the_scope_the_same_way(
    env: _Env, how: str, name_id: str
) -> None:
    """Fails when the fork refusal through `/mcp`, by the op's own tool or through
    `loom_op`, is not `AUTH_INSUFFICIENT: `, the HTTP message and the transport's own
    last line, or is larger than a refusal for a scope that cannot be listed."""
    name = _NAMES[name_id]
    refused = env.over_http("fork", name)
    result = env.over_mcp("fork", name, how)
    if _refused_for_its_length(name, refused, field="from_namespace"):
        assert _refused_for_its_length(name, result)
        assert result["structuredContent"]["field"] == "from_namespace"
        assert len(json.dumps(result)) < 2_000
        return
    over_http = refused.json()["detail"]["message"]
    assert result["isError"] is True
    assert result["structuredContent"]["message"] == over_http
    assert quoted_scope(ORG, name) in over_http and _holds_nothing_unseen(over_http)
    assert result["content"][0]["text"] == f"AUTH_INSUFFICIENT: {over_http}{_MCP_TAIL}"


# ------------------------------------------------------------------ the row's error line


@_ALL
@pytest.mark.parametrize("over", ["http", "mcp"])
def test_the_error_line_of_a_refused_forks_ledger_row_shows_a_placeholder(
    env: _Env, over: str, name_id: str
) -> None:
    """Fails when the error line (`args.error`) of the row of a refused fork keeps
    letters, a quote mark or a line break of the scope the call sent: on that line a scope
    that can be listed reads `'…'`, one that cannot reads `(name not shown)`."""
    name = _NAMES[name_id]
    if over == "http":
        refused = env.over_http("fork", name)
        if _refused_for_its_length(name, refused, field="from_namespace"):
            return _row_of_a_length_refusal(env.rows[0], name)
        assert refused.status_code == 403
    else:
        assert env.over_mcp("fork", name)["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    (row,) = env.rows
    assert row.args["error_class"] == "AuthInsufficientError"
    placeholder = NAME_NOT_SHOWN if name_id in _UNLISTED else _SPAN
    error = str(row.args["error"])
    assert error == f"{_SPAN} cannot read {placeholder}; cannot fork from it"
    assert _holds_no_run_of(error, name, 16) and _REST not in error


@pytest.mark.parametrize("name_id", ["plain", "line-break", "long"])
def test_a_refused_copy_keeps_no_error_line(env: _Env, name_id: str) -> None:
    """Fails when the row of a refused `memory.copy_to`, which no check placed in a
    namespace, keeps an error line: it keeps the class and no text."""
    name = _NAMES[name_id]
    refused = env.over_http("copy-source", name)
    (row,) = env.rows
    assert "error" not in row.args
    if _refused_for_its_length(name, refused, field="from_namespace"):
        return _row_of_a_length_refusal(row, name)
    assert refused.status_code == 403
    assert row.args["error_class"] == "AuthInsufficientError"


# ------------------------------------------------------------------ every other text


def _raised(check: Any, error: type[BaseException] = AuthInsufficientError) -> str:
    """The message of the refusal `check` raises, with ALICE signed in."""
    with pytest.raises(error) as refused, acting_as(ALICE):
        asyncio.run(check)
    if isinstance(refused.value, HTTPException):
        assert refused.value.status_code == 403
        return str(refused.value.detail["message"])  # type: ignore[index]
    return str(refused.value)


@_EACH
def test_the_registration_refusal_names_the_scope_through_the_rule(name_id: str) -> None:
    """Fails when the refusal of a non-admin who would rewrite a registered namespace
    writes the scope or the caller another way than the rule does."""
    name = _NAMES[name_id]
    with acting_as(ALICE):
        message = str(asyncio.run(registration.not_admin_error(ORG, name, name)))
    written = f"{quoted_name(name)} is not an admin of {quoted_scope(ORG, name)}; cannot update"
    _names_it(message, written, name)


@_EACH
@pytest.mark.parametrize("module", [speaker_preview, speaker_saga], ids=["preview", "request"])
def test_the_speaker_erasure_refusal_names_the_namespace_through_the_rule(
    module: Any, name_id: str
) -> None:
    """Fails when the refusal of a speaker erasure's preview or request writes the
    namespace it needs admin on another way than the rule does."""
    name = _NAMES[name_id]
    message = str(module._needs_admin(name))
    line = _names_it(message, f"needs admin on {quoted_name(name)}.", name)
    assert line == f"Previewing an erasure needs admin on {_SPAN}."


@_EACH
def test_the_fan_out_refusal_lists_the_refused_namespaces_through_the_rule(name_id: str) -> None:
    """Fails when the code fan-out's refusal lists a refused namespace another way than
    the rule does, or writes the org bare."""
    name = _NAMES[name_id]
    message = _raised(search_fanout.authorize(ORG, ["n", name, "other"]))
    if name_id == "past-bound":  # listed alone, not beside a second name
        assert message == "code.search: not authorized to read 2 of the namespaces named in org 'o'"
        alone = _raised(search_fanout.authorize(ORG, ["n", name]))
        assert alone == f"code.search: not authorized to read namespace(s) ['{name}'] in org 'o'"
        return
    listed = f"namespace(s) [{quoted_name(name)}, 'other'] in org 'o'"
    line = _names_it(message, f"code.search: not authorized to read {listed}", name)
    assert line == (
        f"code.search: not authorized to read namespace(s) [{_SPAN}, {_SPAN}] in org {_SPAN}"
    )


# Eight names of 84 apostrophes and a letter are 2,726 bytes as the list writes them, a
# name of 600 apostrophes is past the bound once quoted, and two names of 127 ideographs
# and a letter are 770 bytes as the list writes them and past the bound as an answer
# lists them (`names_fit`).
_COUNTED = {
    "many": [f"{n:03d}" + "x" * 61 for n in range(200)],
    "escapes-past-the-bound": ["'" * 84 + letter for letter in "abcdefgh"],
    "one-unlistable": ["other", _NAMES["long"]],
    "one-past-the-bound-quoted": ["other", "'" * 600],
    "plain-past-the-bound": ["x" * 1_020, "y" * 1_021],
    "past-the-bound-as-listed": [chr(0x4E2D) * 127 + letter for letter in "ab"],
}


@pytest.mark.parametrize("refused_id", sorted(_COUNTED))
def test_the_fan_out_refusal_counts_namespaces_that_cannot_be_listed_together(
    refused_id: str,
) -> None:
    """Fails when the code fan-out's refusal lists namespaces that are together past the
    bound on listed names, as the list writes them or as an answer lists them, or lists
    one that reads `(name not shown)` beside the others: it gives their count."""
    refused = _COUNTED[refused_id]
    message = _raised(search_fanout.authorize(ORG, ["n", *refused]))
    assert message == (
        f"code.search: not authorized to read {len(refused)} of the namespaces named in org 'o'"
    )
    assert len(message) < 200


def test_the_fan_out_refusal_lists_namespaces_up_to_the_bound() -> None:
    """Fails when the code fan-out's refusal counts namespaces whose list is within the
    bound on listed names: two plain names of 1,020 letters are 2,046 bytes as listed."""
    refused = ["x" * 1_020, "y" * 1_020]
    listed = ", ".join(f"'{name}'" for name in refused)
    assert len(listed) == 2_046
    message = _raised(search_fanout.authorize(ORG, ["n", *refused]))
    assert message == f"code.search: not authorized to read namespace(s) [{listed}] in org 'o'"


@_EACH
def test_the_coverage_watch_refusal_names_the_namespace_through_the_rule(name_id: str) -> None:
    """Fails when the refusal of a coverage watch on a code namespace the caller cannot
    read writes the namespace another way than the rule does."""
    name = _NAMES[name_id]
    message = _raised(coverage_watch._authorize(ORG, name, "inbox"))
    _names_it(message, f"not a viewer of code namespace {quoted_name(name)}", name)


@_EACH
def test_a_mint_refusal_names_the_namespace_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of a token that names a namespace its maker holds no role
    on, restricted or not, writes the namespace another way than the rule does."""
    name = _NAMES[name_id]

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _restricted(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(authz, "grant_role_for", _none)
    flat = _raised(
        delegation._allowed_roles(ALICE, ORG, "alice", {name: None}, False), HTTPException
    )
    _names_it(flat, f"cannot delegate access on {quoted_name(name)}", name)
    monkeypatch.setattr(token_grants.namespace_classification, "is_restricted", _restricted)
    monkeypatch.setattr(token_grants.me_callers, "caller_role_on", _none)
    delegated = SimpleNamespace(namespaces=[name], ns_roles=None, roles=["viewer"])
    restricted = _raised(
        token_grants.restricted_roles(ORG, "alice", delegated, {name: None}),  # type: ignore[arg-type]
        HTTPException,
    )
    assert restricted == flat


@_EACH
@pytest.mark.parametrize("how", ["create", "move"])
def test_a_collection_refusal_names_the_parent_through_the_rule(how: str, name_id: str) -> None:
    """Fails when the refusal of a collection created or moved under a parent the caller
    may not write writes the parent's scope another way than the rule does."""
    name = _NAMES[name_id]
    if how == "create":
        body = CollectionCreateInput(org=ORG, namespace="col-new", parent=name)
        message = _raised(collections.handle_collection_create(body))
    else:
        moved = CollectionMoveInput(org=ORG, namespace="col-new", parent=name)
        message = _raised(collections.handle_collection_move(moved))
    written = f"'alice' cannot add a collection to {quoted_scope(ORG, name)}"
    assert message == written
    _names_it(message, written, name)


@_EACH
def test_the_refusals_of_a_restricted_namespaces_update_name_the_scope_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of an update of a restricted namespace by a caller the
    restricted gate refuses, or of making it public, writes the scope or the caller
    another way than the rule does."""
    name = _NAMES[name_id]
    scope = quoted_scope(ORG, name)
    restricted = {"classification": "restricted"}

    async def _refuses(*_a: Any, **_k: Any) -> PermissionError:
        return PermissionError("no grant")

    async def _admits(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "restricted_refusal", _refuses)
    update = namespace_app.require_admin_of_existing(restricted, ORG, name, name, visibility=None)
    message = _raised(update)
    assert message == f"{quoted_name(name)} cannot update {scope}"
    _names_it(message, scope, name)
    monkeypatch.setattr(authz, "restricted_refusal", _admits)
    public = namespace_app.require_admin_of_existing(
        restricted, ORG, name, name, visibility="public"
    )
    message = _raised(public)
    assert message == f"{scope} is restricted and cannot be made public"
    _names_it(message, scope, name)


@_EACH
def test_the_branch_widening_refusal_names_the_namespace_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of opening a restricted repository by a caller who holds no
    admin grant of their own there writes the namespace another way than the rule does."""
    name = _NAMES[name_id]

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(maintainers, "holds_own_admin", _no)
    asked = SimpleNamespace(org=ORG, namespace=name, confirm=name)
    message = _raised(repo_admin._require_widening(asked, "alice", object()))
    written = f"{quoted_name(name)} is restricted and you hold no admin grant of your own there "
    assert message.startswith(written)
    _names_it(message, written, name)


@_EACH
def test_the_session_delete_refusal_names_the_session_and_the_namespace_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of a delete of a session the caller wrote part of writes
    the session id or the namespace another way than the rule does, or when its ledger
    line keeps either."""
    name = _NAMES[name_id]

    async def _two_writers(_org: str, pairs: list[tuple[str, str]], **_k: Any) -> Any:
        return {pair: {"alice", "ben"} for pair in pairs}

    async def _mine(*_a: Any, **_k: Any) -> tuple[str, ...]:
        return ("alice",)

    monkeypatch.setattr(conversations.session_lexical, "session_writers", _two_writers)
    monkeypatch.setattr(conversations, "my_writer_list", _mine)
    message = _raised(conversations._authorize_session_delete(ORG, name, name, "alice"))
    quoted = quoted_name(name)
    assert message == (
        f"part of session {quoted} was written by another writer or before Loom recorded "
        f"writers; an admin of {quoted} can delete it"
    )
    assert _names_it(message, quoted, name) == (
        f"part of session {_SPAN} was written by another writer or before Loom recorded "
        f"writers; an admin of {_SPAN} can delete it"
    )


@_EACH
def test_the_recording_switch_refusal_names_the_namespace_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of a writer who is no admin of a shared namespace writes
    the namespace another way than the rule does."""
    name = _NAMES[name_id]

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    async def _no_row(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(conversation_logging, "row_reach", _no)
    monkeypatch.setattr(conversation_logging, "caller_owns", _no)
    monkeypatch.setattr(conversation_logging, "creator_owns", _no)
    monkeypatch.setattr(namespaces_repo, "fetch_row", _no_row)
    message = _raised(conversation_logging.check_may_set_logging(ORG, name))
    line = _names_it(message, f"only an admin of {quoted_name(name)} can turn its recording", name)
    assert line.startswith(f"only an admin of {_SPAN} can turn its recording on or off; ")


def _person(*namespaces: str) -> AuthInfo:
    return principal("writer", subject="alice", service_account=False, namespaces=namespaces)


@_EACH
def test_a_copy_rule_save_refusal_names_the_source_through_the_rule(
    rules: Any, name_id: str
) -> None:
    """Fails when the refusal of a copy rule whose source its owner cannot read writes
    the source's scope another way than the rule does."""
    name = _NAMES[name_id]
    scope = quoted_scope(rule_ops.ORG, name)
    saved = asyncio.run(
        rule_ops.refused(rules, AuthInsufficientError, rule_ops.ALICE, from_namespace=name)
    )
    assert str(saved) == f"'alice' cannot read {scope}; cannot copy from it"
    _names_it(str(saved), scope, name)


@_EACH
def test_a_copy_rule_run_refusal_does_not_name_the_source(preview: Any, name_id: str) -> None:
    """Fails when the refusal of a run of a copy rule whose source the caller cannot read
    names that source: it is named only to a reader of it."""
    name = _NAMES[name_id]
    preview.rules["runbooks"] = rule_preview._rule(from_namespace=name)
    with pytest.raises(AuthInsufficientError) as ran:
        asyncio.run(rule_preview.run(rule_preview.OUTSIDER))
    written = "the caller cannot read the source of copy rule 'runbooks'"
    assert str(ran.value) == written
    assert _names_it(str(ran.value), written, name) == (
        f"the caller cannot read the source of copy rule {_SPAN}"
    )


@_EACH
def test_a_schedule_whose_owner_lost_access_names_the_owner_and_both_ends_through_the_rule(
    rules: Any, name_id: str
) -> None:
    """Fails when the refusal of a schedule whose owner holds no grant writes the owner,
    the source or the destination another way than the rule does, or when its ledger line
    keeps one of them: the sentence holds no apostrophe of its own before its last
    name."""
    name = _NAMES[name_id]
    owner = _person(rule_ops.TEAM, name)

    async def _consent_refused() -> Any:
        await rule_ops.save(owner, from_namespace=name)
        rules.standing = "owner_lost_access"
        consent = {"from_namespace": name, **rule_ops.CONSENT}
        return await rule_ops.refused(rules, AuthInsufficientError, owner, "runbooks", **consent)

    refusal = asyncio.run(_consent_refused())
    source = quoted_scope(rule_ops.ORG, name)
    assert str(refusal) == (
        "a scheduled run reads with the grants of its owner: 'alice' needs a viewer grant "
        f"on {source} and a writer grant on 'acme/team'; access from the claims of a token "
        "or a role is not enough"
    )
    assert refusal.to_detail()["reason"] == "owner_lost_access"
    placeholder = NAME_NOT_SHOWN if name_id in _UNLISTED else _SPAN
    assert _names_it(str(refusal), source, name, "alice", "acme/team") == (
        f"a scheduled run reads with the grants of its owner: {_SPAN} needs a viewer grant "
        f"on {placeholder} and a writer grant on {_SPAN}; access from the claims of a token "
        "or a role is not enough"
    )


# ------------------------------------------------------------------ the index refusal


@_ALL
def test_the_index_refusal_writes_the_subject_quoted(env: _Env, name_id: str) -> None:
    """Fails when the refusal of a code or tracker index writes the token's subject bare,
    or over MCP holds a line break or a character that renders as nothing of it."""
    subject = _NAMES[name_id]
    token = AuthInfo(
        subject=subject, org=ORG, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
    )
    body = access_refusal.refusal(token, ORG, "other", noted=False)
    assert body["error"].startswith(
        f"No access: {quoted_name(subject)} cannot read the index 'o/other'. "
    )
    if name_id == "long":  # the gate's provisioning check refuses a subject that long first
        return
    env.carry(token)
    env.monkeypatch.setattr(member_writes, "authorize_op", _AUTHORIZE_OP)
    result = env.wired.call(env.code, {"org": ORG, "namespace": "other"})
    text = result["content"][0]["text"]
    assert text.removesuffix(_MCP_TAIL) == body["error"] == result["structuredContent"]["error"]
    assert _holds_nothing_unseen(text.removesuffix(_MCP_TAIL))


def test_the_index_refusal_over_mcp_shows_no_part_of_a_subject_past_the_bound(env: _Env) -> None:
    """Fails when the index refusal over MCP repeats any part of a subject of 3,000
    letters, which is past the bound on a listed name: it reads `(name not shown)`."""
    subject = "x" * 3_000
    token = AuthInfo(
        subject=subject, org=ORG, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
    )
    env.carry(token)
    env.monkeypatch.setattr(member_writes, "authorize_op", _AUTHORIZE_OP)
    result = env.wired.call(env.code, {"org": ORG, "namespace": "other"})
    text = result["content"][0]["text"]
    assert text.startswith(f"No access: {NAME_NOT_SHOWN} cannot read the index 'o/other'. ")
    assert text.removesuffix(_MCP_TAIL) == result["structuredContent"]["error"]
    assert _holds_no_run_of(json.dumps(result), subject, 32)
    assert len(json.dumps(result)) < 2_000


def test_the_index_refusal_names_a_token_without_a_subject_in_fixed_words() -> None:
    """Fails when the index refusal of a call that carries no token, or a token with no
    subject, names anything but `this token`."""
    nameless = AuthInfo(
        subject="", org=ORG, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
    )
    for auth in (None, nameless):
        body = access_refusal.refusal(auth, ORG, "other", noted=False)
        assert body["error"].startswith("No access: this token cannot read the index 'o/other'. ")


# ------------------------------------------------------------------ texts that quoted already


def _verify_refused(_monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    by_key = MemoryVerifyInput(org=ORG, namespace=name, memory_key="k")
    return _raised(verify.handle_memory_verify(by_key), HTTPException)


def _assistant_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    monkeypatch.setattr(settings, "assistant_enabled", True)
    return _raised(runtime.authorize(ALICE, ORG, name))


def _usage_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    async def _reach(*_a: Any, **_k: Any) -> tuple[list[str], list[str], list[str]]:
        return [], [], []

    monkeypatch.setattr(skill_usage.skills, "reach", _reach)
    usage = SkillUsageInput(org=ORG, namespace=name, by_subject=True)
    return _raised(skill_usage.handle_skill_usage(usage))


def _join_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    async def _closed_row(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"active": 1, "kind": "memory", "join_policy": "closed", "visibility": "private"}

    async def _no_row(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(
        namespace_membership, "get_client", lambda: SimpleNamespace(query_one=_closed_row)
    )
    monkeypatch.setattr("server.identity.store.grants.find_any_grant", _no_row)
    held = SimpleNamespace(status="active", role="viewer", pending_role=None)
    join = namespace_membership.NamespaceJoinInput(org=ORG, namespace=name)
    return _raised(namespace_membership._join(join, "alice", [held]))  # type: ignore[list-item]


# Four of the texts that wrote the namespace between quotes: the call that refuses, and
# the words before and after the namespace.
_QUOTED: dict[str, tuple[Callable[[pytest.MonkeyPatch, str], str], str, str]] = {
    "verify": (_verify_refused, "no access to namespace ", ""),
    "assistant": (_assistant_refused, "the caller cannot read ", " in 'o'"),
    "skill-usage": (
        _usage_refused,
        "`by_subject` names who fetched a skill: it needs admin on ",
        "",
    ),
    "join": (_join_refused, "namespace ", " is closed to self-join; ask an admin for a grant"),
}


@_EACH
@pytest.mark.parametrize("text", sorted(_QUOTED))
def test_a_text_that_quoted_a_namespace_names_it_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, text: str, name_id: str
) -> None:
    """Fails when the refusal of `memory.verify`, of the assistant's read check, of
    `skill.usage` by subject or of `namespace.join` writes the namespace another way than
    the rule does."""
    name = _NAMES[name_id]
    refused, before, after = _QUOTED[text]
    message = refused(monkeypatch, name)
    assert message == f"{before}{quoted_name(name)}{after}"
    line = _names_it(message, quoted_name(name), name)
    assert line == f"{before}{_SPAN}{after}".replace("'o'", _SPAN)


def test_a_plain_name_in_a_text_that_quoted_reads_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a text that wrote a namespace between quotes changes a byte for a plain
    name: the six texts read as `repr` writes `team-alpha`."""
    name = "team-alpha"
    assert repr(name) == quoted_name(name) and repr("alice") == quoted_name("alice")
    assert _verify_refused(monkeypatch, name) == f"no access to namespace {name!r}"
    assert _raised(coverage_watch._authorize(ORG, name, "inbox")) == (
        f"not a viewer of code namespace {name!r}"
    )
    assert _raised(search_fanout.authorize(ORG, [name])) == (
        f"code.search: not authorized to read namespace(s) {[name]!r} in org {ORG!r}"
    )
    assert _assistant_refused(monkeypatch, name) == f"the caller cannot read {name!r} in {ORG!r}"
    assert _usage_refused(monkeypatch, name) == (
        f"`by_subject` names who fetched a skill: it needs admin on {name!r}"
    )
    assert _join_refused(monkeypatch, name) == (
        f"namespace {name!r} is closed to self-join; ask an admin for a grant"
    )


def _slots_full(org: str) -> LoomServerError:
    """The refusal of a call in an org whose one slot is in use."""
    with pytest.raises(RateLimitedError) as refused:
        tenant_slots._refuse_when_full({org: 1}, org, 1, "requests in flight")
    return refused.value


# Each refusal that names an org alone, built for an org.
_ORG_ERRORS: dict[str, Callable[[str], LoomServerError]] = {
    "tenant-slots": _slots_full,
    "scan-slots": scan_slots._full,
    "suspended": lambda org: OrgSuspendedError(org, "suspended"),
    "not-found": OrgNotFoundError,
    "retired": OrgNameRetiredError,
    "wrong-cell": WrongCellError,
    "wrong-cell-placed": lambda org: WrongCellError(org, cell="cell-b"),
}
# The refusals of `_ORG_ERRORS` that carry the org as a field.
_ORG_FIELD = {"suspended", "not-found", "retired", "wrong-cell", "wrong-cell-placed"}
# An org with both quote marks, one with characters that render as nothing and one that
# cannot be listed.
_EACH_ORG = pytest.mark.parametrize("org_id", ["both-marks", "invisible", "long"])


def _names_the_org(message: str, org: str) -> None:
    """`message` holds `org` as the rule writes it, not as sent, and nothing a reader
    cannot see; an org that cannot be listed is not shown, in a text of under 2,000
    characters."""
    assert quoted_name(org) in message and org not in message, message[:300]
    assert _holds_nothing_unseen(message), message[:300]
    if quoted_name(org) == NAME_NOT_SHOWN:
        assert len(message) < 2_000 and _holds_no_run_of(message, org, 32), message[:300]


@_EACH_ORG
@pytest.mark.parametrize("text", sorted(_ORG_ERRORS))
def test_an_org_only_text_names_the_org_through_the_rule(text: str, org_id: str) -> None:
    """Fails when a refusal that names an org alone writes the org another way than the
    rule does, or when its `org` field stops holding the org as sent."""
    org = _NAMES[org_id]
    error = _ORG_ERRORS[text](org)
    _names_the_org(error.message, org)
    assert ("org" in error.extra) == (text in _ORG_FIELD)
    assert error.extra.get("org", org) == org


# What the creator of a delegated token lacks in the org, and the words before the org.
_CREATOR = {
    "inactive": "the account that created this token is not active in ",
    "no-grant": "role WRITER required; the account that created this token holds no grant in ",
}


def _creator_refused(monkeypatch: pytest.MonkeyPatch, lacks: str, org: str) -> str:
    """The refusal of a delegated token's write that names no namespace in `org`, where
    its creator's account is not active or holds no grant."""

    async def _provisioned(auth: Any, org: str) -> None:
        return None

    async def _active(org: str, creator: str) -> bool:
        return lacks != "inactive"

    async def _best(org: str, creator: str) -> Role | None:
        return None

    monkeypatch.setattr(authz, "_check_provisioning", _provisioned)
    monkeypatch.setattr(delegation, "creator_account_active", _active)
    monkeypatch.setattr(delegation, "creator_best_grant", _best)
    token = AuthInfo(
        subject="sa:cli",
        org=org,
        namespaces=("n",),
        roles=(),
        is_service_account=True,
        creator="alice",
    )
    with pytest.raises(PermissionError) as refused:
        asyncio.run(authz._check_creator(token, Role.WRITER, org, None))
    return str(refused.value)


@_EACH_ORG
@pytest.mark.parametrize("lacks", sorted(_CREATOR))
def test_a_delegated_tokens_creator_refusal_names_the_org_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, lacks: str, org_id: str
) -> None:
    """Fails when the refusal of a delegated token whose creator's account is not active
    in the org, or holds no grant in it, writes the org another way than the rule does."""
    org = _NAMES[org_id]
    message = _creator_refused(monkeypatch, lacks, org)
    assert message == f"{_CREATOR[lacks]}{quoted_name(org)}"
    _names_the_org(message, org)


def test_a_plain_org_in_a_text_that_quoted_reads_as_before() -> None:
    """Fails when a text that wrote an org between quotes changes a byte for a plain
    org: each reads as `repr` writes `team-alpha`."""
    org = "team-alpha"
    assert repr(org) == quoted_name(org)
    assert _slots_full(org).message == (
        f"org {org!r} already has 1 requests in flight on this server; retry shortly"
    )
    assert scan_slots._full(org).message == (
        f"org {org!r} holds all its search slots and the cell's pool; retry shortly"
    )
    assert OrgSuspendedError(org, "suspended").message == (
        f"org {org!r} is suspended, not active: this cell refuses calls in it"
    )
    assert OrgNotFoundError(org).message == (
        f"this cell's org registry, which is required here, has no row for org {org!r}: "
        "a platform admin creates it with org.create"
    )
    assert OrgNameRetiredError(org).message == f"org {org!r} was deleted, and its name is retired"
    assert WrongCellError(org).message == (
        f"org {org!r} is not held by this cell. An org reaches a cell through a request "
        "with a token of that org."
    )
    assert WrongCellError(org, cell="cell-b").message == (
        f"org {org!r} is not held by this cell: it is placed in cell 'cell-b'. Call that cell."
    )


def test_the_refusal_of_an_empty_org_shows_no_name() -> None:
    """Fails when the refusal of a call that names an empty org writes the empty name
    between quotes: a name that is empty is not shown."""
    with pytest.raises(ValidationError) as refused:
        org_admin.one_org("")
    assert refused.value.message == f"org must name one org, got {NAME_NOT_SHOWN}"


# A plain org beside the orgs of `_EACH_ORG`: a text that wrote the org between quotes
# reads the same for it.
_EACH_ORG_AND_PLAIN = pytest.mark.parametrize(
    "org_id", ["plain", "both-marks", "invisible", "long"]
)


def _reads(message: str, expected: str, org: str) -> None:
    """`message` is `expected`, and where the rule writes `org` another way than as sent
    it holds the org by the rule alone (`_names_the_org`)."""
    assert message == expected, message[:300]
    if quoted_name(org) != f"'{org}'":
        _names_the_org(message, org)


# One row of the deployment's own org directory, as a change reads it under the org's
# lease.
_ROW = {
    "version": 1,
    "state": "active",
    "owner_claim_version": 1,
    "request_hash": "00",
    "suspended_at": None,
}
_SUSPENDED_AT = local_orgs._now()
_DELETABLE_AT = local_orgs._iso(_SUSPENDED_AT + timedelta(days=1))
_CLAIM = (b"", 5, 60)


def _created(org: str, origin: org_names.OrgOrigin) -> Any:
    return local_orgs.create(org, "Acme", origin, "admin", nonce="", claim_hash=b"", claim_ttl_s=60)


def _deleted(org: str) -> Any:
    return local_orgs.delete(org, "admin", grace_s=86_400, immediate=False, reason="")


# Each refusal of the deployment's own org directory that names its org: the row the
# change reads, the change, and the text for the org as the rule writes it.
_DIRECTORY: dict[str, tuple[dict[str, Any] | None, Callable[[str], Any], str]] = {
    "created-by-another-request": (
        _ROW,
        lambda org: _created(org, "admin"),
        "org {org} exists: another request created it",
    ),
    "in-use": (
        None,
        lambda org: _created(org, "self_service"),
        "org {org} exists: it is in use",
    ),
    "update-of-no-row": (
        None,
        lambda org: local_orgs.update(org, 1, "admin"),
        "the org directory has no org {org}",
    ),
    "update-at-another-version": (
        _ROW,
        lambda org: local_orgs.update(org, 2, "admin"),
        "org {org} is at version 1, not 2: read it again",
    ),
    "update-of-a-deleting-org": (
        {**_ROW, "state": "deleting"},
        lambda org: local_orgs.update(org, 1, "admin"),
        "org {org} is deleting: only an active or suspended org changes",
    ),
    "reissue-at-another-claim-version": (
        _ROW,
        lambda org: local_orgs.update(org, 1, "admin", claim=_CLAIM),
        "org {org} is at claim version 1, so a reissue is claim version 2",
    ),
    "delete-of-no-row": (None, _deleted, "the org directory has no org {org}"),
    "delete-of-an-active-org": (
        _ROW,
        _deleted,
        "org {org} is active: suspend it with org.update before deleting it",
    ),
    "delete-inside-the-grace": (
        {**_ROW, "state": "suspended", "suspended_at": _SUSPENDED_AT},
        _deleted,
        "org {org} was suspended less than its grace ago: delete it after "
        f"{_DELETABLE_AT}, or now with immediate and a reason",
    ),
    "close-of-no-row": (None, local_orgs.mark_deleted, "the org directory has no org {org}"),
    "close-of-an-active-org": (_ROW, local_orgs.mark_deleted, "org {org} is active, not deleting"),
    "claim-spent": (
        None,
        lambda org: local_orgs.claimed(org, 1, b""),
        "org {org}'s owner claim is spent, expired or reissued",
    ),
}


@_EACH_ORG_AND_PLAIN
@pytest.mark.parametrize("text", sorted(_DIRECTORY))
def test_the_org_directory_names_the_org_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, text: str, org_id: str
) -> None:
    """Fails when a refusal of the deployment's own org directory writes the org another
    way than the rule does, or changes a byte for a plain org. The name rule, which
    answers before a create reads the directory, is stubbed."""
    row, change, words = _DIRECTORY[text]

    @asynccontextmanager
    async def _changing(org: str) -> AsyncIterator[dict[str, Any] | None]:
        yield row

    async def _in_use(org: str) -> bool:
        return True

    monkeypatch.setattr(local_orgs, "_changing", _changing)
    monkeypatch.setattr(local_orgs, "in_use", _in_use)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda migration: True)
    monkeypatch.setattr(org_names, "chosen_refusal", lambda *args, **kwargs: "")
    org = _NAMES[org_id]
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(change(org))
    _reads(refused.value.message, words.format(org=quoted_name(org)), org)


class _RouterRows:
    """The router's directory as the statements of one change read it: `row` answers each
    read of one row, `value` each read of one value, and nothing is written."""

    def __init__(self, row: dict[str, Any] | None = None, value: Any = None) -> None:
        self.row, self.value = row, value

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_RouterRows]:
        yield self

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    async def execute(self, statement: str, *args: Any) -> None:
        return None

    async def fetch(self, statement: str, *args: Any) -> list[Any]:
        return []

    async def fetchrow(self, statement: str, *args: Any) -> dict[str, Any] | None:
        return self.row

    async def fetchval(self, statement: str, *args: Any) -> Any:
        return self.value


_CELL = "cell-a"
# One row of the router's directory, placed on `_CELL`, which has read the directory to
# its end.
_PLACED = {**_ROW, "cell": _CELL, "reconciled_generation": 1, "mutation_generation": 1}
_NO_ROWS = _RouterRows()
_ROUTER_DELETABLE_AT = datetime.now(UTC) + timedelta(days=1)


def _router_created(org: str) -> Any:
    return router_orgs.create(
        _CELL,
        "credential",
        name=org,
        display_name="Acme",
        origin="admin",
        actor="admin",
        refusal=lambda cell: "",
    )


def _router_updated(org: str, version: int, **change: Any) -> Any:
    return router_orgs.update(_CELL, "credential", name=org, version=version, actor="a", **change)


def _router_deleted(org: str) -> Any:
    return router_orgs.delete(
        _CELL, "credential", name=org, actor="admin", grace_s=86_400, immediate=False, reason=""
    )


# Each refusal of the router's org directory that names its org: the row and the value
# its statements read, the change, and the text for the org as the rule writes it.
_ROUTER: dict[str, tuple[_RouterRows, Callable[[str], Any], str]] = {
    "created-by-another-request": (
        _RouterRows({**_PLACED, "request_hash": b"\x00"}),
        _router_created,
        "org {org} exists: another request created it, or it was registered",
    ),
    "retired": (
        _RouterRows({**_PLACED, "state": "deleted"}),
        _router_created,
        "org {org} was deleted, and its name is retired",
    ),
    "another-spelling": (
        _RouterRows(),
        _router_created,
        "org {org} exists: another spelling of org {spelling}",
    ),
    "no-row": (
        _RouterRows(),
        lambda org: router_orgs.get(_CELL, "credential", org),
        "the org directory has no org {org}",
    ),
    "update-at-another-version": (
        _RouterRows(_PLACED),
        lambda org: _router_updated(org, 2),
        "org {org} is at version 1, not 2: read it again",
    ),
    "update-of-a-deleting-org": (
        _RouterRows({**_PLACED, "state": "deleting"}),
        lambda org: _router_updated(org, 1),
        "org {org} is deleting: only an active or suspended org changes",
    ),
    "reissue-at-another-claim-version": (
        _RouterRows(_PLACED),
        lambda org: _router_updated(org, 1, claim=_CLAIM),
        "org {org} is at claim version 1, so a reissue is claim version 2, not 5",
    ),
    "delete-of-an-active-org": (
        _RouterRows(_PLACED),
        _router_deleted,
        "org {org} is active: suspend it with org.update before deleting it",
    ),
    "delete-inside-the-grace": (
        _RouterRows({**_PLACED, "state": "suspended"}, _ROUTER_DELETABLE_AT),
        _router_deleted,
        "org {org} was suspended less than its grace ago: delete it after "
        f"{_ROUTER_DELETABLE_AT.isoformat()}, or now with immediate and a reason",
    ),
    "close-of-an-active-org": (
        _RouterRows(_PLACED),
        lambda org: router_orgs.deleted(_CELL, "credential", org),
        "org {org} is active, not deleting",
    ),
    "claim-spent": (
        _RouterRows(_PLACED),
        lambda org: router_orgs.claimed(
            _CELL, "credential", name=org, claim_version=1, claim_hash=b""
        ),
        "org {org}'s owner claim is spent, expired or reissued",
    ),
    "not-placed": (
        _NO_ROWS,
        lambda org: router_identity._refuse_unplaced(_NO_ROWS, _CELL, {org}, lock=False),
        "org {org} is not placed on cell 'cell-a', or is deleted",
    ),
}


@_EACH_ORG_AND_PLAIN
@pytest.mark.parametrize("text", sorted(_ROUTER))
def test_the_routers_org_directory_names_the_org_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, text: str, org_id: str
) -> None:
    """Fails when a refusal of the router's org directory writes the org, or the other
    spelling of it that is placed, another way than the rule does, or changes a byte for
    a plain org."""
    rows, change, words = _ROUTER[text]

    async def _first_cell(conn: Any, cell_name: str, presented: str, **kwargs: Any) -> Any:
        return {"is_first": True}

    async def _spelling(conn: Any, org: str) -> str:
        return org.swapcase()

    monkeypatch.setattr(router_directory, "session", rows.session)
    monkeypatch.setattr(router_directory, "case_variant", _spelling)
    monkeypatch.setattr(router_orgs, "calling_cell", _first_cell)
    org = _NAMES[org_id]
    with pytest.raises(router_orgs.OrgRefused) as refused:
        asyncio.run(change(org))
    expected = words.format(org=quoted_name(org), spelling=quoted_name(org.swapcase()))
    _reads(refused.value.reason, expected, org)


class _NothingPlaced(_RouterRows):
    """The router's directory as a new placement reads it: no org is placed, and `row`
    answers every other read of one row."""

    async def fetchrow(self, statement: str, *args: Any) -> dict[str, Any] | None:
        return None if statement == router_directory._WINNER else self.row


# An org of the longest name an op's input admits, which no answer lists.
_ORG_AT_THE_INPUT_BOUND = "x" * 2_048
# A plain org, the org with both quote marks, the one with characters that render as
# nothing, and that longest one: each reaches a text an op or a route builds for the org.
_EACH_ORG_A_CALL_SENDS = pytest.mark.parametrize(
    "org",
    ["team-alpha", _NAMES["both-marks"], _NAMES["invisible"], _ORG_AT_THE_INPUT_BOUND],
    ids=["plain", "both-marks", "invisible", "past-bound"],
)


@_EACH_ORG_A_CALL_SENDS
def test_a_placement_of_another_spelling_names_both_orgs_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, org: str
) -> None:
    """Fails when the refusal of a new placement of an org whose other spelling is placed
    writes the org, or the spelling that is placed, another way than the rule does, or
    changes a byte for a plain org."""
    rows = _NothingPlaced(dict.fromkeys(router_directory._CELL_FIELDS))

    async def _spelling(conn: Any, org: str) -> str:
        return org.swapcase()

    monkeypatch.setattr(router_directory, "_connection", rows.session)
    monkeypatch.setattr(router_directory, "case_variant", _spelling)
    with pytest.raises(router_directory.PlacementRefused) as refused:
        asyncio.run(router_directory.place(org, _CELL, lambda cell: "", actor="admin"))
    spelling = quoted_name(org.swapcase())
    expected = f"org {quoted_name(org)} is another spelling of org {spelling}"
    _reads(refused.value.reason, expected, org)


# The words of each busy refusal that names an org alone, before the org.
_BUSY: dict[str, tuple[Callable[[str], Any], str]] = {
    "collections": (grant_claims.collections_change, "the collections of "),
    "model-calls": (grant_claims.model_calls_change, "the model-call switch of "),
    "retention": (grant_claims.org_retention_change, "the default retention of "),
}


@_EACH_ORG_AND_PLAIN
@pytest.mark.parametrize("change", sorted(_BUSY))
def test_a_busy_refusal_of_an_orgs_change_names_the_org_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, change: str, org_id: str
) -> None:
    """Fails when the refusal of a change of an org's collection tree, model-call switch
    or default retention, while another change holds it, writes the org another way than
    the rule does."""

    async def _held_by_another(name: str, **kwargs: Any) -> None:
        return None

    async def _attempt(claim: Any) -> None:
        async with claim:
            raise AssertionError("the claim was taken")

    monkeypatch.setattr(grant_claims, "take", _held_by_another)
    claimed, words = _BUSY[change]
    org = _NAMES[org_id]
    with pytest.raises(GrantBusyError) as busy:
        asyncio.run(_attempt(claimed(org)))
    expected = f"another change to {words}{quoted_name(org)} is running; retry shortly"
    _reads(busy.value.message, expected, org)


_UPDATES: dict[str, tuple[dict[str, Any], str]] = {
    "suspension-by-its-own-token": (
        {"state": "suspended"},
        "this token acts in org {org}, so it could not reactivate it: suspend it with a "
        "token of another org",
    ),
    "admin-change-at-another-version": (
        {"add_org_admin": "bob"},
        "org {org} is at version 3, not 1: read it again",
    ),
}


@_EACH_ORG_A_CALL_SENDS
@pytest.mark.parametrize("text", sorted(_UPDATES))
def test_an_org_update_refusal_names_the_org_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, text: str, org: str
) -> None:
    """Fails when `org.update` refuses a suspension by a token of the org itself, or an
    org admin change at another version, in a text that writes the org another way than
    the rule does."""

    async def _row(name: str) -> dict[str, Any]:
        return {"version": 3}

    monkeypatch.setattr(org_ops, "_admin", lambda **kwargs: "admin")
    monkeypatch.setattr(org_ops, "current_caller", lambda: ("alice", org))
    monkeypatch.setattr(org_ops.org_admin_changes, "org_here", _row)
    change, words = _UPDATES[text]
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(org_ops.handle_update(OrgUpdateInput(name=org, version=1, **change)))
    _reads(refused.value.message, words.format(org=quoted_name(org)), org)


@_EACH_ORG_A_CALL_SENDS
def test_an_admin_route_names_the_org_it_refuses_through_the_rule(
    monkeypatch: pytest.MonkeyPatch, org: str
) -> None:
    """Fails when the 403 of an admin route whose caller the org's own check refuses
    writes the org its body named another way than the rule does, or changes a byte for a
    plain org."""

    async def _refuses(org: str | None, auth: Any) -> None:
        raise authz.ActedForRefused("the subject is deprovisioned")

    monkeypatch.setattr(tenancy, "acted_for_and_held", _refuses)
    caller = AuthInfo(
        subject="alice", org=org, namespaces=("*",), roles=(), is_service_account=False
    )
    message = _raised(admin_routes.admit_org(caller, org, "mint a token for"), HTTPException)
    expected = (
        f"cannot mint a token for org {quoted_name(org)}: the subject this token acts for "
        "is refused there"
    )
    _reads(message, expected, org)


@_EACH_ORG
def test_the_org_name_rule_names_a_refused_name_through_the_rule(org_id: str) -> None:
    """Fails when the refusal of a name no new org may take writes the name another way
    than the rule does."""
    org = _NAMES[org_id]
    message = org_names.chosen_refusal(org, frozenset())
    assert message == (
        f"org name {quoted_name(org)} is not a DNS label: 1 to 63 of a-z, 0-9 and '-', "
        "starting and ending with a letter or digit"
    )
    _names_the_org(message, org)


def test_the_loom_op_refusal_lists_its_keys_together_or_names_none() -> None:
    """Fails when the refusal of a `loom_op` call that carries a key whose quoted form is
    past the bound on a listed name writes `(name not shown)` between the names of its
    other keys, or when `ignored_args` stops holding keys that can be listed as sent."""
    keys = ["'" * 600, "plain"]
    body = mcp_op._envelope_refusal(keys, "loom_op reads only op and arguments", "")
    assert body["error"] == (
        "loom_op reads only op and arguments; a key beside them is too large or invalid "
        "to name; nothing ran"
    )
    assert body["ignored_args"] == keys


def test_the_loom_op_refusal_of_a_key_it_does_not_read_writes_each_key_quoted() -> None:
    """Fails when the refusal of a `loom_op` call that carries a key beside the ones it
    reads writes a key that holds a character that renders as nothing as it is, or when
    `ignored_args` stops holding the keys as sent."""
    keys = ["a\u3164b", "plain"]
    body = mcp_op._envelope_refusal(keys, "loom_op reads only op and arguments", "")
    assert body["error"] == (
        "loom_op reads only op and arguments, not 'a\\u3164b', 'plain'; nothing ran"
    )
    assert _holds_nothing_unseen(body["error"])
    assert body["ignored_args"] == keys
