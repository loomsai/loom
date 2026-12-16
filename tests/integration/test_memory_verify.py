"""memory.verify end to end against a live Loom + ClickHouse.

The attestation binds to content: set → verify reads `human`; an edit turns
it `stale` without anyone touching the attestation; namespace.validate
reports the stale attestation as a warning naming the key; re-verify makes
it `human` again against the new content; revoke returns it to `none`.
Under a person's JWT the actor is `human:<subject>` (the body's `actor` is
ignored); under a service-account token it is `process:<subject>` — a bot
cannot attest as a human. A token whose only authority is the writer role on
one namespace attests there, and a row past its expiry takes no attestation.
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("verify")


def _human_token(*, org: str, namespaces: list[str], subject: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=False,
    )


def _scoped_token(*, org: str, namespace: str, subject: str) -> str:
    """A service account's token with no flat role: the writer role on one namespace
    is all it holds."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=[namespace],
        roles=[],
        ns_roles={namespace: "writer"},
        ttl_seconds=600,
        is_service_account=True,
    )


# Every read here is loom.memory FINAL in the same process after a
# synchronous insert (async_insert=0, wait_for_async_insert=1): deterministic.
# The single search-free path means no embedding race to bridge.


@pytest.mark.asyncio
async def test_attestation_follows_the_content(control_plane_url, mint_test_token) -> None:
    from loom import Agent

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    # A PERSON's token (the fixture mints service accounts, which attest as
    # `process:`); the human path is the one the dashboard button takes.
    tok = _human_token(org=ORG, namespaces=[ns], subject="alice")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        w = await a.memory.set(
            "deploy_window", "Tue and Thu only; never Friday.", memory_type="semantic"
        )
        assert w["memory_id"] and w["content_sha256"]

        got = await a.memory.get("deploy_window")
        assert got and got["verification"] == "none" and got["verified_by"] == ""

        # attest — the body's actor is ignored under auth; the token decides
        v = await a.memory.verify("deploy_window", actor="process:spoof")
        assert v["found"] and v["changed"] and v["verification"] == "human"
        assert v["verified_by"] == "human:alice"
        assert v["content_sha256"] == w["content_sha256"]

        got = await a.memory.get("deploy_window")
        assert got["verification"] == "human" and got["verified_by"] == "human:alice"
        assert got["verified_at"]
        # the attestation rides every version row: content hash unchanged
        assert got["content_sha256"] == w["content_sha256"]

        # a re-verify by the same actor writes a fresh attestation
        again = await a.memory.verify("deploy_window")
        assert again["found"] and again["changed"] and again["verification"] == "human"
        assert (await a.memory.get("deploy_window"))["verified_at"] >= got["verified_at"]

        # an edit voids it without touching the attestation columns
        upd = await a.memory.update_by_id(w["memory_id"], "Fridays are fine now.")
        assert upd["updated"] and upd["content_sha256"] != w["content_sha256"]
        got = await a.memory.get("deploy_window")
        assert got["verification"] == "stale"
        assert got["verified_by"] == "human:alice"  # who said so is kept
        assert got["content_sha256"] == upd["content_sha256"]

        # the integrity report names it
        rep = await a.namespaces.validate()
        stale = next(f for f in rep["findings"] if f["check"] == "stale_verification")
        assert stale["severity"] == "warning" and stale["count"] >= 1
        assert any(s["memory_key"] == "deploy_window" for s in stale["samples"])
        assert "memory.verify" in stale["detail"]
        assert rep["healthy"] is True  # a warning, not an error

        # re-verify binds to the new content; the report clears
        v2 = await a.memory.verify("deploy_window")
        assert v2["changed"] and v2["verification"] == "human"
        assert v2["content_sha256"] == upd["content_sha256"]
        rep = await a.namespaces.validate()
        stale = next(f for f in rep["findings"] if f["check"] == "stale_verification")
        assert not any(s["memory_key"] == "deploy_window" for s in stale["samples"])

        # revoke → none; revoking again is a no-op
        r = await a.memory.verify("deploy_window", revoke=True)
        assert r["changed"] and r["verification"] == "none" and r["verified_by"] == ""
        got = await a.memory.get("deploy_window")
        assert got["verification"] == "none" and got["verified_by"] == ""
        r = await a.memory.verify("deploy_window", revoke=True)
        assert r["found"] and r["changed"] is False


