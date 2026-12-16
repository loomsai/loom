"""`CodeClient.why` sends the range, the end line defaulting to the start, and the
repository, commit and namespace only when given: the server defaults them.
`CodeClient.catch_up` sends its one scope and the rest only when it differs from the
server's default, and `remember` only when asked."""

from __future__ import annotations

from typing import Any

import pytest
from loom.code import CodeClient


class _Transport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, op_path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        self.calls.append((op_path, payload))
        return {"verdict": "unknown"}


class _Agent:
    def __init__(self) -> None:
        self.transport = _Transport()


@pytest.mark.asyncio
async def test_why_sends_the_range_and_only_the_fields_given() -> None:
    agent = _Agent()
    code = CodeClient(agent)  # type: ignore[arg-type]
    await code.why("src/a.py", 10)
    await code.why(
        "src/a.py", 10, 14, repo="acme/api", at_commit="abc1234", limit_prs=5, namespace="code-x"
    )
    (op, bare), (_, full) = agent.transport.calls
    assert op == "/v1/code.why"
    assert bare == {"path": "src/a.py", "start_line": 10, "end_line": 10, "limit_prs": 3}
    assert full == {
        "path": "src/a.py",
        "start_line": 10,
        "end_line": 14,
        "limit_prs": 5,
        "repo": "acme/api",
        "at_commit": "abc1234",
        "namespace": "code-x",
    }


@pytest.mark.asyncio
async def test_catch_up_sends_one_scope_and_remember_only_when_asked() -> None:
    agent = _Agent()
    code = CodeClient(agent)  # type: ignore[arg-type]
    await code.catch_up(prefix="src/")
    await code.catch_up(
        path="src/a.py",
        repo="acme/api",
        since="2026-12-01",
        until="2026-12-10",
        remember=True,
        limit=20,
        namespace="code-x",
    )
    (op, bare), (_, full) = agent.transport.calls
    assert op == "/v1/code.catch_up"
    assert bare == {"prefix": "src/", "limit": 100}
    assert full == {
        "path": "src/a.py",
        "limit": 20,
        "repo": "acme/api",
        "until": "2026-12-10",
        "namespace": "code-x",
        "since": "2026-12-01",
        "remember": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes", [{}, {"path": "a.py", "symbol": "f"}])
async def test_catch_up_refuses_anything_but_one_scope(scopes: dict[str, str]) -> None:
    agent = _Agent()
    with pytest.raises(ValueError, match="exactly one"):
        await CodeClient(agent).catch_up(**scopes)  # type: ignore[arg-type]
    assert agent.transport.calls == []
