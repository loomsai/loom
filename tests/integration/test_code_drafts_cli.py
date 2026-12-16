"""The review commands a code draft's requester is given, run against Loom in process:
the SDK's transport hands each call to the op's handler on the test's event loop, as
the person who asked for the draft. `loom docs diff` shows the new document's whole text
added under a byline that names Loom, and `loom docs publish` creates it at revision 1."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration.test_code_drafts import (  # noqa: E402
    ORG,
    PERSON,
    URI,
    _draft,
    _get,
    _text,
    acting,
)
from tests.integration.test_code_drafts import signed_in as signed_in  # noqa: E402

pytestmark = pytest.mark.asyncio

Run = Callable[..., Awaitable[tuple[int, str, str]]]


async def _dispatch(op: str, body: dict[str, Any], namespace: str) -> tuple[int, Any]:
    """The op's handler on `body` as the transport calls it: the fields the op takes, as
    the person over HTTP; (status, answer)."""
    from fastapi import HTTPException

    from server.operations.registry import OPERATIONS_BY_NAME

    spec = OPERATIONS_BY_NAME[op]
    fields = {k: v for k, v in body.items() if k in spec.input_model.model_fields}
    with acting(PERSON, namespace):
        try:
            out = await spec.handler(spec.input_model.model_validate({**fields, "org": ORG}))
        except HTTPException as e:
            return e.status_code, {"detail": e.detail}
    return 200, out.model_dump(mode="json")


@pytest.fixture
async def namespace(signed_in: None) -> str:
    return f"docs-{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def loom(
    namespace: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> Run:
    """Runs `loom docs <argv>` in a thread at a terminal whose person answers yes, its
    calls answered on this loop; its exit code, standard output and standard error."""
    from loom import cli

    loop = asyncio.get_running_loop()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "in-process")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr("loom.cli_docs.on_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def answer(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        done = asyncio.run_coroutine_threadsafe(_dispatch(op, body, namespace), loop)
        status, payload = done.result(timeout=300)
        return httpx.Response(status, json=payload)

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(answer)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)

    async def run(*argv: str) -> tuple[int, str, str]:
        monkeypatch.chdir(tmp_path)
        capsys.readouterr()
        code = await asyncio.to_thread(cli.main, ["docs", *argv, "--org", ORG], "loom")
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return run


async def test_the_printed_review_and_publish_commands_run(namespace: str, loom: Run) -> None:
    """AC 6: the diff names Loom and the requester and adds every line of the text; the
    publish creates the document at revision 1."""
    with acting(PERSON, namespace):
        held = await _draft(namespace, _text())
    short = held.draft_id[:8]
    address = f"knowledge:{namespace}/{URI}"

    code, out, err = await loom("diff", short, "--uri", address)
    assert code == 0, err
    assert f"Drafted from code by Loom at {PERSON}'s request against" in out
    added = [ln for ln in out.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    assert added == [f"+{ln}" for ln in _text().splitlines()]

    code, out, err = await loom("publish", short, "--uri", address)
    assert code == 0, err
    assert f"published draft {short} of {URI} as revision 1" in out
    with acting(PERSON, namespace):
        live = await _get(namespace)
    assert (live.found, live.revision) == (True, 1)
