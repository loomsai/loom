"""A generic SDK call reads every agent's rows where the op's `agent` defaults to them.

`memory.search` reads `agent` as an author filter: an `Agent`'s own name there would answer
only the rows it wrote, while its `memory.search` helper and the server's default read them
all. `Agent.call`, and `agent.client` and `loom call` through it, send "*" there unless the
caller names an agent."""

from __future__ import annotations

from typing import Any

from loom import Agent
from loom.ops import OPS


class _Transport:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    async def post(self, op_path: str, payload: dict[str, Any], *args: Any, **kw: Any) -> Any:
        self.payloads.append(payload)
        return {"results": []}

    async def aclose(self) -> None:
        return None

    def token_claims(self) -> None:
        return None


def _agent() -> tuple[Agent, _Transport]:
    agent = Agent("acme", "team", "reader-bot", base_url="http://x", api_key="k")
    sent = _Transport()
    agent.transport = sent  # type: ignore[assignment]
    return agent, sent


async def test_a_generic_read_is_not_narrowed_to_the_callers_own_rows() -> None:
    agent, sent = _agent()
    await agent.call("memory.search", {"query": "on-call lead"})
    await agent.client.memory.ask({"query": "on-call lead"})
    await agent.call("memory.search", {"query": "q"}, agent_id="writer-bot")
    await agent.call("memory.search", {"query": "q", "agent": "writer-bot"})
    await agent.call("memory.set", {"memory_key": "k", "value": "v"})
    # A write addressed by key stays on this Agent's row: under "*" the server would take
    # the newest row of any agent and user.
    await agent.call("memory.outcome", {"memory_key": "k", "outcome": "positive"})
    assert [p["agent"] for p in sent.payloads] == [
        "*",
        "*",
        "writer-bot",
        "writer-bot",
        "reader-bot",
        "reader-bot",
    ]


async def test_the_helpers_of_every_agent_reads_send_every_agent() -> None:
    agent, sent = _agent()
    await agent.memory.search_trace("q")
    await agent.memory.extraction_status()
    await agent.procedure.list()
    await agent.memory.search_trace("q", agent_id="writer-bot")
    await agent.procedure.list(agent_id="writer-bot")
    # Addressed by key: a named agent reads its own row first, then any agent's.
    await agent.procedure.locate("procedure_deploy")
    assert [p["agent"] for p in sent.payloads] == [
        "*",
        "*",
        "*",
        "writer-bot",
        "writer-bot",
        "reader-bot",
    ]


def test_the_sdk_table_marks_the_reads_whose_agent_defaults_to_every_agent() -> None:
    assert {name for name, spec in OPS.items() if spec.every_agent} == {
        "conversation.threads",
        "decision.precedents",
        "memory.ask",
        "memory.demonstrate",
        "memory.extraction_status",
        "memory.search",
        "memory.search_trace",
        "procedure.list",
        "procedure.match",
    }
