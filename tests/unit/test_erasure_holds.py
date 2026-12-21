"""An erasure beside legal holds, against fakes: the request gate, the filter every
document statement carries in each mode, how a document step runs beside held documents
(`beside_holds`), the record of the documents it skipped (`record_waits`), unread holds
failing a step so the saga runs it again, the document index of a held namespace rebuilt
rather than dropped with its state, the people scrubs keeping a held document's names, a
release leaving the rows that are not its documents', and the hold fields of an erasure:
counted per group, attributed to the hold that keeps them, for the admins of their
namespaces."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.domain.index.repo_documents import rid_of
from server.core.errors import HoldsUnreadableError, OverloadedError
from server.erasure.app import hold_waits, saga, saga_steps
from server.erasure.domain.held_scope import DocFilter, HeldScope
from server.erasure.store import hold_waits as wait_store
from server.erasure.store import mutations, steps_held
from server.knowledge.domain.legal_holds import HoldsUnreadable

ERASURE = "00000000-0000-0000-0000-0000000000e1"


class _CH:
    """Counts answer `n`; every statement is recorded."""

    def __init__(self, n: int = 3) -> None:
        self.n = n
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, int]:
        self.counts.append((sql, params or {}))
        return {"n": self.n}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append((sql, params or {}))

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "system.mutations" in sql:
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        return []


def _delete_chunks(ch: _CH) -> int:
    return asyncio.run(
        mutations.count_then_mutate(
            "loom.chunks",
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": "o", "ns": "legal"},
            final=False,
            ch=ch,  # type: ignore[arg-type]
        )
    )


EXCLUDE = DocFilter(mode="exclude", doc_keys=((11, 12),), namespaces=("legal",))
INCLUDE = DocFilter(mode="include", doc_keys=((13,),), docs=(("legal", "doc://free"),))
OUTSIDE = DocFilter(mode="outside", namespaces=("legal",))


@pytest.mark.parametrize(
    ("f", "fragment", "bound"),
    [
        (None, "", {}),
        (
            EXCLUDE,
            " AND cityHash64(namespace, source_uri) NOT IN {f_d0:Array(UInt64)}",
            {"f_d0": [11, 12]},
        ),
        (
            INCLUDE,
            " AND (cityHash64(namespace, source_uri) IN {f_d0:Array(UInt64)})",
            {"f_d0": [13]},
        ),
        (OUTSIDE, " AND namespace NOT IN {f_ns:Array(String)}", {"f_ns": ["legal"]}),
    ],
)
def test_a_document_statement_carries_the_filter_in_its_count_and_its_delete(
    f: DocFilter | None, fragment: str, bound: dict[str, Any]
) -> None:
    ch = _CH()
    with mutations.doc_filter_scope(f):
        _delete_chunks(ch)
    ((count_sql, count_params),) = ch.counts
    ((delete_sql, delete_params),) = ch.executed
    assert fragment in count_sql if fragment else "f_" not in count_sql
    assert fragment in delete_sql
    for k, v in bound.items():
        assert count_params[k] == v and delete_params[k] == v


def test_the_filter_changes_the_mutation_tag() -> None:
    """A resumed step finds its own filtered mutation, never another filter's."""
    plain, held = _CH(), _CH()
    _delete_chunks(plain)
    with mutations.doc_filter_scope(EXCLUDE):
        _delete_chunks(held)
    assert plain.executed[0][0] != held.executed[0][0]


@pytest.mark.parametrize("table", ["loom.document_rules", "loom.decision_sources", "loom.memory"])
def test_include_touches_only_document_rows(table: str) -> None:
    with mutations.doc_filter_scope(INCLUDE):
        assert mutations.doc_filter_sql(table) == (" AND 0", {})
    for f in (EXCLUDE, OUTSIDE):
        with mutations.doc_filter_scope(f):
            assert mutations.doc_filter_sql(table) == ("", {})


def test_a_pending_table_is_left_whole_under_include_only() -> None:
    with mutations.doc_filter_scope(INCLUDE):
        assert mutations.doc_filter_sql("loom.knowledge_uploads") == (" AND 0", {})
    with mutations.doc_filter_scope(EXCLUDE):
        assert mutations.doc_filter_sql("loom.knowledge_uploads") == ("", {})


# ---- beside_holds ----


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """What `held_scope` answers, and the pages of a held namespace's erasable documents."""
    state: dict[str, Any] = {"held": HeldScope(namespaces=()), "pages": [], "fits": True}

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return list(state["held"].namespaces), {}

    async def held_scope(*_a: Any, **_k: Any) -> HeldScope:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return state["held"]

    def exclusion(held: HeldScope) -> DocFilter | None:
        return held.exclusion(lambda v: [v]) if state["fits"] else None

    async def pages(*_a: Any, **_k: Any) -> Any:
        for p in state["pages"]:
            yield p

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(steps_held, "exclusion", exclusion)
    monkeypatch.setattr(steps_held, "erasable_pages", pages)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    yield state


