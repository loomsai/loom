"""The identity world's directory answers the trust, owners, writers and aliases it was
given and records each read, and fails its reads when told; the `directory` fixture puts
it behind the configured headers with no request bound; `request_as` binds a token's
request; an embedding stub is a row of acme."""

from __future__ import annotations

import pytest

from server.auth.context import current_auth_var
from server.observability import genai
from server.settings import settings
from tests.unit.identity_world import (
    AGENT,
    AGENT_NS,
    HEADERS,
    IdentityDirectory,
    embedding_stub,
    request_as,
)
from tests.unit.identity_world import directory as directory  # the fixture


async def test_the_directory_answers_what_it_was_given_and_records_each_read() -> None:
    d = IdentityDirectory()
    claims = {"tenant_id": "t1", "org_id": "o9", "agent_id": "*"}
    assert await d.machine("cell-t1") == {"name": "cell-t1", "claims": claims}
    assert await d.machine("cell-t2") is None
    assert await d.owner(None, "acme", AGENT_NS) == AGENT
    assert await d.aliases("acme", "sso-alice") == ["sso-alice", "alice@example.com"]
    assert d.reads == [
        ("trust", "cell-t1"),
        ("trust", "cell-t2"),
        ("owner", AGENT_NS),
        ("aliases", "sso-alice"),
    ]
    d.writers[("acme", AGENT_NS, "a", "u1", "-", "k1")] = "process:x"
    head = {"agent": "a", "user_id": "u1", "session_id": "-", "actor": "process:x"}
    assert await d.actors_by_key("acme", [(AGENT_NS, "k1")], scope=None) == {
        (AGENT_NS, "k1"): [head]
    }
    d.failing = True
    with pytest.raises(ConnectionError):
        await d.machine("cell-t1")
    with pytest.raises(ConnectionError):
        await d.owner(None, "acme", AGENT_NS)


def test_the_fixture_configures_the_headers_and_request_as_binds_a_token(directory) -> None:
    assert settings.inference_identity_headers_json == HEADERS
    assert current_auth_var.get() is None and genai.admitted_org() == ""
    request_as("sso-alice", service=False, namespace="ns", user_id="end-user-1")
    auth = current_auth_var.get()
    assert auth is not None
    assert (auth.subject, auth.org, auth.namespaces, auth.is_service_account) == (
        "sso-alice",
        "acme",
        ("ns",),
        False,
    )
    assert genai.admitted_org() == "acme"


def test_an_embedding_stub_is_a_row_of_acme() -> None:
    assert embedding_stub("ns", "k1", "text") == {
        "org": "acme",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": "k1",
        "content_excerpt": "text",
    }