@pytest.mark.asyncio
async def test_list_carries_the_state_and_by_id_addressing_works(
    control_plane_url, mint_test_token
) -> None:
    from loom import Agent

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    # the fixture mints a SERVICE-ACCOUNT token: it attests as `process:`
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="ci-reviewer")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        w = await a.memory.set(
            "db_engine", {"engine": "postgres", "major": 16}, memory_type="semantic"
        )
        v = await a.memory.verify(memory_id=w["memory_id"], actor="human:spoof")
        assert v["found"] and v["verification"] == "process" and v["memory_key"] == "db_engine"
        assert v["verified_by"] == "process:ci-reviewer"  # never human: from a service account

        by_id = await a.memory.get_by_id(w["memory_id"])
        assert by_id["verification"] == "process" and by_id["verified_by"] == "process:ci-reviewer"

        listed = await a.memory.list()
        entry = next(e for e in listed["entries"] if e["memory_key"] == "db_engine")
        assert entry["verification"] == "process" and entry["verified_by"] == "process:ci-reviewer"

        # bulk_get shares get's read shape: identity, lifecycle, attestation
        bulk = await a.memory.bulk_get(["db_engine", "nope"])
        row = bulk["results"]["db_engine"]
        assert row["memory_id"] == w["memory_id"] and row["status"] == "active"
        assert row["verification"] == "process" and row["verified_by"] == "process:ci-reviewer"
        assert row["content_sha256"] == w["content_sha256"] and row["value"] == {
            "engine": "postgres",
            "major": 16,
        }
        assert bulk["missing"] == ["nope"]

        missing = await a.memory.verify(memory_id="00000000-0000-0000-0000-000000000000")
        assert missing["found"] is False


@pytest.mark.asyncio
async def test_a_set_or_bulk_set_revision_keeps_the_attestation_as_stale(
    control_plane_url,
) -> None:
    """memory.set and memory.bulk_set revise a key the way memory.update does:
    the attestation stays on the new version, over the old bytes, so it reads
    `stale` and keeps who attested."""
    from loom import Agent

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    tok = _human_token(org=ORG, namespaces=[ns], subject="alice")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        # distinct values throughout: bulk_set folds an entry whose content an
        # existing row of the identity already holds into that row
        await a.memory.set("via_set", "Deploys on Tue and Thu.", memory_type="semantic")
        await a.memory.set("via_bulk", "Backups run at 02:00 UTC.", memory_type="semantic")
        for key in ("via_set", "via_bulk"):
            v = await a.memory.verify(key)
            assert v["verification"] == "human"
        await a.memory.set("via_set", "Deploys on any weekday.", memory_type="semantic")
        await a.memory.bulk_set(
            [
                {
                    "memory_key": "via_bulk",
                    "value": "Backups run at 03:30 UTC.",
                    "memory_type": "semantic",
                }
            ]
        )
        for key in ("via_set", "via_bulk"):
            got = await a.memory.get(key)
            assert got["verification"] == "stale", key
            assert got["verified_by"] == "human:alice", key