def _run_beside(scope_type: str = "namespace") -> list[DocFilter | None]:
    seen: list[DocFilter | None] = []

    async def step() -> int:
        seen.append(mutations.current_doc_filter())
        return 1

    asyncio.run(saga_steps.beside_holds("o", scope_type, "legal", step, user_id="u"))
    return seen


def test_with_nothing_held_a_step_runs_as_it_always_did(scope: dict[str, Any]) -> None:
    assert _run_beside() == [None]


def test_held_keys_that_fit_run_the_step_once_under_exclude(scope: dict[str, Any]) -> None:
    scope["held"] = HeldScope(namespaces=("legal",), doc_keys=(11,))
    (f,) = _run_beside("user_id")
    assert f is not None and f.mode == "exclude" and f.doc_keys == ((11,),)


def test_held_keys_that_do_not_fit_run_outside_then_a_page_at_a_time(
    scope: dict[str, Any],
) -> None:
    scope["held"] = HeldScope(namespaces=("legal",), doc_keys=(11,))
    scope["fits"] = False
    scope["pages"] = [INCLUDE, DocFilter(mode="include", doc_keys=((14,),))]
    seen = _run_beside()
    assert [f.mode for f in seen if f is not None] == ["outside", "include", "include"]
    assert seen[0] == DocFilter(mode="outside", namespaces=("legal",))


def test_unread_holds_fail_the_step_so_the_saga_runs_it_again(scope: dict[str, Any]) -> None:
    scope["held"] = HoldsUnreadable("ValueError")
    with pytest.raises(HoldsUnreadable):
        _run_beside()

    async def step() -> int:
        return await saga_steps.beside_holds("o", "namespace", "legal", _one)

    row = type("Row", (), {"id": uuid.UUID(ERASURE), "org": "o"})()
    with pytest.raises(saga_steps.ErasureStepError) as e:
        asyncio.run(
            saga._do_step(
                step_name="chunks.supersede",
                step_fn=step,
                completed=set(),
                row=row,  # type: ignore[arg-type]
            )
        )
    assert isinstance(e.value.cause, HoldsUnreadableError)
    assert e.value.step == "chunks.supersede"
    assert isinstance(e.value.cause, saga._TRANSIENT_FAILURES)
    assert saga._gives_back_attempt(e.value)


async def _one() -> int:
    return 1


def test_document_steps_name_both_discussion_turn_steps() -> None:
    assert {"discussion_turns.delete", "discussion_turns.delete_by_user"} <= (
        saga_steps.DOCUMENT_STEPS
    )


# ---- the document index of a held namespace ----


def test_a_held_namespace_keeps_its_index_state_and_rebuilds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    async def held_namespaces(_org: str, _t: str, names: Any, **_k: Any) -> list[str]:
        return [n for n in names if n == "legal"]

    async def rebuild(_org: str, names: Any, **_k: Any) -> int:
        calls.append(("rebuild", sorted(names)))
        return 2

    async def drop(_spec: Any, _org: str, names: Any, _sleep: Any) -> int:
        calls.append(("drop", names))
        return 3

    monkeypatch.setattr(steps_held, "held_namespaces", held_namespaces)
    monkeypatch.setattr(saga_steps, "rebuild_document_index", rebuild)
    monkeypatch.setattr(saga_steps, "_drop_index_by_ns", drop)
    n = asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", ["legal", "free"]))
    assert n == 5 and calls == [("rebuild", ["legal"]), ("drop", ["free"])]
    calls.clear()
    assert asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", "free")) == 3
    assert calls == [("drop", "free")]
    calls.clear()
    # A release page (`include`) rebuilds whatever it names, held or not.
    with mutations.doc_filter_scope(INCLUDE):
        asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", "free"))
    assert calls == [("rebuild", ["free"])]


# ---- the record of what an erasure skipped ----


class _WaitStore:
    def __init__(self, stored: dict[str, dict[str, Any]]) -> None:
        self.stored = stored
        self.written: list[dict[str, Any]] = []

    async def stored_rows(self, *_a: Any, **_k: Any) -> dict[str, dict[str, Any]]:
        return self.stored

    async def write(self, rows: list[dict[str, Any]], **_k: Any) -> None:
        self.written.extend(rows)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> _WaitStore:
    store = _WaitStore({})
    monkeypatch.setattr(wait_store, "stored_rows", store.stored_rows)
    monkeypatch.setattr(wait_store, "write", store.write)
    return store


