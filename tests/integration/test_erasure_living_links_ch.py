"""Erasure of the documents pages were built from, on the real schema: erasing a source's
namespace leaves no link row naming it, in either table, and the page built from it
reads the source as no longer available once the links leg observes it, with no address
in its mark; a user's erasure scrubs and deletes the edges naming the user's documents by
the typed edge key.

A defect these fail on: a scrub whose key tuple the tables refuse (the `Enum8` kind or
the `UUID` edge id compared as text), an older version that still names the erased
address, a reverse row left behind, a page whose source mark names the address, an
edge of the user's that a version another writer wrote over keeps serving, and an ended
edge that serves again, live, once its versions naming the user go.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.datetimes import naive_utc_now_ms  # noqa: E402
from server.erasure.store import mutations as erasure_mutations  # noqa: E402
from server.erasure.store import steps_living_documents as living_steps  # noqa: E402
from server.knowledge.app import link_pass  # noqa: E402
from server.knowledge.app.anchor_pass import AnchorPassResult  # noqa: E402
from server.knowledge.domain.document_links import target_key  # noqa: E402
from server.knowledge.store import document_links  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

SOURCE, PAGE = "kb/refunds.md", "kb/customer-faq.md"


def _count(ch: Any, table: str, where: str, params: dict[str, Any]) -> int:
    return int(
        ch.query(f"SELECT count() FROM {table} WHERE {where}", parameters=params).result_rows[0][0]
    )


@pytest.fixture
def merges_held(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Merges of both link tables stopped until the step's first delete: a merge would
    collapse the versions a test wrote before the step reads them, and a lightweight
    delete waits for merges, so they start again just before it."""
    tables = ("loom.document_links", "loom.document_link_targets")

    def merges(verb: str) -> None:
        for table in tables:
            ch_client.command(f"SYSTEM {verb} MERGES {table}")

    delete = erasure_mutations.run_lightweight_delete

    async def start_then_delete(*args: Any, **kwargs: Any) -> None:
        merges("START")
        await delete(*args, **kwargs)

    merges("STOP")
    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", start_then_delete)
    try:
        yield
    finally:
        merges("START")


def _edge(org: str, ns: str, page: str, **over: Any) -> document_links.LinkRow:
    """A new edge of `page` to SOURCE, both in `ns`."""
    fields: dict[str, Any] = {
        "org": org,
        "namespace": ns,
        "source_uri": page,
        "kind": "derived_from",
        "edge_id": str(uuid.uuid4()),
        "target_namespace": ns,
        "target_uri": SOURCE,
        "target_key": target_key(org, ns, SOURCE),
        "target_revision": 1,
        "target_revision_now": 1,
    }
    return document_links.link_row(**(fields | over))


