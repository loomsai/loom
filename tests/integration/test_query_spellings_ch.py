"""The query spelling lookup against ClickHouse.

A whole-namespace lookup reads the spelling roll-up (`loom.memory_spelling_freq`) in one
statement, and its counts pick what the full counts over the default read set pick. The
refresh, the late-row fold and the rebuild count each row once however often they fold
it, a rebuild waits for another of the same namespace, and a user erasure leaves no
spelling only that user wrote. A narrowed lookup counts the caller's own rows at their
latest version, and never another user's or session's.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import leases
from server.erasure.store import census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_graph as graph_steps
from server.memory.domain import spelling_rollup_sql
from server.memory.domain.query_spelling import WORD_PATTERN, pick_spellings
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.spelling_rollup_sql import TABLE, VIEW, rebuild_claim
from server.memory.store import bm25_stats, term_freq
from server.memory.store.query_spellings import namespace_spelling_rows, spelling_rows

MODEL = "fake-spelling-test"
_MEMORY_IDENTITY = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
ORG = "~spelling"
# The stored vector column is quantized at Loom's standard width.
VEC = [0.1] * 3072


class _Async:
    """The async `query_all` the store calls, over the sync test client; each
    statement carries `tag` as its log_comment."""

    def __init__(self, client: Any, tag: str = "") -> None:
        self._c, self._tag = client, tag

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        settings = {"log_comment": self._tag} if self._tag else None
        return list(self._c.query(sql, parameters=params, settings=settings).named_results())


@pytest.fixture
async def ach() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def ns(ch_client: Any) -> Any:
    name = f"test-spelling-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
    yield name
    tables = ("loom.memory", "loom.memory_embeddings", "loom.shared", "loom.shared_versions")
    for table in (*tables, TABLE):
        ch_client.command(
            f"DELETE FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
            parameters={"org": ORG, "ns": name},
        )


def _insert(ch: Any, ns: str, rows: list[tuple[str, str, str, str, int]], **extra: Any) -> None:
    """rows: (memory_key, content, user_id, session_id, version); `extra` sets a column on
    every row. Both vector columns are quantized, so both carry a full-width vector."""
    cols = {
        "org": ORG,
        "namespace": ns,
        "agent": "a",
        "memory_type": "semantic",
        "scope": "private",
        "embedding_model": MODEL,
        "embedding_dim": len(VEC),
        "embedding": VEC,
        "memory_key_embedding_dim": len(VEC),
        "memory_key_embedding": VEC,
        **extra,
    }
    names = ["memory_key", "content_excerpt", "user_id", "session_id", "version", *cols]
    ch.insert(
        "loom.memory_embeddings",
        [[*row, *cols.values()] for row in rows],
        column_names=names,
    )


def _q(ns: str, **kw: Any) -> SearchQuery:
    return SearchQuery(
        org=ORG,
        namespace=ns,
        scope="private",
        agent="*",
        embedding_model=MODEL,
        query_vec=[],
        top_k=0,
        **kw,
    )


def _counts(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, int]:
    """The narrowed lookup's counts."""
    return asyncio.run(spelling_rows(_Async(ch), q, tokens))


def _full_counts(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, int]:
    """Every row's vote: a read of the whole read set at its latest version."""
    where, params = _build_where(q)
    params.update({"tokens": tokens, "word_re": WORD_PATTERN})
    rows = ch.query(
        f"""
        SELECT spelling, count() AS n
        FROM (
            SELECT arrayJoin(arrayDistinct(arrayFilter(
                       w -> lower(w) IN {{tokens:Array(String)}},
                       extractAll(e.content_excerpt, {{word_re:String}})))) AS spelling
            FROM loom.memory_embeddings AS e FINAL
            WHERE {" AND ".join(where)}
        )
        GROUP BY spelling
        """,
        parameters=params,
    ).named_results()
    return {str(r["spelling"]): int(r["n"]) for r in rows}


async def _rollup(ch: Any, ns: str, tokens: list[str]) -> dict[str, int]:
    return await namespace_spelling_rows(ch, ORG, ns, tokens)


async def _rebuild(ch: Any, ns: str) -> None:
    await term_freq.rebuild(ch, org=ORG, namespace=ns, planes=("spelling",))