def _record(**kw: Any) -> None:
    held = kw.pop("held", {"doc://a": (1,), "doc://b": (2, 1)})
    asyncio.run(
        hold_waits.record_waits(
            "o",
            "legal",
            ERASURE,
            "namespace",
            held,
            reference="",
            source_names={"doc://a": "planning"},
            turns={"doc://b": 4},
            **kw,
        )
    )


def test_a_fresh_address_waits_with_its_source_turns_and_holds(waits: _WaitStore) -> None:
    _record()
    by_uri = {r["source_uri"]: r for r in waits.written}
    assert by_uri["doc://a"]["state"] == "waiting"
    assert by_uri["doc://a"]["source_name"] == "planning"
    assert by_uri["doc://b"]["hold_ids"] == [1, 2] and by_uri["doc://b"]["turns"] == 4
    assert by_uri["doc://a"]["finished_at"] is None


def test_a_waiting_row_is_rewritten_above_its_version_keeping_its_creation(
    waits: _WaitStore,
) -> None:
    created = hold_waits._now().replace(year=2026, month=1, day=2)
    far = 2**62
    waits.stored = {
        "doc://a": {"state": "waiting", "version": far, "created_at": created},
    }
    _record(held={"doc://a": (3,)})
    (row,) = waits.written
    assert row["version"] == far + 1 and row["created_at"] == created
    assert row["hold_ids"] == [3]


def test_a_done_row_stays_done_unless_reopened(waits: _WaitStore) -> None:
    far = 2**62
    waits.stored = {"doc://a": {"state": "done", "version": far, "created_at": None}}
    _record()
    assert [r["source_uri"] for r in waits.written] == ["doc://b"]
    waits.written.clear()
    _record(held={"doc://a": (5,)}, reopen_done=True)
    (row,) = waits.written
    assert (row["state"], row["finished_at"], row["hold_ids"]) == ("waiting", None, [5])
    assert row["version"] == far + 1


def test_a_rewritten_row_keeps_its_decision_keys_and_gains_new_ones(waits: _WaitStore) -> None:
    """A speaker row's keys name decisions whose heads an unconfirmed purge deleted: a
    rewrite that dropped them would leave them to no later purge."""
    waits.stored = {
        "doc://a": {"state": "waiting", "version": 1, "created_at": None, "decision_keys": ["k1"]}
    }
    _record(held={"doc://a": (3,), "doc://b": (3,)}, decision_keys={"doc://a": ["k2", "k1"]})
    by_uri = {r["source_uri"]: r for r in waits.written}
    assert by_uri["doc://a"]["decision_keys"] == ["k1", "k2"]
    assert by_uri["doc://b"]["decision_keys"] == []


@pytest.mark.parametrize(("state", "keys"), [("waiting", ("k1",)), ("done", ())])
def test_a_waiting_rows_decision_keys_are_read_and_a_done_rows_are_not(
    waits: _WaitStore, state: str, keys: tuple[str, ...]
) -> None:
    """A done row's release confirmed its keys: purging them again buys nothing."""
    waits.stored = {"doc://a": {"state": state, "decision_keys": ["k1"]}}
    read = hold_waits.waiting_decision_keys("o", "legal", ERASURE, "doc://a")
    assert asyncio.run(read) == keys
    waits.stored = {}
    assert asyncio.run(hold_waits.waiting_decision_keys("o", "legal", ERASURE, "doc://a")) == ()


def test_noting_decision_keys_writes_a_version_above_the_row_and_updates_it(
    waits: _WaitStore,
) -> None:
    row = {"erasure_id": ERASURE, "source_uri": "doc://a", "version": 2**62, "decision_keys": []}
    asyncio.run(hold_waits.note_decision_keys(row, ["k1"]))
    (written,) = waits.written
    assert written["decision_keys"] == ["k1"] and written["version"] == 2**62 + 1
    # The runner's caller writes `done` from the row it holds: above the noted version.
    assert row["version"] == written["version"] and row["decision_keys"] == ["k1"]
    assert hold_waits._done_row(row, hold_waits._now())["version"] > written["version"]
    asyncio.run(hold_waits.note_decision_keys(row, ["k1"]))
    assert len(waits.written) == 1


# ---- the request gate ----


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"held": True, "fleet": True, "fleet_reads": 0}

    async def has_held(*_a: Any, **_k: Any) -> bool:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return bool(state["held"])

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["fleet_reads"] += 1
        return bool(state["fleet"])

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(steps_held, "scope_has_held_documents", has_held)
    monkeypatch.setattr(hold_waits.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    return state


def test_a_held_scope_waits_for_the_fleet(gate: dict[str, Any]) -> None:
    gate["fleet"] = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "legal"))
    assert e.value.extra["retry_after_s"] == 30
    gate["fleet"] = True
    asyncio.run(hold_waits.require_holds_rollout("o", "user_id", "u"))


