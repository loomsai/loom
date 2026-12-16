"""The command line's inspection commands are an inspector, as the dashboard and the
assistant are.

`loom skill show` and `loom skill diff` name the consumer `loom-cli-inspect`. A report
that leaves inspectors out of what it counts as use reads `INSPECTOR_CONSUMERS`, so
these tests fail when the command line's consumer is not a member, when the SDK's
constant is not the server's, when the namespace audit's summary counts such a read as
use, or when a token's own `consumer` claim is replaced by the field. The summary's
sentence is checked in `test_namespace_audit.py`.
"""

from __future__ import annotations

from typing import Any

import pytest
from loom import cli_skill

from server.identity.api.models_namespace_catalog import NamespaceAuditInput
from server.identity.app import namespace_audit as na
from server.observability import consumer
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import principal


def test_the_command_line_inspector_is_the_third_inspector() -> None:
    assert consumer.CLI_INSPECT_CONSUMER == cli_skill.INSPECT_CONSUMER == "loom-cli-inspect"
    assert consumer.INSPECTOR_CONSUMERS == ("loom-ui", "loom-assistant", "loom-cli-inspect")
    assert len(consumer.CLI_INSPECT_CONSUMER) <= consumer.CONSUMER_MAX_CHARS


def test_a_tokens_consumer_claim_outranks_the_field() -> None:
    """A token minted with a bound `consumer` keeps that name whatever the request
    sends, so the looks of such a token stay counted."""
    sent = {"consumer": consumer.CLI_INSPECT_CONSUMER}
    bound = principal("viewer", consumer="deploy-bot")
    assert consumer.resolve_consumer_and_source(sent, bound) == (
        "deploy-bot",
        consumer.SOURCE_CLAIMED,
    )
    assert consumer.resolve_consumer_and_source(sent, principal("viewer")) == (
        consumer.CLI_INSPECT_CONSUMER,
        consumer.SOURCE_SELF_REPORTED,
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_inspector_consumers() -> None:
    """Fails when the namespace audit's summary counts a read by the command line's
    inspection commands as use of the namespace."""

    def call(operation: str, named: str) -> str:
        return (
            "INSERT INTO loom.agent_events (org, namespace, agent, operation, consumer, ts) "
            f"VALUES ('o', 'ns', 'bot', '{operation}', '{named}', now())"
        )

    rows = [
        call("memory.get", ""),
        call("memory.get", consumer.CLI_INSPECT_CONSUMER),
        call("memory.search", consumer.CLI_INSPECT_CONSUMER),
        # A name close to the inspector's is another consumer, and counts.
        call("memory.search", "loom-cli"),
    ]

    class _Local:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            # The ledger summary also reads which keys are procedures (loom.memory).
            return run(
                [
                    "SET enable_quantized_codec = 1",
                    ddl("memory"),
                    ddl("agent_events"),
                    ddl("agent_events_private"),
                    *rows,
                ],
                sql,
                params,
            )

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            found = await self.query_all(sql, params)
            return found[0] if found else None

    audit = na.new_audit(NamespaceAuditInput(org="o", namespace="ns"), ch=_Local())
    await audit.summary_ledger()
    s = audit.summary
    assert (s.gets, s.searches, s.inspector_calls, s.ledger_calls) == (1, 1, 2, 2)