async def _fold_past(ch: Any, version: int) -> None:
    """Run refresh passes until one has folded every version up to `version`, which a pass
    folds once it is 10 s old."""
    hwm = (
        "SELECT max(ts_hwm) AS v FROM loom.memory_spelling_freq"
        " WHERE org = '' AND namespace = '' AND word = '' AND spelling = ''"
    )
    for _ in range(60):
        await ch.execute(f"SYSTEM REFRESH VIEW {VIEW}")
        await ch.execute(f"SYSTEM WAIT VIEW {VIEW}")
        if int((await ch.query_one(hwm))["v"] or 0) >= version:
            return
        await asyncio.sleep(1)
    raise AssertionError(f"no refresh pass folded past {version}")


def _memory_row(ch: Any, ns: str, user: str, key: str) -> None:
    ch.insert(
        "loom.memory",
        [[ORG, ns, "a", user, "s", key, "fact", "a note", 1, []]],
        column_names=[*_MEMORY_IDENTITY, "memory_type", "value", "version", "tags"],
    )


def _copy(ch: Any, ns: str, user: str, key: str, text: str) -> None:
    """A shared copy of `user`'s memory `a1` and its search row, under the shared agent and
    no user, as a promote writes them."""
    row = {
        "org": ORG,
        "namespace": ns,
        "memory_key": key,
        "value": json.dumps(text),
        "memory_type": "semantic",
        "confidence": 1.0,
        "promoted_from": [f"{ORG}/{ns}/a/{user}/s/a1"],
        "promotion_event": str(uuid.uuid4()),
        "promoted_by": "explicit",
        "reversible_until": datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
        "version": time.time_ns(),
    }
    ch.insert("loom.shared", [list(row.values())], column_names=list(row))
    _insert(ch, ns, [(key, text, "-", "-", 1)], agent="_shared", scope="shared")


def _drop_link_queue(ch: Any, ns: str) -> None:
    """What `code_links.delete` removes: the link queue rows the memory inserts wrote."""
    ch.command(
        "DELETE FROM loom.memory_code_link_queue"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    )


async def _residue(ch: Any, user: str) -> dict[str, int]:
    return await census.table_residue(ORG, "user_id", user, ch=ch, spellings=[user])


async def _retire(ch: Any, user: str) -> None:
    with erasure_mutations.step_scope("memory.retire"):
        await graph_steps.retire_memory_by_user(ORG, user, ch=ch)