def test_a_scope_with_nothing_held_is_not_gated(gate: dict[str, Any]) -> None:
    gate["held"], gate["fleet"] = False, False
    asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "free"))
    asyncio.run(hold_waits.require_holds_rollout("o", "session", "s"))
    assert gate["fleet_reads"] == 0


def test_unread_holds_refuse_the_request(gate: dict[str, Any]) -> None:
    gate["held"] = HoldsUnreadable("ValueError")
    with pytest.raises(HoldsUnreadableError):
        asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "legal"))


# ---- the people of documents, under each filter ----


def test_the_people_scrub_carries_the_filter_so_a_held_document_keeps_the_name() -> None:
    """A held document another writer wrote that names the user as its publisher,
    protector or hidden-passage reviewer is left as it is (`exclude`), and a release
    blanks the name on its documents alone (`include`)."""
    from server.erasure.store import steps_living_documents as living

    for f, fragment in (
        (EXCLUDE, " AND cityHash64(namespace, source_uri) NOT IN {f_d0:Array(UInt64)}"),
        (INCLUDE, " AND (cityHash64(namespace, source_uri) IN {f_d0:Array(UInt64)})"),
    ):
        ch = _CH()
        with mutations.doc_filter_scope(f):
            asyncio.run(living.scrub_document_people("o", ["ana"], ch=ch))  # type: ignore[arg-type]
        ((count_sql, _),) = ch.counts
        ((update_sql, params),) = ch.executed
        assert fragment in count_sql and fragment in update_sql
        assert "UPDATE published_by" in update_sql and params["f_d0"] == list(f.doc_keys[0])


class _PgConn:
    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> None:
        self.statements.append((sql, args))

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.statements.append((sql, args))
        return 0

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.statements.append((sql, args))
        if sql.startswith("SELECT namespace, source_uri FROM loom.knowledge_heads"):
            return [{"namespace": "docs", "source_uri": "doc://named"}]
        return []


def test_the_postgres_people_scrub_keeps_a_held_documents_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    from contextlib import asynccontextmanager

    from server.erasure.store import steps_pg

    conn = _PgConn()

    @asynccontextmanager
    async def dedicated(**_k: Any) -> Any:
        yield conn

    @asynccontextmanager
    async def transaction() -> Any:
        yield

    async def wait_out(_leases: Any) -> None:
        return None

    conn.transaction = transaction  # type: ignore[attr-defined]
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg.pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg.pg, "wait_out", wait_out)
    held = DocFilter(mode="exclude", docs=(("legal", "doc://held"),), namespaces=("legal",))
    with mutations.doc_filter_scope(held):
        done = asyncio.run(steps_pg.scrub_pg_document_people("o", ["ana"], before=None))
    assert len(conn.statements) == 7  # the lock, then a head and an owed update per column
    # The lock statement answers the addresses of the heads it locks, for the step to
    # wait out their writes.
    assert conn.statements[0][0].endswith("ORDER BY org, namespace, source_uri FOR UPDATE")
    assert done == (0, [("docs", "doc://named")])
    for sql, args in conn.statements:
        assert "AND NOT (namespace, source_uri) IN (SELECT * FROM unnest(" in sql
        # Every placeholder has its argument, the held addresses last.
        assert max(int(n) for n in re.findall(r"\$(\d+)", sql)) == len(args)
        assert args[-2:] == (["legal"], ["doc://held"])


# ---- a release runner leaves the rows that are not its documents' ----


def test_a_user_release_rewrites_no_setter(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.erasure.store import steps_living_documents as living

    called: list[str] = []

    def recorded(name: str) -> Any:
        async def run(*_a: Any, **_k: Any) -> Any:
            called.append(name)
            return set()

        return run

    for name in ("scrub_rules", "scrub_repository_setters", "scrub_link_targets"):
        monkeypatch.setattr(living, name, recorded(name))
    monkeypatch.setattr(living, "scrub_anchor_cursors", recorded("scrub_anchor_cursors"))

    class _Empty(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            return []

    for f, expected in (
        (INCLUDE, ["scrub_link_targets", "scrub_anchor_cursors"]),
        (
            EXCLUDE,
            [
                "scrub_link_targets",
                "scrub_anchor_cursors",
                "scrub_rules",
                "scrub_repository_setters",
            ],
        ),
    ):
        called.clear()
        with mutations.doc_filter_scope(f):
            asyncio.run(living.delete_by_user("o", ["ana"], ch=_Empty(n=0)))  # type: ignore[arg-type]
        assert called == expected, f.mode


_HELD_PAGE = ("legal", "doc://brief.md")  # another writer's page a hold keeps
_FREE_PAGE = ("team", "doc://free.md")  # another writer's page no hold keeps


def _links_ch(tmp_path: Any) -> Any:
    """loom.document_links (and its reverse index) holding one derived_from edge from each
    of `_HELD_PAGE` and `_FREE_PAGE`, both written by `wes`, to `ana`'s document."""
    from tests.unit.clickhouse_local import KeptCH, ddl, view

    ch = KeptCH(
        tmp_path,
        *(ddl(t) for t in ("document_parses", "document_anchors", "code_files")),
        *(ddl(t) for t in ("document_open_marks", "document_marks", "document_mark_events")),
        *(ddl(t) for t in ("code_index_state", "document_rules")),
        *(ddl(t) for t in ("document_links", "document_link_targets")),
        view("document_link_targets_mv"),
    )
    for i, (ns, uri) in enumerate((_HELD_PAGE, _FREE_PAGE), start=1):
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
                " user_id, declared_by, target_namespace, target_uri, target_key,"
                " target_user_id, state, version) VALUES ('o', {ns:String}, {uri:String},"
                " 'derived_from', {edge:UUID}, 'wes', 'field', 'work', 'doc://notes.md', 42,"
                " 'ana', 'live', 1)",
                {"ns": ns, "uri": uri, "edge": f"00000000-0000-0000-0000-00000000000{i}"},
            )
        )
    return ch


