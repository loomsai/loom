"""The term-frequency and doc-stats aggregates and the spelling counts hold a
namespace's vocabulary and are erased with it; a user erasure rebuilds the
spelling counts of the user's namespaces."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.claims_fake import FakeLockTable
from tests.unit.clock_fake import ManualClock

_WAIT = "SYSTEM WAIT VIEW loom.memory_spelling_freq_refresh"
_SAMPLE = "SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory_embeddings"


class _FakeCH:
    """Counts per table; `search_rows` the search rows per namespace, of which the sample
    a rebuild reads holds one in `every` (none when not named), `held` the live rebuild
    claim each read of the lease table finds (none once they run out) and `holder` who
    holds it."""

    def __init__(
        self,
        counts: dict[str, int],
        namespaces: tuple[str, ...] = (),
        *,
        search_rows: dict[str, int] | None = None,
        held: tuple[str, ...] = (),
        holder: str = "host-b:2:0b1c2d3e",
    ) -> None:
        self.counts = counts
        self.namespaces = namespaces
        self.search_rows = search_rows or {}
        self.held = list(held)
        self.holder = holder
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.counted: list[str] = []

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if "SELECT holder" in sql and "loom._migration_lock" in sql:
            return {"holder": self.holder, "acquired_at": datetime.now(UTC), "stale": False}
        if "loom._migration_lock" in sql:
            return {"name": self.held.pop(0), "stale": False} if self.held else None
        table = " ".join(sql.split()).split("FROM ")[1].split(" ")[0]
        self.counted.append(table)
        return {"n": self.counts.get(table, 0)}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append((" ".join(sql.split()), dict(params or {})))

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if sql.startswith("SELECT DISTINCT namespace"):
            return [{"namespace": ns} for ns in self.namespaces]
        if sql.startswith(_SAMPLE):
            assert params is not None
            key = {"agent": "a", "user_id": "-", "session_id": "-"}
            return [
                {"namespace": ns, **key, "memory_key": f"k{i:06}"}
                for ns in params["ns"]
                for i in range(self.search_rows.get(ns, 0) // params["every"])
            ]
        return [
            {
                "mutation_id": "mutation_1.txt",
                "is_done": 1,
                "parts_to_do": 0,
                "latest_fail_reason": "",
            }
        ]


def _claims(monkeypatch: pytest.MonkeyPatch, ch: _FakeCH) -> None:
    """Each rebuild claim shows in `ch.executed` as `take <name>`, then `release <name>`,
    or `expire <name>` when the block left it to expire (`Lease.let_expire`, after which
    the release deletes nothing)."""
    from server.core import leases

    @asynccontextmanager
    async def cluster_lease(name: str, **_kw: Any) -> AsyncIterator[Any]:
        ch.executed.append((f"take {name}", {}))
        claim = SimpleNamespace(expired=False)
        claim.let_expire = lambda: setattr(claim, "expired", True)
        try:
            yield claim
        finally:
            ch.executed.append((f"{'expire' if claim.expired else 'release'} {name}", {}))

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)


class _LockedCH(FakeLockTable):
    """The lease table, with real leases taken on it, beside the statements of a user
    rebuild over namespaces a and b. The fold runs until the test cuts it off."""

    def __init__(self) -> None:
        super().__init__()
        self.folding = asyncio.Event()
        self.fold_bound = 0.0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        if sql.startswith("SELECT DISTINCT namespace"):
            return [{"namespace": "a"}, {"namespace": "b"}]
        if sql.startswith(_SAMPLE):
            return []
        return await super().query_all(sql, params)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        from server.core.ch import statement_timeout_var

        if sql.startswith("SYSTEM"):
            return
        if "INSERT INTO loom.memory_spelling_freq" in sql:
            self.fold_bound = statement_timeout_var.get()
            self.folding.set()
            await asyncio.Event().wait()
        await super().execute(sql, params, **kw)


async def _three(*_a: Any, **_kw: Any) -> int:
    return 3


def test_every_aggregate_table_is_deleted_by_namespace_and_empty_ones_are_skipped() -> None:
    from server.erasure.store.steps_memory import (
        TERM_AGGREGATE_TABLES,
        delete_term_aggregates_by_namespace,
    )

    assert set(TERM_AGGREGATE_TABLES) == {
        "loom.memory_term_freq",
        "loom.memory_doc_stats",
        "loom.chunk_term_freq",
        "loom.session_term_freq",
        "loom.memory_spelling_freq",
    }
    ch = _FakeCH(
        {
            "loom.memory_term_freq": 120,
            "loom.memory_doc_stats": 0,
            "loom.chunk_term_freq": 7,
            "loom.memory_spelling_freq": 3,
        }
    )
    n = asyncio.run(delete_term_aggregates_by_namespace("o", "ns", ch=ch))
    assert n == 130
    assert ch.counted == list(TERM_AGGREGATE_TABLES)  # every table counted, in order
    # A spelling pass that may have read the namespace's deleted rows ends first.
    wait, *deletes = ch.executed
    assert wait[0] == _WAIT
    deleted = [sql.split("ALTER TABLE ")[1].split(" ")[0] for sql, _ in deletes]
    assert deleted == [
        "loom.memory_term_freq",
        "loom.chunk_term_freq",
        "loom.memory_spelling_freq",
    ]  # empty one skipped
    for sql, params in deletes:
        assert "DELETE WHERE (org = {org:String} AND namespace = {ns:String})" in sql
        assert "mutations_sync = 0" in sql
        assert {k: v for k, v in params.items() if k != "erasure_mutation_tag"} == {
            "org": "o",
            "ns": "ns",
        }


def test_namespace_saga_erases_the_aggregates_after_the_rows_they_derive_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import saga as erasure

    names: list[str] = []

    async def _fake_step(
        *, step_name: str, step_fn: Any, completed: set[str], row: dict[str, Any], **kw: Any
    ) -> Any:
        names.append(step_name)
        return None

    monkeypatch.setattr(erasure, "_do_step", _fake_step)
    monkeypatch.setattr("server.erasure.app.backends.all_backends", lambda: [])
    asyncio.run(erasure._saga_namespace("o", "ns", completed=set(), row={}))
    assert "term_aggregates.delete" in names
    assert names.index("term_aggregates.delete") > names.index("memory_embeddings.tombstone")
    assert names.index("term_aggregates.delete") > names.index("procedure_runs.delete")


def test_a_user_erasure_rebuilds_the_spelling_counts_of_the_users_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.store.steps_memory import rebuild_spellings_by_user

    ch = _FakeCH(
        {"loom.memory_spelling_freq": 40},
        namespaces=("b", "a"),
        search_rows={"a": 10, "b": 450_000},
    )
    _claims(monkeypatch, ch)
    assert asyncio.run(rebuild_spellings_by_user("o", "alice", deleted_from=(), ch=ch)) == 40
    wait, take_a, take_b, delete, *folds, release_b, release_a = ch.executed
    assert wait[0] == _WAIT
    # After the wait, one delete over every namespace, under every namespace's claim,
    # taken in order, then each namespace's fold, a statement per range of about 200k of
    # its rows, cut at its sampled keys.
    assert (take_a[0], take_b[0]) == ("take spelling.rebuild/o/a", "take spelling.rebuild/o/b")
    assert delete[0].startswith("ALTER TABLE loom.memory_spelling_freq DELETE WHERE")
    assert "namespace IN {ns:Array(String)}" in delete[0]
    assert delete[1]["org"] == "o" and delete[1]["ns"] == ["a", "b"]
    for sql, _ in folds:
        assert sql.startswith("INSERT INTO loom.memory_spelling_freq")
        assert "FROM loom.memory_embeddings FINAL" in sql
        assert "namespace = {ns:String} AND org = {slice_org:String}" in sql
        assert "tombstoned_at IS NULL" in sql
    assert [(p["ns"], p.get("slice_after_3"), p.get("slice_upto_3")) for _, p in folds] == [
        ("a", None, None),
        ("b", None, "k000194"),
        ("b", "k000194", "k000389"),
        ("b", "k000389", None),
    ]
    assert all(p["slice_org"] == "o" for _, p in folds)
    assert (release_b[0], release_a[0]) == (
        "release spelling.rebuild/o/b",
        "release spelling.rebuild/o/a",
    )


def test_a_user_with_no_rows_rebuilds_nothing() -> None:
    from server.erasure.store.steps_memory import rebuild_spellings_by_user

    ch = _FakeCH({"loom.memory_spelling_freq": 40})
    assert asyncio.run(rebuild_spellings_by_user("o", "alice", deleted_from=(), ch=ch)) == 0
    assert ch.executed == []


def test_the_user_saga_rebuilds_the_spelling_counts_after_the_search_rows_leave() -> None:
    # `memory.retire` rebuilds them, after the steps that delete the search rows
    from server.erasure.app.saga_steps import USER_STEPS

    names = [name for name, _ in USER_STEPS]
    at = names.index("memory.retire")
    for before in ("memory_embeddings.tombstone", "consolidated.tombstone", "shared.tombstone"):
        assert names.index(before) < at, before


def test_a_live_search_row_of_the_user_reruns_memory_retire_alone() -> None:
    # `memory_embeddings.tombstone` would delete the row first, and with it what names its
    # namespace for the rebuild
    from server.erasure.store import census

    residue = {"loom.memory_embeddings": 1, "loom.memory_spelling_freq": 2}
    assert census.steps_to_reopen(residue, "user_id") == {"memory.retire"}
    assert census.steps_to_reopen(residue, "namespace") == {
        "memory_embeddings.tombstone",
        "term_aggregates.delete",
    }


def test_a_shared_copy_of_the_user_reruns_memory_retire_alone() -> None:
    # `shared.tombstone` would delete the copy and its search row first, and with them what
    # names the copy's namespace for the rebuild
    from server.erasure.store import census

    residue = {"loom.shared": 1, "loom.shared_versions": 1, "loom.memory_embeddings": 1}
    assert census.steps_to_reopen(residue, "user_id") == {"memory.retire"}
    assert census.steps_to_reopen(residue, "namespace") == {
        "shared.tombstone",
        "shared_versions.delete",
        "memory_embeddings.tombstone",
    }


def _clocked(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    from server.erasure.store import steps_memory

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(steps_memory, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(steps_memory, "asyncio", SimpleNamespace(sleep=clock.async_sleep))
    return clock


def test_a_user_rebuild_also_rebuilds_the_namespaces_read_before_the_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The user's rows name "a"; "b" was named only by a search row the step has deleted.
    from server.erasure.store.steps_memory import rebuild_spellings_by_user

    ch = _FakeCH({"loom.memory_spelling_freq": 4}, namespaces=("a",))
    _claims(monkeypatch, ch)
    assert asyncio.run(rebuild_spellings_by_user("o", "alice", deleted_from={"b"}, ch=ch)) == 4
    (delete,) = [p for sql, p in ch.executed if sql.startswith("ALTER TABLE")]
    assert delete["ns"] == ["a", "b"]


def test_a_namespace_erasure_waits_out_a_rebuild_that_holds_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rebuild that read the namespace's rows before their delete lands its fold while it
    # holds the claim: the delete comes after it.
    from server.erasure.store.steps_memory import delete_term_aggregates_by_namespace

    clock = _clocked(monkeypatch)
    held = "spelling.rebuild/o/ns"
    ch = _FakeCH({"loom.memory_spelling_freq": 2}, held=(held, held))
    assert asyncio.run(delete_term_aggregates_by_namespace("o", "ns", ch=ch)) == 2
    assert clock.sleeps == [1.0, 1.0]
    assert ch.executed[-1][0].startswith("ALTER TABLE loom.memory_spelling_freq DELETE")


_HOLDERS = [
    # another erasure's rebuild: the saga gives the attempt back
    ("erasure/e2/host-b:2:0b1c2d3e", True, False),
    # another run of this saga: it leaves the saga's row to that run
    ("erasure/e1/host-a:1:0a1b2c3d", True, True),
    # the CLI's rebuild: the attempt counts
    ("host-c:3:0c1d2e3f", False, False),
]


def _judged(busy: Any, by_erasure: bool, same_saga: bool) -> None:
    """The saga judges the busy claim by its holder, as for a credit-retraction claim."""
    from server.core.errors import BackendUnavailableError
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import ErasureStepError

    assert isinstance(busy, BackendUnavailableError)  # transient: one warning line
    assert (busy.by_erasure, busy.same_saga) == (by_erasure, same_saga)
    failed = ErasureStepError("memory.retire", busy)
    assert saga._gives_back_attempt(failed) is by_erasure
    assert saga._held_by_another_run(failed) is same_saga


@pytest.mark.parametrize(("holder", "by_erasure", "same_saga"), _HOLDERS)
def test_a_rebuild_that_never_ends_fails_the_namespace_step(
    monkeypatch: pytest.MonkeyPatch, holder: str, by_erasure: bool, same_saga: bool
) -> None:
    from server.erasure.store import mutations
    from server.erasure.store.steps_memory import (
        SpellingClaimBusy,
        delete_term_aggregates_by_namespace,
    )

    _clocked(monkeypatch)
    held = ("spelling.rebuild/o/ns",) * 400
    ch = _FakeCH({"loom.memory_spelling_freq": 2}, held=held, holder=holder)
    with mutations.saga_scope("e1"), pytest.raises(SpellingClaimBusy) as busy:
        asyncio.run(delete_term_aggregates_by_namespace("o", "ns", ch=ch))
    assert not any(sql.startswith("ALTER TABLE") for sql, _ in ch.executed)
    _judged(busy.value, by_erasure, same_saga)


@pytest.mark.parametrize(("holder", "by_erasure", "same_saga"), _HOLDERS)
async def test_a_user_rebuild_that_finds_a_claim_held_fails_judged_by_its_holder(
    monkeypatch: pytest.MonkeyPatch, holder: str, by_erasure: bool, same_saga: bool
) -> None:
    from server.erasure.store import mutations, steps_memory
    from server.memory.domain import spelling_rollup_sql

    monkeypatch.setattr(steps_memory, "count_then_mutate", _three)
    monkeypatch.setattr(spelling_rollup_sql, "CLAIM_WAIT_S", 0.2)
    ch = _LockedCH()
    ch.seed("spelling.rebuild/o/b", holder)
    with mutations.saga_scope("e1"), pytest.raises(steps_memory.SpellingClaimBusy) as busy:
        await steps_memory.rebuild_spellings_by_user("o", "alice", deleted_from=(), ch=ch)
    # nothing deleted, and the claim taken first let go
    assert ch.keys.keys() == {"spelling.rebuild/o/b"}
    _judged(busy.value, by_erasure, same_saga)


async def test_a_rebuild_cut_off_mid_fold_leaves_its_claims_to_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ClickHouse runs the INSERT on to its deadline once the client goes (Ctrl-C on the
    # CLI, a replica shutting down), so no other rebuild may delete before it has landed
    # or stopped: the keys stay until their TTL, half of which outlasts that deadline.
    from server.erasure.store import mutations, steps_memory
    from server.memory.domain import spelling_rollup_sql

    monkeypatch.setattr(steps_memory, "count_then_mutate", _three)
    ch = _LockedCH()
    with mutations.saga_scope("e1"):
        rebuild = asyncio.create_task(
            steps_memory.rebuild_spellings_by_user("o", "u", deleted_from=(), ch=ch)
        )
    await ch.folding.wait()
    rebuild.cancel()
    with pytest.raises(asyncio.CancelledError):
        await rebuild
    assert {name: str(ch.holder(name))[:11] for name in ch.keys} == {
        "spelling.rebuild/o/a": "erasure/e1/",
        "spelling.rebuild/o/b": "erasure/e1/",
    }
    assert ch.fold_bound == spelling_rollup_sql.FOLD_TIMEOUT_S
    assert spelling_rollup_sql.CLAIM_TTL_S / 2 > spelling_rollup_sql.FOLD_TIMEOUT_S


def test_memory_retire_rebuilds_the_spellings_after_the_search_rows_written_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A summary written since `consolidated.tombstone`, a row of the user or a copy written
    # since `memory_embeddings.tombstone`, loses its search row first. Every run rebuilds,
    # so a rerun after a failed rebuild, which finds nothing left to delete, still does,
    # after the copies' delete and before the user's rows, which name the namespaces, are
    # deleted. The namespaces are read first too: on a rerun for a search row or a copy
    # written since, that row may be all that names its namespace.
    from server.erasure.store import steps_graph

    calls: list[str] = []
    rebuilt: dict[str, Any] = {}

    def step(name: str, result: Any = 0) -> Any:
        async def run(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            return result

        return run

    async def rebuild(*_a: Any, deleted_from: Any, **_kw: Any) -> int:
        calls.append("rebuild_spellings_by_user")
        rebuilt["deleted_from"] = deleted_from
        return 0

    monkeypatch.setattr(steps_graph, "_retire_summaries", step("summaries", (0, [])))
    monkeypatch.setattr(steps_graph, "user_namespaces", step("user_namespaces", {"a"}))
    monkeypatch.setattr(steps_graph, "rebuild_spellings_by_user", rebuild)
    for name in (
        "delete_embeddings_by_user",
        "tombstone_scoped",
        "delete_llm_response_cache_by_user",
        "delete_ask_precedents_by_user",
        "delete_code_answers_by_user",
        "delete_memory_by_user",
    ):
        monkeypatch.setattr(steps_graph, name, step(name))
    derived = (step("delete_shared_by_user"), step("delete_memory_versions_by_user"))
    monkeypatch.setattr(steps_graph, "_SUMMARY_DERIVED_STEPS", derived)
    asyncio.run(steps_graph.retire_memory_by_user("o", "alice", ch=object()))
    at = calls.index("rebuild_spellings_by_user")
    assert calls[0] == "user_namespaces" and rebuilt == {"deleted_from": {"a"}}
    assert calls.index("summaries") < calls.index("delete_embeddings_by_user") < at
    assert calls.index("delete_shared_by_user") < at
    assert calls.index("delete_memory_versions_by_user") < at < calls.index("delete_memory_by_user")
