"""The reads LOOM_INFERENCE_IDENTITY_HEADERS_JSON makes, stubbed (`IdentityDirectory`):
the `directory` fixture configures headers naming the tenant, the agent, the person's
address, the org, the namespace and the user (`HEADERS`), and puts the directory behind
them; `request_as` makes the current request one of a subject's token, and
`embedding_stub` is a row an embedding job works on.

    def test_x(directory: IdentityDirectory) -> None:
        request_as(AGENT)
        assert customer.headers(asyncio.run(customer.require()))["X-Agent"] == "agent-7"
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.llm import identity
from server.observability import genai
from server.settings import settings

AGENT = "sa:cell-t1:agent-7"
AGENT_NS = "cell-t1-agent-7"
HEADERS = (
    '{"X-Tenant": "{tenant}", "X-Agent": "{agent}", "X-Actor": "{email}", '
    '"X-Org": "{org}", "X-Namespace": "{namespace}", "X-User": "{user_id}"}'
)


class IdentityDirectory:
    """The reads identity headers make, stubbed: trust `cell-t1` requires
    `tenant_id=t1`, namespace `cell-t1-agent-7` is its agent's, `sso-alice`'s
    address is alice@example.com."""

    def __init__(self) -> None:
        self.claims: dict[str, dict[str, str]] = {
            "cell-t1": {"tenant_id": "t1", "org_id": "o9", "agent_id": "*"}
        }
        self.owners: dict[tuple[str, str], str] = {("acme", AGENT_NS): AGENT, ("acme", "ns"): ""}
        self.reads: list[tuple[str, str]] = []
        self.failing = False
        # The writer (`actor`) of each memory, by identity key and memory key.
        self.writers: dict[tuple[str, str, str, str, str, str], str] = {}

    async def machine(self, name: str, *, active_only: bool = True, ch: Any = None) -> Any:
        self.reads.append(("trust", name))
        if self.failing:
            raise ConnectionError("clickhouse is away")
        claims = self.claims.get(name)
        return None if claims is None else {"name": name, "claims": claims}

    async def owner(self, ch: Any, org: str, namespace: str) -> str | None:
        self.reads.append(("owner", namespace))
        if self.failing:
            raise ConnectionError("clickhouse is away")
        return self.owners.get((org, namespace))

    async def actors_by_key(
        self, org: str, keys: Any, *, scope: Any, ch: Any = None
    ) -> dict[tuple[str, str], list[dict[str, str]]]:
        wanted = {(org, ns, key) for ns, key in keys}
        out: dict[tuple[str, str], list[dict[str, str]]] = {}
        for (o, ns, agent, uid, sid, key), actor in self.writers.items():
            if (o, ns, key) in wanted:
                head = {"agent": agent, "user_id": uid, "session_id": sid, "actor": actor}
                out.setdefault((ns, key), []).append(head)
        return out

    async def aliases(self, org: str, subject: str, *, ch: Any = None) -> list[str]:
        self.reads.append(("aliases", subject))
        return [subject, "alice@example.com"] if subject == "sso-alice" else [subject]


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> Iterator[IdentityDirectory]:
    d = IdentityDirectory()
    monkeypatch.setattr(settings, "inference_identity_headers_json", HEADERS)
    monkeypatch.setattr(settings, "inference_customer_header", "")
    monkeypatch.setattr("server.auth.machines.get", d.machine)
    monkeypatch.setattr("server.auth.personal_namespace.namespace_owner", d.owner)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", d.aliases)
    monkeypatch.setattr("server.auth.aliases.read_aliases", d.aliases)
    monkeypatch.setattr("server.memory.store.actors_by_key", d.actors_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    identity._reset_for_tests()
    genai._identity.set(None)
    token = current_auth_var.set(None)
    yield d
    current_auth_var.reset(token)
    genai._identity.set(None)
    identity._reset_for_tests()


def request_as(
    subject: str, *, service: bool = True, namespace: str = AGENT_NS, user_id: str = ""
) -> None:
    """A request of `subject`'s token, addressing acme/`namespace`."""
    current_auth_var.set(
        AuthInfo(
            subject=subject,
            org="acme",
            namespaces=(namespace,),
            roles=(),
            is_service_account=service,
        )
    )
    genai.set_identity(org="acme", namespace=namespace, user_id=user_id, operation="memory.search")


def embedding_stub(namespace: str, key: str, text: str, *, user_id: str = "u1") -> dict[str, Any]:
    """An embedding stub of acme/`namespace`, its memory keyed `key`."""
    return {
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": user_id,
        "session_id": "-",
        "memory_key": key,
        "content_excerpt": text,
    }
