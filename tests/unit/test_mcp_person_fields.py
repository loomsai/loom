"""The fields only a person gives, over MCP: a call that sends one is refused with
OP_NOT_ON_MCP before its handler runs, naming the first such field, and the refusal names
where a person gives it, a command naming its namespace and source in full."""

from __future__ import annotations

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call, mcp_op

ORG = "acme"
NS = "team"
CHANNEL = "C0123ABCD"


def test_a_channel_confirmation_is_refused_over_mcp_and_names_where_a_person_confirms() -> None:
    """Fails when an agent's confirmation is not refused before the handler, the refusal
    names `members_notified` first, or its text does not name the dashboard list and the
    command."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    given = op.input_model(
        org=ORG, namespace=NS, name="chat", confirm_channels=[CHANNEL], members_notified=True
    )

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert shown["code"] == "OP_NOT_ON_MCP"
    assert shown["fields"][0] == "confirm_channels"
    assert "Channels waiting for their notice" in shown["instead"]
    assert "--confirm-channel" in shown["instead"]
    assert (
        mcp_op.person_field_refusal(op.name, ("confirm_channels",))["instead"] == (shown["instead"])
    )


@pytest.mark.parametrize("field", sorted(mcp_op._PERSON_FIELD_INSTEAD))
def test_every_source_command_a_refusal_names_takes_the_namespace_and_the_source(
    field: str,
) -> None:
    """A command without `--namespace` acts on the default namespace's source of that name,
    or none: the person runs what the text says."""
    instead = mcp_op._PERSON_FIELD_INSTEAD[field]
    if "loom knowledge source" in instead:
        assert "--namespace <ns>" in instead and "--name <source>" in instead, field
