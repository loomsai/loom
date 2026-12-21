"""`knowledge.catalog` on the test's own ClickHouse, through the real HTTP transport in this
process on a server that requires a token: a shared chat source's card, items and counts
after the catalogue leg's refresh phase ran in this process; the answer to a namespace the
caller cannot read; the stats rows' write, read back and erasure; and the mirrored-item
rule, on a mirrored source whose rows in its mirror count item `channel:p` under two access
lists, one admitting member m and one admitting only another person, read by m, by a
namespace admin a no list admits, by a platform admin and by a viewer n no list admits."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fixtures.catalog import standing_body
from tests.integration import _mirrored_copy
from tests.integration._catalog import counted, post
from tests.integration._catalog import served as served  # the fixture
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org

SENTINEL = "sealed-credential-sentinel"


def _token(mint: Any, org: str, ns: str, role: str) -> str:
    return mint(org=org, namespaces=[ns], roles=[role], subject=f"{role}-{ns}@example.com")


async def _chat_source(org: str, ns: str) -> Any:
    """A shared chat source of channel C1, which its sync state names `general`, with a
    card, a sealed credential and two copies of C1 written by the sync, its catalogue rows
    refreshed by the leg's refresh phase."""
    from server.knowledge.app import catalog_admin, catalog_leg, catalog_tags
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name="chat",
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=[{"type": "channel", "id": "C1"}],
        credential_enc=SENTINEL,
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    await sources.write_state(
        org,
        ns,
        src.name,
        source_id=src.source_id,
        state_value="",
        detail={"slack_channels": {"C1": {"name": "general"}}},
    )
    await catalog_admin.insert_add_card(
        src,
        {
            "description": "Holds the support team's chat. Dates are when a thread was updated.",
            "tags": ["family:issues"],
            "item_descriptions": {"channel:C1": "Customer escalations only."},
        },
    )
    for ts in ("1700000000.000100", "1700000100.000200"):
        await document(
            org,
            ns,
            f"slack://T1/C1/{ts}",
            f"escalation thread {ts}",
            title="Escalation",
            tags=("source:chat",),
            actor=SYNC_WORKER_ACTOR,
        )
    owner = catalog_tags.source_owner(src)
    assert owner is not None
    tally = catalog_leg.Tally()
    await catalog_leg.refresh_phase([owner], stop_at=time.monotonic() + 60, tally=tally)
    assert tally.refreshed == 1 and not tally.behind
    return src


async def test_a_viewer_reads_the_card_its_items_and_their_counts(
    served: Any, mint_test_token: Any
) -> None:
    from server.knowledge.app import catalog_tags
    from server.knowledge.domain import card_tags

    org, ns = unique_org("catalog"), "support"
    src = await _chat_source(org, ns)
    viewer = _token(mint_test_token, org, ns, "viewer")

    r = await post(served, viewer, {"org": org, "namespace": ns, "lint": True})

    assert r.status_code == 200, r.text[:500]
    answer = r.json()
    [card] = answer["sources"]
    assert (card["name"], card["kind"], card["engine"], card["owner"]) == (
        "chat",
        "slack",
        "native",
        "namespace",
    )
    assert card["description"].startswith("Holds the support team's chat.")
    assert card["tags"] == ["family:issues"] and card["authority"] == "unrated"
    assert "channel:" in card["facet_prefixes"]
    assert card["documents"] == 2
    [item] = card["items"]
    assert (item["key"], item["name"], item["visibility"]) == ("channel:C1", "general", "full")
    assert item["description"] == "Customer escalations only."
    # Its channel facet, the tag a write gives each of its copies.
    owner = catalog_tags.source_owner(src)
    assert owner is not None
    [wanted] = await catalog_tags.wanted_of([owner])
    copy_tags = card_tags.managed(wanted, uri="slack://T1/C1/1700000000.000100", metadata={})
    assert item["tags"] == ["channel:general"] and "channel:general" in copy_tags
    assert item["documents"] == 2 and item["newest_at"].endswith(("Z", "+00:00"))
    assert card["clocks"]["deletion"]["state"] == "behind"  # no full listing yet
    assert card["mode"]["computed"]["name"] and card["data_sets"][0]["name"] == "documents"
    assert card["card_lint"] is None and answer["ignored_args"] == ["lint"]
    # The namespace's first read starts the count of its document sets and says so.
    assert answer["coverage"]["legs"] == [
        {"leg": "catalog", "state": "partial", "reason": "sets_pending", "namespaces": [ns]}
    ]
    later = await counted(lambda: post(served, viewer, {"org": org, "namespace": ns}))
    assert later["coverage"]["legs"] == [{"leg": "catalog", "state": "searched"}]
    # Nothing of the registration's configuration or credential.
    assert SENTINEL not in r.text and '"config"' not in r.text
    assert "credential_mode" not in r.text


