"""A source's retirement against a running server, under either memory authority: each
retired document leaves a restorable removal record naming the listing that decided it
(its item count and digest), the retirement's audit row names the same, and
`knowledge.source.inspect` answers a namespace admin the counts and the newest listing,
a reader none of it, another org's admin no source, and a mirrored source's counts a
platform admin alone.

Documents are written in this process as the sync worker writes them, and the page is
retired in this process as a full turn retires what its listing lacks, on this test's
namespace only. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.naming import new_mirror_name
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import document_removals, source_sync, writes
from server.knowledge.domain.removals import Decided, listing_digest
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import mirrors as mirrors_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration._eventually import eventually
from tests.integration._in_process import run
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration._sources import seed_source

NAME = "planning-docs"


def _ask(url: str, token: str, org: str, ns: str) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/knowledge.source.inspect",
        json={"org": org, "namespace": ns, "name": NAME},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
    )


def _inspect(url: str, token: str, org: str, ns: str) -> dict[str, Any]:
    r = _ask(url, token, org, ns)
    assert r.status_code == 200, r.text[:400]
    return r.json()


async def _sync_write(org: str, ns: str, uri: str) -> None:
    """A document as the sync worker writes one: imported, tagged with its source."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org,
                namespace=ns,
                source_uri=uri,
                content=f"Planning notes of {uri}.\n\nThey name the launch.",
                title=uri,
                tags=[f"source:{NAME}"],
                source_class="imported",
            )
        )
    assert out.written, out


def _audit_subjects(ch_client: Any, org: str, ns: str, count: int) -> list[dict[str, Any]]:
    """The sync worker's `knowledge.delete` rows of the namespace, once there are `count`."""

    async def rows() -> list[dict[str, Any]]:
        found = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {o:String}"
            " AND namespace = {n:String} AND event_type = 'knowledge.delete'"
            " AND actor = {a:String}",
            parameters={"o": org, "n": ns, "a": SYNC_WORKER_ACTOR},
        ).result_rows
        return [json.loads(row[0]) for row in found] if len(found) == count else []

    return run(lambda: eventually(rows, description=f"{count} retirement audit rows"))


def test_a_listing_retirement_is_recorded_and_inspected_by_an_admin(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("retrec"), uuid.uuid4().hex[:6]
    ns = f"rr-{tag}"
    gone = [f"doc://gone-{i}-{tag}.md" for i in range(2)]
    kept = f"doc://kept-{tag}.md"
    seed_source(ch_client, org, ns, NAME)
    # The listing names the kept document's item and two more; the two gone are absent.
    listed = ["item-kept", "item-new-1", "item-new-2"]

    async def retire() -> set[str]:
        for uri in [*gone, kept]:
            await _sync_write(org, ns, uri)
        src = await sources_store.get_source(org, ns, NAME)
        assert src is not None
        decided = document_removals.decided_for(src, "listing", listed=listed)
        return await source_sync.retire_page(
            src, gone, cause="store_retired", decided=decided, pass_id=f"p_{tag}"
        )

    assert run(retire) == set(gone)
    digest = listing_digest(listed)
    records = run(lambda: document_removals.removals_where(org, ns, state="removed", limit=10))
    assert sorted(r.source_uri for r in records) == sorted(gone)
    for r in records:
        assert (r.kind, r.cause, r.pass_id) == ("restorable", "store_retired", f"p_{tag}")
        assert (r.mechanism, r.listing_count, r.listing_digest) == ("listing", 3, digest)
    assert run(lambda: document_removals.removals_where(org, ns, state="candidate", limit=10)) == []

    subjects = _audit_subjects(ch_client, org, ns, len(gone))
    assert sorted(s["source_uri"] for s in subjects) == sorted(gone)
    assert {(s["mechanism"], s["listing_count"], s["listing_digest"]) for s in subjects} == {
        ("listing", 3, digest)
    }

    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    shown = _inspect(control_plane_url, admin, org, ns)["retirements"]
    assert shown["days"] == 30
    assert [(c["mechanism"], c["cause"], c["count"]) for c in shown["counts"]] == [
        ("listing", "store_retired", 2)
    ]
    last = shown["last_listing"]
    assert (last["pass_id"], last["listing_count"], last["listing_digest"]) == (
        f"p_{tag}",
        3,
        digest,
    )
    assert (last["profile_digest"], last["retired"]) == ("", 2)

    if auth_on_sync(control_plane_url):
        reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="rae")
        assert "retirements" not in _inspect(control_plane_url, reader, org, ns)


def test_another_orgs_admin_is_answered_no_source(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when an org admin of another org reads the source, or learns it exists."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("with sign-in off every caller is the one local identity")
    org, ns = unique_org("retrec"), f"rr-{uuid.uuid4().hex[:6]}"
    seed_source(ch_client, org, ns, NAME)
    other = unique_org("retrec")
    admin = mint_test_token(org=other, namespaces=["*"], roles=["org_admin"], subject="ola")
    # Refused at the gate in the source's org, before anything is read; in its own org
    # there is no such source.
    refused = _ask(control_plane_url, admin, org, ns)
    assert refused.status_code == 403, refused.text[:400]
    missing = _ask(control_plane_url, admin, other, ns)
    assert missing.status_code == 404, missing.text[:400]
    assert missing.json()["detail"]["code"] == "SOURCE_NOT_FOUND"


def test_a_mirrored_sources_retirements_are_a_platform_admins_alone(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when an org admin is shown how a mirrored source's copies were retired, or a
    platform admin is not, or they are read outside the namespace's mirror."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("with sign-in off every caller is the one local identity")
    org, tag = unique_org("retrec"), uuid.uuid4().hex[:6]
    ns, mirror = f"rr-{tag}", new_mirror_name()
    gone = f"gdrive:gone-{tag}#{tag}"

    async def retired_in_the_mirror() -> None:
        await sources_store.insert_source(
            KnowledgeSource(
                org=org,
                namespace=ns,
                name=NAME,
                kind="gdrive",
                source_id=str(uuid.uuid4()),
                created_at=datetime.now(UTC).replace(microsecond=0),
                items=[{"type": "file", "id": "synthetic-file"}],
                access="mirrored",
                active=True,
            )
        )
        await mirrors_store.add_mirror(org, ns, mirror)
        # The records a retirement in the mirror leaves, as `retire_page` writes them.
        rows = await document_removals.record_retiring(
            org,
            mirror,
            [gone],
            cause="store_retired",
            source_name=NAME,
            pass_id=f"p_{tag}",
            actor=SYNC_WORKER_ACTOR,
            decided=Decided("lookup"),
        )
        await document_removals.settle_retiring(rows, [gone])

    run(retired_in_the_mirror)
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="ana")
    assert "retirements" not in _inspect(control_plane_url, admin, org, ns)
    platform = mint_test_token(org="*", roles=["platform_admin"], subject="operator")
    shown = _inspect(control_plane_url, platform, org, ns)["retirements"]
    assert [(c["mechanism"], c["cause"], c["count"]) for c in shown["counts"]] == [
        ("lookup", "store_retired", 1)
    ]
    assert shown.get("last_listing") is None
