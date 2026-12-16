"""What the tests of the curator's pass share: a fresh org with its admin's calls, a
scripted model in place of the deployment's, and a filed proposal.

The tick and the model step run in-process, on the store the server under test writes
to, so a test that asks a model installs `_Model` with `_asks` and no test calls a
provider."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.memory.app import curator_gates, curator_opinions
from server.observability import cost_accumulator
from server.tasks.domain.session_runs import PASS_AGENT, is_pass_run_id
from tests.integration._resources import unique_org

OWNER = "owner@example.com"


class _Org:
    """A fresh org, its admin's token, and the calls a test makes in it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org = unique_org("curator-tick")
        self.token = mint_test_token(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="tick-admin"
        )
        # Reads the deployment's settings, which an org's admin does not.
        self.operator = mint_test_token(org="*", roles=["platform_admin"], subject="tick-operator")

    async def call(self, op: str, **body: Any) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def namespace(self, mode: str) -> str:
        """A new memory namespace of the org, registered with `mode`."""
        name = f"team-{uuid.uuid4().hex[:8]}"
        await self.call("namespace.register", namespace=name, owner_email=OWNER, curator_mode=mode)
        return name

    async def switch_on(self) -> bool:
        """Whether the server under test runs with the deployment's curator switch."""
        r = await self.client.post(
            "/v1/admin/settings.list",
            json={"prefix": "curator_enabled"},
            headers={"Authorization": f"Bearer {self.operator}"},
        )
        assert r.status_code == 200, r.text[:400]
        (row,) = [s for s in r.json()["settings"] if s["name"] == "curator_enabled"]
        return bool(row["value"])

    async def status(self, namespace: str) -> dict[str, Any]:
        """What the server under test answers for the namespace, with the queue's
        counts as its one section."""
        return await self.call("curator.status", namespace=namespace, sections=["proposals"])

    async def passes(self, namespace: str, **filters: Any) -> list[dict[str, Any]]:
        """The pass rows `run.list` serves of the namespace, oldest first."""
        listed = await self.call("run.list", namespace=namespace, agent=PASS_AGENT, **filters)
        rows = [r for r in listed["runs"] if is_pass_run_id(r["run_id"])]
        return sorted(rows, key=lambda r: r["run_id"])


class _Model:
    """A model in place of the deployment's: it answers every call with one object,
    charges `cost_usd` for it under the name `charged_as` and keeps each prompt it was
    sent."""

    def __init__(self, answer: str, cost_usd: float = 0.0, charged_as: str = "scripted-1") -> None:
        self.answer = answer
        self.cost_usd = cost_usd
        self.charged_as = charged_as
        self.prompts: list[str] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.prompts.append(user)
        if self.cost_usd:
            cost_accumulator.report_charge(self.charged_as, self.cost_usd)
        return SimpleNamespace(text=self.answer)


def _asks(monkeypatch: pytest.MonkeyPatch, model: _Model) -> None:
    """The tick asks `model`, as a deployment with a provider asks its own."""
    monkeypatch.setattr(curator_gates, "no_model_error", lambda: "")
    monkeypatch.setattr(curator_opinions.llm_client, "get_llm_client", lambda: model)


async def _propose(org: _Org, namespace: str, key: str, value: Any, **more: Any) -> dict[str, Any]:
    filed = await org.call(
        "memory.set",
        namespace=namespace,
        agent="bot",
        memory_key=key,
        value=value,
        proposed=True,
        **more,
    )
    assert filed["status"] == "proposed", filed
    return filed


def _opinion_counts(answer: dict[str, Any]) -> tuple[int, int]:
    """The served verdicts and the withheld opinions the queue's section counts."""
    return answer["proposals"]["with_opinion"], answer["proposals"]["opinion_withheld"]
