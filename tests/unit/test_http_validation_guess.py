"""A read refused by validation over HTTP names the field an unknown key meant, as a
served read and a refused write do."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core.listed_names import quoted_name
from server.settings import settings


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    import server.transport.http as http

    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    app = FastAPI()
    http.attach(app)
    return TestClient(app, raise_server_exceptions=False)


def test_a_refused_read_names_the_field_a_key_meant(client: TestClient) -> None:
    """Fails when `memory.get` with `key` answers only that `memory_key` is required."""
    r = client.post("/v1/memory.get", json={"org": "o", "namespace": "n", "key": "k"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert detail["message"] == "Input validation failed; did you mean 'memory_key' for 'key'?"
    assert detail["did_you_mean"] == {"key": "memory_key"}
    assert detail["ignored_args"] == ["key"]
    assert detail["errors"][0]["loc"] == ["memory_key"]


@pytest.mark.parametrize(
    ("key", "written"),
    [
        ("memory_ke\u3164y", "'memory_ke\\u3164y'"),
        ("memory_ke'y", "'memory_ke\\x27y'"),
        ("memory_key_" + "'" * 600, "(name not shown)"),
    ],
    ids=["a-character-that-renders-as-nothing", "a-quote-mark", "too-long-to-quote"],
)
def test_a_refused_read_names_an_unknown_key_as_a_quoted_name(
    client: TestClient, key: str, written: str
) -> None:
    """Fails when the clause writes an unknown key that holds a quote mark or a character
    that renders as nothing as it is, holds one whose quoted form is past the bound on a
    listed name, or when `ignored_args` or `did_you_mean` stops holding the key as sent."""
    r = client.post("/v1/memory.get", json={"org": "o", "namespace": "n", key: "k"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert written == quoted_name(key)
    assert detail["message"] == f"Input validation failed; did you mean 'memory_key' for {written}?"
    assert detail["did_you_mean"] == {key: "memory_key"}
    assert detail["ignored_args"] == [key]


def test_a_refusal_with_no_unknown_key_is_unchanged(client: TestClient) -> None:
    """Fails when a body with no unknown key gains a guess or an empty list."""
    r = client.post("/v1/memory.get", json={"org": "o", "namespace": "n"})
    detail = r.json()["detail"]
    assert detail["message"] == "Input validation failed"
    assert "did_you_mean" not in detail and "ignored_args" not in detail
