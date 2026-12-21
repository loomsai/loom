"""The one-time identity pass: its cursor, the repair's groups and endpoint test, the
sweep's flatten and variant rules, the ways a pass ends early, and the state
`memory.health` reports."""

from __future__ import annotations

import random
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import BackendTimeoutError
from server.memory.app import entity_redecide as app
from server.memory.domain.entity_identity import (
    Facts,
    MapRow,
    gate_reason,
    names_in_text,
    star,
    walk_end,
)
from server.memory.domain.entity_redecide import (
    MAX_CURSOR,
    SWEEP_HOPS,
    Cursor,
    Summary,
    endpoint_fate,
    fates,
    fitting,
    flatten,
    flush_bound,
    furthest,
    groups,
    variant_head,
)
from server.memory.domain.graph_quality import compact_canonical, identifier_mismatch
from server.memory.store.entity_identity import DecisionRow
from server.memory.store.entity_repair import EDGES, TRIPLES
from server.workers import pass_context

WALKING = Cursor(t0=7, step="repair", org="o", namespace="n", orgs_at="2026-01-01T00:00:00")


def _facts(joins: dict[str, str]) -> Facts:
    return Facts(forward={m: MapRow(m, c) for m, c in joins.items()})


# --- the cursor ------------------------------------------------------------------------


def test_cursor_round_trips_and_ignores_text_it_did_not_write() -> None:
    at = replace(WALKING, table="memory", after=("a", "u", "s", "k"), counts=(1, 2, 3))
    assert Cursor.parse(at.text()) == at
    for text in ("", "null", "[1]", '{"t0": 1}', "not json", at.text().replace("repair", "x")):
        assert Cursor.parse(text) == Cursor()


def test_a_cursor_too_long_to_keep_drops_its_place_not_its_pass() -> None:
    long = replace(WALKING, org="o" * 63, namespace="ñ" * 128, table="memory")
    at = replace(long, after=("é" * MAX_CURSOR, "u", "s", "k"), counts=(4, 5, 6))
    assert not at.fits()
    kept = Cursor.parse(at.text())
    assert len(at.text()) <= MAX_CURSOR
    # The residue walk restarts its table, so its count restarts too; the rest stays.
    assert kept == replace(at, after=(), counts=(4, 5, 0))
    flatten_at = replace(long, step="sweep", table="", after=("é" * MAX_CURSOR,), counts=(4, 5, 6))
    assert Cursor.parse(flatten_at.text()).counts == (4, 5, 6)


def test_a_page_ends_at_its_last_key_whose_cursor_fits() -> None:
    at = replace(WALKING, org="o" * 63, namespace="n" * 128, step="sweep")
    keys = [("a",), ("b" * 100,), ("c" * MAX_CURSOR,), ("d",)]
    assert fitting(at, keys) == 4
    assert fitting(at, keys[:3]) == 2
    assert fitting(at, [("x" * MAX_CURSOR,)]) == 1  # none fits: the page keeps all its keys


def test_place_orders_the_walk_then_each_catch_up() -> None:
    keys = Cursor(t0=7)
    repair = replace(keys, step="repair", org="a", namespace="n")
    sweep = replace(keys, step="sweep", org="a", namespace="m")
    idle = Cursor(t0=7, walked=True, orgs_seq=3, orgs_at="t1")
    catching = replace(idle, org="b", step="keys", catch_at="t2", catch_seq=3)
    later_org = replace(catching, org="c")
    later_catch = Cursor(t0=7, walked=True, orgs_seq=4, orgs_at="t2")
    ordered = [keys, repair, sweep, idle, catching, later_org, later_catch]
    assert sorted(ordered, key=Cursor.place) == ordered
    shuffled = [c.text() for c in ordered]
    random.Random(3).shuffle(shuffled)
    assert furthest(shuffled) == later_catch.text()
    assert furthest([]) == ""


def test_may_visit_while_walking_or_catching_up_an_org_not_yet_passed() -> None:
    assert Cursor().may_visit("any")
    idle = Cursor(t0=7, walked=True, orgs_seq=3, orgs_at="t1")
    assert not idle.may_visit("a")
    catching = replace(idle, org="m", catch_at="t2")
    assert catching.may_visit("m") and catching.may_visit("z") and not catching.may_visit("a")


def test_the_cursor_width_is_the_status_row_width() -> None:
    assert MAX_CURSOR == pass_context.MAX_CURSOR


def test_flush_bound() -> None:
    assert flush_bound(300.0, 900.0) == 300.0
    assert flush_bound(600.0, 900.0) == 450.0
    assert flush_bound(0.0, 900.0) == 450.0  # 0 is unbounded


def test_summary_keeps_only_fields_of_their_type() -> None:
    full = Summary(1, 2, 3, 4, 5, "2026-01-01T00:00:00")
    assert Summary.parse(full.text()) == full
    assert Summary.parse('{"healed": "4", "swept_at": 5, "residue_rows": 2}') == Summary(
        residue_rows=2
    )
    assert Summary.parse("[]") == Summary.parse("bad") == Summary()


# --- the repair ------------------------------------------------------------------------


def test_groups_join_every_stored_version() -> None:
    # A flip left C_old -> m and n -> m; an older version m -> C_old is still stored.
    by_name = groups([("c_old", "m"), ("n", "m"), ("m", "c_old"), ("x", "y")])
    assert by_name["n"] == by_name["c_old"] == frozenset({"c_old", "m", "n"})
    assert by_name["x"] == frozenset({"x", "y"})


def test_an_endpoint_is_rederived_to_the_one_other_name_its_text_names() -> None:
    group = frozenset({"acme corp", "acme-labs", "globex"})
    met = "Met Acme Labs today."
    assert names_in_text(met, group) == {"acme-labs"}
    assert names_in_text("acme laboratories", group) == frozenset()  # whole words only
    assert endpoint_fate(names_in_text(met, group), "globex") == "acme-labs"
    assert endpoint_fate(names_in_text("Globex and Acme Labs", group), "globex") == "globex"
    both = names_in_text("Acme Corp bought Acme Labs", group)
    assert endpoint_fate(both, "globex") is None
    assert endpoint_fate(names_in_text("nothing", group), "globex") is None
    # The rule `entity.decide` counts residue by: a dot is no separator.
    assert names_in_text("see decisions_py", {"decisions.py"}) == frozenset()
    by_name = {name: group for name in group}
    assert fates(met, ["globex", "acme-labs", "other"], by_name) == {
        "globex": "acme-labs",
        "acme-labs": "acme-labs",
    }


def _link(
    mid: str, a: str, b: str, *, sha: str = "s", relation: str | None = None
) -> dict[str, Any]:
    row = {
        "id": mid,
        "sha": sha,
        "user_id": "u",
        "agent": "ag",
        "session_id": "-",
        "memory_key": f"k/{mid}",
        "end_a": hash((mid, a)) & 0xFFFF,
        "end_b": hash((mid, b)) & 0xFFFF,
    }
    if relation is None:
        return {**row, "entity_a": a, "entity_b": b}
    return {**row, "subject": a, "object": b, "relation": relation, "inferred": False}