def _edges(ch: Any) -> dict[tuple[str, str], tuple[str, int]]:
    """Each page's served edge target and the number of versions it has."""
    rows = asyncio.run(
        ch.query_all(
            "SELECT namespace, source_uri, argMax(target_uri, version) AS target,"
            " count() AS versions FROM loom.document_links GROUP BY namespace, source_uri"
        )
    )
    return {(r["namespace"], r["source_uri"]): (r["target"], int(r["versions"])) for r in rows}


def _page_key(ch: Any) -> int:
    row = asyncio.run(
        ch.query_one(
            "SELECT cityHash64({ns:String}, {uri:String}) AS k",
            {"ns": _HELD_PAGE[0], "uri": _HELD_PAGE[1]},
        )
    )
    return int(row["k"])


@pytest.mark.parametrize("mode", ["exclude", "outside"])
def test_a_held_page_keeps_its_edge_to_the_users_document_until_its_release(
    tmp_path: Any, mode: str
) -> None:
    """Another writer's held page names the erased user as its edge's target: the user's
    erasure neither scrubs nor deletes that edge, and the release does both."""
    from server.erasure.store import steps_living_documents as living
    from tests.unit.clickhouse_local import CLICKHOUSE

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = _links_ch(tmp_path)
    key = _page_key(ch)
    held = (
        DocFilter(mode="exclude", doc_keys=((key,),), namespaces=(_HELD_PAGE[0],))
        if mode == "exclude"
        else DocFilter(mode="outside", namespaces=(_HELD_PAGE[0],))
    )
    with mutations.doc_filter_scope(held):
        _, touched = asyncio.run(living.delete_by_user("o", ["ana"], ch=ch))
    assert _edges(ch) == {_HELD_PAGE: ("doc://notes.md", 1), _FREE_PAGE: ("", 1)}
    assert _HELD_PAGE not in touched and _FREE_PAGE in touched

    released = DocFilter(mode="include", doc_keys=((key,),), docs=(_HELD_PAGE,))
    with mutations.doc_filter_scope(released):
        _, touched = asyncio.run(living.delete_by_user("o", ["ana"], ch=ch))
    assert _edges(ch) == {_HELD_PAGE: ("", 1), _FREE_PAGE: ("", 1)}
    assert _HELD_PAGE in touched
    for table in ("loom.document_links", "loom.document_link_targets"):
        named = asyncio.run(
            ch.query_one(f"SELECT count() AS n FROM {table} WHERE target_user_id = 'ana'")
        )
        assert int(named["n"]) == 0, table


