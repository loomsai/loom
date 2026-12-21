"""The MCP screen leaves an argument nested too deep to the refusal that names it.

Dispatch refuses an argument nested more than `MAX_NESTING` deep by name before
validation (`arg_check.named_argument_error`), as HTTP does before its gates. A namespace
nested that deep is no name: the screen does not refuse it as one it cannot list, while a
string namespace of the same text still is, and so is a namespace the caller cannot read
beside another argument nested that deep.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.auth.jwt import AuthInfo
from server.core.nesting import MAX_NESTING
from server.operations.base import Role
from server.transport.mcp_auth import _screen_tool_call


def _nested(depth: int) -> Any:
    value: Any = "x"
    for _ in range(depth):
        value = [value]
    return value


def _call(namespace: Any, value: Any = "v") -> dict[str, Any]:
    arguments = {"namespace": namespace, "memory_key": "k", "value": value}
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_memory_set", "arguments": arguments},
    }


def _member() -> AuthInfo:
    return AuthInfo(
        subject="bob",
        org="acme",
        namespaces=("personal-bob",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def test_a_namespace_nested_too_deep_is_left_to_the_refusal_that_names_it() -> None:
    for depth in (MAX_NESTING + 1, 1_000):
        assert asyncio.run(_screen_tool_call(_call(_nested(depth)), _member())) is None


def test_a_string_namespace_that_cannot_be_listed_is_still_refused() -> None:
    out = asyncio.run(_screen_tool_call(_call(str(_nested(1_000))), _member()))
    assert out is not None
    assert out["result"]["structuredContent"]["code"] == "NAMESPACE_NOT_ACCESSIBLE"


def test_another_argument_nested_too_deep_leaves_the_namespace_screened() -> None:
    """Dispatch may rewrite an argument other than the namespace before its check, so
    only a namespace nested too deep is left to it."""
    out = asyncio.run(_screen_tool_call(_call("elsewhere", _nested(1_000)), _member()))
    assert out is not None
    assert out["result"]["structuredContent"]["code"] == "NAMESPACE_NOT_ACCESSIBLE"
