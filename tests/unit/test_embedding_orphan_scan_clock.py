"""The orphan reconciliation reads what just arrived on every pass, and one slice of
its walk over every memory.

`find_memories_without_embedding_rows(since_seconds=…)` narrows the anti-join to the
memories of the window and the embedding keys of their namespaces;
`find_orphans_in_slice` reads one slice of one org's keys on both sides.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.domain.repair_walk import KeySlice
from server.memory.workers import embedding as w
from server.settings import settings
from tests.unit.supervisor_fake import Passes


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls.append((sql, dict(params or {})))
        return []


class _TwoPhase(_CH):
    """Phase 1 returns one orphan key, so the scan goes on to phase 2."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        await super().query_all(sql, params)
        if len(self.calls) > 1:
            return []
        key = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
        return [{**key, "memory_key": "k"}]


@pytest.mark.asyncio
async def test_window_narrows_both_sides_of_the_anti_join() -> None:
    ch = _CH()
    out = await memory_repo.find_memories_without_embedding_rows(
        batch_size=100, embedding_model="served", since_seconds=900, ch=ch
    )
    assert out == []
    sql, params = ch.calls[0]
    assert "WITH recent AS" in sql and "SELECT DISTINCT org, namespace" in sql
    # the recent-namespace set is read without FINAL (a superset only widens the pruned side)
    recent = sql.split("WITH recent AS", 1)[1].split("SELECT m.org", 1)[0]
    assert (
        "FINAL" not in recent
        and "created_at > now() - toIntervalSecond({since_s:UInt32})" in recent
    )
    # right side pruned to those namespaces; left side to the window and those namespaces
    assert "WHERE tombstoned_at IS NULL AND (org, namespace) IN recent" in sql
    assert "(m.org, m.namespace) IN recent" in sql
    assert "m.created_at > now() - toIntervalSecond({since_s:UInt32})" in sql
    assert params["since_s"] == 900 and params["cand_lim"] == 200
    assert "LEFT ANTI JOIN" in sql and "FROM loom.memory AS m FINAL" in sql


@pytest.mark.asyncio
async def test_the_windowed_pass_joins_the_served_slot_on_the_content_hash() -> None:
    """A key whose live embedding row mirrors another text is served by that text's
    vector. A join on the identity alone matches it and never returns it: the windowed
    pass's right side is the served slot (scope `private`, the served model) and its
    join compares the row's hash with the head's, in the statement, so no namespace is
    read into the worker to be compared there."""
    ch = _CH()
    await memory_repo.find_memories_without_embedding_rows(
        batch_size=100, embedding_model="served", since_seconds=900, ch=ch
    )
    sql, params = ch.calls[0]
    right = sql.split("LEFT ANTI JOIN (", 1)[1].split(") AS e", 1)[0]
    assert "session_id, memory_key, content_sha256\n" in right
    assert "AND scope = 'private' AND embedding_model = {model:String}" in right
    assert params["model"] == "served"
    assert "AND toStringCutToZero(m.content_sha256) = e.content_sha256\n" in sql
    assert "'served'" not in sql  # bound, never formatted in


@pytest.mark.asyncio
async def test_a_slice_joins_on_the_identity_within_the_slice_on_both_sides() -> None:
    """The slice form joins on the identity alone and reads no hash; both sides name the
    org and the key range column by column, so the primary index prunes them, and its
    keys come in key order so a full batch can stop at its last key."""
    ch = _CH()
    key_slice = KeySlice("o", ("n", "a", "u", "s", "k1"), ("n", "b", "u", "s", "k9"))
    scan = await memory_repo.find_orphans_in_slice(batch_size=50, key_slice=key_slice, ch=ch)
    assert scan == memory_repo.SliceOrphans([], None)
    sql, params = ch.calls[0]
    assert "WITH recent" not in sql and "content_sha256" not in sql
    right = sql.split("LEFT ANTI JOIN (", 1)[1].split(") AS e", 1)[0]
    assert "embedding_model" not in right
    assert " AND org = {slice_org:String}" in right and "m.org = {slice_org:String}" in sql
    # both sides by all five columns, above `after` and up to `upto`: the embedding side
    # sorts scope and model before the memory key, and the index still prunes a slice's
    # edge groups by the memory key within each scope and model
    assert "(namespace > {slice_after_0:String} OR (namespace = {slice_after_0:String}" in right
    assert "memory_key > {slice_after_4:String}" in right
    assert "memory_key <= {slice_upto_4:String}" in right
    left = sql.split(") AS e", 1)[1]
    assert "m.memory_key > {slice_after_4:String}" in left
    assert "m.memory_key <= {slice_upto_4:String}" in left
    assert "(m.namespace, m.agent" not in sql  # a tuple comparison prunes nothing
    assert params["slice_org"] == "o" and params["slice_upto_1"] == "b"
    assert "ORDER BY m.namespace, m.agent, m.user_id, m.session_id, m.memory_key" in sql
    assert params["lim"] == 50


@pytest.mark.asyncio
async def test_a_full_batch_stops_at_its_last_key() -> None:
    ch = _TwoPhase()
    scan = await memory_repo.find_orphans_in_slice(
        batch_size=1, key_slice=KeySlice("o", None, None), ch=ch
    )
    assert scan.stopped_at == ("n", "a", "u", "s", "k")
    ch = _TwoPhase()
    scan = await memory_repo.find_orphans_in_slice(
        batch_size=2, key_slice=KeySlice("o", None, None), ch=ch
    )
    assert scan.stopped_at is None


@pytest.mark.asyncio
async def test_run_pass_reads_the_window_and_one_slice_and_no_full_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first pass reads the window and one slice of the walk, never every key."""
    seen: list[Any] = []

    async def _orphans(**kw: Any) -> list[dict[str, Any]]:
        seen.append(("window", kw["since_seconds"]))
        return []

    async def _slice(**kw: Any) -> memory_repo.SliceOrphans:
        seen.append(("slice", kw["key_slice"]))
        return memory_repo.SliceOrphans([], None)

    async def _org(after: str, **kw: Any) -> str | None:
        return "o" if after < "o" else None

    async def _end(org: str, after: Any, **kw: Any) -> None:
        return None

    async def _none(**kw: Any) -> list[dict[str, Any]]:
        return []

    class _Embedder:
        model_name = "fake"
        dim = 3

    monkeypatch.setattr(memory_repo, "find_memories_without_embedding_rows", _orphans)
    monkeypatch.setattr(memory_repo, "find_orphans_in_slice", _slice)
    monkeypatch.setattr(memory_repo, "next_memory_org", _org)
    monkeypatch.setattr(memory_repo, "slice_end", _end)
    monkeypatch.setattr(memory_repo, "find_embedding_stubs", _none)
    monkeypatch.setattr(w, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(settings, "embedding_worker_orphan_recent_seconds", 900)
    passes = Passes("embedding_worker")
    await passes.run(w.run_pass)
    assert seen == [("window", 900), ("slice", KeySlice("o", None, None))]
    # A zero window turns the windowed read off and leaves the walk.
    seen.clear()
    monkeypatch.setattr(settings, "embedding_worker_orphan_recent_seconds", 0)
    monkeypatch.setattr(settings, "repair_walk_interval_seconds", 0)
    await passes.run(w.run_pass)
    assert seen == []  # the walk ended after its one org; the next pass starts another
    await passes.run(w.run_pass)
    assert seen == [("slice", KeySlice("o", None, None))]


@pytest.mark.asyncio
async def test_phase_two_never_references_the_phase_one_cte() -> None:
    """The window's `(m.org, m.namespace) IN recent` must not ride the shared
    predicate into phase two, whose statement has no `recent` CTE (ClickHouse
    code 47 on every windowed pass, and orphaned memories never re-embedded).
    Phase two addresses exact keys; only the org/namespace filters may follow
    it."""

    ch = _TwoPhase()
    await memory_repo.find_memories_without_embedding_rows(
        batch_size=10, embedding_model="m", since_seconds=900, org_filter="o", ch=ch
    )
    assert len(ch.calls) == 2
    p1, p1_params = ch.calls[0]
    assert "WITH recent AS" in p1 and "(m.org, m.namespace) IN recent" in p1
    assert p1_params["since_s"] == 900
    p2, p2_params = ch.calls[1]
    assert "recent" not in p2, p2
    assert "toIntervalSecond" not in p2
    assert "m.org = {org_filter:String}" in p2  # the scope filter still applies
    assert "since_s" not in p2_params and p2_params["keys"] == [("o", "n", "a", "u", "s", "k")]
    assert "model" not in p2_params  # phase two has no placeholder for it


async def _scan(form: str, ch: Any, batch_size: int = 10) -> None:
    if form == "window":
        await memory_repo.find_memories_without_embedding_rows(
            batch_size=batch_size, embedding_model="m", since_seconds=900, ch=ch
        )
    else:
        await memory_repo.find_orphans_in_slice(
            batch_size=batch_size, key_slice=KeySlice("o", None, None), ch=ch
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["window", "slice"])
async def test_rows_that_are_never_embedded_are_not_orphans(form: str) -> None:
    """memory.set writes no embedding row for an episodic or profile row
    (`is_embedded`), so the reconcile must not stub and embed one either."""
    from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES

    ch = _CH()
    await _scan(form, ch)
    sql, params = ch.calls[0]
    assert "AND m.memory_type NOT IN {unsearchable:Array(String)}" in sql
    assert params["unsearchable"] == sorted(NON_SEARCHABLE_TYPES)


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["window", "slice"])
async def test_the_orphan_scan_skips_heads_younger_than_the_grace(
    form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write stores its memory rows, then their embedding rows. A head younger than the
    grace may sit between the two: a stub for it lands over the writer's vector, and its
    fill carries no conflict mark. Both forms of the scan, and the read of the rows it
    returns, take only a head at or below the cutoff: the clock less
    `orphan_vector_reconcile_grace_seconds`, in the version's nanoseconds."""
    from server.memory.store import sweeps

    drawn = 1_785_542_400 * 1_000_000_000
    monkeypatch.setattr(settings, "orphan_vector_reconcile_grace_seconds", 600)
    monkeypatch.setattr(sweeps, "next_version", lambda: drawn)
    ch = _TwoPhase()
    await _scan(form, ch)
    assert len(ch.calls) == 2
    for sql, params in ch.calls:
        assert "AND m.version <= {cutoff:UInt64}" in sql, sql
        assert params["cutoff"] == drawn - 600 * 1_000_000_000
        assert "m.created_at <" not in sql  # a rewrite carries created_at forward


def test_both_repair_scans_draw_one_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cutoff is the pass's version less the grace, never below zero: the rule the
    orphan vector reconcile's drift scan and this scan share."""
    monkeypatch.setattr(settings, "orphan_vector_reconcile_grace_seconds", 600)
    assert memory_repo.in_flight_cutoff(601 * 1_000_000_000) == 1_000_000_000
    assert memory_repo.in_flight_cutoff(5) == 0
    monkeypatch.setattr(settings, "orphan_vector_reconcile_grace_seconds", -1)
    assert memory_repo.in_flight_cutoff(7) == 7


def test_the_default_window_is_wider_than_the_default_grace() -> None:
    """The windowed pass reads memories created inside its window and takes only heads
    older than the grace. With a window at or below the grace it finds nothing, and
    only the walk repairs: the defaults keep the window the wider."""
    from server.settings import Settings

    fields = Settings.model_fields
    window = fields["embedding_worker_orphan_recent_seconds"].default
    assert window > fields["orphan_vector_reconcile_grace_seconds"].default