async def test_knowledge_catalog_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """The viewer of namespace B names namespace A, which holds a source, among its extra
    namespaces. Fails when the answer differs from the one naming a namespace nobody has,
    or names A's source; a token of another org is refused at the gate."""
    org, tag = unique_org("catalog-leak"), uuid.uuid4().hex[:6]
    ns_a, ns_b = f"cat-a-{tag}", f"cat-b-{tag}"
    await _chat_source(org, ns_a)
    viewer_b = _token(mint_test_token, org, ns_b, "viewer")
    # B's document sets counted first, so both answers read the same.
    await counted(lambda: post(served, viewer_b, {"org": org, "namespace": ns_b}))

    theirs = await post(served, viewer_b, {"org": org, "namespace": ns_b, "namespaces": [ns_a]})
    nobody = f"cat-x-{tag}"
    absent = await post(served, viewer_b, {"org": org, "namespace": ns_b, "namespaces": [nobody]})

    assert theirs.status_code == absent.status_code == 200, theirs.text[:300]
    assert theirs.json() == absent.json()
    assert ns_a not in theirs.text and "chat" not in json.dumps(theirs.json()["sources"])

    # The holder of A reads its card; another org's token is refused on A.
    reader_a = _token(mint_test_token, org, ns_a, "viewer")
    seen = await post(served, reader_a, {"org": org, "namespace": ns_a})
    assert [c["name"] for c in seen.json()["sources"]] == ["chat"], seen.text[:300]
    foreign = _token(mint_test_token, unique_org("catalog-foreign"), ns_a, "viewer")
    refused = await post(served, foreign, {"org": org, "namespace": ns_a})
    assert refused.status_code == 403, refused.text[:300]


async def test_a_stats_row_reads_back_by_its_key_and_a_namespace_erasure_deletes_it(
    served: Any,
) -> None:
    from server.core.ch import own_write_reads
    from server.core.datetimes import as_aware_utc
    from server.erasure.store import steps_ledgers
    from server.knowledge.app import catalog_stats
    from server.knowledge.store import catalog as store

    org, ns = unique_org("catalog-stats"), "support"
    at = datetime.now(UTC).replace(microsecond=123000)
    older = at - timedelta(hours=1)

    def row(kind: Any, computed_at: datetime, **columns: Any) -> Any:
        return store.stat_row(
            org,
            ns,
            "src-1",
            home_namespace=ns,
            source_name="chat",
            kind=kind,
            computed_at=computed_at,
            **columns,
        )

    counted = row(
        "count",
        at,
        item_key="channel:C1",
        documents=3,
        oldest_at=at,
        newest_at=at,
    )
    await store.write_stats([row("count", older, item_key="channel:C1", documents=1)])
    await store.write_stats([counted, row("clocks", at, body=standing_body(at))])
    with own_write_reads():
        [(newest, body)] = (await store.newest_clocks_of(org, [ns], ["src-1"])).values()
        standing = catalog_stats.standing(body)
        assert standing.count_generation is not None
        [back] = await store.read_stats(org, [(ns, "src-1", "count", standing.count_generation.at)])
    assert as_aware_utc(newest) == at and standing.count_generation.at == at
    assert {k: as_aware_utc(v) if isinstance(v, datetime) else v for k, v in back.items()} == {
        k: counted[k] for k in store.SHOWN_COLUMNS
    }

    await steps_ledgers.delete_source_stats_by_namespace(org, ns)
    with own_write_reads():
        assert await store.read_stats(org, [(ns, "src-1", "count", at)]) == []
        assert await store.newest_clocks_of(org, [ns], ["src-1"]) == {}


