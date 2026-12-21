"""Card examples on the test's own ClickHouse, through the real HTTP transport in this
process on a server that requires a token: an update that changes a shared source's
examples runs them at once as a plain reader, an example nothing answers flags the card in
`knowledge.catalog` and as a `card_probe_failing` contract incident, and fixing it clears
both; a field an example relies on that the source's last complete listing lacked flags
the card, and the next complete listing that provides it runs the examples again and
clears it; and a mirrored source whose one copy only its owner's access list admits reads
`no_hit`, which the card and the incident say without naming the copy or counting it,
until the copy's list admits anyone."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from tests.integration import _mirrored_copy
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration.test_catalog import _chat_source, _token
from tests.integration.test_catalog import served as served  # the fixture

FOUND = "escalation thread"
NOTHING = "zzqx qqzv vvkj"
PRIVATE = "harbour board minutes"


async def _update(
    client: Any, bearer: str, org: str, ns: str, examples: Any, *, name: str = "chat"
) -> Any:
    r = await client.post(
        "/v1/knowledge.source.update",
        json={"org": org, "namespace": ns, "name": name, "examples": examples},
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    return r.json()


async def _card(client: Any, bearer: str, org: str, ns: str) -> dict[str, Any]:
    r = await client.post(
        "/v1/knowledge.catalog",
        json={"org": org, "namespace": ns, "fields": ["probe"]},
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    [card] = r.json()["sources"]
    return card


async def _probed(client: Any, bearer: str, org: str, ns: str, *, failing: bool) -> Any:
    """The card once its newest probe says `failing`, polled for up to 30 seconds."""
    deadline = time.monotonic() + 30
    while True:
        card = await _card(client, bearer, org, ns)
        if card["probe"] is not None and card["probe"]["failing"] is failing:
            return card
        assert time.monotonic() < deadline, f"no probe with failing={failing}: {card}"
        await asyncio.sleep(0.2)


async def _contract(org: str) -> list[tuple[str, str]]:
    from server.knowledge.app import catalog

    rows = await catalog.contract_incidents(org, scope="", scope_params={}, limit=10)
    return [(str(r["reason"]), str(r["detail"])) for r in rows]


async def test_an_example_nothing_answers_flags_the_card_until_it_is_fixed(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("card-probe"), "support"
    await _chat_source(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    viewer = _token(mint_test_token, org, ns, "viewer")

    out = await _update(served, admin, org, ns, [{"query": FOUND}, {"query": NOTHING}])
    assert [e["query"] for e in out["card"]["examples"]] == [FOUND, NOTHING]

    card = await _probed(served, viewer, org, ns, failing=True)
    assert [r["outcome"] for r in card["probe"]["examples"]] == ["ok", "no_hit"]
    assert [e["query"] for e in card["examples"]] == [FOUND, NOTHING]
    assert card["missing_fields"] == []  # no complete listing was read
    assert ("card_probe_failing", "1 of 2 examples found nothing") in await _contract(org)

    await _update(served, admin, org, ns, [{"query": FOUND}])
    card = await _probed(served, viewer, org, ns, failing=False)
    assert [r["outcome"] for r in card["probe"]["examples"]] == ["ok"]
    assert all(reason != "card_probe_failing" for reason, _ in await _contract(org))


async def test_a_field_the_last_complete_listing_lacked_flags_the_card(
    served: Any, mint_test_token: Any
) -> None:
    from server.knowledge.app import catalog_probe
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    org, ns = unique_org("card-fields"), "support"
    src = await _chat_source(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    viewer = _token(mint_test_token, org, ns, "viewer")
    await document(
        org,
        ns,
        "slack://T1/C1/1700000200.000300",
        "escalation thread about a crash",
        title="Escalation",
        tags=("source:chat", "label:bug"),
        actor=SYNC_WORKER_ACTOR,
    )
    await catalog_probe.record_fields(src, read=3)  # a complete listing of three ended

    await _update(served, admin, org, ns, [{"query": FOUND, "fields": ["label", "severity"]}])
    card = await _probed(served, viewer, org, ns, failing=True)
    assert card["missing_fields"] == ["severity"]
    assert [r["outcome"] for r in card["probe"]["examples"]] == ["ok"]
    assert ("card_probe_failing", "fields missing: severity") in await _contract(org)

    await document(
        org,
        ns,
        "slack://T1/C1/1700000300.000400",
        "escalation thread about an outage",
        title="Escalation",
        tags=("source:chat", "severity:high"),
        actor=SYNC_WORKER_ACTOR,
    )
    await catalog_probe.record_fields(src, read=4)  # the next complete listing
    card = await _probed(served, viewer, org, ns, failing=False)
    assert card["missing_fields"] == []


async def _search(client: Any, bearer: str, org: str, ns: str, query: str, tag: str) -> Any:
    """The hits of the search an example makes, as `bearer`."""
    r = await client.post(
        "/v1/knowledge.search",
        json={
            "org": org,
            "namespace": ns,
            "query": query,
            "tags": [tag],
            "tags_every": True,
            "namespace_scope": "this",
            "rerank": "none",
        },
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    return r.json()["results"]


async def test_a_mirrored_sources_private_copy_answers_no_example_and_is_named_nowhere(
    served: Any, mint_test_token: Any
) -> None:
    """Fails when the probe reads a mirrored copy its access list keeps to one person, so a
    card passes on what a plain reader cannot find, or when the card or the incident a
    viewer reads names the copy or counts it. The controls: the person the list admits
    finds the copy with the example's own search, and once the list admits anyone the
    probe finds it too, so the probe does search the mirror."""
    from server.knowledge.app import catalog_probe
    from server.knowledge.domain.access_list import AccessList
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources

    org, ns = unique_org("card-private"), "team"
    copy = await _mirrored_copy.install(
        org,
        ns,
        f"{PRIVATE}: the pier lease terms",
        AccessList(owner="source-owner"),
        embed=PRIVATE,
        tags=("source:mirrored",),
        actor=SYNC_WORKER_ACTOR,
    )
    admin = _token(mint_test_token, org, ns, "admin")
    viewer = _token(mint_test_token, org, ns, "viewer")
    owner = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["viewer"],
        subject="source-owner",
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    found = await _search(served, owner, org, ns, PRIVATE, "source:mirrored")
    assert [h["source_uri"] for h in found] == [copy.public_uri]

    await _update(served, admin, org, ns, [{"query": PRIVATE}], name="mirrored")
    card = await _probed(served, viewer, org, ns, failing=True)
    assert card["probe"]["examples"] == [{"example": 0, "outcome": "no_hit", "reason": ""}]
    assert set(card["probe"]) == {"ran_at", "failing", "examples"}  # no count of anything
    assert card["missing_fields"] == []  # a mirrored source's fields are not read
    incidents = [r for r in await _contract(org) if r[0] == "card_probe_failing"]
    assert incidents == [("card_probe_failing", "1 of 1 examples found nothing")]
    shown = json.dumps([card, incidents])
    for private in (copy.content, copy.row["title"], copy.public_uri, copy.mirror):
        assert private not in shown, private

    await _mirrored_copy.set_access(copy, AccessList(anyone=True))
    src = await sources.get_source(org, ns, "mirrored")
    assert src is not None
    catalog_probe.start(src)  # the run the catalogue leg makes a day later
    card = await _probed(served, viewer, org, ns, failing=False)
    assert card["probe"]["examples"] == [{"example": 0, "outcome": "ok", "reason": ""}]


async def _call(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    r = await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )
    assert r.status_code == 200, r.text[:500]
    return r.json()


async def test_a_collection_runs_no_example_until_it_admits_everyone(
    served: Any, mint_test_token: Any
) -> None:
    """Fails when the probe reads a collection past its gate, which admits a reader only
    through grants and the probe through none, or when that refusal flags the card; and
    when the probe does not run once a grant admits everyone in the org."""
    from server.knowledge.app import catalog_probe

    org, ns = unique_org("card-col"), "col-team"
    owner = mint_test_token(
        org=org, namespaces=["*"], roles=["admin", "org_admin"], subject="col-owner"
    )
    await _call(served, owner, "collection.create", {"org": org, "namespace": ns})
    src = await _chat_source(org, ns)

    await _update(served, owner, org, ns, [{"query": FOUND}, {"query": NOTHING}])
    card = await _probed(served, owner, org, ns, failing=False)
    refused = {"example": 0, "outcome": "unknown", "reason": "PermissionError"}
    assert card["probe"]["examples"] == [refused, {**refused, "example": 1}]
    assert all(reason != "card_probe_failing" for reason, _ in await _contract(org))

    grant = {"org": org, "namespace": ns, "subject": "everyone", "role": "viewer"}
    await _call(served, owner, "grants.create", grant)
    catalog_probe.start(src)
    card = await _probed(served, owner, org, ns, failing=True)
    assert [r["outcome"] for r in card["probe"]["examples"]] == ["ok", "no_hit"]