def test_a_release_step_is_not_recorded_as_the_sagas(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.erasure.store import pg_ledger, steps_pg

    marked: list[str] = []

    async def mark_step(_conn: Any, _org: str, _saga: str, step: str) -> None:
        marked.append(step)

    monkeypatch.setattr(pg_ledger, "mark_step", mark_step)
    with mutations.saga_scope(ERASURE):
        for step in ("release:pg_knowledge.delete", "pg_knowledge.delete"):
            with mutations.step_scope(step):
                asyncio.run(steps_pg._mark_step(None, "o"))
    assert marked == ["pg_knowledge.delete"]


# ---- the record step counts what it wrote ----


def test_the_record_step_counts_the_rows_it_wrote(
    monkeypatch: pytest.MonkeyPatch, waits: _WaitStore
) -> None:
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    held = HeldScope(
        namespaces=("legal",),
        docs=(("legal", "doc://a", "planning"), ("legal", "doc://b", "")),
    )

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return ["legal"], {}

    async def held_scope(*_a: Any, **_k: Any) -> HeldScope:
        return held

    async def held_set(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={"planning": (1,)}, docs={"doc://b": (2,)})

    async def by_tags(*_a: Any, **_k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", by_tags)
    waits.stored = {"doc://a": {"state": "done", "version": 1, "created_at": None}}
    n = asyncio.run(saga_steps.record_held_waits("o", "namespace", "legal", erasure_id=ERASURE))
    assert n == 1 and [r["source_uri"] for r in waits.written] == ["doc://b"]


# ---- the hold fields of erasure.status and erasure.list ----


E2 = "00000000-0000-0000-0000-0000000000e2"


@pytest.fixture
def fields(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The grouped counts, the waiting rows, the source names of their heads, the holds of
    each namespace ("lost" unreadable) and the reads made."""
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    state: dict[str, Any] = {
        "counts": [],
        "targeted": [],
        "heads": {},
        "sets": {"legal": HeldSet(sources={"planning": (1,)}, docs={"doc://x": (3,)})},
        "asked": [],
    }

    async def hold_counts(_org: str, ids: Any, **_k: Any) -> list[dict[str, Any]]:
        state["asked"].append(("counts", list(ids)))
        return state["counts"]

    def kept_otherwise(r: dict[str, Any]) -> bool:
        """At a document target, or held through a head tag or in a held repository's
        document set when its source is not."""
        held = state["sets"][r["namespace"]]
        names = state["heads"].get(r["source_uri"], ())
        return r["source_uri"] in held.docs or (
            r["source_name"] not in held.sources
            and (any(n in held.sources for n in names) or rid_of(r["source_uri"]) in held.repos)
        )

    async def waiting_rows_held_otherwise(_org: str, ids: Any, names: Any, **_k: Any) -> list[Any]:
        state["asked"].append(("targeted", list(names)))
        return [r for r in state["targeted"] if r["namespace"] in names and kept_otherwise(r)]

    async def source_tags_of(_org: str, ns: str, uris: list[str], **_k: Any) -> dict[str, Any]:
        state["asked"].append(("heads", ns, list(uris)))
        return {u: (frozenset(state["heads"][u]), "") for u in uris if u in state["heads"]}

    async def held_set(_org: str, ns: str) -> HeldSet:
        if ns not in state["sets"]:
            raise HoldsUnreadable("ValueError")
        return state["sets"][ns]

    monkeypatch.setattr(wait_store, "hold_counts", hold_counts)
    monkeypatch.setattr(wait_store, "waiting_rows_held_otherwise", waiting_rows_held_otherwise)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    return state


def _group(eid: str, ns: str, state: str, name: str, holds: list[int], n: int) -> dict[str, Any]:
    return {
        "erasure_id": eid,
        "namespace": ns,
        "state": state,
        "source_name": name,
        "hold_ids": holds,
        "documents": n,
        "turns": 0,
    }


def test_hold_fields_count_groups_and_attribute_each_by_the_hold_that_keeps_it(
    fields: dict[str, Any],
) -> None:
    fields["counts"] = [
        _group(ERASURE, "legal", "waiting", "planning", [1], 3),
        _group(ERASURE, "legal", "waiting", "", [2], 2),
        _group(ERASURE, "legal", "done", "", [2], 4),
        _group(ERASURE, "lost", "waiting", "", [5, 4], 1),
        _group(E2, "legal", "done", "planning", [1], 1),
    ]
    # One of the two rows recorded under H-2 sits at H-3's document target.
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": "doc://x",
            "source_name": "",
            "hold_ids": [2],
            "turns": 0,
        }
    ]
    out = asyncio.run(
        hold_waits.hold_fields(
            "o", [(ERASURE, "namespace_list", '["legal", "lost"]'), (E2, "namespace", "legal")]
        )
    )
    assert out[ERASURE].held_skipped == 10
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 3, "turns": 0},
        {"hold_id": "H-3", "namespace": "legal", "documents": 1, "turns": 0},
        # Recorded under H-2, which no longer covers it: released, the leg erases it next.
        {"hold_id": None, "namespace": "legal", "documents": 1, "turns": 0},
        # The namespace's holds are unread: the lowest hold it recorded.
        {"hold_id": "H-4", "namespace": "lost", "documents": 1, "turns": 0},
    ]
    assert out[E2].held_skipped == 1 and out[E2].waiting_on_holds is None
    # One grouped read; the rows read one by one are picked in the statement, which binds
    # only the namespaces whose holds may keep a row otherwise than by its recorded source.
    # The row at a document target needs no head read.
    assert fields["asked"] == [("counts", [ERASURE, E2]), ("targeted", ["legal"])]


@pytest.mark.parametrize(
    ("sources", "hold_id"),
    [
        ({"b": (5,)}, "H-5"),  # held through b, as recorded
        ({"b": (6,)}, "H-6"),  # H-5 released, H-6 placed on b since
        ({"c": (5,)}, None),  # b removed from H-5, which still holds c: free
    ],
    ids=["recorded", "another-hold", "target-removed"],
)
def test_a_document_held_through_another_source_tag_shows_the_hold_that_keeps_it(
    fields: dict[str, Any], sources: dict[str, tuple[int, ...]], hold_id: str | None
) -> None:
    """Tagged source:a and source:b, held through b: the row records source a and hold
    H-5. Its hold reads the one that keeps b now, by its head's tags; null (the release
    leg erases it next) once none does."""
    from server.knowledge.domain.legal_holds import HeldSet

    fields["sets"]["legal"] = HeldSet(sources=sources, docs={})
    fields["heads"] = {"doc://d": ("a", "b")}
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "a", [5], 1)]
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": "doc://d",
            "source_name": "a",
            "hold_ids": [5],
            "turns": 0,
        }
    ]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": hold_id, "namespace": "legal", "documents": 1, "turns": 0}
    ]
    heads = [a for a in fields["asked"] if a[0] == "heads"]
    assert heads == ([("heads", "legal", ["doc://d"])] if hold_id else [])


def test_rows_whose_recorded_source_is_held_are_counted_without_a_row_read(
    fields: dict[str, Any],
) -> None:
    """With no document target and every waiting row's recorded source held, no row can
    be kept otherwise: the statement binds no namespace."""
    from server.knowledge.domain.legal_holds import HeldSet

    fields["sets"]["legal"] = HeldSet(sources={"planning": (1,)}, docs={})
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "planning", [1], 4)]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 4, "turns": 0}
    ]
    assert fields["asked"] == [("counts", [ERASURE]), ("targeted", [])]


def test_a_repository_holds_waiting_documents_show_the_hold_that_keeps_them(
    fields: dict[str, Any],
) -> None:
    """A repository's document records no source: under a hold on the repository alone,
    its rows are read apart and shown under that hold, never as kept by none."""
    from server.knowledge.domain.legal_holds import HeldSet

    rid = "0a1b2c3d4e"
    fields["sets"]["legal"] = HeldSet(sources={}, docs={}, repos={rid: (7,)})
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "", [7], 2)]
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": f"repo-doc:{rid}:{path}",
            "source_name": "",
            "hold_ids": [7],
            "turns": 0,
        }
        for path in ("README.md", "docs/a.md")
    ]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-7", "namespace": "legal", "documents": 2, "turns": 0}
    ]
    assert fields["asked"] == [("counts", [ERASURE]), ("targeted", ["legal"])]


def test_hold_fields_leave_out_a_namespace_the_caller_does_not_administer(
    fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    fields["counts"] = [
        _group(ERASURE, "legal", "waiting", "planning", [1], 2),
        _group(ERASURE, "other", "waiting", "", [7], 5),
    ]

    async def admitted(_org: str, _names: Any) -> set[str]:
        return {"legal"}

    async def partial(_org: str, _t: str, _v: str, admitted: set[str], **_k: Any) -> bool:
        return "other" not in admitted

    monkeypatch.setattr(hold_waits, "admin_namespaces", admitted)
    monkeypatch.setattr(hold_waits, "holds_partial", partial)
    out = asyncio.run(
        hold_waits.hold_fields("o", [(ERASURE, "namespace_list", '["legal", "other"]')])
    )
    assert out[ERASURE].held_skipped == 2 and out[ERASURE].holds_partial is True
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 2, "turns": 0}
    ]
    assert "H-7" not in str(out)


# ---- who reads the hold fields ----

# An org-wide view that leaves out restricted namespace "r", as `every_namespace_scope`
# answers a caller holding no grant and claim for it.
_HIDING_R = (" AND namespace NOT IN {ns_hidden:Array(String)}", {"ns_hidden": ["r"]})


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """`as_(...)` makes the caller an org admin or a member admin of `namespaces`, whose
    org-wide view hides "r" (`hiding`), nothing, or cannot be classified (`accessible`).
    The view's filter runs on clickhouse-local, as every org-wide read runs it."""
    from server.auth import authz
    from server.auth import context as auth_context
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    monkeypatch.setattr(wait_store, "_default_client", LocalCH)

    def as_(
        *,
        org_admin: bool,
        namespaces: tuple[str, ...] = ("*",),
        hiding: bool = True,
        accessible: bool = True,
    ) -> None:
        roles = (Role.ORG_ADMIN,) if org_admin else (Role.ADMIN,)
        auth_context.set_current_auth(
            AuthInfo(
                subject="ana@acme.com",
                org="o",
                namespaces=namespaces,
                roles=roles,
                is_service_account=False,
            )
        )
        where, params = _HIDING_R if hiding else ("", {})

        async def every_namespace_scope(_org: str, **_k: Any) -> Any:
            return auth_context.OrgScopeFilter(
                accessible=accessible, where=where if accessible else "", params=dict(params)
            )

        async def row_reach(_org: str, ns: str, _role: Any) -> bool:
            return ns in namespaces

        monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
        monkeypatch.setattr(authz, "row_reach", row_reach)

    yield as_
    auth_context.set_current_auth(None)


def test_an_org_admin_reads_the_holds_of_what_its_view_admits(caller: Any) -> None:
    caller(org_admin=True)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n"}
    caller(org_admin=True, hiding=False)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n", "r"}


def test_an_unclassified_view_reads_no_hold_fields(caller: Any, fields: dict[str, Any]) -> None:
    caller(org_admin=True, accessible=False)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n"])) is None
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "planning", [1], 2)]
    assert asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "user_id", "ulla")])) == {}


