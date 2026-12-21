"""A refusal of the gates names the org and namespace a request sent as one quoted name,
between single quotes with each quote mark, backslash, control character, separator and
character that renders as nothing written as an escape, and as `(name not shown)` when the
pair cannot be listed: on HTTP and MCP, in the role gate, the collection gate, the member
claim refusal, the history policy refusal and the index refusal. The role gate and the
collection gate write the token's subject by the same rule, and so does the MCP screen's
refusal of a collection to a token its own claim caps. The index refusal's
`namespace` field is present only for a namespace that can be listed. The ledger row of a
refused call shows a placeholder where the scope stood. A refusal logs no name, and the
warning of a grants read that failed names the scope as the refusal does. A namespace
longer than a call may send never reaches these texts: the call is refused for the
length, by a sentence that holds two sizes and nothing of the name."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.authz as authz
import server.auth.bearer as bearer_mod
import server.code.app.member_writes as member_writes
from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core.cell import ORG_MAX_BYTES
from server.core.errors import IdentityIncompleteError, register_exception_handler
from server.core.invisible_chars import export_ranges, strip_invisible
from server.core.listed_names import (
    NAME_NOT_SHOWN,
    names_fit,
    quoted_name,
    quoted_scope,
    shown_name,
)
from server.core.naming import NAMESPACE_MAX_LEN, sent_name_refusal
from server.identity.app import policy_gate
from server.identity.domain import policy_rules
from server.observability.event_args import bounded_error
from server.operations import registry
from server.operations.base import Operation, Role
from server.transport import gates, mcp_auth
from server.transport import mcp as mcp_mod
from tests.unit.nesting_transports import Transports, probe, wire

# `wire` serves with the role gate stubbed; these cases put it back.
_AUTHORIZE_OP = member_writes.authorize_op
# The `plane` fixture answers every grant lookup itself; the case of a grants read that
# failed puts the gate's own back.
_LOOKUP_GRANT = authz._lookup_grant

ORG = "o"
# What a name with a quote mark ends with: a ledger row holds none of it.
_REST = "-rest-of-the-name"
# A pair of 2,044 characters is the longest plain one an answer lists. `invisible` holds a
# Hangul filler and a variation selector, which render as nothing.
_NAMES = {
    "long": "x" * 100_000,
    "past-bound": "x" * 2_043,
    "line-break": "a\nb",
    "control": "a\x1b[31mb\x00c",
    "apostrophe": f"a'b{_REST}",
    "double-quote": f'a"b{_REST}',
    "both-marks": f"a'b\"c{_REST}",
    "invisible": "team\u3164al\ufe0fpha",
    "at-bound": "x" * 2_042,
    "plain": "team-alpha",
}
_UNLISTED = ("long", "past-bound")
_LISTED = tuple(name_id for name_id in _NAMES if name_id not in _UNLISTED)
# The names longer than a namespace a call may send: a call that names one is refused
# for its length before a gate writes a scope.
_UNSENT = tuple(name_id for name_id, name in _NAMES.items() if len(name) > NAMESPACE_MAX_LEN)
_ALL = pytest.mark.parametrize("name_id", sorted(_NAMES))
# What the ledger row holds where a quoted span stood.
_SPAN = "'…'"
_MCP_TAIL = "\n(auth: do not retry unchanged)"


def _token(kind: str) -> AuthInfo:
    """`uncovered`: a claim that does not cover the namespace. `star-viewer`: a `*` claim
    below the write op's role. `scoped`: a scoped token that names another namespace.
    `every-org`: a token that acts in every org."""
    base: dict[str, Any] = {"subject": "alice", "org": ORG, "is_service_account": True}
    if kind == "uncovered":
        return AuthInfo(namespaces=("n",), roles=(Role.VIEWER,), **base)
    if kind == "star-viewer":
        return AuthInfo(namespaces=("*",), roles=(Role.VIEWER,), **base)
    if kind == "scoped":
        return AuthInfo(namespaces=("n",), roles=(), ns_roles=(("n", "viewer"),), **base)
    assert kind == "every-org"
    return AuthInfo(namespaces=("*",), roles=(Role.PLATFORM_ADMIN,), **{**base, "org": "*"})


# Each role refusal of the three tokens: the op it is refused on, and the words before
# and after the scope.
_REFUSALS: dict[str, tuple[str, str, str]] = {
    "uncovered": ("read", "cannot access ", " (JWT namespaces + no grant)"),
    "star-viewer": ("write", "a grant from an admin of ", ", or a token minted with WRITER"),
    "scoped": ("read", "VIEWER required on ", "; token grants no access there."),
}
_TOKENS = pytest.mark.parametrize("kind", sorted(_REFUSALS))


class _Named(BaseModel):
    org: str = ""
    namespace: str
    agent: str = "-"


class _Out(BaseModel):
    ran: bool = True


@dataclasses.dataclass
class _Env:
    wired: Transports
    rows: list[Any]
    ops: dict[str, Operation]
    monkeypatch: pytest.MonkeyPatch

    def sign_in(self, kind: str) -> AuthInfo:
        """Every later call carries the token `kind` names."""
        return self.carry(_token(kind))

    def carry(self, token: AuthInfo) -> AuthInfo:
        """Every later call carries `token`."""
        self.wired.auth = token
        self.monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
        self.monkeypatch.setattr(mcp_mod, "_verify_bearer", AsyncMock(return_value=token))
        return token

    def refused_over_http(self, kind: str, name: str) -> Any:
        self.sign_in(kind)
        return self.wired.post(self.ops[_REFUSALS[kind][0]], {"org": ORG, "namespace": name})

    def refused_past_the_screen(self, kind: str, name: str) -> dict[str, Any]:
        """The tool call as the dispatcher runs it once the namespace screen has passed."""
        self.sign_in(kind)
        return self.wired.call(self.ops[_REFUSALS[kind][0]], {"org": ORG, "namespace": name})

    def refused_over_mcp(self, kind: str, name: str) -> dict[str, Any]:
        """The tool call through `/mcp`: the JSON-RPC `result`."""
        self.sign_in(kind)
        op = self.ops[_REFUSALS[kind][0]]
        answer = self.wired.frames(op, {"org": ORG, "namespace": name}, batch=False)
        return answer.json()["result"]  # type: ignore[no-any-return]


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> None:
    """No repository is configured, nobody holds a grant and nothing is restricted or
    closed."""
    import server.code.domain.index.repos as repos
    from server.identity.app import namespace_classification

    async def _no_grant(_org: str, _ns: str, _subject: str) -> None:
        return None

    async def _not_restricted(_org: str, _ns: str) -> bool:
        return False

    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: None)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, plane: None) -> _Env:
    """A viewer's read, a writer's write and a code read behind both transports, with the
    role gate as in service and each ledger row kept."""
    rows: list[Any] = []

    async def _run(_inp: Any) -> _Out:
        return _Out()

    ops = {
        "read": probe("test.refusal_read", _Named, _Out, _run, writes=False),
        "write": dataclasses.replace(
            probe("test.refusal_write", _Named, _Out, _run), required_role=Role.WRITER
        ),
        "code": probe("code.refusal_probe", _Named, _Out, _run, writes=False),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(member_writes, "authorize_op", _AUTHORIZE_OP)
    return _Env(wired=wired, rows=rows, ops=ops, monkeypatch=monkeypatch)


def _holds_no_run_of(text: str, name: str, length: int) -> bool:
    """Whether `text` holds no `length` characters in a row of `name`."""
    return len(name) < length or name[:length] not in text


def _error_of(row: Any) -> str:
    return str(row.args.get("error", ""))


def _holds_nothing_unseen(text: str) -> bool:
    """Whether every character of `text` prints and none renders as nothing."""
    return text.isprintable() and strip_invisible(text) == text


def _refused_for_its_length(
    name: str, refusal: Any, code: str = "VALIDATION_FAILED", field: str = "namespace"
) -> bool:
    """Whether `name` is a namespace longer than a call may send, once `refusal` is seen
    to be the length refusal and no other: the HTTP 422 that names `field`, a tool result
    with `code` (`AUTH_INSUFFICIENT` from the role check of a tool call that starts past
    `/mcp`) or the text a check raised. It holds two sizes and no run of the name."""
    if len(name) <= NAMESPACE_MAX_LEN:
        return False
    sentence = sent_name_refusal("namespace", name)
    assert sentence == f"namespace name is {len(name)} characters; the maximum is 128"
    if isinstance(refusal, str):
        assert refusal == sentence
    elif isinstance(refusal, dict):
        body = refusal["structuredContent"]
        assert refusal["isError"] is True and body["code"] == code
        assert sentence in refusal["content"][0]["text"]
        assert _holds_no_run_of(json.dumps(refusal), name, 32)
    else:
        assert refusal.status_code == 422
        detail = refusal.json()["detail"]
        assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", field)
        assert detail["message"] == f"`{field}`: {sentence}"
        assert _holds_no_run_of(refusal.text, name, 32)
    return True


def _row_of_a_length_refusal(row: Any, name: str, code: str = "VALIDATION_FAILED") -> None:
    """The row of a call refused for the length of its namespace holds no run of it."""
    assert (row.success, row.error_code) == (False, code)
    assert row.namespace == "-" and _holds_no_run_of(json.dumps(row.args), name, 16)


# ------------------------------------------------------------------ the rule


def test_quoted_scope_is_the_pair_as_one_listed_name() -> None:
    """Fails when the org and namespace are quoted apart, cut, or shown past the bound on
    listed names: the pair is one name, whole and escaped, or `(name not shown)`."""
    assert quoted_scope("o", "team-alpha") == "'o/team-alpha'"
    assert quoted_scope("o", "a\nb") == r"'o/a\nb'"
    assert quoted_scope("o", _NAMES["at-bound"]) == "'o/" + "x" * 2_042 + "'"
    assert quoted_scope("o", _NAMES["past-bound"]) == NAME_NOT_SHOWN
    assert quoted_scope(*_PAIRS["past-bound"]) == NAME_NOT_SHOWN
    assert quoted_scope("o", "a\ud800b") == NAME_NOT_SHOWN
    assert quoted_scope("o", "team-alpha") == quoted_name("o/team-alpha")
    # The pair is written as one name, so the separator inside a part is not told apart.
    assert quoted_scope("a", "b/c") == quoted_scope("a/b", "c") == "'a/b/c'"


def test_a_quoted_name_stands_between_single_quotes_and_holds_no_quote_mark() -> None:
    """Fails when a quoted name is written between double quotes, holds a quote mark of
    the name as itself, or writes two different names as one text: each quote mark is its
    hexadecimal escape, and a backslash of the name is doubled before any escape."""
    assert quoted_scope("o", "a'b") == r"'o/a\x27b'"
    assert quoted_scope("o", 'a"b') == r"'o/a\x22b'"
    assert quoted_scope("o", "a'b\"c") == r"'o/a\x27b\x22c'"
    assert quoted_scope("o", "a\\b") == r"'o/a\\b'"
    # A name that spells an escape is told from the character the escape stands for.
    assert quoted_scope("o", r"a\nb") == r"'o/a\\nb'" != quoted_scope("o", "a\nb")
    assert quoted_scope("o", r"a\x27b") == r"'o/a\\x27b'" != quoted_scope("o", "a'b")
    assert quoted_scope("o", "a\\'b") == r"'o/a\\\x27b'"
    # A direction mark and a line separator are escapes, as a control character is.
    assert quoted_scope("o", "a\u202eb") == r"'o/a\u202eb'"
    assert quoted_scope("o", "a\u2028b") == r"'o/a\u2028b'"
    for name in ("a'b", 'a"b', "a'b\"c", "'", '"', "a\\'b\\\"c"):
        written = quoted_name(name)
        assert written[0] == written[-1] == "'"
        assert not {"'", '"'} & set(written[1:-1]), written


def test_a_quoted_name_holds_no_character_that_renders_as_nothing() -> None:
    """Fails when a quoted name holds, as itself, a character that renders as nothing: a
    filler, a variation selector and every other character of that table is an escape."""
    assert quoted_scope("o", _NAMES["invisible"]) == r"'o/team\u3164al\ufe0fpha'"
    assert quoted_name("a\u034fb") == r"'a\u034fb'"
    assert quoted_name("a\U000e0100b") == r"'a\U000e0100b'"
    for first, last, _class in export_ranges():
        for code_point in range(first, last + 1):
            written = quoted_name(f"a{chr(code_point)}b")
            assert written.isascii() and _holds_nothing_unseen(written), hex(code_point)


def test_a_quoted_name_is_within_the_bound_as_it_is_written() -> None:
    """Fails when a quoted name is longer, as written, than the longest name an answer
    lists (2,046 bytes). The escape of a quote mark, a backspace or a form feed is longer
    than the bound counts the character, so a name that can be listed and whose quoted
    form is past the bound is `(name not shown)`. The escape of a character that renders
    as nothing is within what the bound counts for the character."""
    marks = "'\"" * 255 + "'"
    at_bound = quoted_name(marks)
    assert at_bound == "'" + r"\x27\x22" * 255 + r"\x27'"
    assert len(at_bound.encode()) == 2_046
    assert shown_name(marks + "a") == marks + "a"
    assert quoted_name(marks + "a") == NAME_NOT_SHOWN
    for control, escape in (("\b", r"\x08"), ("\f", r"\x0c")):
        assert quoted_name(control * 511) == "'" + escape * 511 + "'"
        assert len(quoted_name(control * 511).encode()) == 2_046
        assert shown_name(control * 512) == control * 512
        assert quoted_name(control * 512) == NAME_NOT_SHOWN
    # 227 fillers and three letters, and 170 supplementary selectors and four letters, are
    # the longest such names an answer lists.
    fillers = "\u3164" * 227 + "abc"
    selectors = "\U000e0100" * 170 + "abcd"
    assert names_fit((fillers,)) and not names_fit((fillers + "d",))
    assert names_fit((selectors,)) and not names_fit((selectors + "e",))
    assert quoted_name(fillers) == "'" + r"\u3164" * 227 + "abc'"
    assert quoted_name(selectors) == "'" + r"\U000e0100" * 170 + "abcd'"
    assert quoted_name(fillers + "d") == quoted_name(selectors + "e") == NAME_NOT_SHOWN


# ------------------------------------------------------------------ the role gate


@_ALL
@_TOKENS
def test_a_role_refusal_names_the_scope_quoted_or_not_shown(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when a role refusal over HTTP names the scope bare, repeats a line break or a
    control character of it, or repeats any part of a scope that cannot be listed."""
    name = _NAMES[name_id]
    _, before, after = _REFUSALS[kind]
    refused = env.refused_over_http(kind, name)
    if _refused_for_its_length(_NAMES[name_id], refused):
        return
    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert f"{before}{quoted_scope(ORG, name)}{after}" in detail["message"]
    assert _holds_nothing_unseen(detail["message"])