WRITTEN = datetime(2026, 3, 1, 12, 0, 0, 250)  # the first version of every value


def _text(value: str, **dated: Any) -> dict[str, Any]:
    version = int((WRITTEN - datetime(1970, 1, 1)) / timedelta(microseconds=1)) * 1000
    undated = {"valid_at": None, "valid_to": None, "temporal_anchor": None}
    return {"value": value, "confidence": 0.5, "version": version, **undated, **dated}


def _judged(
    table: Any,
    links: list[dict[str, Any]],
    texts: dict[tuple[str, str], dict[str, Any]],
    by_name: dict[str, frozenset[str]],
    seen: dict[tuple[str, ...], list[dict[str, Any]]] | None = None,
) -> Any:
    """A judged page with its rows, the old facts' rows being `seen`."""
    page = app._judge(table, links, texts, by_name)
    app._add_rows(page, table, "o", "n", seen or {})
    return page


def test_judge_rewrites_edges_from_their_own_text() -> None:
    by_name = groups([("beta", "alpha")])
    links = [
        _link("1", "beta", "gamma"),  # the text names alpha: re-derived
        _link("2", "beta", "gamma"),  # the text names beta: right as stored
        _link("3", "beta", "delta"),  # the text names neither: not re-derived
        _link("4", "beta", "zeta"),  # re-derived to a link the value already stores
        _link("4", "alpha", "zeta"),
        _link("5", "alpha", "beta"),  # both ends would become one name: left as stored
    ]
    texts = {
        ("1", "s"): _text("alpha met gamma"),
        ("2", "s"): _text("beta met gamma"),
        ("3", "s"): _text("nothing here"),
        ("4", "s"): _text('"alpha and zeta"'),
        ("5", "s"): _text("alpha alone"),
    }
    page = _judged(EDGES, links, texts, by_name)
    # A stored link is written again with its aggregates: a stopped pass can have stored
    # the link without them.
    assert [(r["memory_id"], r["entity_a"], r["entity_b"]) for r in page.links] == [
        ("1", "alpha", "gamma"),
        ("4", "alpha", "zeta"),
    ]
    assert [(r["entity_a"], r["entity_b"], r["co_occur"]) for r in page.facts] == [
        ("alpha", "gamma", 1),
        ("alpha", "zeta", 1),
    ]
    assert [r["memory_key"] for r in page.memories] == ["k/1", "k/4"]
    assert (page.repaired, page.not_rederived) == (2, 2)
    assert page.ends == [links[0]["end_a"], links[3]["end_a"]]
    assert page.votes == {("1", "s"): {"beta": "alpha"}, ("4", "s"): {"beta": "alpha"}}


def test_judge_names_each_old_endpoint_of_a_value_once() -> None:
    by_name = groups([("beta", "alpha")])
    links = [_link("6", "beta", "gamma"), _link("6", "beta", "delta"), _link("6", "gamma", "delta")]
    page = _judged(EDGES, links, {("6", "s"): _text("alpha, gamma, delta")}, by_name)
    assert page.ends == [links[0]["end_a"]] and links[0]["end_a"] == links[1]["end_a"]
    assert [(r["entity_a"], r["entity_b"]) for r in page.links] == [
        ("alpha", "gamma"),
        ("alpha", "delta"),
    ]
    assert (page.repaired, page.not_rederived) == (2, 0)
    # A collapsed row of the same value goes with that endpoint's rows: the value keeps
    # the other row's replacement.
    collapsed = [*links, _link("6", "alpha", "beta")]
    again = _judged(EDGES, collapsed, {("6", "s"): _text("alpha, gamma, delta")}, by_name)
    assert again.ends == page.ends and (again.repaired, again.not_rederived) == (2, 1)


def test_judge_rewrites_triples_with_their_relation_and_provenance() -> None:
    by_name = groups([("beta", "alpha")])
    links = [_link("1", "gamma", "beta", relation="knows")]
    page = _judged(TRIPLES, links, {("1", "s"): _text("Gamma knows Alpha")}, by_name)
    assert [(r["subject"], r["relation"], r["object"]) for r in page.links] == [
        ("gamma", "knows", "alpha")
    ]
    fact = page.facts[0]
    assert (fact["provenance"], fact["confidence"], fact["adapter_name"]) == (
        "extracted",
        0.5,
        "entity_redecide",
    )
    assert page.ends == [links[0]["end_b"]]


def test_a_link_whose_value_no_stored_version_holds_is_counted_and_left() -> None:
    by_name = groups([("beta", "alpha")])
    gone = [_link("1", "beta", "gamma"), _link("1", "gamma", "delta")]
    kept = _link("2", "beta", "gamma")
    page = _judged(EDGES, [*gone, kept], {("2", "s"): _text("alpha met gamma")}, by_name)
    # Value 1's link to a group name is counted; its other link names none.
    assert (page.repaired, page.not_rederived) == (1, 1)
    assert page.ends == [kept["end_a"]]


def _stored(start: Any, seen: datetime, end: Any = None, **more: Any) -> dict[str, Any]:
    """A stored aggregate row as `observations` reads it."""
    last = seen.replace(microsecond=0)
    stood = {
        "invalid_at": None,
        "closed_by": "",
        "co_occur": 1,
        "restore_id": "",
        "confidence": 0.75,
        "adapter_name": "extractor-model",
        **more,
    }
    return {"valid_from": start, "valid_to": end, "seen": seen, "last_seen": last, **stood}


def test_a_rederived_fact_stands_as_the_old_one_did_for_its_value() -> None:
    by_name = groups([("acme labs", "acme corp")])
    text = {("1", "s"): _text("Alice works at Acme Labs")}
    closed = datetime(2026, 4, 1)

    own = _stored(None, WRITTEN + timedelta(milliseconds=3), closed, invalid_at=closed)
    triples = [
        _stored(datetime(2025, 1, 1), WRITTEN),  # another start: another value's
        _stored(None, WRITTEN + timedelta(days=60)),  # stated again later, still open
        own,  # this value's, closed when a later value superseded it
    ]
    links = [_link("1", "alice", "acme corp", relation="works_at")]
    page = _judged(TRIPLES, links, text, by_name, {("alice", "works_at", "acme corp"): triples})
    (fact,) = page.facts
    assert fact["object"] == "acme labs"
    assert (fact["valid_from"], fact["valid_to"], fact["invalid_at"]) == (None, closed, closed)
    assert (fact["seen_at"], fact["last_seen"]) == (own["seen"], own["last_seen"])
    # The extractor that wrote the old row still owns it, its key link too.
    (key_link,) = page.memories
    for row in (fact, key_link):
        assert (row["adapter_name"], row["confidence"]) == ("extractor-model", 0.75)

    edge = _stored(None, WRITTEN.replace(microsecond=0), closed, closed_by="c1")
    pairs = {("acme corp", "alice"): [edge]}
    page = _judged(EDGES, [_link("1", "acme corp", "alice")], text, by_name, pairs)
    (fact,) = page.facts
    assert (fact["entity_a"], fact["valid_to"], fact["closed_by"]) == ("acme labs", closed, "c1")

    # With no row of the old fact, the row the writer stores at the value's first
    # version: a triple with no start of its own starts at its anchor.
    anchored = {("1", "s"): {**text[("1", "s")], "temporal_anchor": datetime(2026, 1, 1)}}
    (fact,) = _judged(TRIPLES, links, anchored, by_name).facts
    assert (fact["valid_from"], fact["valid_to"], fact["invalid_at"]) == (
        datetime(2026, 1, 1),
        None,
        None,
    )
    assert (fact["seen_at"], fact["last_seen"]) == (WRITTEN, WRITTEN.replace(microsecond=0))


