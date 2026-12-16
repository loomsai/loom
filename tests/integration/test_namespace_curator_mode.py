"""A namespace's curator mode against a live Loom + ClickHouse.

An admin sets the mode with `namespace.register`, and `namespace.get` and
`namespace.list` return it; a register that omits it keeps it. A person's own namespace
and a namespace of another kind refuse every mode but `off`, whether the call sends the
mode or keeps a stored one, and a caller who may not update the namespace cannot change
it.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.com"


class _Org:
    """A fresh org, its admin's token, and the calls a test makes in it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org = unique_org("curator-mode")
        self._mint = mint_test_token
        self.admin = self.token("org_admin", "admin", subject="mode-admin")

    def token(self, *roles: str, subject: str, namespace: str = "*") -> str:
        return self._mint(org=self.org, namespaces=[namespace], roles=list(roles), subject=subject)

    async def call(self, op: str, *, token: str = "", expect: int = 200, **body: Any) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token or self.admin}"},
        )
        assert r.status_code == expect, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def register(self, namespace: str, *, expect: int = 200, **fields: Any) -> Any:
        body = {"namespace": namespace, "owner_email": OWNER, **fields}
        return await self.call("namespace.register", expect=expect, **body)

    async def mode(self, namespace: str) -> str:
        """The mode `namespace.get` serves; `namespace.list` serves the same one."""
        got = await self.call("namespace.get", namespace=namespace)
        assert got["found"] is True, got
        listed = (await self.call("namespace.list"))["rows"]
        (row,) = [r for r in listed if r["namespace"] == namespace]
        assert row["curator_mode"] == got["curator_mode"]
        return str(got["curator_mode"])


@pytest.fixture
async def org(control_plane_url: str, mint_test_token: Any):
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        yield _Org(client, mint_test_token)


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def test_an_admin_sets_the_mode_and_get_and_list_return_it(org: _Org) -> None:
    team = _name("team")
    await org.register(team, description="what the team knows", tags=["billing"])
    assert await org.mode(team) == "off"
    await org.register(team, curator_mode="findings")
    assert await org.mode(team) == "findings"
    # A register that omits the mode keeps it, and changes what it sent.
    await org.register(team, description="changed", tags=["billing"])
    got = await org.call("namespace.get", namespace=team)
    assert (got["curator_mode"], got["description"]) == ("findings", "changed")
    await org.register(team, curator_mode="off")
    assert await org.mode(team) == "off"
    # A mode outside the set is refused and the stored one stays.
    await org.register(team, curator_mode="findings")
    await org.register(team, curator_mode="everything", expect=422)
    assert await org.mode(team) == "findings"
    # A fresh namespace takes the mode with its first row.
    born = _name("born")
    await org.register(born, curator_mode="findings")
    assert await org.mode(born) == "findings"


async def test_a_personal_namespace_refuses_a_mode(org: _Org) -> None:
    # The caller's own, known by its name, and one claimed at signup, whose directory
    # row names the namespace itself as its owner.
    own, claimed = _name("personal-alice"), _name("alice")
    await org.register(own)
    await org.register(claimed, owner_email=claimed)
    for namespace, owner in ((own, OWNER), (claimed, claimed)):
        refused = await org.register(
            namespace, owner_email=owner, curator_mode="findings", expect=422
        )
        assert refused["detail"]["code"] == "PERSONAL_NAMESPACE", refused
        assert await org.mode(namespace) == "off"
        # `off` is taken everywhere.
        await org.register(namespace, owner_email=owner, curator_mode="off")
        assert await org.mode(namespace) == "off"
    # A fresh personal name with a mode is refused before its row is written.
    unborn = _name("personal-bob")
    await org.register(unborn, curator_mode="findings", expect=422)
    assert (await org.call("namespace.get", namespace=unborn))["found"] is False


