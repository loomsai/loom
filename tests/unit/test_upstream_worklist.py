"""The worklist's `upstream_changed` kind, `memory.health`'s count and `memory.backlinks`'
`dependents_total` (`server.memory.app.upstream_worklist`), over a namespace's edges and
versions held in memory.

These tests fail when a page lists one upstream's rows before another's first, when an
entry names the upstream in place of the row that rests on it or carries no call that
keeps the row resting on it, when a walk that stopped early is not capped, when a walk
outruns what is left of its op's budget, when a namespace with no counted edge is walked,
when the health count reads past its slice or answers 0 for a count it could not make,
when the count of other writers' rows is not the caller's, walks the rows at other keys
or runs for a count, when a count inside a caller's sequential scope reads plainly, and
when `upstream_key` is taken beside another kind.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import sequential_reads, sequential_reads_var
from server.core.errors import ValidationError
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app import namespace_worklist
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import upstream, upstream_worklist
from server.memory.domain.upstream import Edge, Version, counted
from server.memory.domain.worklist import Caller
from server.memory.store import operator_edges, upstream_reads

pytestmark = pytest.mark.upstream_edges

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
CALLER = Caller("writer", "ann")


def ver(key: str, mid: str, minutes: float, sha: str, *, agent: str = "a", **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    return Version(
        memory_key=key,
        memory_id=mid,
        agent=agent,
        user_id=kw.pop("user_id", "-"),
        session_id="-",
        version=int(stamp.timestamp() * 1e9),
        stamped_at=stamp,
        content_sha256=sha,
        actor=kw.pop("actor", f"human:{agent}"),
        **kw,
    )


class Store:
    """One namespace's edges and versions, read as the store reads them."""

    def __init__(self) -> None:
        self.edges: list[Edge] = []
        self.versions: list[Version] = []
        self.reads: list[str] = []
        self.delay = 0.0

    def rests(self, dependent: str, upstream_key: str, revised_at: float, **kw: Any) -> None:
        """A live row at `dependent` linked to `upstream_key` at T0, whose row is revised
        `revised_at` minutes after it."""
        self.edges.append(Edge(dependent, upstream_key, "depends_on", T0))
        self.versions.append(ver(dependent, f"id-{dependent}", -10, "d", **kw))
        if not any(v.memory_key == upstream_key for v in self.versions):
            self.versions.append(ver(upstream_key, f"id-{upstream_key}", -20, "u1"))
            self.versions.append(ver(upstream_key, f"id-{upstream_key}", revised_at, "u2"))

    async def window_end(self, org: str, namespace: str, *, after: str, rows: int, **_: Any):
        self.reads.append("window_end")
        later = sorted((e.from_key, e.to_key, e.relation) for e in self.edges if e.from_key > after)
        return later[rows][0] if len(later) > rows else None

    async def counted_edge_window(
        self, org: str, namespace: str, *, after: str, end: str | None, **_: Any
    ):
        await asyncio.sleep(self.delay)
        return [
            e
            for e in self.edges
            if e.from_key > after and (end is None or e.from_key <= end) and counted(e)
        ]

    async def edges_into(self, org: str, namespace: str, keys: list[str], **_: Any):
        self.reads.append("edges_into")
        return [e for e in self.edges if e.to_key in keys]

    async def any_counted_edge(self, *_: Any, **__: Any) -> bool:
        self.reads.append("any_counted_edge")
        return any(counted(e) for e in self.edges)

    async def holds_state_rows(self, *_: Any, **__: Any) -> bool:
        return False

    async def changed_upstreams(
        self, org: str, namespace: str, since: dict[str, datetime], *, limit: int, **_: Any
    ):
        found = [
            (key, max(v.stamped_at for v in changed))
            for key, at in since.items()
            if (changed := [v for v in self.versions if v.memory_key == key and v.stamped_at > at])
        ]
        return sorted(found, key=lambda kt: (-kt[1].timestamp(), kt[0]))[:limit]

    async def ladder_versions(self, org: str, namespace: str, keys: list[str], **_: Any):
        return {k: [v for v in self.versions if v.memory_key == k] for k in keys}, set()

    async def pg_head_versions(self, *_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def version_rows(self, org: str, namespace: str, refs: list[Any], **_: Any):
        """Every version's own text, so a new hash is a new claim."""

        class Row:
            def __init__(self, text: str) -> None:
                self.value_text = text

        return {ref: Row(f'"text of {ref[1]}"') for ref in refs}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    for name in ("window_end", "counted_edge_window", "edges_into", "any_counted_edge"):
        monkeypatch.setattr(operator_edges, name, getattr(s, name))
    for name in ("holds_state_rows", "changed_upstreams", "ladder_versions", "pg_head_versions"):
        monkeypatch.setattr(upstream_reads, name, getattr(s, name))
    monkeypatch.setattr(upstream, "version_rows", s.version_rows)
    monkeypatch.setattr(upstream_worklist, "request_time_left_s", lambda op: 1.0)
    return s


@pytest.fixture
def degraded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        upstream_worklist.degradations,
        "partial",
        lambda op, effect, reason="": notes.append((op, effect)),
    )
    return notes