def test_a_member_admin_reads_the_holds_of_the_namespaces_it_administers(caller: Any) -> None:
    caller(org_admin=False, namespaces=("n",))
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n"}


@pytest.mark.parametrize(
    ("who", "scope_type", "scope_value", "partial"),
    [
        ({"org_admin": True}, "user_id", "ulla", True),
        ({"org_admin": True, "hiding": False}, "user_id", "ulla", False),
        ({"org_admin": True}, "namespace_list", '["n", "r"]', True),
        ({"org_admin": True}, "namespace", "n", False),
        # A user's erasure reaches every namespace of the org, a member's view only some.
        ({"org_admin": False, "namespaces": ("n",)}, "user_id", "ulla", True),
    ],
    ids=["hidden", "nothing-hidden", "list-hidden", "namespace", "member"],
)
def test_holds_partial_follows_the_scope_and_the_callers_view(
    caller: Any, who: dict[str, Any], scope_type: str, scope_value: str, partial: bool
) -> None:
    caller(**who)
    names = ["n", "r"] if scope_type == "namespace_list" else ["n"]
    admitted = asyncio.run(hold_waits.admin_namespaces("o", names))
    assert admitted is not None
    got = asyncio.run(hold_waits.holds_partial("o", scope_type, scope_value, admitted))
    assert got is partial