async def test_the_governance_pass_reads_no_clocks_row_of_a_mirror(served: Any) -> None:
    """A mirrored source's rows live in its mirror: `newest_clocks`, the governance pass's
    read, takes the home namespace's newest row of every org it names, in one statement,
    and never the mirror's."""
    from server.core.ch import own_write_reads
    from server.core.datetimes import as_aware_utc
    from server.knowledge.store import catalog as store

    org, ns, mirror = unique_org("catalog-home"), "support", "acl-" + uuid.uuid4().hex[:24]
    other = unique_org("catalog-home")
    at = datetime.now(UTC).replace(microsecond=0)
    for owner, namespace, source, when in (
        (org, ns, "shared", at - timedelta(minutes=15)),
        (org, ns, "shared", at),
        (org, mirror, "private", at),
        (other, ns, "theirs", at),
    ):
        await store.write_stats(
            [
                store.stat_row(
                    owner,
                    namespace,
                    source,
                    home_namespace=ns,
                    source_name=source,
                    kind="clocks",
                    computed_at=when,
                )
            ]
        )
    with own_write_reads():
        newest = await store.newest_clocks([org, other])
        assert set(newest) == {(org, ns, "shared"), (other, ns, "theirs")}
        assert as_aware_utc(newest[(org, ns, "shared")][0]) == at
        assert set(await store.newest_clocks_of(org, [mirror], ["private"])) == {
            (mirror, "private")
        }


async def test_a_shared_source_past_its_deletion_bound_is_a_contract_incident(
    served: Any,
) -> None:
    """Two active shared sources and a removed one, each with a newest clocks row: the one
    whose row raises the deletion incident by now is read, the one whose row raises it
    only tomorrow is not, nor the removed one, whose row outlives it."""
    from server.core.ch import own_write_reads
    from server.knowledge.app import catalog
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import catalog as store
    from server.knowledge.store import sources

    org, ns = unique_org("catalog-contract"), "support"
    at = datetime.now(UTC).replace(microsecond=0)
    rows = []
    for name, incident_at, active in (
        ("late", at - timedelta(hours=1), True),
        ("prompt", at + timedelta(days=1), True),
        ("gone", at - timedelta(hours=1), False),
    ):
        src = KnowledgeSource(
            org=org,
            namespace=ns,
            name=name,
            kind="slack",
            source_id=str(uuid.uuid4()),
            created_at=at,
            active=active,
        )
        await sources.insert_source(src)
        clock = {"at": None, "bound_s": 7200, "state": "behind"}
        body = {"clocks": {"deletion": clock}, "deletion_incident_at": incident_at.isoformat()}
        rows.append(
            store.stat_row(
                org,
                ns,
                src.source_id,
                home_namespace=ns,
                source_name=name,
                kind="clocks",
                computed_at=at,
                body=json.dumps(body),
            )
        )
    for row in rows:
        await store.write_stats([row])

    with own_write_reads():
        found = await catalog.contract_incidents(org, scope="", scope_params={}, limit=10)

    assert [(r["source_name"], r["reason"], r["detail"]) for r in found] == [
        ("late", "deletion_lag", "7200")
    ]