@pytest.mark.parametrize("over", ["http", "mcp"])
def test_a_role_refusal_shows_no_scope_past_the_bound_on_listed_names(env: _Env, over: str) -> None:
    """Fails when a role refusal repeats a scope that cannot be listed. The longest org a
    call may send (2,048 bytes) with a namespace within its bound is such a pair: the text
    and the ledger row read `(name not shown)` and hold no run of the org."""
    org = "x" * ORG_MAX_BYTES
    assert not sent_name_refusal("org", org) and quoted_scope(org, "team-alpha") == NAME_NOT_SHOWN
    env.carry(dataclasses.replace(_token("uncovered"), org=org))
    arguments = {"org": org, "namespace": "team-alpha"}
    if over == "http":
        refused = env.wired.post(env.ops["read"], arguments)
        assert refused.status_code == 403
        text = refused.json()["detail"]["message"]
    else:
        result = env.wired.call(env.ops["read"], arguments)
        assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
        text = result["content"][0]["text"]
    assert f"cannot access {NAME_NOT_SHOWN} (JWT namespaces + no grant)" in text
    assert _holds_no_run_of(text, org, 32) and len(text) < 2_000
    (row,) = env.rows
    assert f"cannot access {NAME_NOT_SHOWN} (J" in _error_of(row)
    assert _holds_no_run_of(_error_of(row), org, 16)


