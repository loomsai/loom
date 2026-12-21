"""The profile sections of the MCP session primer are read under the token's read scope.

A token that reads the whole namespace is handed every section of its default namespace.
A token pinned to one user is handed that user's sections and the ones written for the
namespace under no user. A token whose scope needs a user or a session the handshake
cannot name is handed no profile section, as `profile.render` refuses it on a call with
no arguments. The same holds on the five surfaces that serve the primer: the
`instructions` of `initialize` and `server/discover`, the `loom` prompt, `loom://primer`
and `loom_activate`.

The cases over rows run the render's own statement on clickhouse-local and skip without
the `clickhouse` binary; the cases over a recording client need none.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any
from unittest import mock

import pytest

import server.core.ch as core_ch
import server.transport.mcp as mcp
import server.transport.mcp_call as mcp_call
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.identity.domain.read_scope import ReadFilters, request_read_filters
from server.transport import mcp_primer
from tests.unit._mcp_request import handle_request
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

DEFAULTS = {"org": "o", "namespace": "ns", "agent": "bot"}


async def _defaults(auth: Any, client_name: str | None = None, **_: Any) -> dict[str, Any]:
    return dict(DEFAULTS)


# Two users of one namespace, and a section written for the namespace under no user.
A_STYLE = "user-a prefers short answers"
A_NOTE = "user-a drinks tea"
B_STYLE = "user-b reviews on fridays"
B_LABEL = "user-b-private-label"
B_NOTE = "user-b works from the east office"
PERSONA = "namespace persona: answer in English"
# (agent, user_id, label, text): the fold's shape (agent `-`), an agent's own section,
# and the dashboard's persona.
SECTIONS = [
    ("-", "user-a", "working_style", A_STYLE),
    ("-", "user-b", "working_style", B_STYLE),
    ("bot", "user-a", "user-a-label", A_NOTE),
    ("bot", "user-b", B_LABEL, B_NOTE),
    ("loom-ui", "-", "persona", PERSONA),
]


def _token(name: str, **claims: str) -> AuthInfo:
    return principal(org="o", namespaces=("ns",), subject=f"sa:{name}", **claims)


PINNED = _token("pinned", read_user_id="user-a")
WHOLE = _token("whole")
# What a caller is handed: (user-a's sections, the persona, anything of user-b).
OWN, EVERY, NO_SECTION = (True, True, False), (True, True, True), (False, False, False)
CALLERS: dict[str, tuple[AuthInfo, tuple[bool, bool, bool]]] = {
    "pinned": (PINNED, OWN),
    "pinned with the own_user claim": (
        _token("pinned-claim", read_scope="own_user", read_user_id="user-a"),
        OWN,
    ),
    "own_user with no pin": (_token("own-user", read_scope="own_user"), NO_SECTION),
    "own_session with no pin": (_token("own-session", read_scope="own_session"), NO_SECTION),
    "own_session with a pin": (
        _token("pinned-session", read_scope="own_session", read_user_id="user-a"),
        NO_SECTION,
    ),
    "namespace-wide": (WHOLE, EVERY),
}
NAMES_NO_USER = ["own_user with no pin", "own_session with no pin", "own_session with a pin"]

# Each surface's request, and the ledger row it files for a caller with a token.
SURFACES: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "initialize": ("initialize", {}, ["mcp.initialize"]),
    "server/discover": ("server/discover", {}, []),
    "the loom prompt": ("prompts/get", {"name": "loom"}, ["prompts.loom"]),
    "loom://primer": ("resources/read", {"uri": "loom://primer"}, []),
    "loom_activate": ("tools/call", {"name": "loom_activate", "arguments": {}}, ["loom_activate"]),
}
# The two surfaces that inline no profile and file no row without a token.
NEEDS_A_TOKEN = {"initialize", "server/discover"}


def _handed(answer: Any) -> tuple[bool, bool, bool]:
    """Whether an answer holds user-a's sections, the persona, and anything of user-b."""
    text = json.dumps(answer)
    return (
        A_STYLE in text and A_NOTE in text,
        PERSONA in text,
        any(part in text for part in (B_STYLE, B_LABEL, B_NOTE)),
    )


