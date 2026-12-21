"""Erasure of the tables derived from one item, against a running server: a user's
erasure deletes their link, alias, facet and audit rows by whole key in every namespace
(a mirrored item's copy and a derived namespace included), with the links naming their
person entity; a namespace's erasure deletes its rows and leaves the namespaces around
it; a legal hold keeps a held item's rows until its release, when the release leg
deletes them. Each erasure's census passes, and passes again afterwards.

A defect these fail on: a census table whose user or namespace predicate the steps do
not delete to zero, or that binds a parameter the census does not send; a key that keeps
an older version of another writer; a view target left behind its source; a held owner
whose rows the namespace step deletes, or that the release leg never reaches.

The rows are written through the store's builders, in one insert per table, with merges
paused until the erasure's own delete (`versions_kept`). Skips without LOOM_BASE_URL and
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.knowledge.domain.addresses import person_address
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    AliasReason,
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import alias_row, derivation_row, link_row
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration._versions_kept import versions_kept

pytestmark = pytest.mark.usefixtures("ch_target_required")

TABLES = (
    "loom.item_links",
    "loom.item_link_ends",
    "loom.address_aliases",
    "loom.address_alias_owners",
    "loom.document_facets",
    "loom.document_facet_items",
    "loom.item_derivations",
    "loom.link_audit_labels",
)
EPOCH = "1970-01-01 00:00:00"


class _Seed:
    """Rows of one org written through the builders."""

    def __init__(self, ch_client: Any, org: str) -> None:
        self.ch, self.org = ch_client, org
        self.version = 1

    def _next(self) -> int:
        self.version += 1
        return self.version

    def _writer(self, user: str) -> Writer:
        return Writer(actor=f"human:{user}", source_class="derived", user_id=user)

    def link(self, ns: str, owner: str, to: str, user: str, **over: Any) -> dict[str, Any]:
        a = LinkAssertion(
            "mentions", owner.split("#")[0], to, Basis.STATED, Authority.LEAD, STATED_ASSERTER
        )
        item = ItemRef(self.org, ns, owner, 1)
        return {
            **link_row(item, a, self._writer(user), asserted_at=_now(), version=self._next()),
            **over,
        }

    def alias(self, ns: str, owner: str, user: str) -> dict[str, Any]:
        return alias_row(
            ItemRef(self.org, ns, owner, 1),
            self._writer(user),
            alias_address=f"{owner}.old",
            canonical_address=owner,
            reason=AliasReason.MOVED,
            asserted_at=_now(),
            version=self._next(),
        )

    def facet(self, ns: str, uri: str, user: str) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": ns,
            "field": "status",
            "value": "open",
            "source_uri": uri,
            "value_type": "keyword",
            "rule_id": "r1",
            "revision": 1,
            "user_id": user,
            "actor": f"human:{user}",
            "source_class": "derived",
            "version": self._next(),
        }

    def derivation(self, ns: str, uri: str, user: str) -> dict[str, Any]:
        return derivation_row(
            ItemRef(self.org, ns, uri, 1),
            self._writer(user),
            content_sha256="ab" * 32,
            profile_version=1,
            profile_digest="d",
            state="current",
            counts=DerivationCounts(links_written=1),
            version=self._next(),
        )

    def audit(self, ns: str, owner: str, user: str) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": ns,
            "source_name": "tracker",
            "extractor_id": "issue-ref",
            "extractor_version": 1,
            "sample_id": uuid.uuid4().hex,
            "owner_namespace": ns,
            "owner_uri": owner,
            "owner_revision": 1,
            "relation": "mentions",
            "from_address": owner,
            "to_address": "kb://b.md",
            "span_start": 0,
            "span_end": 4,
            "label": "correct",
            "user_id": user,
            "actor": f"human:{user}",
            "version": self._next(),
        }

    def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        """One insert per table, so the versions of a key land in one part as written."""
        self.ch.insert(
            table,
            [list(r.values()) for r in rows],
            column_names=list(rows[0]),
            settings={"optimize_on_insert": 0},
        )


def _now() -> Any:
    from server.core.datetimes import naive_utc_now_ms

    return naive_utc_now_ms()


def _count(ch_client: Any, table: str, where: str, params: dict[str, Any]) -> int:
    return int(
        ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} AND {where}",
            parameters=params,
        ).result_rows[0][0]
    )


def _api(url: str, mint: Callable[..., str], org: str) -> Callable[..., dict[str, Any]]:
    token = mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject="ana@acme.com",
        is_service_account=False,
    )

    def ok(op: str, **body: Any) -> dict[str, Any]:
        r = httpx.post(
            f"{url}/v1/{op}",
            json={"org": org, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=300.0,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        return r.json()

    return ok


def _left(census: dict[str, int]) -> dict[str, int]:
    return {t: n for t, n in census.items() if n and t != "loom.read_receipts"}


async def _census(org: str, scope_type: str, scope: str) -> dict[str, int]:
    from server.erasure.app import saga_steps
    from server.erasure.store import census

    async with stores():
        spellings = (
            await saga_steps.folded_spellings(org, scope) if scope_type == "user_id" else None
        )
        return _left(await census.residue_census(org, scope_type, scope, spellings=spellings))


@pytest.mark.slow
async def test_a_user_and_then_a_namespace_erasure_leave_no_row_in_scope(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, tag = unique_org("itemlinks"), uuid.uuid4().hex[:6]
    pub, acl, user = f"pub-{tag}", f"acl-{tag}", f"u-{tag}"
    ok = _api(control_plane_url, mint_test_token, org)
    # The call blocks in a thread, so the pause's poll resumes merges for the deletes.
    async with stores(), versions_kept(org, *TABLES):
        _seed_user(ch_client, org, pub, acl, user)
        out = await asyncio.to_thread(
            ok,
            "erasure.request",
            namespace=pub,
            scope_type="user_id",
            scope_value=user,
            requester="ops",
        )
    assert out["status"] == "completed", out
    assert _left(out["census"]) == {}
    params = {"org": org, "u": user, "pub": pub}
    for table in TABLES:
        assert _count(ch_client, table, "user_id = {u:String}", params) == 0, table
    links = ch_client.query(
        "SELECT namespace, owner_uri, to_address FROM loom.item_links WHERE org = {org:String}",
        parameters=params,
    ).result_rows
    assert links == [(f"{pub}~derived", "kb://d.md", "kb://a.md")]
    assert _count(ch_client, "loom.item_link_ends", "1", params) == 2
    for table in ("loom.document_facets", "loom.item_derivations", "loom.link_audit_labels"):
        assert _count(ch_client, table, "namespace = {pub:String}", params) == 1, table
    assert await _census(org, "user_id", user) == {}

    out = ok(
        "erasure.request", namespace=pub, scope_type="namespace", scope_value=pub, requester="ops"
    )
    assert out["status"] == "completed", out
    assert _left(out["census"]) == {}
    for table in TABLES:
        assert _count(ch_client, table, "namespace = {pub:String}", params) == 0, table
    assert _count(ch_client, "loom.item_links", "1", params) == 1  # the derived namespace's
    assert await _census(org, "namespace", pub) == {}


def _seed_user(ch_client: Any, org: str, pub: str, acl: str, user: str) -> None:
    """The user's rows in `pub`, in `acl` (a mirrored item's copy) and in the derived
    namespace, and other writers' rows beside them."""
    derived = f"{pub}~derived"
    mirrored = f"kb://shared/plan.md#{uuid.uuid4()}"
    seed = _Seed(ch_client, org)
    first = seed.link(pub, "kb://a.md", "kb://b.md", user)
    seed.insert(
        "loom.item_links",
        [
            # the user's link, written over by another writer: the key goes whole
            first,
            {**first, "user_id": "ana", "actor": "human:ana", "version": seed._next()},
            seed.link(acl, mirrored, "kb://b.md", user),
            # another writer's link to the user's person entity, and one that stays
            seed.link(derived, "kb://d.md", person_address(user), "ana"),
            seed.link(derived, "kb://d.md", "kb://a.md", "ana"),
        ],
    )
    seed.insert("loom.address_aliases", [seed.alias(pub, "kb://a.md", user)])
    seed.insert(
        "loom.document_facets",
        [seed.facet(pub, "kb://a.md", user), seed.facet(pub, "kb://c.md", "ana")],
    )
    seed.insert(
        "loom.item_derivations",
        [seed.derivation(pub, "kb://a.md", user), seed.derivation(pub, "kb://c.md", "ana")],
    )
    seed.insert(
        "loom.link_audit_labels",
        [seed.audit(pub, "kb://a.md", user), seed.audit(pub, "kb://c.md", "ana")],
    )