def test_a_marker_of_the_old_fact_goes_to_the_new_fact_once_per_restore() -> None:
    # Fails when a value whose fact was stated again after its close (a marker row) is
    # left closed under its new name, or when one restore's marker is carried twice.
    by_name = groups([("acme labs", "acme corp")])
    restored, ended = datetime(2026, 4, 2), datetime(2026, 5, 1)
    texts = {(mid, "s"): _text("Alice works at Acme Labs") for mid in ("1", "2")}
    before = WRITTEN - timedelta(days=1)
    # Closed in the second the values were written. The settle dates its marker at that
    # close, to the second: microseconds before the values' own row.
    closed = WRITTEN.replace(microsecond=0)
    marker = _stored(closed, closed, restore_id="r2")
    triples = [
        _stored(before, before, closed, invalid_at=closed, restore_id="r0"),  # before the value
        _stored(None, WRITTEN, closed, invalid_at=closed),  # the values' own, closed
        marker,  # the settle stated it again: open from then
        _stored(restored, restored, co_occur=0, restore_id="r3"),  # the new fact holds r3
    ]
    seen = {
        ("alice", "works_at", "acme corp"): triples,
        ("alice", "works_at", "acme labs"): [_stored(restored, restored, restore_id="r3")],
    }
    # Two values of the old fact on one page.
    links = [_link(mid, "alice", "acme corp", relation="works_at") for mid in ("1", "2")]
    page = _judged(TRIPLES, links, texts, by_name, seen)
    assert len(page.links) == len(page.memories) == 2
    assert {f["object"] for f in page.facts} == {"acme labs"}
    assert [
        (f["valid_from"], f["valid_to"], f["seen_at"], f["co_occur"], f["restore_id"])
        for f in page.facts
    ] == [
        (None, closed, WRITTEN, 1, ""),
        (closed, None, marker["seen"], 1, "r2"),
        (None, closed, WRITTEN, 1, ""),
    ]

    # An edge's marker goes the same way, with the close that later ended it.
    pairs = {
        ("acme corp", "alice"): [
            _stored(None, WRITTEN, closed, closed_by="c1"),
            _stored(restored, restored, ended, closed_by="c2", restore_id="r2"),
        ]
    }
    page = _judged(EDGES, [_link("1", "acme corp", "alice")], texts, by_name, pairs)
    assert [
        (f["entity_a"], f["valid_to"], f["closed_by"], f["restore_id"]) for f in page.facts
    ] == [
        ("acme labs", closed, "c1", ""),
        ("acme labs", ended, "c2", "r2"),
    ]


def test_residue_is_a_served_head_whose_text_names_another_name_of_its_group() -> None:
    by_name = groups([("beta", "alpha")])
    assert app._rederives("alpha shipped", ["beta", "x"], by_name)
    assert not app._rederives("beta shipped", ["beta"], by_name)
    assert not app._rederives("alpha shipped", ["x"], by_name)


def test_a_batch_takes_any_page_when_empty_and_none_past_its_bound() -> None:
    batch = app._Batch()
    huge = list(range(10**18, 10**18 + 4000))
    assert batch.fits(("o", "n"), huge)
    batch.add(("o", "n"), huge)
    assert not batch.fits(("o", "n"), [1])
    small = app._Batch()
    small.add(("o", "n"), [1, 2])
    assert small.fits(("o", "m"), [3])


# --- the sweep -------------------------------------------------------------------------


def test_flatten_rewrites_a_chain_to_one_hop() -> None:
    facts = _facts({"a": "b", "b": "c", "c": "c"})
    plan = flatten(facts, [("a", "b"), ("b", "c"), ("c", "c")])
    assert plan.rows == {"a": "c"} and plan.separated == []


def test_flatten_heals_refused_joins_as_reads_answer_them() -> None:
    facts = _facts({"issue 123": "issue-123", "issue-123": "issue-124", "issue-124": "issue-124"})
    plan = flatten(facts, [("issue 123", "issue-123"), ("issue-123", "issue-124")])
    # `issue 123 -> issue-123` stays; `issue-123` is separated from `issue-124`.
    assert plan.rows == {"issue-123": "issue-123"}
    assert plan.separated == [("issue-123", "issue-124")]
    assert gate_reason("issue-123", "issue-124") == "digit_runs"


def test_flatten_ends_a_cycle_at_its_smallest_name_from_any_page() -> None:
    facts = _facts({"b": "c", "c": "a", "a": "b"})
    pairs = [("a", "b"), ("b", "c"), ("c", "a")]
    for page in ([p] for p in pairs):
        assert flatten(facts, page).rows.get("a") == "a"
    assert walk_end(facts, "b", 64) == ("a", True)


def test_flatten_writes_the_same_rows_in_any_page_order_and_nothing_twice() -> None:
    joins = {
        "lib/x.py": "src/lib/x.py",
        "src/lib/x.py": "pkg/lib/x.py",
        "pkg/lib/x.py": "pkg/lib/x.py",
        "a/b/cell": "a/b/cella",
        "a/b/cella": "x/a/b/cellar",
        "p": "q",
        "q": "r",
        "r": "p",
        "s": "p",
    }
    facts = _facts(joins)
    pairs = sorted(joins.items())
    whole = flatten(facts, pairs)
    for seed in range(20):
        shuffled = pairs[:]
        random.Random(seed).shuffle(shuffled)
        rows: dict[str, str] = {}
        separated: set[tuple[str, str]] = set()
        for i in range(0, len(shuffled), 3):
            plan = flatten(facts, shuffled[i : i + 3])
            rows.update(plan.rows)
            separated |= set(plan.separated)
        assert rows == whole.rows and separated == set(whole.separated)
    after = {**joins, **whole.rows}
    for name in joins:
        assert star(_facts(after), name, 64) == star(facts, name, 64)
    again = flatten(_facts(after), sorted(after.items()))
    assert again.separated == [] and all(after[m] == c for m, c in again.rows.items())