@pytest.mark.parametrize("name_id", _LISTED)
def test_a_role_refusal_over_mcp_names_the_scope_the_same_way(env: _Env, name_id: str) -> None:
    """Fails when the MCP role refusal differs from the HTTP one after its
    `role check failed for <op>: ` lead, or holds a raw line break or control character
    of the scope. The text block is that error and the transport's own last line."""
    name = _NAMES[name_id]
    refused = env.refused_over_http("star-viewer", name)
    result = env.refused_over_mcp("star-viewer", name)
    if _refused_for_its_length(_NAMES[name_id], refused):
        assert _refused_for_its_length(_NAMES[name_id], result)
        return
    over_http = refused.json()["detail"]["message"]
    body = result["structuredContent"]
    assert result["isError"] is True and body["code"] == "AUTH_INSUFFICIENT"
    assert body["error"] == f"role check failed for test.refusal_write: {over_http}"
    assert _holds_nothing_unseen(body["error"])
    assert result["content"][0]["text"] == body["error"] + _MCP_TAIL


@pytest.mark.parametrize("name_id", _UNLISTED)
def test_a_role_refusal_past_the_mcp_screen_shows_no_unlisted_scope(
    env: _Env, name_id: str
) -> None:
    """Fails when the tool call's own role check repeats a namespace that cannot be
    listed: it is longer than a call may send, so the check refuses it for its length
    and the result stays small."""
    name = _NAMES[name_id]
    result = env.refused_past_the_screen("star-viewer", name)
    text = result["content"][0]["text"]
    assert _refused_for_its_length(_NAMES[name_id], result, "AUTH_INSUFFICIENT")
    assert _holds_nothing_unseen(text) and _holds_no_run_of(text, name, 32)
    assert len(json.dumps(result)) < 2_000