def _served_status_rows(ch: Any, ns: str) -> None:
    """Rows of every status and of the types a default search leaves out, deleted
    rows, rows without a vector and re-versioned keys."""
    _insert(ch, ns, [(f"c{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(3)])
    _insert(ch, ns, [(f"p{i}", "a datalakecatalog note", "u", "s", 1) for i in range(1)])
    _insert(ch, ns, [("k1", "the PREWHERE clause", "u", "s", 1)], status="conflicted")
    _insert(ch, ns, [("k2", "the PREWHERE clause", "u", "s", 1)])
    for status in ("tombstoned", "duplicate", "superseded", "rejected", "proposed"):
        _insert(ch, ns, [(status, "the DATALAKECATALOG engine", "u", "s", 1)], status=status)
    for memory_type in ("episodic", "profile", "reflection"):
        _insert(
            ch,
            ns,
            [(memory_type, "the DATALAKECATALOG engine", "u", "s", 1)],
            memory_type=memory_type,
        )
    _insert(ch, ns, [("stub", "the DATALAKECATALOG engine", "u", "s", 1)], embedding_dim=0)
    # A key re-versioned away from a spelling, and one re-versioned onto it.
    _insert(ch, ns, [("old", "the DATALAKECATALOG engine", "u", "s", 1)])
    _insert(ch, ns, [("old", "nothing to see", "u", "s", 2)])
    _insert(ch, ns, [("new", "a datalakecatalog note", "u", "s", 1)])
    _insert(ch, ns, [("new", "the DataLakeCatalog engine", "u", "s", 2)])


@pytest.mark.parametrize(
    ("slice_rows", "every"),
    [(spelling_rollup_sql.SLICE_ROWS, spelling_rollup_sql.SAMPLE_EVERY), (2, 1)],
)
async def test_the_rollup_counts_what_the_full_counts_count(
    ch_client, ach, ns, monkeypatch, slice_rows, every
):
    # A rebuild that folds the namespace a few keys a statement counts the same: every
    # version of a key falls in one range.
    monkeypatch.setattr(spelling_rollup_sql, "SLICE_ROWS", slice_rows)
    monkeypatch.setattr(spelling_rollup_sql, "SAMPLE_EVERY", every)
    _served_status_rows(ch_client, ns)
    await _rebuild(ach, ns)
    tokens = ["datalakecatalog", "prewhere"]
    full = _full_counts(ch_client, _q(ns), tokens)
    assert full == {"DataLakeCatalog": 4, "datalakecatalog": 1, "PREWHERE": 2}
    assert await _rollup(ach, ns, tokens) == full
    assert pick_spellings(tokens, full) == {
        "datalakecatalog": "DataLakeCatalog",
        "prewhere": "PREWHERE",
    }


def _granules(ch: Any, fold: str, params: dict[str, Any]) -> int:
    """The granules the index leaves a fold's SELECT to read."""
    select = fold.strip().split("\n", 1)[1]
    plan = ch.query(f"EXPLAIN indexes = 1 {select}", parameters=params).result_rows
    return min(
        int(line.split("Granules:")[1].split("/")[0])
        for (line,) in plan
        if "Granules:" in line and "/" in line
    )


async def test_a_rebuild_reads_each_range_of_the_namespace_once(ch_client, ach, ns, monkeypatch):
    # Each statement reads the granules of its range of the sort key, not the namespace's.
    monkeypatch.setattr(spelling_rollup_sql, "SLICE_ROWS", 1024)
    monkeypatch.setattr(spelling_rollup_sql, "SAMPLE_EVERY", 1)
    ch_client.command(
        """
        INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,
            memory_key, memory_type, scope, embedding_model, content_excerpt, embedding_dim,
            embedding, memory_key_embedding_dim, memory_key_embedding, version)
        SELECT {org:String}, {ns:String}, 'a', 'u', 's', concat('k', leftPad(toString(number),
               4, '0')), 'semantic', 'private', {model:String}, 'the DataLakeCatalog engine',
               3072, arrayWithConstant(3072, 0.1), 3072, arrayWithConstant(3072, 0.1), 1
        FROM numbers(4000)
        """,
        parameters={"org": ORG, "ns": ns, "model": MODEL},
    )
    sample = ch_client.query(
        spelling_rollup_sql.SAMPLE_SQL, parameters={"org": ORG, "ns": [ns], "every": 1}
    ).named_results()
    folds = spelling_rollup_sql.fold_slices(ORG, [ns], list(sample))
    assert len(folds) == 4
    whole = spelling_rollup_sql.fold_sql("org = {org:String} AND namespace = {ns:String}")
    namespace = _granules(ch_client, whole, {"org": ORG, "ns": ns})
    assert namespace >= 16
    assert all(_granules(ch_client, sql, params) <= namespace // 2 for sql, params in folds)
    await _rebuild(ach, ns)
    sliced = await _rollup(ach, ns, ["datalakecatalog"])
    assert sliced["DataLakeCatalog"] > 3900  # an estimate past uniqCombined's exact range
    # The ranges cover the namespace: folding it again in one statement changes nothing.
    await ach.execute(whole, params={"org": ORG, "ns": ns})
    assert await _rollup(ach, ns, ["datalakecatalog"]) == sliced


async def test_the_refresh_folds_the_served_rows(ch_client, ach, ns):
    # Rows written now are folded by the first pass once they are 10 s old; the
    # rebuild's counts are the refresh's.
    now = time.time_ns()
    rows = [(f"c{i}", "the DataLakeCatalog engine", "u", "s", now) for i in range(3)]
    _insert(ch_client, ns, rows)
    _insert(ch_client, ns, [("t", "the DATALAKECATALOG engine", "u", "s", now)], status="proposed")
    _insert(
        ch_client, ns, [("e", "the DATALAKECATALOG engine", "u", "s", now)], memory_type="episodic"
    )
    await _fold_past(ach, now)
    folded = await _rollup(ach, ns, ["datalakecatalog"])
    assert folded == {"DataLakeCatalog": 3}
    await _rebuild(ach, ns)
    assert await _rollup(ach, ns, ["datalakecatalog"]) == folded


async def test_a_late_row_is_folded_once(ch_client, ach, ns):
    _insert(ch_client, ns, [(f"c{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(2)])
    rows = [
        {
            "org": ORG,
            "namespace": ns,
            "agent": "a",
            "user_id": "u",
            "session_id": "s",
            "memory_key": f"c{i}",
            "version": 1,
            "embedding_dim": len(VEC),
            "tombstoned_at": None,
        }
        for i in range(2)
    ]
    assert await bm25_stats.index_late_rows(rows, ch=ach) == 2
    assert await _rollup(ach, ns, ["datalakecatalog"]) == {"DataLakeCatalog": 2}
    # A repeat, as from a retried write, changes no count.
    assert await bm25_stats.index_late_rows(rows, ch=ach) == 2
    assert await _rollup(ach, ns, ["datalakecatalog"]) == {"DataLakeCatalog": 2}


async def test_the_whole_namespace_lookup_is_one_read_of_the_rollup(ch_client, ach, ns):
    _insert(ch_client, ns, [(f"c{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(2)])
    await _rebuild(ach, ns)
    tag = f"spelling-{uuid.uuid4().hex}"
    got = await namespace_spelling_rows(
        _Async(ch_client, tag), ORG, ns, ["datalakecatalog", "prewhere"]
    )
    assert got == {"DataLakeCatalog": 2}
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT tables FROM system.query_log WHERE log_comment = {tag:String} "
        "AND type = 'QueryFinish' AND event_date >= yesterday()",
        parameters={"tag": tag},
    ).result_rows
    assert [list(tables) for (tables,) in logged] == [[TABLE]]


async def test_a_user_erasure_leaves_no_spelling_only_that_user_wrote(ch_client, ach, ns):
    # Written just before the erasure: no pass has folded the live versions yet, and one
    # that runs after the rebuild finds none of them, as the erasure deleted them.
    user = f"alice-{uuid.uuid4().hex[:6]}"
    now = time.time_ns()
    _memory_row(ch_client, ns, user, "a0")
    _insert(
        ch_client,
        ns,
        [(f"a{i}", "the DataLakeCatalog engine", user, "s", now) for i in range(2)],
    )
    # bob's rows are newer than any of alice's: a pass that folds past them reads every
    # version as old as hers
    _insert(ch_client, ns, [("b1", "the PREWHERE clause", "bob", "s", now + 2)])
    _insert(ch_client, ns, [("b2", "the DataLakeCatalog engine", "bob", "s", now + 2)])
    await _rebuild(ach, ns)
    tokens = ["datalakecatalog", "prewhere"]
    assert await _rollup(ach, ns, tokens) == {"DataLakeCatalog": 3, "PREWHERE": 1}
    # alice deleted her keys just before the erasure: each key's newest version is
    # tombstoned and its older live version is still there, which the erasure deletes too.
    rows = [(f"a{i}", "the DataLakeCatalog engine", user, "s", now + 1) for i in range(2)]
    erased_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    _insert(ch_client, ns, rows, status="tombstoned", tombstoned_at=erased_at)
    with erasure_mutations.step_scope("memory_embeddings.tombstone"):
        assert await graph_steps.delete_search_rows_by_user(ORG, user, ch=ach) == 4
    await _retire(ach, user)
    # bob's own DataLakeCatalog row stays; alice's two leave the count.
    assert await _rollup(ach, ns, tokens) == {"DataLakeCatalog": 1, "PREWHERE": 1}
    await _fold_past(ach, now + 2)
    assert await _rollup(ach, ns, tokens) == {"DataLakeCatalog": 1, "PREWHERE": 1}
    assert (await _residue(ach, user))[TABLE] == 0


async def test_memory_retire_deletes_a_search_row_of_the_user_written_since_before_it_rebuilds(
    ch_client, ach, ns
):
    # A write of alice's that lands after `memory_embeddings.tombstone`: `memory.retire`
    # deletes her search row before it rebuilds the counts, while her memory row still names
    # the namespace.
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _memory_row(ch_client, ns, user, "a1")
    _insert(ch_client, ns, [("a1", "the PREWHERE clause", user, "s", 1)])
    _insert(ch_client, ns, [("b1", "the PREWHERE clause", "bob", "s", 1)])
    await _rebuild(ach, ns)
    with erasure_mutations.step_scope("memory_embeddings.tombstone"):
        await graph_steps.delete_search_rows_by_user(ORG, user, ch=ach)
    _memory_row(ch_client, ns, user, "a2")
    _insert(ch_client, ns, [("a2", "a Zyxwvutq note", user, "s", 2)])
    await _rebuild(ach, ns)  # as a refresh pass folds it
    await _retire(ach, user)
    assert await _rollup(ach, ns, ["prewhere", "zyxwvutq"]) == {"PREWHERE": 1}
    residue = await _residue(ach, user)
    assert (residue["loom.memory_embeddings"], residue[TABLE]) == (0, 0)


async def test_a_search_row_written_during_memory_retire_reruns_it_alone(ch_client, ach, ns):
    # A write of alice's that lands while `memory.retire` runs, after it deleted her search
    # rows: her memory row goes with the step's last delete, her search row stays and a pass
    # folds it. The census reruns `memory.retire` alone, which reads the namespace from that
    # row before it deletes it, then rebuilds the counts.
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _memory_row(ch_client, ns, user, "a1")
    _insert(ch_client, ns, [("a1", "the PREWHERE clause", user, "s", 1)])
    _insert(ch_client, ns, [("b1", "the PREWHERE clause", "bob", "s", 1)])
    await _rebuild(ach, ns)
    with erasure_mutations.step_scope("memory_embeddings.tombstone"):
        await graph_steps.delete_search_rows_by_user(ORG, user, ch=ach)
    await _retire(ach, user)
    tokens = ["prewhere", "zyxwvutq"]
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1}
    _insert(ch_client, ns, [("a2", "a Zyxwvutq note", user, "s", 2)])
    await _rebuild(ach, ns)
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1, "Zyxwvutq": 1}
    _drop_link_queue(ch_client, ns)
    residue = await _residue(ach, user)
    assert residue["loom.memory_embeddings"] == 1 and residue[TABLE] > 0
    assert census.steps_to_reopen(residue, "user_id") == {"memory.retire"}
    await _retire(ach, user)
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1}
    residue = await _residue(ach, user)
    assert (residue["loom.memory_embeddings"], residue[TABLE]) == (0, 0)


@pytest.mark.parametrize("before_the_rebuild", [False, True], ids=["after", "during"])
async def test_a_shared_copy_promoted_since_reruns_memory_retire_alone(
    ch_client, ach, ns, monkeypatch, before_the_rebuild
):
    # A copy of alice's memory promoted once `memory.retire` ran, or while it ran, after it
    # deleted the copies: the copy and its search row stay, and its search row, under the
    # shared agent and no user, is folded. The census reruns `memory.retire` alone, which
    # reads the namespace from the copy before it deletes it, then rebuilds the counts.
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _memory_row(ch_client, ns, user, "a1")
    _insert(ch_client, ns, [("a1", "the PREWHERE clause", user, "s", 1)])
    _insert(ch_client, ns, [("b1", "the PREWHERE clause", "bob", "s", 1)])
    await _rebuild(ach, ns)
    with erasure_mutations.step_scope("memory_embeddings.tombstone"):
        await graph_steps.delete_search_rows_by_user(ORG, user, ch=ach)
    rebuild = graph_steps.rebuild_spellings_by_user

    async def promote_then_rebuild(*args: Any, **kw: Any) -> int:
        _copy(ch_client, ns, user, "copy", "a Zyxwvutq note")
        return await rebuild(*args, **kw)

    if before_the_rebuild:
        with monkeypatch.context() as m:
            m.setattr(graph_steps, "rebuild_spellings_by_user", promote_then_rebuild)
            await _retire(ach, user)
    else:
        await _retire(ach, user)
        _copy(ch_client, ns, user, "copy", "a Zyxwvutq note")
        await _rebuild(ach, ns)  # as a refresh pass folds it
    tokens = ["prewhere", "zyxwvutq"]
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1, "Zyxwvutq": 1}
    _drop_link_queue(ch_client, ns)
    copies = ("loom.shared", "loom.shared_versions", "loom.memory_embeddings")
    residue = await _residue(ach, user)
    assert {t: residue[t] for t in copies} == dict.fromkeys(copies, 1)
    assert census.steps_to_reopen(residue, "user_id") == {"memory.retire"}
    await _retire(ach, user)
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1}
    residue = await _residue(ach, user)
    assert {t: residue[t] for t in (*copies, TABLE)} == dict.fromkeys((*copies, TABLE), 0)


async def test_memory_retire_rebuilds_the_counts_after_deleting_a_summary_written_since(
    ch_client, ach, ns
):
    # A summary of alice's memory, under another identity, written after
    # `consolidated.tombstone` ran: `memory.retire` deletes its search row, then rebuilds
    # the counts, which lose its words with it.
    ch_client.insert(
        "loom.memory",
        [[ORG, ns, "a", "alice", "s", "a1", "fact", "alice's note", 1, []]],
        column_names=[*_MEMORY_IDENTITY, "memory_type", "value", "version", "tags"],
    )
    summary = [("topic", "the DataLakeCatalog engine", "-", "-", 1)]
    _insert(ch_client, ns, summary, tags=["consolidated", "src:a1"])
    _insert(ch_client, ns, [("b1", "the PREWHERE clause", "bob", "s", 1)])
    await _rebuild(ach, ns)
    tokens = ["datalakecatalog", "prewhere"]
    assert await _rollup(ach, ns, tokens) == {"DataLakeCatalog": 1, "PREWHERE": 1}
    with erasure_mutations.step_scope("memory.retire"):
        await graph_steps.retire_memory_by_user(ORG, "alice", ch=ach)
    assert await _rollup(ach, ns, tokens) == {"PREWHERE": 1}


async def test_a_rebuild_waits_while_another_holds_the_namespace(ch_client, ach, ns):
    # A fold lands when it ends: one rebuild at a time per namespace, so no fold that read
    # rows another rebuild's erasure has since deleted lands after that one's delete.
    _insert(ch_client, ns, [(f"c{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(2)])
    other = await leases.take(rebuild_claim(ORG, ns), ttl_s=30, ch=ach)
    assert other is not None
    rebuild = asyncio.create_task(_rebuild(ach, ns))
    await asyncio.sleep(2)
    assert not rebuild.done()
    await other.release()
    await rebuild
    assert await _rollup(ach, ns, ["datalakecatalog"]) == {"DataLakeCatalog": 2}


async def test_the_user_census_counts_the_rollup_while_a_search_row_of_the_user_lives(
    ch_client, ach, ns
):
    _insert(ch_client, ns, [("a1", "the DataLakeCatalog engine", "alice", "s", 1)])
    await _rebuild(ach, ns)
    residue = await census.table_residue(ORG, "user_id", "alice", ch=ach, spellings=["alice"])
    assert residue[TABLE] == 2  # DataLakeCatalog and engine


def test_a_user_pinned_read_never_sees_another_users_spelling(ch_client, ns):
    _insert(ch_client, ns, [("k2", "DataLakeCatalog bug", "u2", "s2", 1)])
    assert _counts(ch_client, _q(ns, user_id="u1"), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, user_id="u2"), ["datalakecatalog"]) == {"DataLakeCatalog": 1}


def test_a_session_pinned_read_never_sees_another_sessions_spelling(ch_client, ns):
    _insert(ch_client, ns, [("k2", "DataLakeCatalog bug", "u1", "s2", 1)])
    assert _counts(ch_client, _q(ns, session_id="s1"), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, session_ids=["s1"]), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, session_id="s2"), ["datalakecatalog"]) == {
        "DataLakeCatalog": 1
    }


def test_a_narrowed_read_counts_the_latest_version(ch_client, ns):
    _insert(ch_client, ns, [("k1", "DataLakeCatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k1", "datalakecatalog", "u", "s", 2)])
    _insert(ch_client, ns, [("k2", "datalakecatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k2", "DataLakeCatalog", "u", "s", 2)])
    _insert(ch_client, ns, [("k3", "DataLakeCatalog", "u", "s", 1)])
    erased_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    _insert(
        ch_client,
        ns,
        [("k3", "DataLakeCatalog", "u", "s", 2)],
        status="tombstoned",
        tombstoned_at=erased_at,
    )
    q = _q(ns, user_id="u")
    assert _counts(ch_client, q, ["datalakecatalog"]) == {
        "DataLakeCatalog": 1,
        "datalakecatalog": 1,
    }


def test_a_narrowed_read_counts_whole_words_once_per_row(ch_client, ns):
    rows = [
        ("k1", "datalakecatalogue datalakecatalog2 x_datalakecatalog", "u", "s", 1),
        ("k2", "the DataLakeCatalog DataLakeCatalog engine", "u", "s", 1),
    ]
    _insert(ch_client, ns, rows)
    assert _counts(ch_client, _q(ns, user_id="u"), ["datalakecatalog"]) == {"DataLakeCatalog": 1}