@pytest.mark.asyncio
async def test_verify_refuses_the_hash_of_an_edited_row(control_plane_url) -> None:
    """`if_match_sha256` names the content the caller read: after an edit that hash
    attests nothing and revokes nothing, and the row keeps the state it had."""
    from loom import Agent, PreconditionFailed

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    tok = _human_token(org=ORG, namespaces=[ns], subject="alice")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        w = await a.memory.set("on_call", "Rota A covers weekends.", memory_type="semantic")
        read = w["content_sha256"]
        upd = await a.memory.update_by_id(w["memory_id"], "Rota B covers weekends.")
        live = upd["content_sha256"]
        assert upd["updated"] and live != read

        with pytest.raises(PreconditionFailed) as refused:
            await a.memory.verify("on_call", if_match_sha256=read)
        assert refused.value.current_sha256 == live
        got = await a.memory.get("on_call")
        assert got["verification"] == "none" and got["verified_by"] == ""
        assert got["content_sha256"] == live and got["version"] == upd["new_version"]

        v = await a.memory.verify(memory_id=w["memory_id"], if_match_sha256=live)
        assert v["found"] and v["changed"] and v["verification"] == "human"
        assert v["verified_by"] == "human:alice" and v["content_sha256"] == live

        with pytest.raises(PreconditionFailed) as refused:
            await a.memory.verify("on_call", revoke=True, if_match_sha256=read)
        assert refused.value.current_sha256 == live
        got = await a.memory.get("on_call")
        assert got["verification"] == "human" and got["verified_by"] == "human:alice"
        assert got["content_sha256"] == live and got["version"] == v["version"]


@pytest.mark.asyncio
async def test_a_token_scoped_to_one_namespace_attests_by_key_and_by_id(
    control_plane_url,
) -> None:
    """A service account that holds writer on one namespace and no flat role attests the
    row it wrote, addressed either way, and the row reads attested by that process."""
    from loom import Agent

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    tok = _scoped_token(org=ORG, namespace=ns, subject="sa:alerts-bot")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        w = await a.memory.set(
            "paging_policy", "Page the on-call for a P1 only.", memory_type="semantic"
        )
        by_key = await a.memory.verify("paging_policy")
        assert by_key["found"] and by_key["changed"] and by_key["verification"] == "process"
        assert by_key["verified_by"] == "process:sa:alerts-bot"
        assert (by_key["memory_id"], by_key["namespace"]) == (w["memory_id"], ns)

        by_id = await a.memory.verify(memory_id=w["memory_id"])
        assert by_id["found"] and by_id["changed"] and by_id["verification"] == "process"
        assert by_id["verified_by"] == "process:sa:alerts-bot"
        assert (by_id["memory_key"], by_id["namespace"]) == ("paging_policy", ns)
        assert by_id["version"] > by_key["version"] > w["version"]

        got = await a.memory.get("paging_policy")
        assert got["verification"] == "process"
        assert got["verified_by"] == "process:sa:alerts-bot" and got["verified_at"]
        assert got["version"] == by_id["version"]
        assert got["content_sha256"] == w["content_sha256"] == by_id["content_sha256"]


@pytest.mark.asyncio
async def test_a_row_past_its_expiry_takes_no_attestation(control_plane_url) -> None:
    """Once `memory.get` no longer finds a row whose expiry passed, `memory.verify`
    answers `found=false` by key and by id, for an attestation and a revoke, and the row
    keeps the version the set wrote."""
    from loom import Agent

    ns = f"vf-{uuid.uuid4().hex[:6]}"
    tok = _human_token(org=ORG, namespaces=[ns], subject="alice")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        w = await a.memory.set(
            "standup_room", "Room 4 this week.", memory_type="semantic", ttl_seconds=1
        )
        deadline = time.monotonic() + 30
        while await a.memory.get("standup_room"):
            assert time.monotonic() < deadline, "the row was still served 30 s after its expiry"
            await asyncio.sleep(0.5)

        for revoke in (False, True):
            by_key = await a.memory.verify("standup_room", revoke=revoke)
            by_id = await a.memory.verify(memory_id=w["memory_id"], revoke=revoke)
            for answer in (by_key, by_id):
                assert answer["found"] is False and answer["changed"] is False
                assert answer["verified_by"] == "" and answer["memory_id"] == ""

        served = await a.memory.get_by_id(w["memory_id"])
        if served is not None:  # a read by id may still serve the row
            assert served["verified_by"] == "" and served["verification"] == "none"
            assert served["version"] == w["version"]
