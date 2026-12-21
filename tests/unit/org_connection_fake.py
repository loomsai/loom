"""Orgs that serve their own sign-in connection (`server.auth.org_connections`), for the
tests of the ways in a connection opens and closes, with no Postgres:
`org_connections.serving`, `sso_only` and `closed_orgs` run as they do, over a fixed index
and fixed rows."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.auth import org_connections
from server.core.secrets_at_rest import seal


def connection(org: str = "acme", **changes: Any) -> org_connections.Connection:
    """An enabled connection of `org` at its own issuer."""
    made = org_connections.Connection(
        org=org,
        connection_id="7d1d0a51-0000-4000-8000-000000000001",
        issuer=f"https://idp.{org}.example",
        client_id=f"{org}-client",
        client_secret_sealed=seal(org_connections.SECRET_PURPOSE, f"{org}-secret"),
        email_domains=(),
        jit_role="writer",
        admin_group=f"{org}-admins",
        enabled=True,
        version=1,
    )
    return dataclasses.replace(made, **changes)


def serve(monkeypatch: pytest.MonkeyPatch, *connections: org_connections.Connection) -> None:
    """Each of `connections` is its org's only row; the enabled ones serve. No other org
    has a connection."""
    by_org = {c.org: (c,) for c in connections}

    async def enabled_orgs() -> frozenset[str]:
        return frozenset(c.org for c in connections if c.enabled)

    async def rows(org: str) -> tuple[org_connections.Connection, ...]:
        return by_org.get(org, ())

    async def no_refusal(org: str) -> str:
        return ""

    monkeypatch.setattr(org_connections, "deployment_refusal", lambda: "")
    monkeypatch.setattr(org_connections, "serve_refusal", no_refusal)
    monkeypatch.setattr(org_connections, "_enabled_orgs", enabled_orgs)
    monkeypatch.setattr(org_connections, "rows", rows)