async def test_a_namespace_of_another_kind_refuses_a_mode(org: _Org) -> None:
    repo = _name("repo")
    await org.register(repo, kind="code")
    refused = await org.register(repo, curator_mode="findings", expect=422)
    assert refused["detail"]["code"] == "VALIDATION_FAILED", refused
    assert await org.mode(repo) == "off"
    await org.register(repo, curator_mode="off")
    assert await org.mode(repo) == "off"
    # A memory namespace that would become a code one in the same call is refused whole.
    team = _name("team")
    await org.register(team)
    await org.register(team, kind="code", curator_mode="findings", expect=422)
    assert (await org.call("namespace.get", namespace=team))["kind"] == "memory"


async def test_a_first_row_that_names_the_namespace_its_owner_refuses_a_mode(org: _Org) -> None:
    # The row this call would write is the one a signup writes: no stored row says so yet.
    claimed = _name("bob")
    refused = await org.register(claimed, owner_email=claimed, curator_mode="findings", expect=422)
    assert refused["detail"]["code"] == "PERSONAL_NAMESPACE", refused
    assert (await org.call("namespace.get", namespace=claimed))["found"] is False
    # The same row without the mode is written.
    await org.register(claimed, owner_email=claimed)
    assert await org.mode(claimed) == "off"


async def test_a_deleted_personal_namespace_refuses_a_mode(org: _Org) -> None:
    claimed = _name("alice")
    await org.register(claimed, owner_email=claimed)
    assert (await org.call("namespace.delete", namespace=claimed))["deleted"] is True
    # Reactivated with the mode, or left deleted with it for a restore to reactivate.
    for reactivate in ({"active": True}, {}):
        refused = await org.register(
            claimed, owner_email=claimed, curator_mode="findings", expect=422, **reactivate
        )
        assert refused["detail"]["code"] == "PERSONAL_NAMESPACE", refused
        got = await org.call("namespace.get", namespace=claimed)
        assert (got["active"], got["curator_mode"]) == (False, "off"), got
    await org.register(claimed, owner_email=claimed, active=True, curator_mode="off")
    assert await org.mode(claimed) == "off"


async def test_a_stored_mode_refuses_a_call_that_leaves_it_where_none_is_taken(org: _Org) -> None:
    # A call that omits the mode keeps the stored one, so the row it writes is judged.
    for kind, change in (("code", {"kind": "code"}), ("bench", {"traffic_class": "bench"})):
        team = _name("team")
        await org.register(team, curator_mode="findings")
        refused = await org.register(team, expect=422, **change)
        assert refused["detail"]["code"] == "VALIDATION_FAILED", refused
        got = await org.call("namespace.get", namespace=team)
        assert (got["kind"], got["curator_mode"]) == ("memory", "findings"), got
        # The same change is taken with the mode turned off in the call.
        await org.register(team, curator_mode="off", **change)
        got = await org.call("namespace.get", namespace=team)
        assert (got["kind"], got["curator_mode"]) == (kind, "off"), got
    # A shared namespace that would name itself its owner.
    team = _name("team")
    await org.register(team, curator_mode="findings")
    refused = await org.register(team, owner_email=team, expect=422)
    assert refused["detail"]["code"] == "PERSONAL_NAMESPACE", refused
    got = await org.call("namespace.get", namespace=team)
    assert (got["owner_email"], got["curator_mode"]) == (OWNER, "findings"), got


async def test_a_caller_below_the_register_role_cannot_set_it(org: _Org) -> None:
    team = _name("team")
    await org.register(team)
    for role in ("writer", "viewer"):
        below = org.token(role, subject=f"mode-{role}", namespace=team)
        refused = await org.call(
            "namespace.register",
            token=below,
            expect=403,
            namespace=team,
            owner_email=OWNER,
            curator_mode="findings",
        )
        assert refused["detail"]["code"] == "AUTH_INSUFFICIENT", refused
        # The same caller reads the mode it could not change.
        got = await org.call("namespace.get", token=below, namespace=team)
        assert got["curator_mode"] == "off"
    assert await org.mode(team) == "off"
    # An admin of another namespace is refused as well.
    elsewhere = org.token("admin", subject="mode-elsewhere", namespace=f"{team}-other")
    await org.call(
        "namespace.register",
        token=elsewhere,
        expect=403,
        namespace=team,
        owner_email=OWNER,
        curator_mode="findings",
    )
    assert await org.mode(team) == "off"
