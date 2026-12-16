"""The agent-use operations: `code.hook_events`, the code hook's post of what it
checked; `code.agent_use`, the report of how coding agents used the code index;
`code.agent_sessions`, the sessions behind it the caller may see; and
`code.session_timeline`, one such session's steps in order.

The three reads are org-level: their handler resolves the caller's code reach and scopes
every statement to it, so the transport checks the role alone (`skip_namespace_authz`)
and gates a scoped token on its best namespace role (`deployment_scoped`)."""

from __future__ import annotations

from server.code.api.models_agent_use import (
    CodeAgentSessionsInput,
    CodeAgentSessionsOutput,
    CodeAgentUseInput,
    CodeAgentUseOutput,
    CodeSessionTimelineInput,
    CodeSessionTimelineOutput,
)
from server.code.api.models_hook_events import CodeHookEventsInput, CodeHookEventsOutput
from server.code.app.agent_use import handle_code_agent_sessions, handle_code_agent_use
from server.code.app.hook_events import handle_code_hook_events
from server.code.app.session_timeline import handle_code_session_timeline
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    # The code hook's own post: a viewer of the repository records what its hook checked.
    Operation(
        name="code.hook_events",
        session_content=True,
        input_model=CodeHookEventsInput,
        output_model=CodeHookEventsOutput,
        handler=handle_code_hook_events,
        idempotent=True,
        required_role=Role.VIEWER,
        writes=True,
    ),
    Operation(
        name="code.agent_use",
        input_model=CodeAgentUseInput,
        output_model=CodeAgentUseOutput,
        handler=handle_code_agent_use,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
    Operation(
        name="code.agent_sessions",
        input_model=CodeAgentSessionsInput,
        output_model=CodeAgentSessionsOutput,
        handler=handle_code_agent_sessions,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
    Operation(
        name="code.session_timeline",
        input_model=CodeSessionTimelineInput,
        output_model=CodeSessionTimelineOutput,
        handler=handle_code_session_timeline,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
]