@pytest.mark.slow
async def test_a_held_items_rows_stay_until_the_release_leg(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    from server.erasure.app import hold_waits

    org, tag = unique_org("itemhold"), uuid.uuid4().hex[:6]
    ns = f"ih-{tag}"
    held, free = f"doc://held-{tag}.md", f"doc://free-{tag}.md"
    ok = _api(control_plane_url, mint_test_token, org)
    for uri in (held, free):
        ok(
            "knowledge.add",
            namespace=ns,
            source_uri=uri,
            title=uri,
            content=f"Planning notes of {uri}.\n\nThey name the launch date.",
        )
    seed = _Seed(ch_client, org)
    seed.insert(
        "loom.item_links",
        [seed.link(ns, held, "kb://b.md", "ana"), seed.link(ns, free, "kb://b.md", "ana")],
    )
    seed.insert("loom.address_aliases", [seed.alias(ns, held, "ana"), seed.alias(ns, free, "ana")])
    seed.insert("loom.document_facets", [seed.facet(ns, held, "ana"), seed.facet(ns, free, "ana")])
    placed = ok(
        "knowledge.legal_hold.place",
        namespace=ns,
        reason="Matter 2026-14",
        targets=[{"kind": "document", "value": held}],
    )
    hold_id = str(placed["hold"]["hold_id"])
    owned = "owner_uri = {u:String}"

    out = ok(
        "erasure.request", namespace=ns, scope_type="namespace", scope_value=ns, requester="ops"
    )
    assert out["status"] == "completed", out
    assert _left(out["census"]) == {}
    for table, where in (
        ("loom.item_links", owned),
        ("loom.item_link_ends", owned),
        ("loom.address_alias_owners", owned),
        ("loom.document_facet_items", "source_uri = {u:String}"),
    ):
        assert _count(ch_client, table, where, {"org": org, "u": held}) > 0, table
        assert _count(ch_client, table, where, {"org": org, "u": free}) == 0, table

    preview = ok("knowledge.legal_hold.release", namespace=ns, hold_id=hold_id, dry_run=True)
    ok(
        "knowledge.legal_hold.release",
        namespace=ns,
        hold_id=hold_id,
        confirm=hold_id,
        preview_sha256=preview["would_run"]["preview_sha256"],
    )
    async with stores():
        released = await hold_waits.run_released(org, ns)
    assert not released.left and released.finished == 1, released
    for table in TABLES:
        assert _count(ch_client, table, "namespace = {ns:String}", {"org": org, "ns": ns}) == 0
    assert await _census(org, "namespace", ns) == {}
