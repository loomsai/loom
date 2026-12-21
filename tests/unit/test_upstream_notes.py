"""Upstream notes on the rows a read serves (`server.memory.app.upstream`) and on a search
page (`search.output.flag_upstream`): the reads behind them, what an unread or lagging
history answers, and the rank-down."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import upstream
from server.memory.domain import code_change
from server.memory.domain.upstream import Edge, Version
from server.memory.store import MemoryRow, operator_edges, upstream_reads

pytestmark = pytest.mark.upstream_edges

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NS = "team"
DEP = upstream.RowRef(NS, "a", "-", "-", "decisions/db")


def ver(key: str, mid: str, minutes: float, sha: str, *, agent: str = "a", **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    return Version(
        memory_key=key,
        memory_id=mid,
        agent=agent,
        user_id="-",
        session_id="-",
        version=int(stamp.timestamp() * 1e9),
        stamped_at=stamp,
        content_sha256=sha,
        actor=kw.pop("actor", f"human:{agent}"),
        **kw,
    )


class Store:
    """The edges and versions one namespace holds, read as the store reads them."""

    def __init__(self) -> None:
        self.edges = [Edge("decisions/db", "assumption/pg", "depends_on", T0)]
        self.versions = [
            ver("decisions/db", "dep", -10, "d1"),
            ver("assumption/pg", "up", -20, "u1"),
            ver("assumption/pg", "up", 5, "u2"),
        ]
        self.heads: dict[Any, tuple[str, int]] = {}
        self.texts: dict[Any, str] = {}
        self.ladder_reads = 0
        self.delay = 0.0

    async def counted_edges(self, org: str, namespace: str, keys: list[str], **_: Any):
        await asyncio.sleep(self.delay)
        return [e for e in self.edges if e.from_key in keys]

    async def ladder_versions(self, org: str, namespace: str, keys: list[str], **_: Any):
        self.ladder_reads += 1
        found = {k: [v for v in self.versions if v.memory_key == k] for k in keys}
        return found, set()

    async def pg_head_versions(self, *_: Any, **__: Any):
        return self.heads

    async def version_rows(self, org: str, namespace: str, refs: list[Any], **_: Any):
        class Row:
            def __init__(self, text: str) -> None:
                self.value_text = text

        return {ref: Row(self.texts.get(ref, f'"text of {ref[1]}"')) for ref in refs}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(operator_edges, "counted_edges", s.counted_edges)
    monkeypatch.setattr(upstream_reads, "ladder_versions", s.ladder_versions)
    monkeypatch.setattr(upstream_reads, "pg_head_versions", s.pg_head_versions)
    monkeypatch.setattr(upstream, "version_rows", s.version_rows)
    return s


@pytest.fixture
def degraded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    notes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        upstream.degradations,
        "partial",
        lambda op, effect, reason="": notes.append((op, effect, str(reason))),
    )
    return notes


async def test_a_revised_upstream_is_listed(store: Store, degraded: list) -> None:
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, with_others=True)
    notes = found[DEP]
    assert notes.state == "changed"
    entries, more = upstream.change_entries(notes, NS)
    assert more == 0 and len(entries) == 1
    entry = entries[0].model_dump(mode="json")
    assert entry["key"] == "assumption/pg" and entry["change"] == "revised"
    assert entry["changed_by"] == "human:a" and entry["version_then"] is not None
    # The call that settles the note re-affirms this edge; the row was revised in place.
    assert entry["keep_call"] == {
        "op": "memory.link",
        "arguments": {
            "namespace": NS,
            "from_key": "decisions/db",
            "to_key": "assumption/pg",
            "relation": "depends_on",
            "reaffirm": True,
            "successor_key": None,
        },
    }
    flag = upstream.upstream_flag(notes)
    assert flag is not None and (flag.key, flag.change, flag.more) == (
        "assumption/pg",
        "revised",
        0,
    )
    assert degraded == []


async def test_a_row_with_no_watched_edge_costs_one_read(store: Store) -> None:
    store.edges = [Edge("decisions/db", "assumption/pg", "related_to", T0)]
    assert await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE) == {}
    assert store.ladder_reads == 0


async def test_a_row_read_alone_serves_its_changes_with_the_state_its_guidance_reads(
    store: Store,
) -> None:
    """Fails when memory.get's upstream read answers its changes without the row's state,
    which the same answer's `use_guidance` is decided with."""
    row = MemoryRow(
        memory_id="dep",
        org="o",
        namespace=NS,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="decisions/db",
        memory_type="decision",
        value="pick a store => ClickHouse",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=T0,
        expires_at=None,
    )
    read = await upstream.upstream_changes("o", row, scope=WHOLE_NAMESPACE, op="memory.get")
    assert (len(read.changes), read.more, read.state) == (1, 0, "changed")
    store.edges = []
    assert await upstream.upstream_changes("o", row, scope=WHOLE_NAMESPACE, op="memory.get") == (
        [],
        0,
        "not_applicable",
    )


