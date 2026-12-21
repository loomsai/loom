"""What the kind tests share: one namespace of a fresh org, called with an admin token,
the state tags a kind writer adds to a row, written through the store, and the record ops
of the kinds and `memory.set_aside`, each sent as one call through an SDK agent."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

AGENT = "a"


class KindsNamespace:
    """One namespace of a fresh org, called with an admin token."""

    def __init__(self, agent: Any, org: str, namespace: str) -> None:
        self.agent, self.org, self.namespace = agent, org, namespace

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.namespace, "agent": AGENT, **body}
        out: dict[str, Any] = await self.agent.transport.post(f"/v1/{op}", sent)
        return out

    async def set(self, key: str, value: str, memory_type: str, **kw: Any) -> dict[str, Any]:
        return await self.call(
            "memory.set", memory_key=key, value=value, memory_type=memory_type, **kw
        )

    async def search(self, query: str, **kw: Any) -> dict[str, Any]:
        return await self.call("memory.search", query=query, top_k=10, **kw)

    async def searched(self, keys: set[str], query: str, **kw: Any) -> dict[str, Any]:
        """The search's answer once every key in `keys` is among its hits."""
        answer: dict[str, Any] = {}

        async def _all() -> bool:
            nonlocal answer
            answer = await self.search(query, **kw)
            return {h["memory_key"] for h in answer["results"]} >= keys

        await eventually(_all, max_wait=20.0, description=f"{sorted(keys)} searchable")
        return answer

    def guidance(self, pack: dict[str, Any], key: str) -> dict[str, Any]:
        """The `use_guidance` entry a `context.pack` answer carries for `key`."""
        citation = f"memory:{self.namespace}/{key}"
        lines = [g for g in pack.get("use_guidance") or [] if g["citation"] == citation]
        assert lines, (citation, pack.get("use_guidance"))
        return dict(lines[0])


@asynccontextmanager
async def kinds_namespace(
    control_plane_url: str, mint_test_token: Any, name: str
) -> AsyncIterator[KindsNamespace]:
    """A namespace named after `name` in a fresh org, with an admin token."""
    from loom import Agent

    org, namespace = unique_org(name), f"{name}-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as agent:
        yield KindsNamespace(agent, org, namespace)


async def add_tags(ns: KindsNamespace, memory_id: str, tags: list[str]) -> None:
    """Write a version of the row holding `tags` as well, through the store, with its tags
    copied onto its vector rows, which a search leg reads them from, as a kind writer does."""
    from server.core.ch import get_client
    from server.memory.store.lifecycle import write_versions_by_ids

    ch = get_client()
    await ch.connect()
    try:
        written = await write_versions_by_ids(
            ns.org,
            [memory_id],
            lambda row: {"tags": [*row.tags, *tags]},
            namespace=ns.namespace,
            ch=ch,
            strong=True,
            strict=True,
            carry=("tags",),
        )
    finally:
        await ch.disconnect()
    assert written == 1


async def record_hypothesis(agent: Any, *, name: str, claim: str, **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = await agent.call(
        "hypothesis.record", {"name": name, "claim": claim, **kw}
    )
    return out


async def record_experiment(
    agent: Any, *, name: str, tried: str, status: str = "done", **kw: Any
) -> dict[str, Any]:
    body = {"name": name, "tried": tried, "status": status, **kw}
    out: dict[str, Any] = await agent.call("experiment.record", body)
    return out


async def record_requirement(agent: Any, *, name: str, statement: str, **kw: Any) -> dict[str, Any]:
    body = {"name": name, "statement": statement, **kw}
    out: dict[str, Any] = await agent.call("requirement.record", body)
    return out


async def set_aside(
    agent: Any, key: str, reason: str | None, note: str = "", restore: bool = False
) -> dict[str, Any]:
    body: dict[str, Any] = {"memory_key": key, "note": note, "restore": restore}
    if reason is not None:
        body["reason"] = reason
    out: dict[str, Any] = await agent.call("memory.set_aside", body)
    return out
