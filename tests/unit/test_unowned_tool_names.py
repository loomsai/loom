"""The skill handler's tool names are the transport's.

`skill.check` reports `loom_op` and `loom_activate` as known tools, and reads the
arguments of an example call written as `loom_op {op: ..., arguments: {...}}`. Its
modules sit below `server.transport` and may not import it, so they hold the names as
literals; a rename in the transport that they missed would report a listed tool as
unknown and leave that form of an example call unread.
"""

from __future__ import annotations

from server.identity.app.skills import UNOWNED_TOOLS
from server.identity.domain import skill_arguments
from server.transport import mcp_config, mcp_op


def test_the_handlers_literals_are_the_transports_tool_names() -> None:
    assert UNOWNED_TOOLS == (mcp_op.LOOM_OP_TOOL_NAME, mcp_config._LOOM_ACTIVATE_TOOL_NAME)
    assert skill_arguments._ENVELOPE_TOOL == mcp_op.LOOM_OP_TOOL_NAME
