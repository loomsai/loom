"""Who made a code call (`server/code/app/call_identity.py`): each field of the identity a
code trace row carries comes from its first rule that holds, in the order below."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from typing import Any

import pytest

from server.auth import aliases
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app.call_identity import CallIdentity, code_call_identity, own_actor_spellings
from server.observability import invocation
from server.observability.consumer import UI_CONSUMER, set_current_consumer
from server.operations.base import Role


def _auth(subject: str, *, service: bool = False) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("team",),
        roles=(Role.VIEWER,),
        is_service_account=service,
    )


def _identity(
    declared: dict[str, str] | None = None,
    *,
    consumer: str = "",
    auth: AuthInfo | None = None,
    **body: str,
) -> CallIdentity:
    """The identity under `declared` values, a consumer and a token, in a context of its
    own so nothing leaks into the next case."""

    def run() -> CallIdentity:
        set_current_auth(auth)
        set_current_consumer(consumer)
        with invocation.bind(declared or {}):
            return code_call_identity(**body)

    return contextvars.copy_context().run(run)


def _in_context[T](fn: Callable[[], T]) -> T:
    return contextvars.copy_context().run(fn)


# ---- client: one case per rule, in order


def test_a_body_client_wins_over_everything():
    declared = {"client": "codex", "origin": "hook", "transport": "mcp"}
    got = _identity(declared, consumer=UI_CONSUMER, body_client="cursor")
    assert got.client == "cursor"


def test_a_body_client_outside_the_ids_falls_through():
    assert _identity({"client": "codex"}, body_client="vim").client == "codex"


def test_a_declared_client_comes_next():
    declared = {"client": "gemini", "origin": "hook", "transport": "mcp"}
    assert _identity(declared, consumer=UI_CONSUMER).client == "gemini"


def test_a_client_is_read_in_any_letter_case():
    # `X-Loom-Client: Codex` names Codex here as it does for the instruction-file filter.
    assert _identity(invocation.from_headers({"x-loom-client": "Codex"})).client == "codex"
    assert _identity({"client": "codex"}, body_client="Cursor").client == "cursor"


def test_a_declared_value_outside_the_ids_is_not_a_client():
    assert _identity({"client": "vim", "transport": "mcp"}).client == "mcp"


def test_a_hook_that_names_no_client_is_unknown():
    assert _identity({"origin": "hook", "transport": "mcp"}).client == "unknown"


def test_an_mcp_call_that_names_no_client_is_mcp():
    assert _identity({"origin": "tool", "transport": "mcp"}, consumer=UI_CONSUMER).client == "mcp"


def test_the_dashboard_consumer_is_the_dashboard():
    assert _identity({"transport": "http"}, consumer=UI_CONSUMER).client == "dashboard"


def test_anything_else_is_the_sdk():
    assert _identity({"transport": "http"}).client == "sdk"
    assert _identity().client == "sdk"


# ---- session


def test_a_well_formed_body_session_wins():
    got = _identity({"conversation_id": "declared"}, body_session="sess-1:a.b")
    assert got.session_id == "sess-1:a.b"


@pytest.mark.parametrize("bad", ["", "has space", "x" * 129, "line\nbreak"])
def test_a_malformed_body_session_falls_back_to_the_declared_conversation(bad: str):
    assert _identity({"conversation_id": "declared"}, body_session=bad).session_id == "declared"


def test_no_session_anywhere_is_a_dash():
    assert _identity(body_session="no spaces allowed").session_id == "-"


# ---- actor


def test_the_actor_is_the_folded_token_principal_and_nothing_else():
    got = _identity(
        {"client": "codex", "conversation_id": "c"},
        auth=_auth("Kim.Lee@Example.COM"),
        body_client="claude-code",
        body_session="s",
    )
    assert got.actor == "human:kim.lee@example.com"
    assert _identity(auth=_auth("Bot", service=True)).actor == "process:bot"
    assert _identity().actor == "-"


# ---- origin


def test_the_origin_defaults_to_unknown():
    assert _identity().origin == "unknown"
    assert _identity(invocation.parse({})).origin == "unknown"
    assert _identity(invocation.parse({"origin": "hook"})).origin == "hook"


def test_a_worker_binding_gives_the_worker_origin():
    assert _identity({"origin": "worker", "caller_type": "worker"}).origin == "worker"
    assert invocation.parse({"origin": "worker"})["origin"] == "unknown", "only the server binds it"


# ---- own_actor_spellings


def _spellings(auth: AuthInfo | None) -> list[str]:
    def run() -> list[str]:
        set_current_auth(auth)
        return asyncio.run(own_actor_spellings("acme"))

    return _in_context(run)


def test_own_actor_spellings_folds_and_sorts_the_alias_spellings(monkeypatch):
    async def tied(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject, "KLee", "Kim@Example.com"]

    monkeypatch.setattr(aliases, "subject_aliases", tied)
    assert _spellings(_auth("Kim")) == ["human:kim", "human:kim@example.com", "human:klee"]


def test_own_actor_spellings_is_empty_with_no_auth():
    assert _spellings(None) == []


def test_a_failed_alias_read_narrows_to_the_subject(monkeypatch):
    async def broken(org: str, subject: str, ch: Any) -> list[str]:
        raise RuntimeError("directory down")

    monkeypatch.setattr(aliases, "read_aliases", broken)
    assert _spellings(_auth("Unread.Subject.CI")) == ["human:unread.subject.ci"]