def test_an_org_admins_answer_does_not_tell_whether_a_hidden_namespace_holds_a_wait(
    caller: Any, fields: dict[str, Any]
) -> None:
    """A user's erasure with waits in hidden "r" and in "legal" reads the same as one with
    waits in "legal" only: the count, the holds and `holds_partial`."""
    caller(org_admin=True)
    legal = _group(ERASURE, "legal", "waiting", "planning", [1], 2)
    answers = []
    for counts in ([legal, _group(ERASURE, "r", "waiting", "", [7], 5)], [legal]):
        fields["counts"] = counts
        answers.append(asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "user_id", "ulla")])))
    assert answers[0] == answers[1]
    out = answers[0][ERASURE]
    assert (out.held_skipped, out.holds_partial) == (2, True)
    assert out.waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 2, "turns": 0}
    ]


# ---- a released document's residue ----


def test_a_released_documents_residue_counts_its_versions_and_its_originals() -> None:
    """A chunk-term row counts against the document of its version (a posting row stores
    no address), a catalog row against every document whose head names the original."""
    from server.erasure.store import census

    keys = steps_held.ReleaseKeys(
        filter=DocFilter(
            mode="include",
            doc_keys=((1, 2),),
            version_ids=((101, 102),),
            blobs=((("legal", "sha-b"),),),
            docs=(("legal", "doc://a"), ("legal", "doc://b")),
        ),
        versions={101: "doc://a", 102: "doc://b"},
        originals={("legal", "sha-b"): ("doc://b",)},
    )

    class _Left:
        def __init__(self) -> None:
            self.reads: list[str] = []

        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            self.reads.append(sql)
            if "FROM loom.chunk_terms" in sql:
                return [{"version_id": 101, "n": 3}, {"version_id": 999, "n": 5}]
            if "FROM loom.document_blobs" in sql:
                return [{"namespace": "legal", "sha": "sha-b", "n": 1}]
            if "FROM loom.chunks WHERE" in sql:
                return [{"source_uri": "doc://b", "n": 2}, {"source_uri": "doc://other", "n": 4}]
            return []

    ch = _Left()
    out = asyncio.run(
        census.document_residue(
            "o",
            "namespace",
            "legal",
            keys,
            skip=("loom.chunk_vectors",),
            ch=ch,  # type: ignore[arg-type]
        )
    )
    assert out == {"doc://a": 3, "doc://b": 3}
    assert not any("loom.chunk_vectors" in sql for sql in ch.reads)