class _Mirrored:
    """The fixture: a mirrored source `private` with a current listing, and its catalogue
    rows in the mirror."""

    def __init__(self, org: str, ns: str, member: str) -> None:
        self.org, self.ns, self.member = org, ns, member

    async def install(self) -> None:
        from server.knowledge.domain.access_list import AccessList, to_json
        from server.knowledge.domain.catalog_card import access_digest
        from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
        from server.knowledge.store import catalog as store

        copy = await _mirrored_copy.install(
            self.org,
            self.ns,
            "a private plan",
            AccessList(owner=self.member),
            name="private",
            actor=SYNC_WORKER_ACTOR,
        )
        self.mirror, self.source = copy.mirror, copy.source
        at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)

        def row(kind: Any, **columns: Any) -> Any:
            return store.stat_row(
                self.org,
                copy.mirror,
                copy.source,
                home_namespace=self.ns,
                source_name="private",
                kind=kind,
                computed_at=at,
                **columns,
            )

        def counted(owner: str, n: int) -> Any:
            access = to_json(AccessList(owner=owner))
            return row(
                "count",
                item_key="channel:p",
                access_json=access,
                access_digest=access_digest(access, mirrored=True),
                documents=n,
                oldest_at=at - timedelta(days=9),
                newest_at=at - timedelta(days=1),
            )

        await store.write_stats(
            [
                row(
                    "item",
                    item_key="channel:p",
                    item_name="plans",
                    item_private=True,
                    follow_state="ok",
                    confirmation="confirmed",
                    listing_state="fresh",
                    content_state="current",
                ),
                counted(self.member, 4),
                counted("other-person", 9),
                row("clocks", body=standing_body(at, clocks=True)),
            ]
        )


def _person(org: str, ns: str, subject: str, role: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject,
        org,
        [ns],
        [role],
        ttl_seconds=600,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )


async def _card(client: Any, bearer: str, org: str, ns: str) -> dict[str, Any]:
    r = await client.post(
        "/v1/knowledge.catalog",
        json={"org": org, "namespace": ns},
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    [card] = r.json()["sources"]
    return card


async def test_each_viewer_sees_the_mirrored_item_as_its_lists_allow(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-mirror"), "team"
    member = f"member-{uuid.uuid4().hex[:6]}"
    fixture = _Mirrored(org, ns, member)
    await fixture.install()

    m = await _card(served, _person(org, ns, member, "viewer"), org, ns)
    [item] = m["items"]
    assert (item["name"], item["visibility"], item["documents"]) == ("plans", "full", 4)
    assert m["documents"] == 4

    a = await _card(served, _person(org, ns, "admin-a", "admin"), org, ns)
    [item] = a["items"]
    assert item["visibility"] == "name_only"
    assert (item["confirmation"], item["follow_state"], item["listing_state"]) == (
        "confirmed",
        "ok",
        "fresh",
    )
    assert item["documents"] is None and item["oldest_at"] is None
    assert item["content_state"] is None and a["documents"] == 0
    # An admin's clocks of the mirror are codes, with no time.
    assert a["clocks"]["deletion"] == {"at": None, "bound_s": 3600, "state": "current"}

    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])
    p = await _card(served, platform, org, ns)
    assert p["items"][0]["documents"] == 13 and p["documents"] == 13
    assert p["clocks"]["deletion"]["at"] is not None

    n = await _card(served, _person(org, ns, "viewer-n", "viewer"), org, ns)
    assert n["items"] == [] and n["documents"] == 0
    assert n["clocks"]["deletion"] is None and n["clocks"]["permissions"] is None


async def test_a_stale_listing_hides_the_item_from_its_member(
    served: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_access
    from server.settings import settings

    org, ns = unique_org("catalog-stale"), "team"
    member = f"member-{uuid.uuid4().hex[:6]}"
    await _Mirrored(org, ns, member).install()
    later = datetime.now(UTC) + timedelta(seconds=settings.knowledge_source_acl_stale_seconds + 60)
    monkeypatch.setattr(source_access, "now", lambda: later)

    m = await _card(served, _person(org, ns, member, "viewer"), org, ns)
    assert m["items"] == [] and m["documents"] is None