def test_variant_head_joins_the_largest_star_unless_a_member_would_be_cut() -> None:
    heads = ["read-me", "readme"]
    weight = {"read-me": 5, "readme": 1}
    assert variant_head(heads, weight, {"read-me": [], "readme": []}, set()) == "read-me"
    assert variant_head(heads, {}, {"read-me": [], "readme": []}, set()) == "read-me"
    assert variant_head(heads, weight, {"read-me": [], "readme": []}, {"readme"}) is None
    assert identifier_mismatch("readme-v2", "read-me")
    assert variant_head(heads, weight, {"read-me": [], "readme": ["readme-v2"]}, set()) is None
    assert variant_head(["readme"], weight, {"readme": []}, set()) is None


class _Crash(Exception):
    pass


class _Map:
    """The identity store the sweep reads and writes, over an in-memory alias map. Each
    read notes whether it ran with sequential consistency; the map insert numbered
    `crash_at` (from 0) raises `_Crash`. Map pages come in name order, or in `order`
    when set."""

    def __init__(
        self,
        joins: dict[str, str],
        *,
        degree: dict[str, int] | None = None,
        decisions: list[DecisionRow] | None = None,
        summary: DecisionRow | None = None,
    ) -> None:
        self.joins = dict(joins)
        self.degrees = degree or {}
        self.decisions = decisions or []
        self.summary = summary
        self.reads: list[tuple[str, bool]] = []
        self.inserts = 0
        self.crash_at: int | None = None
        self.entries: list[dict[str, Any]] = []
        self.order: list[str] | None = None

    def install(self, monkeypatch) -> None:
        for name in (
            "map_page",
            "map_rows",
            "candidates_by_point",
            "members_page",
            "degree",
            "namespace_decisions",
            "pass_summary",
            "insert_map_rows",
            "insert_decision_rows",
        ):
            monkeypatch.setattr(app.identity_store, name, getattr(self, name))

        async def counts(ch: Any, *, org: str, namespace: str) -> tuple[int, int]:
            return 0, 0

        async def no_erasure(*a: Any, **kw: Any) -> list[dict[str, Any]]:
            return []

        monkeypatch.setattr(app.repair, "sweep_counts", counts)
        monkeypatch.setattr(app.ledger_reads, "unfinished_reaching", no_erasure)
        monkeypatch.setattr(app.graph_write_marks, "note_write", lambda org, namespace: None)

    def _read(self, name: str) -> None:
        self.reads.append((name, sequential_reads_active()))

    async def map_page(self, ch: Any, *, org: str, namespace: str, after: str, limit: int):
        self._read("map_page")
        if self.order is None:
            names = [m for m in sorted(self.joins) if m > after]
        else:
            names = self.order[self.order.index(after) + 1 if after else 0 :]
        return [MapRow(m, self.joins[m]) for m in names if m in self.joins][:limit]

    async def map_rows(self, ch: Any, *, org: str, namespace: str, names: Any):
        self._read("map_rows")
        return {n: MapRow(n, self.joins[n]) for n in names if n in self.joins}

    async def candidates_by_point(self, ch: Any, *, org: str, namespace: str, windowed, plain):
        self._read("candidates_by_point")
        keys = {key for _kind, key in plain}
        return [
            ("c", compact_canonical(n), 0, n)
            for n in sorted(self.joins)
            if compact_canonical(n) in keys
        ]

    async def members_page(
        self, ch: Any, *, org: str, namespace: str, head: str, after: str, limit: int
    ):
        self._read("members_page")
        found = sorted(m for m, c in self.joins.items() if c == head != m and m > after)
        return found[:limit], (found[limit - 1] if len(found) >= limit else "")

    async def degree(self, ch: Any, *, org: str, namespace: str, names: Any):
        self._read("degree")
        return {n: self.degrees[n] for n in names if n in self.degrees}

    async def namespace_decisions(self, ch: Any, *, org: str, namespace: str):
        self._read("namespace_decisions")
        return self.decisions

    async def pass_summary(self, ch: Any, *, org: str, namespace: str):
        self._read("pass_summary")
        return self.summary

    async def insert_map_rows(self, ch: Any, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        if self.inserts == self.crash_at:
            raise _Crash
        self.inserts += 1
        self.joins.update({r["mention_text"]: r["canonical_text"] for r in rows})

    async def insert_decision_rows(self, ch: Any, rows: list[dict[str, Any]]) -> None:
        self.entries.extend(rows)


SWEEPING = replace(WALKING, step="sweep")


def _decision(kind: str, entity: str, other: str = "", keep: str = "") -> DecisionRow:
    return DecisionRow(kind, kind, entity, other, keep, "person", datetime(2026, 1, 1))


@pytest.mark.asyncio
async def test_variant_reads_sequential(monkeypatch) -> None:
    store = _Map(
        {
            "a1": "b1",
            "b1": "c1",
            "c1": "c1",
            "github actions": "github actions",
            "github-actions": "github-actions",
        }
    )
    store.install(monkeypatch)
    monkeypatch.setattr(app, "PAGE", 1)  # the flatten reads the rows a page's chain leads to
    await app._Pass(None, SWEEPING, time.monotonic() + 900)._sweep("o", "n")
    assert store.joins["a1"] == "c1" and store.joins["github-actions"] == "github actions"
    # The variant phase starts with the person decisions: every read from there on is
    # sequential, every flatten read before it plain.
    first = [name for name, _ in store.reads].index("namespace_decisions")
    flatten_reads, variant_reads = store.reads[:first], store.reads[first:]
    assert {name for name, _ in flatten_reads} == {"map_page", "map_rows"}
    assert not any(seq for _, seq in flatten_reads)
    assert {name for name, _ in variant_reads} >= {"members_page", "degree", "pass_summary"}
    assert all(seq for _, seq in variant_reads)


@pytest.mark.asyncio
async def test_variant_crash_mid_key(monkeypatch) -> None:
    joins = {
        "github actions": "github actions",
        "github-actions": "github-actions",
        "gh-actions": "github-actions",
        "gha": "github-actions",
    }
    store = _Map(joins, degree={"github actions": 5})
    store.install(monkeypatch)
    monkeypatch.setattr(app, "PAGE", 1)  # one member per member page
    store.crash_at = 1
    work = app._Pass(None, SWEEPING, time.monotonic() + 900)
    with pytest.raises(_Crash):
        await work._sweep("o", "n")
    # Every member was read before the first insert; the crash came after one member
    # page, so the smaller head is still a self-row head with its other member.
    assert store.reads.count(("members_page", True)) == 4
    assert store.joins == {**joins, "gh-actions": "github actions"}
    assert work.cursor.table == "variants" and work.cursor.after == ("gha",)

    store.crash_at = None
    await app._Pass(None, work.cursor, time.monotonic() + 900)._sweep("o", "n")
    assert set(store.joins.values()) == {"github actions"}
    done = store.inserts
    await app._Pass(None, SWEEPING, time.monotonic() + 900)._sweep("o", "n")
    assert store.inserts == done  # a second run writes nothing


@pytest.mark.asyncio
async def test_person_held_stars_are_left_out_of_variant_joins(monkeypatch) -> None:
    joins = {
        "x": "hx",
        "hx": "hx",
        "y": "y",
        "entity": "big",  # a member literally named as a `keep` side
        "big": "big",
        "github actions": "github actions",
        "github-actions": "github-actions",
    }
    decisions = [
        _decision("same", "x", "y", keep="entity"),
        _decision("not_entity", "z"),
        _decision("different", "github-actions", "q"),
    ]
    store = _Map(joins, decisions=decisions)
    store.install(monkeypatch)
    work = app._Pass(None, SWEEPING, time.monotonic() + 900)
    assert await work._held("o", "n") == {"hx", "y", "z", "github-actions", "q"}
    await work._variants("o", "n")
    assert store.joins == joins and store.inserts == 0


# Names of two compact forms, and names the gate refuses against most of them.
_SPELLED = [
    "github actions",
    "github-actions",
    "github_actions",
    "githubactions",
    "read me",
    "read-me",
    "readme",
]
_GATED = ["/readme", "issue-1", "issue 1", "issue-2", "github actions v2", "readme-v2"]


def _random_map(rng: random.Random) -> tuple[dict[str, str], dict[str, int], list[DecisionRow]]:
    """Eight names, two of them gated, in random chains and cycles (a name may have no
    row of its own), with random degrees and up to two person decisions."""
    names = rng.sample(_SPELLED, 6) + rng.sample(_GATED, 2)
    joins: dict[str, str] = {}
    for name in names:
        roll = rng.random()
        if roll < 0.3:
            joins[name] = name
        elif roll < 0.8:
            joins[name] = rng.choice([n for n in names if n != name])
    decisions = []
    for _ in range(rng.randint(0, 2)):
        a, b = rng.sample(names, 2)
        decisions.append(
            _decision("different", a, b) if rng.random() < 0.5 else _decision("not_entity", a)
        )
    return joins, {n: rng.randint(0, 3) for n in names}, decisions


@pytest.mark.asyncio
async def test_both_sweep_phases_write_one_map_in_any_page_order(monkeypatch) -> None:
    """Over random maps, swept in pages of 1, 2, 3 and 8 names in three orders: the
    flatten leaves every name's head where it was, every run ends at the same map and
    entries, every star is one hop with no join the gate refuses, and a second run
    writes nothing."""
    rng = random.Random(3513)
    for _ in range(150):
        joins, degree, decisions = _random_map(rng)
        mentions = sorted(joins)
        before = _facts(joins)
        results = set()
        for size in (1, 2, 3, 8):
            for order in (mentions, mentions[::-1], rng.sample(mentions, len(mentions))):
                store = _Map(joins, degree=degree, decisions=decisions)
                store.order = order
                store.install(monkeypatch)
                monkeypatch.setattr(app, "PAGE", size)
                work = app._Pass(None, SWEEPING, time.monotonic() + 900)
                await work._flatten("o", "n")
                flat = _facts(store.joins)
                for name in joins:
                    assert star(flat, name, SWEEP_HOPS) == star(before, name, SWEEP_HOPS)
                work._move(replace(work.cursor, table="variants", after=()))
                await work._sweep("o", "n")
                entries = {
                    (e["entity"], e["other"])
                    for e in store.entries
                    if e["kind"] == "upgrade_separated"
                }
                results.add((tuple(sorted(store.joins.items())), frozenset(entries)))
                for m, c in store.joins.items():
                    assert store.joins.get(c, c) == c  # one hop
                    assert m == c or not identifier_mismatch(m, c)
                written, entered = store.inserts, len(store.entries)
                await app._Pass(None, SWEEPING, time.monotonic() + 900)._sweep("o", "n")
                assert store.inserts == written
                assert sum(e["kind"] == "upgrade_separated" for e in store.entries[entered:]) == 0
        assert len(results) == 1, joins


def _fence_free(monkeypatch) -> None:
    async def no_erasure(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(app.ledger_reads, "unfinished_reaching", no_erasure)


@pytest.mark.asyncio
async def test_page_enters_batch_whole(monkeypatch) -> None:
    by_name = groups([("beta", "alpha")])
    link = _link("1", "beta", "gamma")
    inserted: list[dict[str, Any]] = []

    async def page_ids(ch: Any, table: Any, **kw: Any) -> list[str]:
        return ["1"]

    async def link_rows(ch: Any, table: Any, **kw: Any) -> list[dict[str, Any]]:
        return [link]

    async def value_texts(ch: Any, **kw: Any) -> dict[tuple[str, str], dict[str, Any]]:
        return {("1", "s"): _text("alpha met gamma")}

    async def insert_rederived(ch: Any, table: Any, **kw: Any) -> None:
        inserted.append(kw)

    async def type_rows(ch: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def observations(ch: Any, table: Any, **kw: Any) -> dict[Any, Any]:
        return {}

    _fence_free(monkeypatch)
    for name, fake in (
        ("page_ids", page_ids),
        ("link_rows", link_rows),
        ("value_texts", value_texts),
        ("insert_rederived", insert_rederived),
        ("type_rows", type_rows),
        ("observations", observations),
    ):
        monkeypatch.setattr(app.repair, name, fake)
    at = replace(WALKING, table="edges")
    full = list(range(10**18, 10**18 + 4000))
    work = app._Pass(None, at, time.monotonic() + 900)
    work.batches[EDGES.name].add(("o", "m"), full)
    with pytest.raises(app._End):
        await work._links(EDGES, "o", "n", by_name)
    assert inserted == [] and work.cursor == at and work.batches[EDGES.name].ends == full

    # The next pass starts with an empty batch, which takes the page whole.
    work = app._Pass(None, at, time.monotonic() + 900)
    await work._links(EDGES, "o", "n", by_name)
    assert len(inserted) == 1 and work.batches[EDGES.name].ends == [link["end_a"]]
    assert work.cursor.after == ("1",) and work.cursor.counts == (1, 0, 0)


class _Links:
    """The repair's statements over the link rows of value 1 (`stored`): a page re-derived
    link is stored when sent, and `insert_rederived` then raises `_Crash` while `crash`
    is set, as a stop between the link insert and the aggregate inserts would. A type
    vote read raises `type_read` when set."""

    def __init__(self, stored: list[dict[str, Any]], text: str) -> None:
        self.stored = stored
        self.text = text
        self.crash = False
        self.type_read: Exception | None = None
        self.inserts = 0
        self.facts: list[tuple[str, str]] = []

    def install(self, monkeypatch) -> None:
        _fence_free(monkeypatch)
        for name in (
            "page_ids",
            "link_rows",
            "value_texts",
            "observations",
            "insert_rederived",
            "type_rows",
        ):
            monkeypatch.setattr(app.repair, name, getattr(self, name))

    async def page_ids(self, ch: Any, table: Any, **kw: Any) -> list[str]:
        return ["1"]

    async def link_rows(self, ch: Any, table: Any, **kw: Any) -> list[dict[str, Any]]:
        return list(self.stored)

    async def value_texts(self, ch: Any, **kw: Any) -> dict[tuple[str, str], dict[str, Any]]:
        return {("1", "s"): _text(self.text)}

    async def observations(self, ch: Any, table: Any, **kw: Any) -> dict[Any, Any]:
        return {}

    async def type_rows(self, ch: Any, **kw: Any) -> list[dict[str, Any]]:
        if self.type_read is not None:
            raise self.type_read
        return []

    async def insert_rederived(
        self, ch: Any, table: Any, *, links: Any, facts: Any, memories: Any
    ) -> None:
        self.inserts += 1
        self.stored += [_link(r["memory_id"], r["entity_a"], r["entity_b"]) for r in links]
        if self.crash:
            raise _Crash
        self.facts += [(r["entity_a"], r["entity_b"]) for r in facts]


@pytest.mark.asyncio
async def test_a_page_read_again_after_a_stop_between_its_inserts_writes_the_aggregates(
    monkeypatch,
) -> None:
    by_name = groups([("beta", "alpha")])
    old = _link("1", "beta", "gamma")
    store = _Links([old], "alpha met gamma")
    store.install(monkeypatch)
    at = replace(WALKING, table="edges")
    store.crash = True
    with pytest.raises(_Crash):
        await app._Pass(None, at, time.monotonic() + 900)._links(EDGES, "o", "n", by_name)
    assert [(r["entity_a"], r["entity_b"]) for r in store.stored] == [
        ("beta", "gamma"),
        ("alpha", "gamma"),
    ]
    assert store.facts == []

    # The next pass reads the page again: the re-derived link is stored, its aggregates
    # are not, and the old row is still named for the delete.
    store.crash = False
    work = app._Pass(None, at, time.monotonic() + 900)
    await work._links(EDGES, "o", "n", by_name)
    assert store.facts == [("alpha", "gamma")]
    assert work.batches[EDGES.name].ends == [old["end_a"]]


@pytest.mark.asyncio
async def test_a_cut_type_vote_read_leaves_the_page_unwritten(monkeypatch) -> None:
    store = _Links([_link("1", "beta", "gamma")], "alpha met gamma")
    store.install(monkeypatch)
    store.type_read = BackendTimeoutError("cut", statement_class="read", timeout_s=1.0)
    at = replace(WALKING, table="edges")
    work = app._Pass(None, at, time.monotonic() + 900)
    with pytest.raises(app._End):
        await work._links(EDGES, "o", "n", groups([("beta", "alpha")]))
    assert store.inserts == 0 and work.cursor == at and not work.batches[EDGES.name].ends


@pytest.mark.asyncio
async def test_type_votes_follow_the_rederived_name(monkeypatch) -> None:
    by_name = groups([("beta", "alpha")])
    links = [_link("1", "beta", "gamma"), _link("2", "beta", "gamma")]
    texts = {("1", "s"): _text("alpha met gamma"), ("2", "s"): _text("beta met gamma")}
    page = _judged(EDGES, links, texts, by_name)
    asked: list[tuple[list[str], list[str]]] = []
    typed: list[dict[str, Any]] = []

    def vote(mid: str) -> dict[str, Any]:
        return {
            "entity": "beta",
            "entity_type": "org",
            "id": mid,
            "sha": "s",
            "user_id": "u",
            "agent": "ag",
            "session_id": "-",
            "memory_key": f"k/{mid}",
        }

    async def insert_rederived(ch: Any, table: Any, **kw: Any) -> None:
        return None

    async def type_rows(
        ch: Any, *, org: str, namespace: str, names: list[str], ids: list[str]
    ) -> list[dict[str, Any]]:
        asked.append((names, ids))
        return [vote("1"), vote("2")]  # value 2 names beta itself: its vote stays

    async def insert_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
        typed.extend(rows)

    monkeypatch.setattr(app.repair, "insert_rederived", insert_rederived)
    monkeypatch.setattr(app.repair, "type_rows", type_rows)
    monkeypatch.setattr(app.entity_type_rows, "insert_rows", insert_rows)
    deadline = time.monotonic() + 900
    await app._Pass(None, WALKING, deadline)._insert(EDGES, "o", "n", ["1", "2"], page, deadline)
    assert asked == [(["beta"], ["1", "2"])]
    assert typed == [
        {
            "entity": "alpha",
            "entity_type": "org",
            "user_id": "u",
            "agent": "ag",
            "session_id": "-",
            "memory_key": "k/1",
            "org": "o",
            "namespace": "n",
            "memory_id": "1",
            "content_sha256": "s",
        }
    ]


# --- a pass that ends early ------------------------------------------------------------


@pytest.fixture
def _registry(monkeypatch):
    from server.core import org_registry

    async def refused() -> list[str]:
        return []

    async def changed(seq: int, at: datetime) -> list[str]:
        return []

    async def no_summary(ch: Any, *, org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app.identity_store, "pass_summary", no_summary)


def _fleet(monkeypatch, *, at: bool = True, mutations: tuple[int, str] = (0, "")) -> None:
    async def fleet(ch: Any, migration: int) -> bool:
        assert migration == app.KEYS_MIGRATION
        return at

    async def unfinished(ch: Any) -> tuple[int, str]:
        return mutations

    monkeypatch.setattr(app, "fleet_at", fleet)
    monkeypatch.setattr(app.repair, "link_mutations", unfinished)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_a_pass_waits_for_the_fleet_and_for_unfinished_mutations(monkeypatch) -> None:
    deadline = time.monotonic() + 900
    _fleet(monkeypatch, at=False)
    progress = await app.run(None, WALKING, deadline=deadline)
    assert (progress.waiting, progress.cursor) == ("fleet", WALKING)
    _fleet(monkeypatch, mutations=(2, "Memory limit exceeded"))
    progress = await app.run(None, WALKING, deadline=deadline)
    assert (progress.waiting, progress.fail_reason) == ("mutation", "Memory limit exceeded")
    assert progress.cursor == WALKING


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_an_unread_erasure_ledger_fences_the_page(monkeypatch) -> None:
    _fleet(monkeypatch)

    async def unread(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ledger down")

    monkeypatch.setattr(app.ledger_reads, "unfinished_reaching", unread)
    at = replace(WALKING, step="keys")
    progress = await app.run(None, at, deadline=time.monotonic() + 900)
    assert (progress.waiting, progress.cursor) == ("erasure", at)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_paging_time_over_ends_the_pass_at_the_page(monkeypatch) -> None:
    _fleet(monkeypatch)
    at = replace(WALKING, step="keys", after=("m",))
    progress = await app.run(None, at, deadline=time.monotonic() + app.FLUSH_MARGIN_S - 1)
    assert (progress.waiting, progress.cursor) == ("", at)


@pytest.mark.asyncio
async def test_an_early_end_flushes_then_saves_and_a_cut_flush_saves_nothing(
    monkeypatch,
) -> None:
    deletes: list[tuple[str, list[tuple[str, str]], list[int]]] = []
    inserted: list[list[dict[str, Any]]] = []
    timeout = False

    async def delete_ends(ch: Any, table: Any, *, scopes: Any, ends: Any) -> None:
        if timeout:
            raise BackendTimeoutError("cut", statement_class="ddl", timeout_s=1.0)
        deletes.append((table.name, scopes, ends))

    async def insert_decision_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
        inserted.append(rows)

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(app.repair, "delete_ends", delete_ends)
    monkeypatch.setattr(app.identity_store, "insert_decision_rows", insert_decision_rows)
    monkeypatch.setattr(app.graph_write_marks, "note_write", lambda o, n: noted.append((o, n)))
    later = replace(WALKING, namespace="p")
    for cut in (False, True):
        timeout = cut
        work = app._Pass(None, WALKING, time.monotonic() + 900)
        work.batches[EDGES.name].add(("o", "n"), [1, 2])
        work.batches[TRIPLES.name].add(("o", "n"), [3])
        work.pending = [{"kind": "pass_summary"}]
        work._move(later)
        await work.end("erasure")
        if cut:
            assert (work.progress.waiting, work.progress.cursor) == ("mutation", WALKING)
        else:
            assert work.progress.cursor == later and inserted == [[{"kind": "pass_summary"}]]
    assert deletes == [
        ("loom.entity_edge_rows", [("o", "n")], [1, 2]),
        ("loom.entity_triple_rows", [("o", "n")], [3]),
    ]
    # Each table's delete drops the walks remembered in its namespaces; a cut one none.
    assert noted == [("o", "n"), ("o", "n")]


# --- memory.health ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_reads_the_pass_state(monkeypatch) -> None:
    from server.memory.app import health

    summary: list[DecisionRow | None] = [None]
    cursors: list[list[str] | Exception] = [[]]

    async def pass_summary(ch: Any, *, org: str, namespace: str) -> DecisionRow | None:
        return summary[0]

    async def read_resume_cursors(worker: str, *, timeout_s: float) -> list[str]:
        assert worker == "entity_redecide" and 0 < timeout_s <= 1
        if isinstance(cursors[0], Exception):
            raise cursors[0]
        return cursors[0]

    monkeypatch.setattr(health, "get_client", lambda: None)
    monkeypatch.setattr(health.entity_identity, "pass_summary", pass_summary)
    monkeypatch.setattr(health.status_store, "read_resume_cursors", read_resume_cursors)

    assert (await health._identity("o", "n")).pass_state == "pending"  # not started
    idle = Cursor(t0=7, walked=True, orgs_seq=1, orgs_at="t")
    cursors[0] = [idle.text()]
    assert (await health._identity("o", "n")).pass_state == "not_needed"
    cursors[0] = [idle.text(), replace(idle, org="m", catch_at="t2").text()]
    assert (await health._identity("o", "n")).pass_state == "pending"
    assert (await health._identity("a", "n")).pass_state == "not_needed"
    cursors[0] = ConnectionError("status store down")
    assert await health._identity("o", "n") is None

    row = DecisionRow(
        "d", "pass_summary", "", "", "", "system:entity-redecide", datetime(2026, 1, 1)
    )
    summary[0] = replace(row, reason=Summary(1, 0, 2).text())
    pending = await health._identity("o", "n")
    assert pending.pass_state == "pending" and pending.residue_rows == 2 and pending.healed is None
    summary[0] = replace(row, reason=Summary(1, 0, 2, 3, 4, "2026-01-02T00:00:00").text())
    swept = await health._identity("o", "n")
    assert (swept.pass_state, swept.variant_groups, swept.swept_at) == (
        "swept",
        4,
        "2026-01-02T00:00:00",
    )


@pytest.mark.asyncio
async def test_the_walk_runs_each_step_over_every_namespace_then_catches_up(monkeypatch) -> None:
    from server.core import org_registry

    spaces = [("a", "1"), ("a", "2"), ("b", "1"), ("c", "1")]
    changed: list[str] = ["c"]  # c's registry row changed since the walk began
    done: list[tuple[str, str, str]] = []

    async def next_namespace(
        ch: Any, *, org: str, namespace: str, refused: Any, within_org: bool = False
    ) -> tuple[str, str] | None:
        later = [
            (o, n)
            for o, n in spaces
            if (o, n) > (org, namespace) and o not in refused and (not within_org or o == org)
        ]
        return later[0] if later else None

    async def refused() -> list[str]:
        return []

    async def changed_since(seq: int, at: datetime) -> list[str]:
        return changed

    async def clock(ch: Any) -> int:
        return 7

    async def count(ch: Any) -> int:
        return len(spaces)

    async def no_summary(ch: Any, *, org: str, namespace: str) -> None:
        return None

    def step(name: str) -> Any:
        async def run(self: Any, org: str, namespace: str) -> None:
            done.append((name, org, namespace))

        return run

    _fleet(monkeypatch)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app.identity_store, "next_namespace", next_namespace)
    monkeypatch.setattr(app.identity_store, "namespace_count", count)
    monkeypatch.setattr(app.identity_store, "pass_summary", no_summary)
    monkeypatch.setattr(app.repair, "clock_ns", clock)
    for name in ("keys", "repair", "sweep"):
        monkeypatch.setattr(app._Pass, f"_{name}", step(name))

    walked = await app.run(None, Cursor(), deadline=time.monotonic() + 900)
    walk = [(s, o, n) for s in ("keys", "repair", "sweep") for o, n in spaces if o != "c"]
    assert done == walk
    at = walked.cursor
    assert (at.walked, at.t0, at.total, at.org, at.namespace, at.step) == (
        True,
        7,
        4,
        "",
        "",
        "keys",
    )
    assert walked.orgs_passed == ["c"]

    done.clear()
    caught = await app.run(None, at, deadline=time.monotonic() + 900)
    assert done == [("keys", "c", "1"), ("repair", "c", "1"), ("sweep", "c", "1")]
    end = caught.cursor
    assert (end.catch_at, end.org) == ("", "")
    assert end.orgs_at > at.orgs_at and not end.may_visit("c")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_a_walk_started_over_writes_nothing_where_it_swept(monkeypatch) -> None:
    # Fails when a walk that starts again with no cursor (its status rows expired) repairs
    # or sweeps a namespace it swept, which writes its summary back to pending and resets
    # its repair counts.
    swept = replace(
        _decision("pass_summary", ""), reason=Summary(5, 1, 2, 3, 4, "2026-01-02T00:00:00").text()
    )
    summaries = {
        ("a", "1"): swept,
        ("b", "1"): replace(swept, reason=Summary(5, 1, 2).text()),  # repaired, not swept
    }
    done: list[tuple[str, str, str]] = []

    async def next_namespace(
        ch: Any, *, org: str, namespace: str, refused: Any, within_org: bool = False
    ) -> tuple[str, str] | None:
        later = [space for space in (*summaries, ("c", "1")) if space > (org, namespace)]
        return later[0] if later else None

    async def pass_summary(ch: Any, *, org: str, namespace: str) -> DecisionRow | None:
        return summaries.get((org, namespace))

    async def clock(ch: Any) -> int:
        return 9

    async def count(ch: Any) -> int:
        return 3

    def step(name: str) -> Any:
        async def run(self: Any, org: str, namespace: str) -> None:
            done.append((name, org, namespace))

        return run

    _fleet(monkeypatch)
    monkeypatch.setattr(app.identity_store, "next_namespace", next_namespace)
    monkeypatch.setattr(app.identity_store, "namespace_count", count)
    monkeypatch.setattr(app.identity_store, "pass_summary", pass_summary)
    monkeypatch.setattr(app.repair, "clock_ns", clock)
    for name in ("keys", "repair", "sweep"):
        monkeypatch.setattr(app._Pass, f"_{name}", step(name))

    walked = await app.run(None, Cursor(), deadline=time.monotonic() + 900)
    assert done == [
        ("keys", "b", "1"),
        ("keys", "c", "1"),
        ("repair", "c", "1"),
        ("sweep", "b", "1"),
        ("sweep", "c", "1"),
    ]
    assert walked.cursor.walked


@pytest.mark.asyncio
async def test_a_catch_up_sweeps_a_namespace_the_walk_repaired_without_repairing_it_again(
    monkeypatch,
) -> None:
    from server.core import org_registry

    # The walk repaired c/1, then c's registry row changed before its sweep step.
    repaired = replace(
        _decision("pass_summary", ""),
        reason=Summary(5, 1, 2).text(),
        version=time.time_ns() + 10**12,  # written by a process whose clock runs ahead
    )
    store = _Map({"c1": "c1"}, summary=repaired)
    store.install(monkeypatch)
    done: list[tuple[str, str, str]] = []

    async def next_namespace(
        ch: Any, *, org: str, namespace: str, refused: Any, within_org: bool = False
    ) -> tuple[str, str] | None:
        return ("c", "1") if (org, namespace) < ("c", "1") else None

    async def refused() -> list[str]:
        return []

    async def changed_since(seq: int, at: datetime) -> list[str]:
        return ["c"]

    def step(name: str) -> Any:
        async def run(self: Any, org: str, namespace: str) -> None:
            done.append((name, org, namespace))

        return run

    _fleet(monkeypatch)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app.identity_store, "next_namespace", next_namespace)
    for name in ("keys", "repair"):
        monkeypatch.setattr(app._Pass, f"_{name}", step(name))

    idle = Cursor(t0=7, walked=True, orgs_seq=1, orgs_at="2026-01-01T00:00:00")
    await app.run(None, idle, deadline=time.monotonic() + 900)
    assert done == [("keys", "c", "1")]
    (swept,) = store.entries
    counts = Summary.parse(swept["reason"])
    assert (counts.repaired_rows, counts.not_rederived, counts.residue_rows) == (5, 1, 2)
    assert counts.swept_at and swept["version"] == repaired.version + 1


@pytest.mark.asyncio
async def test_a_catch_up_waiting_for_a_mutation_leaves_its_orgs_pending(monkeypatch) -> None:
    from server.core import org_registry

    async def refused() -> list[str]:
        return []

    async def changed_since(seq: int, at: datetime) -> list[str]:
        return ["c"]

    _fleet(monkeypatch, mutations=(1, ""))
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    idle = Cursor(t0=7, walked=True, orgs_seq=1, orgs_at="2026-01-01T00:00:00")
    progress = await app.run(None, idle, deadline=time.monotonic() + 900)
    at = progress.cursor
    assert progress.waiting == "mutation" and (at.org, at.step) == ("c", "keys")
    assert at.catch_at and at.may_visit("c")


@pytest.mark.asyncio
async def test_a_catch_up_spans_passes_and_keeps_the_least_registry_seq(monkeypatch) -> None:
    from server.core import org_registry

    changes = {"b": 4, "c": 4}  # each org's last registry change, by seq
    seq = [5]  # what this process's registry map has read
    asked: list[int] = []
    stop = [("keys", "c")]  # the first pass ends at c's keys
    done: list[tuple[str, str, str]] = []

    async def next_namespace(
        ch: Any, *, org: str, namespace: str, refused: Any, within_org: bool = False
    ) -> tuple[str, str] | None:
        return (org, "1") if not namespace else None  # each org holds one namespace

    async def refused() -> list[str]:
        return []

    async def changed_since(since: int, at: datetime) -> list[str]:
        asked.append(since)
        return [org for org, changed in changes.items() if changed > since]

    async def no_summary(ch: Any, *, org: str, namespace: str) -> None:
        return None

    def step(name: str) -> Any:
        async def run(self: Any, org: str, namespace: str) -> None:
            if stop and stop[0] == (name, org):
                stop.clear()
                raise app._End("")
            done.append((name, org, namespace))

        return run

    _fleet(monkeypatch)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(org_registry, "work_seq", lambda: seq[0])
    monkeypatch.setattr(app.identity_store, "next_namespace", next_namespace)
    monkeypatch.setattr(app.identity_store, "pass_summary", no_summary)
    for name in ("keys", "repair", "sweep"):
        monkeypatch.setattr(app._Pass, f"_{name}", step(name))

    idle = Cursor(t0=7, walked=True, orgs_seq=1, orgs_at="2026-01-01T00:00:00")
    first = (await app.run(None, idle, deadline=time.monotonic() + 900)).cursor
    assert done == [("keys", "b", "1"), ("repair", "b", "1"), ("sweep", "b", "1")]
    assert (first.org, first.step, first.catch_seq) == ("c", "keys", 5) and first.catch_at

    # The next pass runs where an older registry map is read, and a, which sorts before
    # the org in hand, changes meanwhile: the catch-up finishes c only.
    seq[0] = 3
    changes["a"] = 6
    done.clear()
    second = (await app.run(None, first, deadline=time.monotonic() + 900)).cursor
    assert done == [("keys", "c", "1"), ("repair", "c", "1"), ("sweep", "c", "1")]
    assert (second.orgs_seq, second.orgs_at, second.catch_seq, second.catch_at, second.org) == (
        3,
        first.catch_at,
        0,
        "",
        "",
    )

    # The next catch-up lists a, and b, which the older map may have judged before its
    # change at 4.
    seq[0] = 6
    done.clear()
    await app.run(None, second, deadline=time.monotonic() + 900)
    assert asked[-1] == 3
    assert [org for name, org, _ in done if name == "keys"] == ["a", "b", "c"]