@pytest.fixture(scope="module")
def sections(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """`loom.memory` as schema.sql defines it, holding the five profile sections."""
    ch = KeptCH(tmp_path_factory.mktemp("primer-read-scope"), ddl("memory"))
    values = ", ".join(
        f"('o', 'ns', '{agent}', '{user}', '-', '{label}', 'profile', '{json.dumps(text)}', {n})"
        for n, (agent, user, label, text) in enumerate(SECTIONS, start=1)
    )
    run(
        [
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            f"memory_type, value, version) VALUES {values}"
        ],
        "SELECT 1",
        path=ch.path,
    )
    return ch


@pytest.fixture
def filed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The caller's defaults, a standard namespace and no mentor warm-up; the ledger rows
    the primer files, by operation."""
    import server.identity.app.namespace_classification as classification
    from server.insights.app import mentor

    rows: list[str] = []

    async def standard(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_primer, "_emit_mcp_event", lambda **kw: rows.append(kw["op_name"]))
    monkeypatch.setattr(classification, "is_restricted", standard)
    monkeypatch.setattr(mentor, "warm_profile", lambda *_a, **_k: None)
    return rows


async def _ask(surface: str, auth: Any) -> Any:
    method, params, _ = SURFACES[surface]
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await handle_request(request, auth=auth, toolset="core")


# ---- the five surfaces, over rows ----


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("caller", CALLERS)
async def test_each_surface_hands_a_caller_the_sections_its_token_reads(
    caller: str,
    surface: str,
    sections: KeptCH,
    filed: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned token is handed its user's sections and the persona, a token that names
    no user or session none, a namespace-wide token every section. The surface files the
    ledger row it files for a namespace with no section, whatever it inlined."""
    monkeypatch.setattr(core_ch, "get_client", lambda: sections)
    auth, handed = CALLERS[caller]
    assert _handed(await _ask(surface, auth)) == handed
    assert filed == SURFACES[surface][2]


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_without_a_token_only_the_prompt_the_resource_and_the_tool_render_the_sections(
    surface: str, sections: KeptCH, filed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off `initialize` and `server/discover` inline no profile and file no row;
    the other three render the default namespace's sections."""
    monkeypatch.setattr(core_ch, "get_client", lambda: sections)
    probe = surface in NEEDS_A_TOKEN
    assert _handed(await _ask(surface, None)) == (NO_SECTION if probe else EVERY)
    assert filed == ([] if probe else SURFACES[surface][2])


# ---- the render's statement, over a recording client ----


USER_PREDICATE = "AND (user_id = {uid:String} OR user_id = '-')"


def _selects_naming_the_user(sql: str) -> list[bool]:
    """For each of the statement's two selects, whether its WHERE holds the user predicate."""
    _columns, *selects = sql.split("FROM loom.memory")
    return [USER_PREDICATE in where for where in selects]


@pytest.fixture
def ran_as() -> list[Any]:
    """The principal bound while each statement of the render was sent."""
    return []


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch, filed: list[str], ran_as: list[Any]) -> RecordingCH:
    """A client that answers the render's read with no row."""

    def no_row(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        ran_as.append(current_auth())
        return []

    return RecordingCH().on("FROM loom.memory", no_row).install(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["pinned", "pinned with the own_user claim"])
async def test_a_pinned_tokens_render_names_its_user_and_runs_as_the_token(
    caller: str, recording: RecordingCH, ran_as: list[Any]
) -> None:
    auth = CALLERS[caller][0]
    assert await mcp_primer._profile_section(auth, DEFAULTS) == ""  # the client answers no row
    (sent,) = recording.calls
    assert sent.params == {"org": "o", "ns": "ns", "uid": "user-a"}
    assert _selects_naming_the_user(sent.sql) == [True, True]
    (bound,) = ran_as
    assert bound is auth
    assert current_auth() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", NAMES_NO_USER)
async def test_a_token_whose_scope_names_no_user_or_session_sends_no_statement(
    caller: str, recording: RecordingCH
) -> None:
    assert await mcp_primer._profile_section(CALLERS[caller][0], DEFAULTS) == ""
    assert recording.calls == []
    assert current_auth() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [WHOLE, None], ids=["namespace-wide", "no token"])
async def test_a_read_of_the_whole_namespace_carries_no_user(
    auth: AuthInfo | None, recording: RecordingCH, ran_as: list[Any]
) -> None:
    await mcp_primer._profile_section(auth, DEFAULTS)
    (sent,) = recording.calls
    assert sent.params == {"org": "o", "ns": "ns"}
    assert _selects_naming_the_user(sent.sql) == [False, False]
    (bound,) = ran_as
    assert bound is auth
    assert current_auth() is None


@pytest.mark.asyncio
async def test_the_principal_bound_before_the_render_is_bound_again_after_it(
    recording: RecordingCH, ran_as: list[Any]
) -> None:
    """The render runs as the token it was handed, and the request context then holds
    the principal it held before."""
    with acting_as(_token("other")) as other:
        await mcp_primer._profile_section(PINNED, DEFAULTS)
        (sent,) = recording.calls
        (bound,) = ran_as
        assert sent.params["uid"] == "user-a" and bound is PINNED
        assert current_auth() is other


# ---- through the endpoint ----

RECALLED = "<memories>\n- [memory:ns/db/units] amounts are in cents\n</memories>"
BEARERS = {
    "tok-pinned": PINNED,
    "tok-own-user": CALLERS["own_user with no pin"][0],
    "tok-whole": WHOLE,
}


@pytest.fixture
def endpoint(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any, sections: KeptCH, filed: list[str]
) -> dict[str, Any]:
    """POST /mcp with a verified bearer, the instructions and the profile render real over
    the rows, and `loom_context_pack` answering RECALLED from a handler that keeps the
    read scope and the user it ran under. The charge, the slots, routing, validation and
    the read-scope gate are real; the screen, `authorize_op`, the caller defaults, the
    run register and the ledger's sink are stubs."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.auth.bearer as bearer_mod
    import server.code.app.member_writes as member_writes
    from server.memory.api.models_context import ContextPackOutput
    from server.settings import settings
    from server.transport import mcp_runs

    settings_override(ratelimit_shared="off", replica_count=1, web_workers=1)
    packs: list[tuple[ReadFilters, Any]] = []
    real = mcp_call.TOOLS_BY_NAME["loom_context_pack"]

    async def handler(inp: Any) -> ContextPackOutput:
        packs.append((request_read_filters(current_auth()), inp.user_id))
        return ContextPackOutput(rendered=RECALLED, sections={}, section_count=0, token_budget=800)

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    async def verify(token: str) -> AuthInfo:
        return BEARERS[token]

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, "loom_context_pack", dataclasses.replace(real, handler=handler)
    )
    monkeypatch.setattr(core_ch, "get_client", lambda: sections)
    monkeypatch.setattr(member_writes, "authorize_op", noop)
    monkeypatch.setattr(mcp, "_screen_tool_call", noop)
    monkeypatch.setattr(mcp, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_runs, "ensure", noop)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", noop)
    monkeypatch.setattr("server.identity.app.namespace_autoregister.maybe_autoregister", noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer_mod, "authenticate_token", mock.AsyncMock(side_effect=verify))
    monkeypatch.setattr("server.auth.jwt.authenticate_token", mock.AsyncMock(side_effect=verify))
    monkeypatch.setattr("server.observability.ledger._dispatch_event", lambda _event: False)
    # Each read of the rows starts a local process: the recall's wait is not under test.
    monkeypatch.setattr(mcp, "_RECALL_WAIT_S", 30.0)
    app = FastAPI()
    mcp.attach(app)
    return {"packs": packs, "client": TestClient(app)}


def _post(world: dict[str, Any], bearer: str, method: str, params: dict[str, Any]) -> Any:
    resp = world["client"].post(
        "/mcp?toolset=core",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


@needs_clickhouse
def test_the_handshake_hands_a_pinned_token_what_its_own_render_call_answers(
    endpoint: dict[str, Any],
) -> None:
    """The instructions hold the pinned user's sections and the persona, as the token's
    `profile.render` call does, and end with a startup recall made under the same pin."""
    instructions = _post(endpoint, "tok-pinned", "initialize", {})["instructions"]
    assert _handed(instructions) == OWN
    assert endpoint["packs"] == [(ReadFilters("own_user", "user-a", None), "user-a")]
    assert instructions.endswith(f"```\n{RECALLED}\n```")
    render = {"op": "profile.render", "arguments": {"format": "xml"}}
    called = _post(endpoint, "tok-pinned", "tools/call", {"name": "loom_op", "arguments": render})
    assert not called["isError"], called
    assert _handed(called) == OWN


@needs_clickhouse
def test_the_handshake_of_an_unpinned_own_user_token_holds_no_profile_and_no_recall(
    endpoint: dict[str, Any],
) -> None:
    instructions = _post(endpoint, "tok-own-user", "initialize", {})["instructions"]
    assert _handed(instructions) == NO_SECTION
    assert "Recalled at session start" not in instructions
    assert endpoint["packs"] == []


@needs_clickhouse
def test_the_handshake_of_a_namespace_wide_token_holds_every_section(
    endpoint: dict[str, Any],
) -> None:
    instructions = _post(endpoint, "tok-whole", "initialize", {})["instructions"]
    assert _handed(instructions) == EVERY
    ((scope, _user),) = endpoint["packs"]
    assert scope.scope == "namespace"
    assert instructions.endswith(f"```\n{RECALLED}\n```")