def _listed(answer: upstream_worklist.UpstreamRead) -> list[tuple[str, str]]:
    return [(e.upstream["key"], e.target_key) for e in answer[2]]


async def test_a_page_spreads_across_upstreams_newest_first_and_keeps_each_together(
    store: Store,
) -> None:
    for n in range(3):
        store.rests(f"old/{n}", "up/old", 1)
    for n in range(2):
        store.rests(f"mid/{n}", "up/mid", 2)
    store.rests("new/0", "up/new", 3)
    answer = await upstream_worklist.list_upstream_changed("o", "n", 4, CALLER)
    assert (answer[0], answer[1], answer.groups) == (6, False, 3)
    # One entry of every upstream before a second of any, newest change first; an
    # upstream's entries come together.
    assert _listed(answer) == [
        ("up/new", "new/0"),
        ("up/mid", "mid/0"),
        ("up/mid", "mid/1"),
        ("up/old", "old/0"),
    ]
    # Counting lists nothing and reads the same notes.
    counted_only = await upstream_worklist.list_upstream_changed("o", "n", 0, CALLER)
    assert (counted_only[0], counted_only.groups, counted_only[2]) == (6, 3, [])


async def test_an_entry_names_the_row_that_rests_on_the_change(store: Store) -> None:
    store.rests("decisions/db", "assumption/pg", 5, user_id="ada")
    (entry,) = (await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER))[2]
    assert (entry.kind, entry.target_kind, entry.target_key) == (
        "upstream_changed",
        "memory",
        "decisions/db",
    )
    # The resting row's id and whole writer identity, never the upstream's.
    assert (entry.ref, entry.agent, entry.user_id, entry.session_id) == (
        "id-decisions/db",
        "a",
        "ada",
        "-",
    )
    assert (entry.state, entry.waiting_since) == ("revised", datetime(2026, 3, 1, 12, 5))
    assert entry.upstream is not None
    assert (entry.upstream["key"], entry.upstream["memory_id"]) == (
        "assumption/pg",
        "id-assumption/pg",
    )
    assert (entry.upstream["relation"], entry.upstream["changed_by"]) == ("depends_on", "human:a")
    assert (entry.upstream_changed_rows, entry.upstream_dependents_flagged) == (1, 1)
    # The call that keeps the row resting on its upstream, in the row's namespace.
    assert entry.upstream["keep_call"] == {
        "op": "memory.link",
        "arguments": {
            "namespace": "n",
            "from_key": "decisions/db",
            "to_key": "assumption/pg",
            "relation": "depends_on",
            "reaffirm": True,
            "successor_key": None,
        },
    }


async def test_an_entry_counts_a_row_revised_and_refuted_once(store: Store) -> None:
    store.rests("decisions/db", "hyp/pg", 5)
    store.versions.append(
        ver("hyp/pg", "id-hyp/pg", 8, "u2", memory_type="hypothesis", state="refuted")
    )
    (entry,) = (await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER))[2]
    assert entry.state == "refuted"
    assert (entry.upstream_changed_rows, entry.upstream_dependents_flagged) == (1, 1)


async def test_an_upstream_key_reads_only_the_edges_into_it(store: Store) -> None:
    store.rests("a/0", "up/a", 1)
    store.rests("b/0", "up/b", 2)
    answer = await upstream_worklist.list_upstream_changed(
        "o", "n", 10, CALLER, upstream_key="up/a"
    )
    assert (_listed(answer), answer.groups) == ([("up/a", "a/0")], 1)
    assert store.reads == ["edges_into"]


