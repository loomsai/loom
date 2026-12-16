"""A `loom_search` names the namespace MCP dropped from it.

Over MCP the screen takes a `namespace` argument off a `loom_search` call
(`server.transport.mcp_auth._screen_tool_call`): the search reads the caller's home
and own memory namespaces. The answer says so in `ignored_args`, merged with the keys
`search.query` has no field for, so an agent that named a namespace does not believe it
searched there. The search itself is unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.unit.test_loom_search_mcp_render import _make_harness, _principal

# The caller's home namespace, which the harness's fan-out [team, alice] leads with.
HOME = "alice"


def _searches(
    monkeypatch: pytest.MonkeyPatch, *calls: dict[str, Any]
) -> list[tuple[dict[str, Any], str]]:
    """Each call as the endpoint routes it, one after another in one task as a batch runs
    them: the screen, then the tool call. Returns each call's result and the namespace its
    search addressed."""
    import server.transport.mcp_call as mcp_call
    from server.transport.mcp_auth import _screen_tool_call

    _, state = _make_harness(monkeypatch)
    auth = _principal()

    async def _routed() -> list[dict[str, Any]]:
        results = []
        for arguments in calls:
            params = {"name": "loom_search", "arguments": dict(arguments)}
            req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            assert await _screen_tool_call(req, auth) is None
            answer = await mcp_call._call_tool(
                1, params, auth=auth, client_name="claude-code", mcp_session_id="s1"
            )
            results.append(answer["result"])
        return results

    results = asyncio.run(_routed())
    return [(r, asked["namespace"]) for r, asked in zip(results, state["asked"], strict=True)]


def test_a_named_namespace_is_ignored_args_and_the_home_is_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [(result, searched)] = _searches(monkeypatch, {"query": "q", "namespace": "other"})
    assert searched == HOME
    assert result["structuredContent"]["ignored_args"] == ["namespace"]
    assert "did_you_mean" not in result["structuredContent"]
    # A client served the text alone reads it too.
    assert "\nIgnored arguments: namespace." in result["content"][0]["text"]


def test_the_namespace_comes_first_among_the_keys_the_op_has_no_field_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [(result, searched)] = _searches(
        monkeypatch, {"query": "q", "namespace": "other", "limit": 3, "colour": "red"}
    )
    assert searched == HOME
    structured = result["structuredContent"]
    assert structured["ignored_args"] == ["namespace", "colour", "limit"]
    assert structured["did_you_mean"] == {"limit": "top_k"}
    assert "\nIgnored arguments: namespace, colour, limit." in result["content"][0]["text"]


@pytest.mark.parametrize("namespace", [None, "", "-", "  "])
def test_a_call_naming_no_namespace_reports_none(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """A blank or "-" namespace names none (`present`), so nothing was dropped."""
    arguments: dict[str, Any] = {"query": "q"}
    if namespace is not None:
        arguments["namespace"] = namespace
    [(result, searched)] = _searches(monkeypatch, arguments)
    assert searched == HOME
    assert "ignored_args" not in result["structuredContent"]
    assert "Ignored arguments" not in result["content"][0]["text"]


def test_the_next_call_of_a_batch_does_not_inherit_the_dropped_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (first, _), (second, searched) = _searches(
        monkeypatch, {"query": "q", "namespace": "other"}, {"query": "q"}
    )
    assert first["structuredContent"]["ignored_args"] == ["namespace"]
    assert searched == HOME
    assert "ignored_args" not in second["structuredContent"]
