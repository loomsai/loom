"""A deployment for unit tests of the `loom skill` commands: an `httpx` handler that
serves the skill ops through their handlers, over the in-memory `loom.skills` of
`tests/unit/skill_store.py`.

    @pytest.fixture
    def server(monkeypatch, tmp_path):
        return wired(monkeypatch, tmp_path)

`wired` points the command line at the stand-in: every request `cli.main` sends is
answered by `Server`, as the writer `ALICE` of the namespace `team`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillDeleteInput,
    SkillGetInput,
    SkillListInput,
    SkillSaveInput,
)
from server.identity.app.skill_delete import handle_skill_delete
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check, handle_skill_get, handle_skill_list
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal
from tests.unit.skill_store import Skills

HANDLERS = {
    "skill.check": (SkillCheckInput, handle_skill_check),
    "skill.list": (SkillListInput, handle_skill_list),
    "skill.get": (SkillGetInput, handle_skill_get),
    "skill.save": (SkillSaveInput, handle_skill_save),
    "skill.delete": (SkillDeleteInput, handle_skill_delete),
}
ALICE = principal(
    "writer", org="dev", namespaces=("team",), subject="alice@example.com", service_account=False
)


class Server:
    """A deployment that serves the skill ops to a writer of the namespace `team`."""

    def __init__(self, store: Skills) -> None:
        self.store = store
        self.serves = set(HANDLERS)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # The HTTP status an op answers in place of its handler's answer.
        self.fails: dict[str, int] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            ops = [{"name": n, "required_role": "VIEWER"} for n in sorted(self.serves)]
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        self.calls.append((op, body))
        if op in self.fails:
            return httpx.Response(self.fails[op], json={"detail": "unavailable"})
        model, handler = HANDLERS[op]
        with acting_as(ALICE):
            answer = await handler(model(**body))
        return httpx.Response(200, content=answer.model_dump_json())

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Server:
    """A `Server` over a fresh store, answering every request the command line sends."""
    wire = Server(skill_store.install(monkeypatch))
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire
