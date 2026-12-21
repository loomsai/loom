"""The revalidation pass against a real ClickHouse: its page read answers only the source's
own live copies, in address order, leaves out a copy retired after the address read while
its last address still moves past it, sends both statements with the query condition cache
off and reads near its page alone however many copies lie past it; and a whole sync turn
of a kind with a registered revalidator writes the changed record as a new version and
retires nothing. In this process, on this test's org only; skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import pytest

from server.clients import upstream_draw
from server.core.ch import get_client, query_tag
from server.knowledge.app import revalidation, source_sync
from server.knowledge.app.revalidation import (
    RevalidateResult,
    RevalidationCopy,
    RevalidationRun,
)
from server.knowledge.domain.revalidation import PAGE
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = [pytest.mark.usefixtures("ch_target_required")]

NS, TAG, NAME = "handbook", "source:policies", "policies"
_INSERT = {"max_threads": 2, "max_insert_threads": 1}


def _address(number: str) -> str:
    return f"concat('https://docs.example.com/p/', leftPad(toString({number}), 8, '0'))"


def _uri(n: int) -> str:
    return f"https://docs.example.com/p/{n:08d}"


def _write_copies(
    ch: Any,
    org: str,
    first: int,
    count: int,
    *,
    ns: str = NS,
    tag: str = TAG,
    version: int = 1,
    retired: bool = False,
    months_back: int = 0,
) -> None:
    """Copies the sync wrote at addresses `first`..`first + count`, ten days ago (and
    `months_back` months before), at `version`; `retired` writes them retired."""
    ch.command(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata, "
        "version, revision, actor, ingested_at, superseded_at) "
        f"SELECT {{org:String}}, {{ns:String}}, {_address('number')}, 'Leave policy.', "
        "[{tag:String}], toJSONString(map('ingested_from', concat('item-', toString(number)), "
        "'source_revision', concat('r', toString({version:UInt64})), 'source_link', "
        f"{_address('number')})), {{version:UInt64}}, {{version:UInt64}}, {{actor:String}}, "
        "now() - toIntervalDay(10) - toIntervalMonth({months:UInt64}), "
        "if({retired:Bool}, now(), NULL) FROM numbers({first:UInt64}, {count:UInt64})",
        parameters={
            "org": org,
            "ns": ns,
            "tag": tag,
            "version": version,
            "actor": SYNC_WORKER_ACTOR,
            "retired": retired,
            "months": months_back,
            "first": first,
            "count": count,
        },
        settings=_INSERT,
    )


def _statements(ch: Any, tag: str) -> list[tuple[int, int]]:
    """Each statement tagged `tag`: its rows read and its query condition cache setting."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT read_rows, Settings['use_query_condition_cache'] FROM system.query_log "
        "WHERE type = 'QueryFinish' AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows
    return [(int(read), int(cache or 1)) for read, cache in rows]


async def _page(org: str, after: str, limit: int, tag: str) -> tuple[list[dict[str, Any]], str]:
    client = get_client()
    await client.connect()
    try:
        with query_tag(tag):
            return await sources.revalidation_page(org, NS, TAG, after, limit, ch=client)
    finally:
        await client.disconnect()


async def test_a_page_reads_the_sources_own_live_copies_with_the_cache_off(ch_client: Any) -> None:
    """Fails when a page answers another source's, namespace's or org's copy, a retired
    copy, a copy out of order or without its fields, stops short of a retired copy's
    address, or sends a statement with the condition cache on."""
    org = unique_org("revalidate")
    _write_copies(ch_client, org, 0, 30)
    _write_copies(ch_client, org, 30, 5, tag="source:minutes")
    _write_copies(ch_client, org, 0, 5, ns="n2")
    _write_copies(ch_client, unique_org("revalidate"), 0, 5)
    # The last copy retired, in another monthly partition, so no merge folds its two rows
    # before the read: the address read still names it, the copy read does not.
    _write_copies(ch_client, org, 29, 1, version=2, retired=True, months_back=1)
    tag = f"it-revalidate-{uuid.uuid4().hex}"
    rows, last = await _page(org, "", 50, tag)
    assert [r["source_uri"] for r in rows] == [_uri(n) for n in range(29)]
    assert last == _uri(29)
    first = rows[0]
    assert set(first) == {"source_uri", "ingested_at", "metadata"}  # never the text
    metadata = json.loads(first["metadata"])
    assert (metadata["ingested_from"], metadata["source_revision"]) == ("item-0", "r1")
    assert metadata["source_link"] == _uri(0)
    # Nothing of the source past the retired copy: the next page ends the rotation.
    assert await _page(org, last, 50, tag) == ([], "")
    statements = _statements(ch_client, tag)
    assert len(statements) == 3  # two for the page, one for the empty page past it
    assert {cache for _, cache in statements} == {0}


@pytest.mark.slow
async def test_a_page_reads_near_its_own_range(ch_client: Any) -> None:
    """Fails when a page reads the copies past it: an open range under FINAL with a LIMIT
    reads to the end of the namespace on every page."""
    org = unique_org("revalidate")
    _write_copies(ch_client, org, 0, PAGE)
    _write_copies(ch_client, org, PAGE, 200_000)
    [[parts]] = ch_client.query(
        "SELECT uniqExact(_part) FROM loom.documents WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    tag = f"it-revalidate-{uuid.uuid4().hex}"
    rows, last = await _page(org, "", PAGE, tag)
    assert len(rows) == PAGE and last == _uri(PAGE - 1)
    read = sum(r for r, _ in _statements(ch_client, tag))
    # Each statement reads its page and at most two granules of 64 rows a part past it.
    assert read <= 2 * (PAGE + 2 * 64 * int(parts)), read


class _Changes:
    """A revalidator that writes a changed record for the first copy it is handed,
    through the sync's own write."""

    kind = "gdrive"

    def __init__(self) -> None:
        self.handed: list[list[str]] = []
        self.scoped: list[bool] = []

    def selects(self, copy: RevalidationCopy) -> bool:
        return True

    async def revalidate(
        self, src: KnowledgeSource, copies: Sequence[RevalidationCopy], run: RevalidationRun
    ) -> RevalidateResult:
        self.handed.append([c.source_uri for c in copies])
        self.scoped.append(upstream_draw.current() is not None)
        first = copies[0]
        f = {"id": first.file_id, "name": "Leave policy", "modifiedTime": "r2"}
        written = await source_sync.write_document(
            src,
            f,
            first.source_uri,
            "Leave policy, with the new carry-over rule.",
            ingested_format="markdown",
        )
        return RevalidateResult(checked=len(copies), changed=int(written))


async def test_a_sync_turn_ends_with_the_pass_and_retires_nothing(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn of a kind with a registered revalidator runs no pass, runs it
    outside the turn's draw scope, loses the changed record, retires a copy or records
    no rotation."""
    org = unique_org("revalidate")
    ns = f"rv-{uuid.uuid4().hex[:8]}"
    seed_source(ch_client, org, ns, NAME)
    _write_copies(ch_client, org, 0, 3, ns=ns)
    rv = _Changes()
    monkeypatch.setattr(revalidation, "_REGISTRY", {"gdrive": rv})

    async def listed_nothing(
        src: KnowledgeSource, state: dict[str, str], run: source_sync.Pass
    ) -> source_sync.TurnResult:
        return source_sync.TurnResult()

    monkeypatch.setattr(source_sync, "_turn_of", lambda src: listed_nothing)
    async with stores():
        src = await sources.get_source(org, ns, NAME)
        assert src is not None
        run = source_sync.Pass(budget=source_sync._budget(), left=40)
        turn = await source_sync._sync_turn(src, run, source_sync.PassResult())
        states = await sources.read_states(org, ns, {NAME: src.source_id})
    assert turn is not None and turn.status == "ok"
    assert rv.handed == [[_uri(n) for n in range(3)]] and rv.scoped == [True]
    live = ch_client.query(
        "SELECT source_uri, version, content FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND superseded_at IS NULL ORDER BY source_uri",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert [uri for uri, _, _ in live] == [_uri(n) for n in range(3)]
    (_, version, content), *_ = live
    assert version > 1 and "carry-over" in content
    detail = json.loads(states[NAME]["detail"])
    entry = detail[revalidation.STATE_KEY]
    assert entry["last"] == {
        "pass": "complete",
        "checked": 3,
        "changed": 1,
        "skipped": 0,
        "gone": 0,
        "moved": 0,
    }
    assert entry["previous_marks"][-1][0] == _uri(2)