# ------------------------------------------------------------------ the ledger row


def _row_holds_a_placeholder(row: Any, name_id: str, before: str, after: str) -> None:
    """The row's error reads `before`, the placeholder and `after` in a row, so the
    placeholder stands for the whole scope, and holds nothing else of the name. Every
    caller has seen that the call was not refused for the length of its namespace, so the
    scope is one an answer lists and the placeholder is the quoted span's."""
    name, error = _NAMES[name_id], _error_of(row)
    assert f"{before}{_SPAN}{after}" in error, error
    assert _holds_nothing_unseen(error)
    assert _holds_no_run_of(error, name, 16) and _REST not in error
    assert not {"\n", "\x1b", "\x00", '"', "\\"} & set(error)


@_ALL
@_TOKENS
def test_the_ledger_row_of_a_refused_scope_shows_a_placeholder_over_http(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when the row of a refused HTTP call keeps letters, a quote mark, a line break
    or a control character of the scope the call sent: a scope that can be listed reads
    `'…'`, one that cannot reads `(name not shown)`."""
    refused = env.refused_over_http(kind, _NAMES[name_id])
    (row,) = env.rows
    if _refused_for_its_length(_NAMES[name_id], refused):
        return _row_of_a_length_refusal(row, _NAMES[name_id])
    assert refused.status_code == 403
    assert row.args["error_class"] == "PermissionError"
    _, before, after = _REFUSALS[kind]
    _row_holds_a_placeholder(row, name_id, before, after[:2])


@_ALL
@_TOKENS
def test_the_ledger_row_of_a_refused_scope_shows_a_placeholder_over_mcp(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when the row of a refused MCP call keeps letters, a quote mark, a line break
    or a control character of the scope the call sent. A `*` claim is refused by the op
    gate through `/mcp` for a name that can be listed; every other case is the tool call's
    own gate."""
    name = _NAMES[name_id]
    if kind == "star-viewer" and name_id in _LISTED:
        result = env.refused_over_mcp(kind, name)
    else:
        result = env.refused_past_the_screen(kind, name)
    (row,) = env.rows
    code = "VALIDATION_FAILED" if kind == "star-viewer" and name_id in _LISTED else ""
    if _refused_for_its_length(_NAMES[name_id], result, code or "AUTH_INSUFFICIENT"):
        return _row_of_a_length_refusal(row, _NAMES[name_id], code or "AUTH_INSUFFICIENT")
    assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert row.args["error_class"] == "PermissionError"
    _, before, after = _REFUSALS[kind]
    _row_holds_a_placeholder(row, name_id, before, after[:2])


@pytest.mark.parametrize("over", ["http", "mcp"])
@pytest.mark.parametrize("name_id", ["plain", "both-marks", "past-bound"])
def test_the_ledger_row_of_a_capped_claim_shows_a_placeholder(
    env: _Env, over: str, name_id: str
) -> None:
    """Fails when the row of a call refused for a claim capped at its subject's grant
    keeps the scope the call sent: the text holds no quote mark before the scope, so the
    row reads `'…'` where it stood, or `(name not shown)`."""
    name = _NAMES[name_id]
    env.monkeypatch.setattr(authz, "claim_cap", AsyncMock(return_value=0))
    env.carry(_claims(name))
    arguments = {"org": ORG, "namespace": name}
    if over == "http":
        refused = env.wired.post(env.ops["write"], arguments)
        if _refused_for_its_length(_NAMES[name_id], refused):
            return _row_of_a_length_refusal(env.rows[0], name)
        assert refused.status_code == 403
        message = refused.json()["detail"]["message"]
    else:
        result = env.wired.call(env.ops["write"], arguments)
        if _refused_for_its_length(_NAMES[name_id], result, "AUTH_INSUFFICIENT"):
            return _row_of_a_length_refusal(env.rows[0], name, "AUTH_INSUFFICIENT")
        assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
        message = result["structuredContent"]["error"]
    before, after = "the reach of this token on ", " goes no further than the grant held there"
    assert f"{before}{quoted_scope(ORG, name)}{after}" in message
    (row,) = env.rows
    _row_holds_a_placeholder(row, name_id, before, after)


# ------------------------------------------------------------------ the index refusal


@_ALL
def test_an_index_refusal_over_http_names_the_scope_quoted_or_not_shown(
    env: _Env, name_id: str
) -> None:
    """Fails when the 403 of a code op repeats a namespace that cannot be listed, in its
    message or in `detail.namespace`: the field is the namespace as sent when it can be
    listed and is absent otherwise; `reason` and `retry` are as they are."""
    name = _NAMES[name_id]
    env.sign_in("uncovered")
    refused = env.wired.post(env.ops["code"], {"org": ORG, "namespace": name})
    if _refused_for_its_length(_NAMES[name_id], refused):
        assert len(refused.content) < 2_000
        return
    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert detail["reason"] == "NO_REPO_ACCESS" and detail["retry"] is False
    assert f"cannot access {quoted_scope(ORG, name)} " in detail["message"]
    assert _holds_nothing_unseen(detail["message"])
    assert detail["namespace"] == name


@_ALL
def test_an_index_refusal_over_mcp_names_the_scope_quoted_or_not_shown(
    env: _Env, name_id: str
) -> None:
    """Fails when the MCP refusal of a code tool names the index or the namespace to
    request bare, or repeats one that cannot be listed in its text or its `namespace`
    field."""
    name = _NAMES[name_id]
    env.sign_in("uncovered")
    result = env.wired.call(env.ops["code"], {"org": ORG, "namespace": name})
    body, text = result["structuredContent"], result["content"][0]["text"]
    assert body["code"] == "AUTH_INSUFFICIENT"
    assert body["reason"] == "NO_REPO_ACCESS" and body["retry"] is False
    assert f"cannot read the index {quoted_scope(ORG, name)}. " in text
    assert f"request access to {quoted_name(name)} from" in text
    assert text == body["error"] and _holds_nothing_unseen(text)
    if name_id == "long":
        assert text.count(NAME_NOT_SHOWN) == 2 and "namespace" not in body
        assert len(json.dumps(result)) < 2_000
    else:  # past the pair's bound the namespace alone can still be listed
        assert body["namespace"] == name
    if name_id == "line-break":
        assert "cannot read the index 'o/a\\nb'" in text
        assert "request access to 'a\\nb'" in text


# ------------------------------------------------------------------ texts that quote already


@pytest.mark.parametrize("name_id", ["plain", "line-break", "long"])
def test_identity_incomplete_names_the_namespace_within_the_bound(env: _Env, name_id: str) -> None:
    """Fails when the 400 of a call that names a namespace and no org repeats a namespace
    that cannot be listed, or changes a byte of the text for one that can."""
    name = _NAMES[name_id]
    env.sign_in("every-org")
    refused = env.wired.post(env.ops["read"], {"namespace": name})
    if _refused_for_its_length(_NAMES[name_id], refused):
        assert len(refused.content) < 2_000
        return
    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert detail["code"] == "IDENTITY_INCOMPLETE"
    assert detail["message"] == (
        f"test.refusal_read names namespace {name!r} but no org, and the token has no "
        "single org to take it from; put `org` in the request"
    )


@pytest.mark.parametrize("name_id", ["plain", "long"])
def test_a_rate_limit_message_names_the_scope_within_the_bound(env: _Env, name_id: str) -> None:
    """Fails when a rate-limit refusal repeats a namespace or an org that cannot be
    listed, or changes a byte of the text for one that can."""
    name, op = _NAMES[name_id], env.ops["read"]
    shown = NAME_NOT_SHOWN if name_id == "long" else repr(name)
    by_namespace = gates.Target(
        org=ORG, namespace=name, named_namespace=name, register_namespace=name
    )
    by_org = gates.Target(org=name, namespace=None, named_namespace=None, register_namespace=None)
    assert (
        gates.rate_limited_message(op, by_namespace)
        == f"namespace {shown} exceeded test.refusal_read rate limit"
    )
    assert (
        gates.rate_limited_message(op, by_org)
        == f"org {shown} exceeded test.refusal_read rate limit"
    )


# ------------------------------------------------------------------ the history policy


@pytest.mark.parametrize("name_id", ["line-break", "long", "both-marks", "invisible"])
def test_a_policy_refusal_names_the_scope_quoted_or_not_shown(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of a write a history rule blocks names the scope bare or
    repeats one that cannot be listed."""
    name = _NAMES[name_id]
    rule = SimpleNamespace(enabled=True, applies_to=lambda _op: True)
    decision = policy_rules.PolicyDecision(
        decision="deny", determining_rules=["cap"], errors=[], verdicts=[], enforcing_rules=["cap"]
    )

    async def _rules(_org: str, _ns: str, **_k: Any) -> list[Any]:
        return [rule]

    async def _evaluate(*_a: Any, **_k: Any) -> policy_rules.PolicyDecision:
        return decision

    monkeypatch.setattr(policy_gate, "_mode", lambda: "enforce")
    monkeypatch.setattr(policy_gate._policy, "rules_for", _rules)
    monkeypatch.setattr(policy_gate._policy, "evaluate", _evaluate)
    with pytest.raises(policy_gate.PolicyForbiddenError) as refused:
        asyncio.run(
            policy_gate.gate(env.ops["write"], {"org": ORG, "namespace": name}, {}, ch=object())
        )
    message = str(refused.value)
    assert message == f"test.refusal_write denied by policy cap on {quoted_scope(ORG, name)}"
    assert _holds_nothing_unseen(message)
    if name_id == "line-break":
        assert message.endswith("on 'o/a\\nb'")


# ------------------------------------------------------------------ every other gate text

# Each remaining text is raised with a line break, with both quote marks and with a pair
# an answer cannot list, so a text that writes the scope another way fails on one of
# them. The pair that cannot be listed is an org near its byte bound with a namespace
# within its own, which the claims check admits: a namespace that long is refused for its
# length before any of these texts is written.
_LONG_ORG = "x" * (ORG_MAX_BYTES - 8)
_PAIRS = {
    "line-break": (ORG, _NAMES["line-break"]),
    "past-bound": (_LONG_ORG, "team-alpha"),
    "both-marks": (ORG, _NAMES["both-marks"]),
}
_EACH = pytest.mark.parametrize(("org", "name"), list(_PAIRS.values()), ids=list(_PAIRS))


def _raised(check: Any) -> str:
    with pytest.raises(PermissionError) as refused:
        asyncio.run(check)
    assert not isinstance(refused.value, IdentityIncompleteError)
    return str(refused.value)


def _names_the_scope(message: str, before: str, org: str, name: str, after: str) -> None:
    """`message` reads `before`, the scope of `org` and `name` as the rule writes it and
    `after` in a row, and holds nothing a reader cannot see and no part of a pair past
    the bound on listed names."""
    assert not sent_name_refusal("org", org) and not sent_name_refusal("namespace", name)
    assert _holds_nothing_unseen(message)
    assert _holds_no_run_of(message, org, 32) and _holds_no_run_of(message, name, 32)
    assert f"{before}{quoted_scope(org, name)}{after}" in message, message


def _claims(name: str, org: str = ORG) -> AuthInfo:
    """A writer's token whose claim names the namespace."""
    return AuthInfo(
        subject="alice",
        org=org,
        namespaces=(name,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _scoped(name: str, role: str = "viewer", org: str = ORG, **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject="sa:bot",
        org=org,
        namespaces=(name,),
        roles=(),
        is_service_account=True,
        ns_roles=((name, role),),
        **claims,
    )


def _granted(monkeypatch: pytest.MonkeyPatch, role: Role) -> None:
    """The subject holds `role` on every namespace through a live grant."""

    async def _grant(_org: str, _ns: str, _subject: str) -> Role:
        return role

    monkeypatch.setattr(authz, "_lookup_grant", _grant)


@_EACH
def test_a_grant_below_the_role_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the refusal of a grant below the op's role names the scope bare."""
    _granted(monkeypatch, Role.VIEWER)
    token = dataclasses.replace(_token("uncovered"), org=org)
    message = _raised(authz.check_authorized(token, Role.WRITER, org=org, namespace=name))
    _names_the_scope(message, "has VIEWER on ", org, name, " through a grant")


@_EACH
def test_a_delegated_token_below_the_role_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the refusal of a delegated token whose creator's grant is below the op's
    role names the scope bare."""

    async def _creator_stands(*_a: Any, **_k: Any) -> None:
        return None

    async def _viewer(*_a: Any) -> Role:
        return Role.VIEWER

    monkeypatch.setattr(authz, "_creator_grant", _viewer)
    monkeypatch.setattr(authz, "_check_creator", _creator_stands)
    token = AuthInfo(
        subject="sa:bot",
        org=org,
        namespaces=(name,),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="carol",
    )
    message = _raised(authz.check_authorized(token, Role.WRITER, org=org, namespace=name))
    _names_the_scope(message, "holds VIEWER on ", org, name, ", which does not allow")


@_EACH
def test_a_scoped_token_below_the_role_names_the_scope_quoted(
    plane: None, org: str, name: str
) -> None:
    """Fails when the refusal of a scoped token whose own role on the namespace is below
    the op's names the scope bare."""
    token = _scoped(name, org=org)
    message = _raised(authz.check_authorized(token, Role.WRITER, org=org, namespace=name))
    _names_the_scope(message, "WRITER required on ", org, name, "; token grants VIEWER")


@_EACH
def test_a_scoped_token_refused_a_members_write_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the refusal of a member's own write on a repository, to a scoped token
    whose role there is below the op's, names the scope bare."""
    import server.code.domain.index.repos as repos

    entry = SimpleNamespace(org_readable=False, classification="standard")
    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: entry)
    message = _raised(
        authz.check_authorized(
            _scoped(name, org=org), Role.WRITER, org=org, namespace=name, member_write=True
        )
    )
    _names_the_scope(message, "WRITER required on ", org, name, "; token grants VIEWER there.")
    assert "This is a repository namespace" in message


@_EACH
def test_a_scoped_token_outside_its_write_claim_names_the_scope_quoted(
    plane: None, org: str, name: str
) -> None:
    """Fails when the refusal of a scoped token whose write claim leaves the namespace out
    names the scope bare."""
    token = _scoped(name, "writer", org=org, write_namespaces=("elsewhere",))
    message = _raised(authz.check_authorized(token, Role.WRITER, org=org, namespace=name))
    _names_the_scope(message, "WRITER required on ", org, name, "; token grants no write")


@_EACH
def test_a_capped_claim_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the refusal of a claim capped at its subject's grant names the scope
    bare, or holds a quote mark before it."""
    monkeypatch.setattr(authz, "claim_cap", AsyncMock(return_value=0))
    token = _claims(name, org)
    message = _raised(authz.check_authorized(token, Role.WRITER, org=org, namespace=name))
    _names_the_scope(message, "the reach of this token on ", org, name, " goes no further")
    assert message.startswith("the reach of this token on ")


@pytest.mark.parametrize("name_id", ["line-break", "long", "both-marks"])
def test_a_namespace_with_no_org_is_named_alone(plane: None, name_id: str) -> None:
    """Fails when the refusal of a namespace named with no org names a pair: there is no
    org to name, so the text names the namespace alone, quoted or not shown."""
    name = _NAMES[name_id]
    message = _raised(
        authz.check_authorized(_token("uncovered"), Role.VIEWER, org=None, namespace=name)
    )
    if _refused_for_its_length(_NAMES[name_id], message):
        return
    assert message == f"principal 'alice' cannot access {quoted_name(name)}"
    assert "None" not in message and _holds_nothing_unseen(message)


@_EACH
def test_a_collection_refusal_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the collection gate names the collection bare."""
    name = f"{sharing.COLLECTION_PREFIX}{name}"

    async def _no_role(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(sharing, "role", _no_role)
    token = dataclasses.replace(_token("uncovered"), org=org)
    message = _raised(sharing.check(token, Role.VIEWER, org, name))
    _names_the_scope(message, "cannot access the collection ", org, name, "")


@_EACH
def test_a_member_claim_refusal_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch, org: str, name: str
) -> None:
    """Fails when the refusal of a member's write whose claim does not reach the
    repository names the scope bare."""

    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("refused")

    async def _member(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "check_authorized", _refused)
    monkeypatch.setattr(member_writes, "is_member", _member)
    op = dataclasses.replace(
        probe("memory.set", _Named, _Out, AsyncMock()), required_role=Role.WRITER
    )
    token = AuthInfo(
        subject="alice",
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
        write_namespaces=("elsewhere",),
    )
    message = _raised(member_writes.authorize_op(token, op, org=org, namespace=name))
    _names_the_scope(message, "memory.set on ", org, name, ": ")
    assert message.startswith("memory.set on ")


# ------------------------------------------------------------------ the subject

# A token's name is free text, and it stands in the middle of the token's subject.
_BOTH_MARKS_SUBJECT = 'sa:it\'s a "test"-c84b56'
# A Hangul filler and a variation selector, which render as nothing.
_INVISIBLE_SUBJECT = "sa:te\u3164am\ufe0f-c84b56"


def _subject_refusals(monkeypatch: pytest.MonkeyPatch, subject: str) -> dict[str, str]:
    """Each refusal of the role gate and the collection gate that names the token's
    subject, raised for a token under `subject`. The collection gate's text for a token
    its own claim caps names it twice: in its first words and in the grant it asks for."""
    token = dataclasses.replace(_token("uncovered"), subject=subject)
    capped = dataclasses.replace(_token("scoped"), subject=subject)

    async def _no_role(*_a: Any, **_k: Any) -> None:
        return None

    def _role_refusal(role: Role, org: str | None) -> str:
        return _raised(authz.check_authorized(token, role, org=org, namespace="team-alpha"))

    monkeypatch.setattr(sharing, "role", _no_role)
    collection = f"{sharing.COLLECTION_PREFIX}team-alpha"
    texts = {
        "no-org": _role_refusal(Role.VIEWER, None),
        "uncovered": _role_refusal(Role.VIEWER, ORG),
        "collection": _raised(sharing.check(capped, Role.VIEWER, ORG, collection)),
    }
    _granted(monkeypatch, Role.VIEWER)
    texts["grant-below"] = _role_refusal(Role.WRITER, ORG)
    return texts


def _screen_refusal(subject: str) -> str:
    """The MCP namespace screen's refusal of a collection to a token its own claim caps,
    raised for a token under `subject`: it names the subject once, in the grant it asks
    for."""
    capped = dataclasses.replace(_token("scoped"), subject=subject)
    collection = f"{sharing.COLLECTION_PREFIX}team-alpha"
    result = mcp_auth._not_accessible_result("loom_memory_get", capped, collection, org=ORG)
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "NAMESPACE_NOT_ACCESSIBLE"
    return str(result["structuredContent"]["error"])


@pytest.mark.parametrize(
    ("subject", "written"),
    [
        (_BOTH_MARKS_SUBJECT, r"'sa:it\x27s a \x22test\x22-c84b56'"),
        (_INVISIBLE_SUBJECT, r"'sa:te\u3164am\ufe0f-c84b56'"),
    ],
    ids=["both-marks", "invisible"],
)
def test_a_gate_refusal_writes_the_subject_as_one_quoted_name(
    plane: None, monkeypatch: pytest.MonkeyPatch, subject: str, written: str
) -> None:
    """Fails when a refusal of the role gate or the collection gate, or the MCP screen's
    refusal of a collection to a token its claim caps, writes the token's subject bare, or
    with a quote mark or a character that renders as nothing of it as itself: the subject
    stands between single quotes with each such character an escape, so the quote marks
    before the scope pair and the ledger row of the refused call keeps no part of the
    scope. A role refusal's row keeps no part of the subject either."""
    assert quoted_name(subject) == written
    texts = _subject_refusals(monkeypatch, subject)
    kept = {kind: bounded_error(PermissionError(text))[1] for kind, text in texts.items()}
    for kind, text in texts.items():
        assert text.count(written) == (2 if kind == "collection" else 1), text
        assert subject not in text and '"' not in text, text
        assert _holds_nothing_unseen(text)
        assert "team-alpha" not in kept[kind] and '"' not in kept[kind], kept[kind]
    screen = _screen_refusal(subject)
    assert screen.count(written) == 1, screen
    assert subject not in screen and '"' not in screen, screen
    assert _holds_nothing_unseen(screen)
    for kind in ("no-org", "uncovered", "grant-below"):
        for part in ("c84b56", "test", "\\"):
            assert part not in kept[kind], kept[kind]
    assert kept["no-org"] == f"principal {_SPAN} cannot access {_SPAN}"
    assert (
        kept["uncovered"] == f"principal {_SPAN} cannot access {_SPAN} (JWT namespaces + no grant)"
    )
    assert kept["grant-below"].startswith(
        f"principal {_SPAN} has VIEWER on {_SPAN} through a grant"
    )
    assert kept["collection"].startswith(
        f"principal {_SPAN} cannot access the collection {_SPAN}: "
    )


def test_a_gate_refusal_shows_no_subject_that_cannot_be_listed(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refusal of the role gate or the collection gate, or the MCP screen's
    refusal of a collection to a token its claim caps, repeats any part of a subject past
    the bound on listed names: it reads `(name not shown)`."""
    subject = "sa:" + "x" * 5_000
    for kind, text in _subject_refusals(monkeypatch, subject).items():
        assert text.count(NAME_NOT_SHOWN) == (2 if kind == "collection" else 1), text
        assert _holds_no_run_of(text, subject, 32)
        assert len(text) < 2_000
    screen = _screen_refusal(subject)
    assert screen.count(NAME_NOT_SHOWN) == 1, screen
    assert _holds_no_run_of(screen, subject, 32)
    assert len(screen) < 2_000


@pytest.mark.parametrize("subject", ["alice@acme.io", "sa:ci-1a2b3c"])
def test_a_gate_refusal_writes_a_plain_subject_as_it_stands(
    plane: None, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    """Fails when a subject that holds no quote mark, backslash, control character or
    character that renders as nothing is written another way than whole between single
    quotes, or when the words around it differ."""
    texts = _subject_refusals(monkeypatch, subject)
    assert texts["no-org"] == f"principal '{subject}' cannot access 'team-alpha'"
    assert texts["uncovered"] == (
        f"principal '{subject}' cannot access 'o/team-alpha' (JWT namespaces + no grant)"
    )
    assert texts["grant-below"].startswith(
        f"principal '{subject}' has VIEWER on 'o/team-alpha' through a grant, which does not "
        "allow WRITER. "
    )
    assert texts["collection"].startswith(
        f"principal '{subject}' cannot access the collection 'o/col-team-alpha': this token's "
        f"claim must name it, and '{subject}' must hold a grant of at least viewer on it or a "
        "collection above it (directly, through a group or to everyone); "
    )
    assert _screen_refusal(subject) == (
        "collection 'col-team-alpha' is not in your accessible list: this token's claim must "
        f"name it, and '{subject}' must hold a grant of at least viewer on it or a collection "
        "above it (directly, through a group or to everyone)."
    )


# ------------------------------------------------------------------ logs


@pytest.mark.parametrize("name_id", ["long", "line-break", "control"])
def test_no_log_line_holds_a_refused_scope(
    env: _Env, caplog: pytest.LogCaptureFixture, name_id: str
) -> None:
    """Fails when a refusal logs the scope a request sent: at DEBUG no record of either
    transport holds 16 characters in a row of the name."""
    name = _NAMES[name_id]
    marked = name if len(name) >= 16 else f"{name}-refused-scope-canary"
    status = 422 if name_id in _UNSENT else 403  # refused for its length, or by the role gate
    with caplog.at_level(logging.DEBUG):
        for kind in sorted(_REFUSALS):
            assert env.refused_over_http(kind, marked).status_code == status
        assert env.refused_past_the_screen("star-viewer", marked)["isError"] is True
        assert env.refused_over_mcp("star-viewer", marked)["isError"] is True
    assert caplog.records
    for record in caplog.records:
        assert marked[:16] not in record.getMessage(), record.name
        assert "refused-scope-canary" not in record.getMessage(), record.name


@pytest.mark.parametrize("name_id", ["past-bound", "control", "both-marks"])
def test_a_failed_grants_read_logs_the_scope_as_a_refusal_names_it(
    env: _Env, caplog: pytest.LogCaptureFixture, name_id: str
) -> None:
    """Fails when the warning of a grants read that failed names the scope the request
    sent another way than a refusal does: quoted and escaped, or `(name not shown)`."""
    import server.auth.aliases as aliases
    import server.auth.service_accounts as service_accounts

    async def _alone(_org: str, subject: str, **_k: Any) -> list[str]:
        return [subject]

    name = _NAMES[name_id]
    env.monkeypatch.setattr(authz, "_lookup_grant", _LOOKUP_GRANT)
    env.monkeypatch.setattr(authz, "read_grant_role", AsyncMock(side_effect=RuntimeError("down")))
    env.monkeypatch.setattr(aliases, "subject_aliases", _alone)
    env.monkeypatch.setattr(service_accounts, "inheriting_creator", AsyncMock(return_value=None))
    with caplog.at_level(logging.DEBUG):
        refused = env.refused_over_http("uncovered", name)
    lines = [r.getMessage() for r in caplog.records if "lookup failed" in r.getMessage()]
    if _refused_for_its_length(_NAMES[name_id], refused):
        assert lines == []  # refused before a grant is read by the name
        return
    assert refused.status_code == 403 and lines
    for line in lines:
        assert line.startswith(f"namespace_grants lookup failed for {quoted_scope(ORG, name)}, ")
        assert _holds_nothing_unseen(line)
    for record in caplog.records:
        assert _holds_no_run_of(record.getMessage(), name, 16), record.name
