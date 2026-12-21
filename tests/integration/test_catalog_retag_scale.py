"""The catalogue retag at scale against a real ClickHouse: fifty thousand copies of one
source given a new card tag. Fails when a batch of RETAG_BATCH copies takes more than a
few dozen statements, when a page of copies is read with FINAL, when a page's read is not
bounded by its own copies, or when one owner retags too slowly for a source at
`knowledge_source_max_documents` copies to finish within
`knowledge_source_sync_full_interval_seconds` on the time each governance pass holds the
catalogue leg to. The copies are clones, made inside ClickHouse, of one document the sync
worker wrote in-process."""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = [pytest.mark.slow, pytest.mark.asyncio]

ORG = unique_org("cat-scale")
NAME = "all-hands"
# Copies of one source: a page read that scanned the namespace would read more than
# twenty-five times its bound.
COPIES = 50_000
TAG = "team:support"
# Statements of one batch, whatever its size up to RETAG_BATCH: the claim's take, stale
# check and release for each wave of 100 keys, the heads read, the suite admission, the
# chunk copy and its count check, the insert with its retirement, and the write effects
# of each 100 documents. A statement for each copy would be RETAG_BATCH.
BATCH_STATEMENTS = 32
GRANULE = 64  # loom.documents' index_granularity: a key range read reads whole granules
# Rows each address holds once retagged: the copy and its rewrite.
VERSIONS = 2
# The pass time the target holds the leg to: the share its retags have after the release
# leg and its own refresh phase, so the target holds when both take their whole share.
LEG_SECONDS = 60.0


def _seed(ch_client: Any, ns: str) -> None:
    config = {"provider": "zoom", "ids": ["84512345678"]}
    row = [ORG, ns, NAME, str(uuid.uuid4()), "recording", json.dumps(config), "not-sealed"]
    ch_client.insert(
        "loom.knowledge_sources",
        [[*row, "ana", True, "shared"]],
        column_names=[
            "org",
            "namespace",
            "name",
            "source_id",
            "kind",
            "config_json",
            "credential_enc",
            "created_by",
            "active",
            "credential_mode",
        ],
    )


def _clone(ch_client: Any, table: str, ns: str, uri: str, n: int) -> None:
    """`n` copies of the address's rows in `table`, each at its own address and, for a
    document, with its own id."""
    own_id = ", generateUUIDv4() AS doc_id" if table == "loom.documents" else ""
    ch_client.command(
        f"INSERT INTO {table} SELECT * EXCEPT (n) REPLACE"
        f" (concat(source_uri, '/', leftPad(toString(n), 6, '0')) AS source_uri{own_id})"
        f" FROM (SELECT * FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND source_uri = {uri:String}) AS one"
        " CROSS JOIN (SELECT number AS n FROM numbers({n:UInt32})) AS copies",
        parameters={"org": ORG, "ns": ns, "uri": uri, "n": n},
    )


async def _logged(tag: str) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    ch = get_client()
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        "SELECT query, read_rows FROM system.query_log WHERE type = 'QueryFinish'"
        " AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},
    )


async def test_one_owner_retags_fifty_thousand_copies_in_few_statements_and_in_time(
    ch_client: Any,
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.code.app.index.pass_budget import PassBudget
    from server.core import pg
    from server.core.ch import get_client, query_tag
    from server.knowledge.app import catalog_tags, source_sync
    from server.knowledge.domain import card_tags, kinds
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.knowledge.workers import source_governance
    from server.memory.domain.provenance import pipeline_actor
    from server.settings import settings

    if pg.enabled():
        pytest.skip("the copies are cloned in ClickHouse; the Postgres authority keeps heads")
    ns = f"cs-{uuid.uuid4().hex[:8]}"
    _seed(ch_client, ns)
    await get_client().connect()
    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    uri = f"https://acme.zoom.us/rec/{ns}/call"
    at = datetime(2026, 3, 9, 15, 0, tzinfo=UTC).isoformat()
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            {"id": "call", "name": uri, "modifiedTime": at},
            uri,
            "Speaker 1: the support rota for the quarter.",
            ingested_format="transcript",
        )
    for table in ("loom.documents", "loom.chunks"):
        _clone(ch_client, table, ns, uri, COPIES)

    owner = catalog_tags.source_owner(src)
    assert owner is not None
    wanted = card_tags.Wanted(
        admin=(TAG,),
        author_types=frozenset(kinds.author_types(src)),
        prefixes=card_tags.managed_prefixes(src),
        card_version=1,
    )
    tag = f"catalog-scale-{uuid.uuid4().hex[:8]}"
    started = time.monotonic()
    with query_tag(tag), pipeline_actor(SYNC_WORKER_ACTOR):
        result = await catalog_tags.retag(owner, wanted, None, PassBudget(started, started + 1800))
    took = time.monotonic() - started
    assert (result.rewritten, result.busy, result.pending) == (COPIES + 1, 0, False), result
    tagged, live, most = ch_client.query(
        "SELECT countIf(has(tags, {tag:String})), count(),"
        " (SELECT max(c) FROM (SELECT count() AS c FROM loom.documents"
        " WHERE org = {org:String} AND namespace = {ns:String} GROUP BY source_uri))"
        " FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND superseded_at IS NULL",
        parameters={"org": ORG, "ns": ns, "tag": TAG},
    ).result_rows[0]
    assert (tagged, live) == (COPIES + 1, COPIES + 1)
    assert most <= VERSIONS, most

    logged = await _logged(tag)
    batches = math.ceil((COPIES + 1) / catalog_tags.RETAG_BATCH)
    pages = math.ceil((COPIES + 1) / catalog_tags.SCAN_PAGE) + 1
    assert len(logged) <= batches * BATCH_STATEMENTS + pages + 2, len(logged)
    pages_read = [r for r in logged if "LIMIT 1 BY source_uri" in r["query"]]
    assert pages_read, "no copy page was read under the tag"
    # A page is read with no FINAL; the one FINAL read of the documents is each batch's
    # heads read under its claims, by address.
    assert not [r for r in pages_read if "FINAL" in r["query"]]
    finals = [r for r in logged if "loom.documents FINAL" in r["query"]]
    assert len(finals) <= batches, len(finals)
    # Each page reads its own copies' rows and a granule at each end of its range, never
    # the rest of the namespace, which holds COPIES / SCAN_PAGE times as many.
    bound = catalog_tags.SCAN_PAGE * VERSIONS + 2 * GRANULE
    page_reads = [int(r["read_rows"]) for r in pages_read]
    assert max(page_reads) <= bound < COPIES, (bound, page_reads)

    # The target: an owner at the copy bound is brought within the full check interval on
    # LEG_SECONDS of each pass, the passes running back to back while it is behind.
    gov = source_governance
    # The retags' window: the leg's stop less its refresh phase's, as the worker sets both.
    retags = gov.MAX_PASS_SECONDS * gov.CATALOG_SHARE - gov.MAX_PASS_SECONDS * gov.REFRESH_SHARE
    assert LEG_SECONDS <= retags, retags
    cycle = gov.MAX_PASS_SECONDS + settings.knowledge_source_governance_behind_interval_seconds
    seconds = settings.knowledge_source_sync_full_interval_seconds / cycle * LEG_SECONDS
    needed = settings.knowledge_source_max_documents / seconds
    rate = (COPIES + 1) / took
    print(
        f"catalogue retag: {COPIES + 1} copies in {took:.0f} s, {rate:.0f} copies/s,"
        f" {needed:.0f} needed, {len(logged)} statements, page reads {max(page_reads)} rows"
    )
    assert rate >= needed, (rate, needed)
