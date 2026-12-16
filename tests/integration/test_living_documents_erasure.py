"""A user's erasure of what documents derive, against a live ClickHouse with a real git
repository indexed commit by commit: every key that holds a version of the user goes
whole, with the episodes of the open marks it deletes, and the saga step asks the anchor
reconcile to parse the touched documents again from the text that stays.

A defect these fail on: an erasure that deletes only the user's versions, so an older
version of another writer comes back (a closed mark open again, a tombstoned anchor
live); an open key deleted while its current episode stays, so history serves an open
episode no open mark backs; a reconcile that never rebuilds the other writer's document;
and, once the user's documents are deleted, a worker cursor that still names an address
of one.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration._anchored_repo import Anchored, anchored_repo, episodes
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("kerase")
ADA, BOB = "ada", "bob"
BILLING = "src/billing.py"
CHARGE = """def charge(card, amount):
    total = amount + 1
    return total


def refund(card, amount):
    return amount
"""
# the tables documents derive whose keys keep versions until a merge
VERSIONED = (
    "loom.document_parses",
    "loom.document_anchors",
    "loom.document_open_marks",
    "loom.document_marks",
)
TEXT = (
    "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
    "Call `charge` with the card.\n\n## Refunds\n\n<!-- loom:covers src/billing.py#refund -->"
    "\n\nCall `refund`.\n"
)


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Anchored]:
    from server.knowledge.app import anchor_reconcile

    async def this_org() -> list[str]:
        return [ORG]  # a reconcile pass pages no other test's org

    monkeypatch.setattr(anchor_reconcile, "_orgs", this_org)
    async with anchored_repo(ORG, tmp_path, monkeypatch, {BILLING: CHARGE}) as env:
        yield env


@contextlib.asynccontextmanager
async def _versions_kept() -> AsyncIterator[None]:
    """Merges of VERSIONED paused for the block, so every version a write left is still a
    row when the erasure reads them (a merge keeps only a key's newest). A table's merges
    resume once a delete of this org is pending on it: a paused table never applies the
    mutation, which by then covers every version the erasure read."""
    from server.core.ch import get_client

    ch = get_client()
    paused = set(VERSIONED)
    for table in paused:
        await ch.execute(f"SYSTEM STOP MERGES {table}")

    async def resume_each_on_its_delete() -> None:
        while paused:
            pending = await ch.query_all(
                "SELECT DISTINCT database || '.' || table AS t FROM system.mutations"
                " WHERE NOT is_done AND position(command, {org:String}) > 0",
                {"org": f"'{ORG}'"},
            )
            for table in {str(r["t"]) for r in pending} & paused:
                await ch.execute(f"SYSTEM START MERGES {table}")
                paused.discard(table)
            await asyncio.sleep(0.05)

    resumer = asyncio.create_task(resume_each_on_its_delete())
    try:
        yield
    finally:
        resumer.cancel()
        for table in paused:
            await ch.execute(f"SYSTEM START MERGES {table}")


def _live_anchors(ch_client: Any, env: Anchored) -> set[str]:
    result = ch_client.query(
        "SELECT declared FROM loom.document_anchors FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND tombstoned_at IS NULL",
        parameters={"org": ORG, "ns": env.ns, "uri": env.uri},
    )
    return {r[0] for r in result.result_rows}


async def _open_episodes(env: Anchored) -> list[str]:
    """The sections whose episode reads open."""
    return sorted(m.section_path[-1] for m in await episodes(ORG, env.ns, env.uri) if m.open)


async def _erase(user: str, *, documents: bool = False) -> None:
    """The saga's living-documents step for `user`, after its documents step when
    `documents`, in the saga's order."""
    from server.erasure.app import saga_steps

    if documents:
        await saga_steps._step_delete_documents_by_user(ORG, user)
    await saga_steps._step_delete_living_documents_by_user(ORG, user)


async def _focused() -> list[list[list[str]]]:
    """The documents of each focus item the reconcile has not served yet."""
    from server.code.app import memory_links as code
    from server.knowledge.app.anchor_reconcile import FOCUS_PREFIX
    from server.knowledge.domain.anchor_check import CURSOR_NS

    items = await code.worker_cursors(f"{FOCUS_PREFIX}{ORG}/d/", namespace=CURSOR_NS)
    return [json.loads(v)["docs"] for v in items.values()]


async def _reconciled() -> None:
    from server.knowledge.app import anchor_reconcile
    from server.knowledge.app.anchor_pass import AnchorPassResult

    result = AnchorPassResult()
    await anchor_reconcile.reconcile(result, until=time.monotonic() + 60)
    assert not result.errors, result.errors


async def _current_record(env: Anchored) -> bool:
    from server.knowledge.store import document_parses, documents

    heads = await documents.document_heads(ORG, env.ns, [env.uri])
    rec = (await document_parses.records(ORG, env.ns, [env.uri])).get(env.uri)
    head = heads[env.uri]
    return document_parses.is_current(rec, content_sha256=head.content_sha256, version=head.version)


@pytest.mark.destructive
async def test_erasing_one_writer_reopens_nothing(indexed: Anchored, ch_client: Any) -> None:
    """Ada's sections are marked; Bob drops the Billing anchor (its part closes, its row
    is tombstoned) and the code span naming `charge`, which would anchor it
    automatically; Ada writes again. Erasing Bob brings back neither the closed mark nor
    the anchor, and the reconcile rebuilds the record from Ada's text."""
    env = indexed
    async with _versions_kept():
        await env.write(TEXT, user=ADA)
        await env.follow()
        changed = CHARGE.replace("amount + 1", "amount + 2").replace(
            "return amount", "return -amount"
        )
        await env.commit({BILLING: changed})
        await env.follow()
        assert set(await env.marks()) == {"Billing", "Refunds"}
        bobs = TEXT.replace("<!-- loom:covers src/billing.py#charge -->\n\n", "").replace(
            "Call `charge` with the card.", "Call charge with a card."
        )
        await env.write(bobs, user=BOB)
        await env.write(bobs.replace("# Guide\n", "# Guide\n\nRead this first.\n"), user=ADA)
        assert set(await env.marks()) == {"Refunds"}
        assert _live_anchors(ch_client, env) == {"src/billing.py#refund"}
        await _erase(BOB)
    assert set(await env.marks()) == {"Refunds"}
    assert await _open_episodes(env) == ["Refunds"]
    assert _live_anchors(ch_client, env) == {"src/billing.py#refund"}
    assert await _focused() == [[[env.ns, env.uri]]]

    await _reconciled()
    assert await _current_record(env)
    assert _live_anchors(ch_client, env) == {"src/billing.py#refund"}
    assert set(await env.marks()) == {"Refunds"}
    assert await _focused() == []


@pytest.mark.destructive
async def test_an_erased_open_key_leaves_no_open_episode(indexed: Anchored) -> None:
    """Bob's anchors open episode E1 on Billing; Ada's rewrite closes it and the next
    change opens E2 on the same open key, all Ada's. The key holds Bob's version, so it
    goes whole, and E2 with it: history serves no open episode, and the reconcile's
    parse of the text that stays opens none."""
    env = indexed
    async with _versions_kept():
        await env.write(TEXT, user=BOB)
        await env.follow()
        await env.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
        await env.follow()
        (first,) = (await env.marks()).values()
        await env.write(TEXT.replace("with the card.", "with a card; it adds two."), user=ADA)
        await env.commit({BILLING: CHARGE.replace("amount + 1", "amount + 3")})
        await env.follow()
        (second,) = (await env.marks()).values()
        assert second.mark_id != first.mark_id
        await _erase(BOB)
    assert await env.marks() == {}
    assert await _open_episodes(env) == []
    await _reconciled()
    assert await _current_record(env)
    assert await env.marks() == {}
    assert await _open_episodes(env) == []


async def test_a_purged_writers_documents_leave_no_cursor_naming_them(
    indexed: Anchored, ch_client: Any
) -> None:
    """Bob's own document waits on the follow's retry cursor (another writer held it
    during the pass). Once Bob's documents and what they derive are erased, and after the
    next reconcile pass, no version of any worker cursor names its address."""
    from server.knowledge.app import anchor_subject, source_claims

    env = indexed
    own = f"{env.uri}-bob"
    await env.write(TEXT, user=BOB, uri=own)
    await env.follow()
    held, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with source_claims.claim_source(ORG, env.ns, own, wait_s=0) as taken:
            assert taken
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await held.wait()
    try:
        await env.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
        await env.follow()
    finally:
        release.set()
        await holder
    retry = await anchor_subject.retry_cursor(ORG, env.trunk).read()
    assert retry == {"docs": [[env.ns, own]]}

    def naming() -> int:
        result = ch_client.query(
            "SELECT count() FROM loom.code_index_state"
            " WHERE position(state_value, {uri:String}) > 0 OR position(state_key, {uri:String}) > 0",
            parameters={"uri": own},
        )
        return int(result.result_rows[0][0])

    await _erase(BOB, documents=True)
    assert naming() == 0
    await _reconciled()
    assert naming() == 0
