"""The lineage edge store's rewrites on real SQL (clickhouse-local over schema.sql): a
stale copy never brings back text an erasure scrubbed, two writers at one version count
once, and the deleted and erasure forms answer in edges."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import steps_lineage
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
M2 = "00000000-0000-0000-0000-0000000000a2"
V1 = 1_000


def _edge(key: str = "decision:k", uri: str = "doc.md", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=("trunk", AGENT, "-", "-", key),
        doc_namespace="docs",
        source_uri=uri,
        memory_id=M1,
        section="Intro",
        doc_revision=2,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(Quote("ship it now", None, "", None, None, None, ""),),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        doc_user_id="u",
        version=V1,
    )
    base.update(over)
    return LineageEdge(**base)


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("decision_sources"), ddl("documents"))


async def _put(ch: Any, edge: LineageEdge, version: int | None = None) -> None:
    await ch.insert(store.TABLE, [store._row(edge, version or edge.version)])


async def _heads(ch: Any) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT memory_key, source_uri, state, cause, quotes, section, doc_user_id, pass_id,"
        " version FROM loom.decision_sources FINAL ORDER BY memory_key, source_uri"
    )


async def _versions(ch: Any) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT memory_key, source_uri, quotes, section, version FROM loom.decision_sources"
        " ORDER BY version"
    )


async def test_a_stale_act_after_a_scrub_writes_nothing(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    n = await store.set_edge_state([copy], state="retired", cause="deleted", ch=ch)
    assert n == 0
    (head,) = await _heads(ch)
    assert (head["state"], head["cause"], head["quotes"]) == ("live", "erasure", "[]")
    assert (head["section"], head["doc_user_id"]) == ("", "")
    assert all(v["quotes"] == "[]" and v["section"] == "" for v in await _versions(ch))


async def test_a_stale_drop_after_a_scrub_leaves_the_stamp(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    await store.drop_edges("o", [copy], ch=ch)
    (head,) = await _heads(ch)
    assert head["cause"] == "erasure"
    assert all(v["version"] > V1 for v in await _versions(ch))


async def test_a_stale_purge_write_after_a_scrub_leaves_the_stamp(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    await store.set_edge_state([copy], state="deleted", cause="retention", ch=ch)
    (head,) = await _heads(ch)
    assert head["source_uri"] == "doc.md" and head["cause"] == "erasure"


async def test_the_copys_text_is_never_written(ch: KeptCH) -> None:
    await _put(ch, _edge(quotes=()))
    copy = _edge(quotes=(Quote("x", None, "", None, None, None, ""),))
    assert await store.set_edge_state([copy], state="kept", kept_by="pinned", ch=ch) == 1
    (head,) = await _heads(ch)
    assert (head["state"], head["quotes"], head["version"]) == ("kept", "[]", V1 + 1)


async def test_changed_at_moves_only_on_a_state_change(ch: KeptCH) -> None:
    await _put(ch, _edge(state="kept"))
    await _put(ch, _edge(uri="b.md"))
    before = {
        r["source_uri"]: r["changed_at"]
        for r in await ch.query_all("SELECT source_uri, changed_at FROM loom.decision_sources")
    }
    kept, live = _edge(state="kept"), _edge(uri="b.md")
    await asyncio.sleep(0.01)
    await store.set_edge_state([kept], state="kept", judged_version=5, ch=ch)
    await store.set_edge_state([live], state="retired", cause="deleted", ch=ch)
    after = {
        r["source_uri"]: r["changed_at"]
        for r in await ch.query_all(
            "SELECT source_uri, changed_at FROM loom.decision_sources FINAL"
        )
    }
    assert after["doc.md"] == before["doc.md"] and after["b.md"] > before["b.md"]


async def test_a_batch_of_rewrites_lands_only_over_the_versions_read(ch: KeptCH) -> None:
    """Fails when one statement of a run's rewrites writes over a head that moved since
    its read, or writes a value that is not the edge's own."""
    read = _edge(uri="a.md", state="retired", cause="deleted")
    stamped = _edge(uri="b.md")
    for e in (read, stamped):
        await _put(ch, e)
    await _put(ch, replace(stamped, quotes=(), section="", cause="erasure"), V1 + 10**9)
    fresh = replace(
        read,
        memory_id=M2,
        state="live",
        cause="",
        section="Body",
        doc_revision=5,
        quotes=(Quote("ship it later", None, "", None, None, None, ""),),
        item_time=datetime(2026, 1, 2, 3, 4, 5),  # read back naive, in UTC
        source_name="wiki",
        doc_user_id="u2",
        judged_version=9,
    )
    missed = await store.rewrite_edges([(fresh, V1), (replace(stamped, memory_id=M2), V1)], ch=ch)
    assert [e.source_uri for e in missed] == ["b.md"]
    heads = {
        e.source_uri: e for e in (await store.edges_of_decisions("o", [read.key], ch=ch))[read.key]
    }
    got = heads["a.md"]
    assert got.version == V1 + 1
    assert replace(got, version=fresh.version, changed_at=None) == replace(
        fresh, outcome_quote_sha256=store._outcome_sha256(fresh), changed_at=None
    )
    assert (heads["b.md"].cause, heads["b.md"].quotes, heads["b.md"].memory_id) == (
        "erasure",
        (),
        M1,
    )