def test_erasing_a_sources_namespace_leaves_no_link_naming_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("links-erase")
    src, pages = f"le-src-{uuid.uuid4().hex[:6]}", f"le-pg-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(
        org=org,
        namespaces=[src, pages],
        roles=["writer"],
        subject="ada@example.com",
        is_service_account=False,
    )

    def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(
            f"{control_plane_url}/v1/{op}",
            json={"org": org, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
        return r.json()

    post(
        "knowledge.upsert",
        {"namespace": src, "source_uri": SOURCE, "content": "# Refunds\n\n30 days.\n"},
    )
    post(
        "knowledge.upsert",
        {
            "namespace": pages,
            "source_uri": PAGE,
            "content": "# FAQ\n\nReturns within 30 days.\n",
            "derived_from": [{"namespace": src, "source_uri": SOURCE, "revision": 1}],
        },
    )

    async def erase() -> tuple[int, set[tuple[str, str]]]:
        n, scrubbed = await living_steps.delete_by_namespace(org, src)
        await link_pass.observe_documents(org, sorted(scrubbed), AnchorPassResult())
        return n, scrubbed

    _, scrubbed = run(erase)
    assert scrubbed == {(pages, PAGE)}
    named = "org = {org:String} AND (target_namespace = {ns:String} OR namespace = {ns:String})"
    params = {"org": org, "ns": src}
    assert _count(ch_client, "loom.document_links", named, params) == 0
    assert _count(ch_client, "loom.document_link_targets", named, params) == 0
    page = post("knowledge.get", {"namespace": pages, "source_uri": PAGE})
    assert page["derived_from"] == [
        {
            "readable": False,
            "state": "gone",
            "namespace": "",
            "source_uri": "",
            "title": "",
            "revision": 0,
            "revision_now": 0,
        }
    ]
    (mark,) = [m for m in page["stale_sections"] if m["cause"] == "source"]
    assert [p["state"] for p in mark["parts"]] == ["gone"]
    assert src not in str(mark) and SOURCE not in str(mark)
    stored = "org = {org:String} AND namespace = {ns:String} AND position(toString(parts), {src:String}) > 0"
    assert (
        _count(ch_client, "loom.document_marks", stored, {"org": org, "ns": pages, "src": src}) == 0
    )


def test_a_users_erasure_scrubs_and_deletes_the_edges_naming_their_documents(
    ch_client: Any, merges_held: None
) -> None:
    org = unique_org("links-user")
    ns, user = f"lu-{uuid.uuid4().hex[:6]}", f"u{uuid.uuid4().hex[:6]}"
    # another writer's page built from the user's document, and the user's own page
    others = _edge(org, ns, "kb/team-page.md", target_user_id=user)
    own = _edge(
        org, ns, "kb/own-page.md", user_id=user, target_user_id="-", target_uri="kb/team.md"
    )
    over_own = document_links.link_row(own, user_id="-", actor="human:bob")

    async def erase() -> tuple[int, set[tuple[str, str]]]:
        await document_links.insert([others, own])
        await document_links.insert([over_own])
        return await living_steps.delete_by_user(org, [user])

    _, touched = run(erase)
    assert {(ns, "kb/team-page.md"), (ns, "kb/own-page.md")} <= touched
    rows = list(
        ch_client.query(
            "SELECT source_uri, target_uri, target_key, target_user_id FROM loom.document_links"
            " WHERE org = {org:String} ORDER BY source_uri, version",
            parameters={"org": org},
        ).named_results()
    )
    # the user's own edge went whole, the version another writer wrote over it included;
    # the other page's edge names nothing now
    assert rows == [
        {"source_uri": "kb/team-page.md", "target_uri": "", "target_key": 0, "target_user_id": ""}
    ]
    named = "org = {org:String} AND (target_user_id = {u:String} OR user_id = {u:String})"
    assert _count(ch_client, "loom.document_link_targets", named, {"org": org, "u": user}) == 0


def test_a_users_erasure_never_brings_back_an_ended_edge(ch_client: Any, merges_held: None) -> None:
    """An edge read live while another writer owned its source, then while the user did,
    then ended by its page: the scrub leaves an ended edge, and deleting only its versions
    naming the user would serve the first one, live and naming the address, again. The
    edge goes whole, from both tables."""
    org = unique_org("links-ended")
    ns, user = f"le-{uuid.uuid4().hex[:6]}", f"u{uuid.uuid4().hex[:6]}"
    first = _edge(org, ns, "kb/team-page.md", target_user_id="bob")
    owned = document_links.link_row(first, target_user_id=user)
    ended = document_links.link_row(owned, tombstoned_at=naive_utc_now_ms())

    async def erase() -> tuple[int, set[tuple[str, str]]]:
        for version in (first, owned, ended):  # one insert would merge them
            await document_links.insert([version])
        return await living_steps.delete_by_user(org, [user])

    run(erase)
    for table in ("loom.document_links", "loom.document_link_targets"):
        assert _count(ch_client, table, "org = {org:String}", {"org": org}) == 0, table