async def test_a_whitespace_edit_reads_the_texts_and_settles(store: Store) -> None:
    old, new = store.versions[1], store.versions[2]
    store.texts = {
        ((old.agent, "-", "-", old.memory_key), old.version): '"Rows lock."',
        ((new.agent, "-", "-", new.memory_key), new.version): '"Rows\\n lock."',
    }
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unchanged" and found[DEP].notes == ()


async def test_an_outrun_read_answers_unknown_and_says_so(store: Store, degraded: list) -> None:
    store.delay = 0.05
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, slice_s=0.01)
    assert found[DEP].state == "unknown"
    assert [(op, effect) for op, effect, _ in degraded] == [
        ("memory.search", "upstream_unavailable")
    ]


async def test_the_slice_scales_with_the_latency_multiplier(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deployment that scales its op budgets for a ClickHouse across a WAN scales the
    # slice too: the read that outran 10 ms ends inside 10 ms times 20.
    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 20.0)
    store.delay = 0.05
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, slice_s=0.01)
    assert found[DEP].state == "changed" and degraded == []


async def test_what_a_write_settles_is_read_past_the_slice(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the notes `memory.set_aside` answers it settled are read inside the read
    path's slice, where one slow statement turns every row unknown and the answer lists
    none."""
    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 1.0)
    store.delay = upstream.SLICE_S * 2
    slow = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert slow[DEP].state == "unknown"
    degraded.clear()
    found = await upstream.key_notes(
        "o", NS, DEP.memory_key, scope=WHOLE_NAMESPACE, op="memory.set_aside"
    )
    [note] = found[DEP].notes
    assert note.edge.to_key == "assumption/pg" and [c.kind for c in note.changes] == ["revised"]
    assert degraded == []


def _publication(monkeypatch: pytest.MonkeyPatch, published: Any) -> list[tuple]:
    """The waits for a namespace's writes to reach ClickHouse; each runs `published`."""
    from server.memory.app.search import pg_validation

    waits: list[tuple] = []

    async def admit(org: str, namespaces: list[str], owed: int) -> bool:
        waits.append((org, namespaces, owed))
        published()
        return True

    monkeypatch.setattr(pg_validation, "admit", admit)
    return waits


async def test_a_lagging_history_is_read_again_once_published(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Postgres head is a revision the ClickHouse history does not hold yet: the notes
    # wait for the namespace's writes, then name it.
    from server.memory.store import pg_memory

    revised = ver("assumption/pg", "up", 6, "u3")
    store.heads = {("a", "-", "-", "assumption/pg"): ("up", revised.version)}
    waits = _publication(monkeypatch, lambda: store.versions.append(revised))
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "changed"
    assert [c.row.content_sha256 for n in found[DEP].notes for c in n.changes] == ["u3"]
    assert waits == [("o", [NS], pg_memory.MEMORY_ROW)]
    assert store.ladder_reads == 2 and degraded == []


async def test_a_history_lagging_past_the_wait_answers_unknown(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.pg_admission import ProjectionBehindError

    store.heads = {("a", "-", "-", "assumption/pg"): ("up", 1)}

    def behind() -> None:
        raise ProjectionBehindError("earlier writes have not reached search yet")

    waits = _publication(monkeypatch, behind)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and len(waits) == 1
    assert [(effect, reason) for _, effect, reason in degraded] == [
        ("upstream_unavailable", "projection_lag")
    ]


async def test_a_failed_read_and_a_lagging_namespace_write_one_note(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the handler of a failed read and the code after it each write a note, or
    when the note drops the failure or a namespace's own reason: a read that ends in the
    handler names both in one `upstream_unavailable` note and raises nothing."""
    store.heads = {("a", "-", "-", "assumption/pg"): ("up", 1)}
    other = upstream.RowRef("other", "a", "-", "-", "decisions/db")
    read = upstream._namespace_notes
    lagged = asyncio.Event()

    async def namespace_notes(org: str, namespace: str, *rest: Any) -> Any:
        if namespace == "other":
            await lagged.wait()
            raise RuntimeError("the statement failed")
        found = await read(org, namespace, *rest)
        lagged.set()
        return found

    monkeypatch.setattr(upstream, "_namespace_notes", namespace_notes)
    found = await upstream.notes_for_rows("o", [DEP, other], scope=WHOLE_NAMESPACE, slice_s=5.0)
    assert found[DEP].state == "unknown" and found[other].state == "unknown"
    assert degraded == [("memory.search", "upstream_unavailable", "RuntimeError, projection_lag")]


def _edge_row(to_key: str, **over: Any) -> dict[str, Any]:
    """A `memory.link` row from the decision, as the handler builds it."""
    return {
        "org": "o",
        "namespace": NS,
        "from_key": "decisions/db",
        "to_key": to_key,
        "relation": "depends_on",
        "label": "",
        "explanation": "the lock order rests on it",
        "evidence": [],
        "confidence": 1.0,
        "weight": 1.0,
        "author": "ana",
        "run_id": "-",
        "created_at": T0.replace(tzinfo=None),
        "tombstoned_at": None,
        "declared_at": T0.replace(tzinfo=None),
    } | over


async def test_a_key_the_history_has_not_caught_up_with_is_written_and_live(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under the Postgres authority a first write answers at its commit, before its
    # ClickHouse flush. Fails when the link that follows at once calls the key unknown,
    # or a re-point removes the edge to a row that is live.
    from server.memory.app import upstream_settle
    from server.memory.domain.upstream import Successor

    stored: list[dict[str, Any]] = []

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return stored

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    store.heads = {("a", "-", "-", "assumption/new"): ("new", 1)}
    plan = await upstream_settle.plan_link(
        _edge_row("assumption/new"), reaffirm=False, successor_key=None
    )
    assert not plan.upstream_unknown and plan.upstream_not_live == []

    # The row the decision rested on was replaced at another key, and another writer's
    # row at the old key is committed but not flushed yet.
    replaced = replace(store.versions[2], version=store.versions[2].version + 1)
    store.versions.append(replace(replaced, status="superseded", superseded_by="s2"))
    store.heads = {("b", "-", "-", "assumption/pg"): ("up-b", 1)}
    stored.append(_edge_row("assumption/pg"))

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    plan = await upstream_settle.plan_link(
        _edge_row("assumption/pg"), reaffirm=True, successor_key="assumption/pg-v2"
    )
    assert plan.kept_old_edge is not None and plan.kept_old_edge.reason == "live_rows_remain"
    assert [(w["to_key"], w["tombstoned_at"]) for w in plan.writes] == [
        ("assumption/pg-v2", None),
        ("assumption/pg", None),
    ]


# When the decision first rested on the upstream, before the link the tests make at T0.
DECLARED = (T0 - timedelta(days=3)).replace(tzinfo=None, microsecond=250)


async def _plan(
    monkeypatch: pytest.MonkeyPatch,
    stored: list[dict[str, Any]],
    row: dict[str, Any],
    *,
    reaffirm: bool = False,
    successor_key: str | None = None,
) -> Any:
    """`plan_link` for `row` over the stored edges `stored`."""
    from server.memory.app import upstream_settle

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in stored]

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    return await upstream_settle.plan_link(row, reaffirm=reaffirm, successor_key=successor_key)


async def test_a_reaffirm_keeps_the_declaration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a re-affirm or a re-point writes the edge as declared at its write time:
    # it only says the dependency still holds.
    from server.memory.domain.upstream import Successor

    stored = [_edge_row("assumption/pg", created_at=DECLARED, declared_at=DECLARED)]
    plan = await _plan(monkeypatch, stored, _edge_row("assumption/pg"), reaffirm=True)
    assert [(w["to_key"], w["declared_at"]) for w in plan.writes] == [("assumption/pg", DECLARED)]

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert [(w["to_key"], w["tombstoned_at"] is None, w["declared_at"]) for w in plan.writes] == [
        ("assumption/pg-v2", True, DECLARED),
        ("assumption/pg", False, DECLARED),
    ]


async def test_a_plain_relink_of_a_live_edge_keeps_the_declaration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when re-linking a live edge declares it again: the caller's fields are written,
    # and the write time alone is what settles.
    stored = [_edge_row("assumption/pg", author="ana", declared_at=DECLARED)]
    row = _edge_row("assumption/pg", author="bo", explanation="still the lock order")
    plan = await _plan(monkeypatch, stored, row)
    (written,) = plan.writes
    assert (written["author"], written["explanation"]) == ("bo", "still the lock order")
    assert written["declared_at"] == DECLARED and written["created_at"] == T0.replace(tzinfo=None)


async def test_a_relink_of_a_removed_edge_declares_it_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = _edge_row("assumption/pg", declared_at=DECLARED, tombstoned_at=DECLARED)
    plan = await _plan(monkeypatch, [removed], _edge_row("assumption/pg"))
    assert [w["declared_at"] for w in plan.writes] == [T0.replace(tzinfo=None)]


async def test_an_edge_without_a_declaration_stays_without_one(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An edge an older build wrote has no declaration; writing it again gives it none, so
    # the time the upstream rule reads for it does not move.
    stored = [_edge_row("assumption/pg", declared_at=None)]
    for reaffirm in (False, True):
        plan = await _plan(monkeypatch, stored, _edge_row("assumption/pg"), reaffirm=reaffirm)
        assert [w["declared_at"] for w in plan.writes] == [None]


async def test_a_repoint_removes_every_authors_row_of_the_old_edge(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each author holds a row of the edge; with no live row left at the old key the edge
    # leaves it whoever declared it, or the other author's row would keep it live there.
    from server.memory.domain.upstream import Successor

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    stored = [
        _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED),
        _edge_row("assumption/pg", author="bo", created_at=DECLARED, declared_at=DECLARED),
        _edge_row("assumption/pg", author="cy", created_at=DECLARED, tombstoned_at=DECLARED),
    ]
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert [(w["to_key"], w["author"], w["tombstoned_at"] is None) for w in plan.writes] == [
        ("assumption/pg-v2", "bo", True),
        ("assumption/pg", "ana", False),
        ("assumption/pg", "bo", False),
    ]


async def test_a_removal_another_author_still_holds_settles_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The upstream changed after the edge was declared, so the edge holds a note: the
    # caller's tombstone settles it only once no other author's row keeps the edge live.
    gone = _edge_row("assumption/pg", author="bo", tombstoned_at=T0.replace(tzinfo=None))
    ana = _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED)
    bo = ana | {"author": "bo"}
    held = await _plan(monkeypatch, [ana, bo], dict(gone))
    assert held.notes_settled == []
    alone = await _plan(monkeypatch, [bo], dict(gone))
    assert [n.upstream_key for n in alone.notes_settled] == ["assumption/pg"]


async def test_a_record_check_reads_an_edge_of_two_authors_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import upstream_settle

    seen: list[list[str]] = []

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        row = _edge_row("assumption/pg", created_at=DECLARED, declared_at=DECLARED)
        return [row, row | {"author": "bo"}]

    async def open_notes(
        _org: str, _ns: str, _key: str, live: list[dict[str, Any]], *_: Any, **__: Any
    ) -> dict[Any, Any]:
        seen.append([str(r["author"]) for r in live])
        return {}

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    monkeypatch.setattr(upstream_settle, "_open_notes", open_notes)
    check = await upstream_settle.check_edges("o", DEP, [], "the lock order", op="decision.record")
    assert seen == [["bo"]] and list(check.live) == [("assumption/pg", "depends_on")]


async def test_other_writers_rows_at_the_key_are_counted(store: Store) -> None:
    store.versions.append(ver("decisions/db", "dep-b", -10, "d1", agent="b"))
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, with_others=True)
    assert found[DEP].others == {("assumption/pg", "depends_on"): 1}
    entries, _ = upstream.change_entries(found[DEP], NS)
    assert entries[0].also_settles_other_writers == 1


async def test_a_refuted_upstream_is_listed_with_its_cause(store: Store) -> None:
    """Fails when a read merges no state change into the edge's note, or serves it without
    its cause and its own reference time, or serves `cause` on a change that has none."""
    store.edges = [
        Edge("decisions/db", "assumption/pg", "depends_on", T0, author="eli", declared=T0)
    ]
    store.versions = [
        ver("decisions/db", "dep", -10, "d1"),
        ver("assumption/pg", "up", -20, "u1", memory_type="hypothesis"),
        ver("assumption/pg", "up", 5, "u2", memory_type="hypothesis"),
        ver(
            "assumption/pg",
            "up",
            9,
            "u2",
            memory_type="hypothesis",
            state="refuted",
            state_cause="exp:latency-run",
            actor="human:eli",
        ),
    ]
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    [note] = found[DEP].notes
    assert [c.kind for c in note.changes] == ["revised", "refuted"]
    entries, _ = upstream.change_entries(found[DEP], NS)
    refuted, revised = (e.model_dump(mode="json") for e in entries)
    assert refuted["change"] == "refuted" and refuted["changed_by"] == "human:eli"
    assert refuted["cause"] == {
        "kind": "experiment",
        "experiment_key": "exp:latency-run",
        "reason": None,
        "note": "",
    }
    # Eli declared the edge after Dana's decision, so the refutation is compared with the
    # epoch, and the revision with the edge's write.
    assert refuted["since"] == "1970-01-01T00:00:00Z" and revised["since"] != refuted["since"]
    assert "cause" not in revised
    # One call settles the edge: it rides the newest change only.
    assert refuted["keep_call"] is not None and revised["keep_call"] is None
    flag = upstream.upstream_flag(found[DEP])
    assert flag is not None and flag.change == "refuted"


# --- search ------------------------------------------------------------------------------


def _hit(key: str, score: float, **kw: Any) -> Any:
    from server.memory.api.models_search import _MemorySearchHit

    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.0,
        similarity=1.0,
        namespace=NS,
        **kw,
    )
    hit._row_identity = ("a", "-", "-")
    hit.rank_score = score
    return hit


def _search() -> Any:
    from server.memory.api.models_search import MemorySearchInput

    return MemorySearchInput(org="o", namespace=NS, query="q")


async def test_a_flagged_hit_moves_down_and_a_held_one_stays(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import output

    monkeypatch.setattr(output, "request_scope", lambda: WHOLE_NAMESPACE)
    hits = [_hit("decisions/db", 0.05)] + [_hit(f"other/{i}", 0.04 - 0.01 * i) for i in range(4)]
    await output.flag_upstream(_search(), hits, move=True)
    flagged = hits[0]
    assert flagged.upstream_changed is True and flagged._upstream_flag == "changed"
    wire = flagged.model_dump(mode="json")
    assert wire["upstream_change"]["key"] == "assumption/pg"
    assert "upstream_changed" not in hits[1].model_dump(mode="json")
    out = code_change.rank_down(hits, 3)
    assert [h.memory_key for h in out][3] == "decisions/db"
    assert out[3].score_components["upstream_changed_places"] == -3.0
    assert "code_changed_places" not in out[3].score_components
    # a parked page only flags
    parked = [_hit("decisions/db", 0.05)]
    await output.flag_upstream(_search(), parked, move=False)
    assert parked[0].upstream_changed is True and parked[0]._upstream_ranked_down is False
    # a row a person holds (pinned, locked or verified) keeps its place
    store.versions[0] = replace(store.versions[0], held=True)
    held = [_hit("decisions/db", 0.05)]
    await output.flag_upstream(_search(), held, move=True)
    assert held[0].upstream_changed is True and held[0]._upstream_ranked_down is False


async def test_a_read_for_another_time_carries_no_note(store: Store) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import output

    hits = [_hit("decisions/db", 0.05)]
    past = MemorySearchInput(org="o", namespace=NS, query="q", as_of="2026-03-01T00:00:00Z")
    await output.flag_upstream(past, hits, move=True)
    assert hits[0].upstream_changed is None and hits[0]._upstream_flag == "not_applicable"