async def test_a_window_without_a_counted_edge_does_not_wait_for_the_state_gate(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_: Any, **__: Any) -> bool:
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(upstream_reads, "holds_state_rows", never)
    store.rests("a/0", "up/a", 1)
    answer = await upstream_worklist.list_upstream_changed(
        "o", "n", 10, CALLER, upstream_key="up/none"
    )
    assert answer == (0, False, [])


async def test_a_walk_that_stops_early_is_capped(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        store.rests(f"dep/{n}", f"up/{n}", n + 1)
    # A count stops at its note limit.
    monkeypatch.setattr(upstream_worklist, "COUNT_STOP", 2)
    monkeypatch.setattr(upstream_worklist, "BATCH", 1)
    answer = await upstream_worklist.list_upstream_changed("o", "n", 0, CALLER)
    assert (answer[0], answer[1]) == (2, True)
    # A list does not, but a window whose changed upstreams fill the prefilter is cut.
    monkeypatch.setattr(upstream_worklist, "SCAN_UPSTREAMS", 2)
    answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
    assert (answer[0], answer[1], answer.groups) == (2, True, 2)
    # Windows of one edge row walk the whole namespace.
    monkeypatch.setattr(upstream_worklist, "SCAN_UPSTREAMS", 2_000)
    monkeypatch.setattr(upstream_worklist, "SCAN_ROWS", 1)
    answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
    assert (answer[0], answer[1]) == (3, False)


async def test_a_namespace_with_no_counted_edge_lists_after_one_read(store: Store) -> None:
    store.edges.append(Edge("notes/a", "notes/b", "related_to", T0))
    answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
    assert (answer, answer.groups, store.reads) == ((0, False, []), 0, ["any_counted_edge"])


async def test_the_list_runs_for_what_is_left_of_the_op_budget(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rests("dep/0", "up/0", 1)
    store.delay = 0.2
    monkeypatch.setattr(
        upstream_worklist, "request_time_left_s", lambda op: upstream_worklist.MARGIN_S + 0.02
    )
    answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
    assert (answer[0], answer[1]) == (0, True)


async def test_a_walk_out_of_time_answers_what_it_found_as_a_floor(store: Store) -> None:
    store.rests("dep/0", "up/0", 1)
    store.delay = 0.2
    found = await upstream_worklist.evaluate(
        "o", "n", scope=WHOLE_NAMESPACE, slice_s=0.01, mode="list", op="namespace.worklist"
    )
    assert (found.flagged, found.capped) == ([], True)


async def test_health_counts_after_one_read_where_no_edge_is_counted(
    store: Store, degraded: list[tuple[str, str]]
) -> None:
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert (count, store.reads) == ((0, False, False), ["any_counted_edge"])
    store.rests("dep/0", "up/0", 1)
    store.rests("dep/1", "up/0", 1)
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert count == (2, False, True)
    assert degraded == []


async def test_health_answers_a_floor_when_cut_and_null_when_unread(
    store: Store, monkeypatch: pytest.MonkeyPatch, degraded: list[tuple[str, str]]
) -> None:
    store.rests("dep/0", "up/0", 1)
    # The op's budget is spent: a floor, read no further.
    monkeypatch.setattr(upstream_worklist, "request_time_left_s", lambda op: 0.01)
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert count == (0, True, True)
    # The count outruns its slice: a floor.
    monkeypatch.setattr(upstream_worklist, "request_time_left_s", lambda op: 0.05)
    store.delay = 0.2
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert count == (0, True, True)

    async def fails(*_: Any, **__: Any) -> Any:
        raise ConnectionError("down")

    # A count that fails is no count, never 0.
    store.delay = 0.0
    monkeypatch.setattr(operator_edges, "counted_edge_window", fails)
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert count == (None, False, True)
    # Nor is one whose edge read fails, which says nothing of the edges either.
    monkeypatch.setattr(operator_edges, "any_counted_edge", fails)
    count = await upstream_worklist.count_upstream_flagged("o", "n", scope=WHOLE_NAMESPACE)
    assert count == (None, False, None)
    assert degraded == [("memory.health", "upstream_unavailable")] * 2


async def test_other_writers_rows_are_counted_for_the_caller(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rests("decisions/db", "assumption/pg", 5)
    store.versions.append(ver("decisions/db", "id-b", -10, "d", agent="b"))
    store.versions.append(ver("decisions/db", "id-c", -10, "d", agent="c"))
    reader = ["human:a"]
    monkeypatch.setattr(
        upstream, "others_writer", lambda actor: "" if actor == reader[0] else actor
    )

    async def settles() -> dict[str, int]:
        answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
        return {e.agent: e.upstream["also_settles_other_writers"] for e in answer[2]}

    # Each row's count leaves out the caller's own rows.
    assert await settles() == {"a": 2, "b": 1, "c": 1}
    reader[0] = "human:b"
    assert await settles() == {"a": 1, "b": 2, "c": 1}


async def test_a_batch_counts_each_rows_other_writers_at_its_own_key_alone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(600):
        store.rests(f"dep/{n}", f"up/{n % 60}", 1)
    store.versions.append(ver("dep/0", "id-b", -10, "d", agent="b"))
    walked: list[int] = []
    others = upstream._others

    def counting(ref: Any, at_key: Any, found: Any, now: Any) -> Any:
        walked.append(len(at_key))
        return others(ref, at_key, found, now)

    monkeypatch.setattr(upstream, "_others", counting)
    answer = await upstream_worklist.list_upstream_changed("o", "n", 10, CALLER)
    assert (answer[0], answer.groups) == (601, 60)
    # One batch of 60 upstream keys: each row walks the rows at its own key, so the
    # batch's work grows with its rows, not with their square. The two writers at dep/0
    # walk each other.
    assert sorted(walked) == [1] * 599 + [2, 2]
    # A count lists no entry, so it walks no other writer's row.
    walked.clear()
    assert (await upstream_worklist.list_upstream_changed("o", "n", 0, CALLER))[0] == 601
    assert walked == []


async def test_dependents_total_counts_the_edges_whose_source_holds_a_live_row(
    store: Store,
) -> None:
    store.rests("live/0", "up/0", 1)
    store.rests("live/1", "up/0", 1)
    store.edges.append(Edge("gone/0", "up/0", "derived_from", T0))
    store.versions.append(ver("gone/0", "id-gone", -10, "d", tombstoned_at=T0))
    store.edges.append(Edge("other/0", "up/0", "related_to", T0))
    store.versions.append(ver("other/0", "id-other", -10, "d"))
    assert await upstream_worklist.dependents_total("o", "n", "up/0", scope=WHOLE_NAMESPACE) == 2
    assert await upstream_worklist.dependents_total("o", "n", "up/x", scope=WHOLE_NAMESPACE) == 0


@pytest.mark.parametrize("kinds", [None, [], ["conflict"], ["upstream_changed", "conflict"]])
async def test_an_upstream_key_is_refused_beside_any_other_kind(kinds: list[str] | None) -> None:
    body = NamespaceWorklistInput(org="o", namespace="n", kinds=kinds, upstream_key="up/0")
    with pytest.raises(ValidationError) as refused:
        await namespace_worklist.handle_namespace_worklist(body)
    assert refused.value.extra == {"reason": "field_not_allowed", "field": "upstream_key"}


async def test_a_count_keeps_its_callers_sequential_reads(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a count asked right after a settle (`namespace.worklist`'s `fresh`, which
    reads inside `sequential_reads()`) reads plainly, so a replica that has not seen the
    settle counts its note, or when a plain count or a list changes how it reads."""
    store.rests("child", "up", 1)
    seen: list[bool] = []

    def watched(module: Any, name: str) -> None:
        read = getattr(module, name)

        async def recorded(*args: Any, **kwargs: Any) -> Any:
            seen.append(sequential_reads_var.get())
            return await read(*args, **kwargs)

        monkeypatch.setattr(module, name, recorded)

    for name in ("any_counted_edge", "window_end", "counted_edge_window"):
        watched(operator_edges, name)
    for name in ("changed_upstreams", "ladder_versions"):
        watched(upstream_reads, name)

    async def reads(limit: int, *, sequential: bool) -> list[bool]:
        seen.clear()
        with sequential_reads() if sequential else nullcontext():
            answer = await upstream_worklist.list_upstream_changed("o", "n", limit, CALLER)
        assert answer[0] == 1
        return list(seen)

    plain = await reads(0, sequential=False)
    assert plain and not any(plain)
    assert all(await reads(0, sequential=True))
    assert all(await reads(10, sequential=False))