class _Competing(KeptCH):
    """Inserts `rival` after the rewrite and before its read-back."""

    rival: dict[str, Any] | None = None

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
        if self.rival is not None and "judged_version, quotes" in sql:
            rival, self.rival = self.rival, None
            await self.insert(store.TABLE, [rival])
        return await super().query_all(sql, params, settings=settings)


async def test_two_writers_at_one_version_count_once(tmp_path: Path) -> None:
    for own, answer in ((False, 0), (True, 1)):
        ch = _Competing(tmp_path / str(own), ddl("decision_sources"))
        copy = _edge()
        await _put(ch, copy)
        rival = store._row(replace(copy, state="refused"), V1 + 1)
        if own:
            rival = store._row(replace(copy, state="retired", cause="deleted", pass_id="p_1"), 0)
            rival["version"] = V1 + 1
            rival["quotes"] = store._row(copy, 0)["quotes"]
        ch.rival = rival
        n = await store.set_edge_state(
            [copy], state="retired", cause="deleted", pass_id="p_1", ch=ch
        )
        assert n == answer


async def test_the_deleted_form_answers_the_edges_that_landed(ch: KeptCH) -> None:
    first, second = _edge(uri="a.md"), _edge(uri="b.md", version=V1 + 5)
    await _put(ch, first)
    await _put(ch, second)
    stamp = replace(second, quotes=(), section="", cause="erasure")
    await _put(ch, stamp, V1 + 1_000_000_000)
    n = await store.set_edge_state(
        [first, second], state="deleted", cause="retention", pass_id="p_1", ch=ch
    )
    assert n == 1
    heads = {r["source_uri"]: r for r in await _heads(ch)}
    assert set(heads) == {"", "b.md"}
    assert (heads[""]["state"], heads[""]["cause"], heads[""]["pass_id"]) == (
        "deleted",
        "retention",
        "p_1",
    )
    assert heads["b.md"]["cause"] == "erasure"


async def test_the_erasure_form_counts_the_keys_left_with_no_edge(ch: KeptCH) -> None:
    k1, k2 = _edge(uri="a.md"), _edge(uri="b.md")
    j = _edge(key="decision:j")
    for e in (k1, k2, j):
        await _put(ch, e)
    await _put(ch, replace(j, quotes=()), time.time_ns() + 10**15)  # written after {now}
    n = await store.set_edge_state([k1, k2, j], state="deleted", cause="erasure", ch=ch)
    assert n == 2
    left = await ch.query_all("SELECT DISTINCT memory_key FROM loom.decision_sources")
    assert left == [{"memory_key": "decision:j"}]


async def test_the_cascade_counts_of_several_sources_come_from_one_read(ch: KeptCH) -> None:
    """Fails when a source's counts differ from its own `cascade_counts`, or a source
    with no edge is missing."""
    rows = [
        ("calls", "a.md", "retired"),
        ("calls", "b.md", "retired"),
        ("calls", "c.md", "deleted"),
        ("calls", "d.md", "live"),  # not the cascade's
        ("decks", "e.md", "kept"),
    ]
    for n, (source, uri, state) in enumerate(rows):
        edge = _edge(key=f"decision:{n}", uri=uri, source_name=source, state=state)
        await _put(ch, replace(edge, key=("docs", *edge.key[1:]), doc_namespace="docs"))
    # The same source's documents read from another namespace are that namespace's.
    other = _edge(key="decision:x", uri="z.md", source_name="calls", state="retired")
    await _put(ch, replace(other, key=("elsewhere", *other.key[1:]), doc_namespace="elsewhere"))
    names = ["calls", "decks", "notes"]
    found = await store.cascade_by_sources("o", "docs", names, ch=ch)  # type: ignore[arg-type]
    assert found == {"calls": {"retired": 2, "deleted": 1}, "decks": {"kept": 1}}
    for name in names:
        alone = await store.cascade_counts("o", "docs", source_name=name, ch=ch)  # type: ignore[arg-type]
        assert found.get(name, {}) == alone
