"""A POST to `/v1/<name>` that names no operation answers a coded 404 with the closest
operations, as `loom_op` does over MCP, not a bare `Not Found`."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from server.core.errors import register_exception_handler
from server.transport import http


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handler(app)
    http.attach(app)

    @app.post("/v1/me/thing")
    async def thing() -> None:
        raise HTTPException(status_code=404, detail="no such thing")

    return TestClient(app, raise_server_exceptions=False)


def test_an_unknown_op_names_the_closest_ones() -> None:
    """Fails when a POST naming no op answers a bare 404, or names other ops than the
    closest, or no code an SDK or agent can branch on."""
    client = _client()
    response = client.post("/v1/memory.serch", json={})
    assert response.status_code == 404, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "UNKNOWN_OP" and detail["category"] == "input"
    assert detail["did_you_mean"][0] == "memory.search"
    assert detail["message"] == "no operation 'memory.serch'; GET /v1/operations lists them"
    assert "run.get" in client.post("/v1/run.start").json()["detail"]["did_you_mean"]
    assert client.post("/v1/zzzzqqqq", json={}).json()["detail"]["did_you_mean"] == []


def test_any_other_404_is_answered_as_before() -> None:
    """Fails when a 404 a route raised, a GET that matches no route or a path of more
    than one segment is answered as an unknown op."""
    client = _client()
    raised = client.post("/v1/me/thing", json={})
    assert (raised.status_code, raised.json()) == (404, {"detail": "no such thing"})
    for response in (client.get("/v1/run.start"), client.post("/v1/me/run.start", json={})):
        assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})
