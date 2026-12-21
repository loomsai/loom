"""A tracker reader finds an item's edges under every id an edge row may name it by: its row
id, the stable id, both older forms and those of each earlier `source_id` of a moved item.
A far end resolves by row id, then through `item_aliases`, and an end out of scope is
dropped with its edge, uncounted. One link held under two forms is answered once."""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pytest

from server.tracker.domain import contract as rc
from server.tracker.domain.item_ids import EARLIER_MAX, id_forms, item_id, legacy_id, legacy_ids
from server.tracker.store.source import TrackerSource, base, reset_cache_for_tests
from server.tracker.store.source import contract_reports as reports
from server.tracker.store.source.source_health import _matched_sql
from tests.unit._tracker_statements import (
    CALLS,
    ESCALATIONS,
    ORG,
    REPO,
    SOURCE,
    T0,
    T1,
    Captured,
    RecordingGate,
    capture,
    configure,
)
from tests.unit.test_tracker_sources import _full_schema

NS = "tracker-forms"
CASES_NS = "tracker-forms-cases"
OTHER = "acme/zz-other"
_TABLE = {"github_issue": "github_issues", "github_pr": "github_prs"}
_FAMILY = {"github_issue": "issue", "github_pr": "change"}


def _item(kind: str, number: int, *, repo: str = REPO, private: bool = False) -> dict[str, Any]:
    """A row as a writer emits it today: its id the older form of its visibility."""
    sid = f"{repo}#{number}"
    return {
        "id": str(legacy_id(f"{kind}_private" if private else kind, sid)),
        "sid": sid,
        "kind": kind,
    }


def _edge(rel: str, from_type: str, from_id: Any, to_type: str, to_id: Any) -> dict[str, Any]:
    return {
        "rel_type": rel,
        "from_type": from_type,
        "to_type": to_type,
        "from_id": str(from_id),
        "to_id": str(to_id),
        "created_at": T0,
    }


def _forms(ref: str) -> set[str]:
    """The forms `forms_sql` gives an earlier ref: each family's stable and older ids."""
    return {
        str(form)
        for family in ("issue", "change")
        for form in (item_id(family, ref), *legacy_ids(family, ref))
    }


@dataclass
class Tracker:
    """A tracker's rows, answering what the readers send as the statements read them: items
    by key, each with the earlier refs it moved from last, or by id, within the bound
    repositories (public rows only, as for a standard namespace); edges by the bound ids;
    the moved items an earlier form names; and which refs an item row holds, in scope or
    not. `aliases` are (source_id, earlier_source_id), the newest move first."""

    items: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    aliases: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if ".edges" in sql:
            ids = set(params["ids"])
            # each stored spelling answered by its relation name, as the statement's
            # `transform` reads it
            names = dict(zip(params.get("spellings", ()), params.get("names", ()), strict=True))
            return [
                {**e, "relation": names.get(e["rel_type"], e["rel_type"])}
                for e in self.edges
                if e["from_id"] in ids or e["to_id"] in ids
            ]
        held = {i["sid"] for i in self.items}
        if "{earlier:Array(String)}" in sql:
            return [{"source_id": ref} for ref in params["earlier"] if ref in held]
        if "{far:Array(UUID)}" in sql:
            # the newest move from a ref each far end is a form of
            moves = (
                next(((s, o) for s, o in self.aliases if far in _forms(o)), None)
                for far in params["far"]
            )
            return [
                {"far_id": far, "source_id": m[0], "earlier_source_id": m[1]}
                for far, m in zip(params["far"], moves, strict=True)
                if m is not None
            ]
        repos = set(params["scope_repos"])
        reached = {i["sid"]: i for i in self.items if i["sid"].split("#")[0] in repos}
        if "{refs:" in sql:
            # the earlier refs are read with the rows, left out the ones a row holds and
            # those another item moved from later where the statement asks
            moves = self.aliases if ".item_aliases" in sql else []
            taken = held if "IN (SELECT earlier_source_id FROM" in sql else set()
            last: dict[str, str] = {}
            for s, o in moves if "argMax(source_id, (moved_at, source_id))" in sql else ():
                last.setdefault(o, s)
            return [
                {
                    "id": i["id"],
                    "source_id": sid,
                    "upstream_id": "",
                    "family": _FAMILY[i["kind"]],
                    "earlier": [
                        o
                        for s, o in moves
                        if s == sid and o not in taken and last.get(o, sid) == sid
                    ][:EARLIER_MAX],
                }
                for sid, i in reached.items()
                if sid in params["refs"] and f"'{_FAMILY[i['kind']]}' AS family" in sql
            ]
        rows = [i for i in reached.values() if f".{_TABLE[i['kind']]} " in sql]
        if "{cur:" in sql:
            return [
                {"id": i["id"], "source_id": i["sid"], "kind": i["kind"]}
                for i in rows
                if i["sid"] in params["cur"]
            ]
        # by every form the statement reads a row under: its id, and its source_id form
        # where its ids may follow `upstream_id`, each found under the form matched
        both = "arrayDistinct([id, " in sql
        return [
            {"id": i["id"], "end_id": form, "source_id": i["sid"], "kind": i["kind"]}
            for i in rows
            for form in dict.fromkeys(
                [i["id"], *([str(item_id(_FAMILY[i["kind"]], i["sid"]))] if both else [])]
            )
            if form in params["ids"]
        ]


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch) -> Any:
    configure(
        monkeypatch,
        {
            NS: {"repos": [REPO]},
            CASES_NS: {
                "repos": [REPO],
                "restricted": True,
                "audience": {"containers": [ESCALATIONS]},
            },
        },
    )
    # a source that holds `item_aliases`
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", _full_schema()))
    yield
    reports.reset_for_tests()


async def _edges(monkeypatch, tracker: Tracker, refs: list[str]) -> tuple[list[Any], Any]:
    gate = RecordingGate(set(), respond=tracker)
    monkeypatch.setattr(base, "_gate", gate)
    reset_cache_for_tests()
    out = await TrackerSource(ORG, NS).edges_from(ORG, NS, refs)
    return [(e["rel_type"], e["src_ref"], e["dst_ref"], e["direction"]) for e in out], gate


A, B, C, M = (
    _item("github_issue", 1),
    _item("github_issue", 2),
    _item("github_pr", 3),
    _item("github_issue", 4),
)
OUTSIDE = _item("github_issue", 5, repo=OTHER)
MOVED_FROM = "acme/zz-old#9"


def _tracker(*, aliases: bool = True, unlisted: bool = True) -> Tracker:
    edges = [
        # written while B was private: its older private form
        _edge(
            "related_to",
            "github_issue_private",
            legacy_id("github_issue_private", B["sid"]),
            "github_issue",
            A["id"],
        ),
        # written before M moved: the older form of its earlier source_id
        _edge("fixes", "github_pr", C["id"], "github_issue", legacy_id("github_issue", MOVED_FROM)),
    ]
    if unlisted:
        edges.append(_edge("related_to", "github_pr", C["id"], "github_issue", OUTSIDE["id"]))
    return Tracker(
        items=[A, B, C, M, OUTSIDE],
        edges=edges,
        aliases=[(M["sid"], MOVED_FROM)] if aliases else [],
    )


async def test_every_form_of_each_row_in_scope_is_bound_and_none_of_a_ref_out_of_it(
    monkeypatch,
) -> None:
    _, gate = await _edges(monkeypatch, _tracker(), [A["sid"], OUTSIDE["sid"]])
    (edges,) = [s for s in gate.statements if ".edges" in s.sql]
    forms = id_forms(
        "issue", row_id=legacy_id("github_issue", A["sid"]), upstream_key="", source_id=A["sid"]
    )
    assert edges.params["ids"] == sorted(str(f) for f in forms)
    assert OUTSIDE["id"] not in edges.params["ids"]


async def test_an_edge_under_the_private_form_of_an_item_now_public_is_found(monkeypatch) -> None:
    found, _ = await _edges(monkeypatch, _tracker(), [B["sid"]])
    assert found == [("references", B["sid"], A["sid"], "out")]


async def test_a_far_end_under_an_earlier_form_of_a_moved_item_resolves_to_its_current_ref(
    monkeypatch,
) -> None:
    found, _ = await _edges(monkeypatch, _tracker(), [C["sid"]])
    assert found == [("fixes", C["sid"], M["sid"], "out")]
    # and from the moved item's side, its earlier forms find the edge
    found, gate = await _edges(monkeypatch, _tracker(), [M["sid"]])
    assert found == [("fixes", M["sid"], C["sid"], "in")]
    # the earlier refs read with its row are those it moved from last, a blank ref and its
    # own left out before the newest are kept
    (ours,) = [s for s in gate.statements if "{refs:" in s.sql]
    assert ".item_aliases" in ours.sql and "last_moved DESC" in ours.sql
    assert "earlier_source_id NOT IN ('', source_id)" in ours.sql
    assert ours.sql.index("NOT IN ('', source_id)") < ours.sql.index(f"LIMIT {EARLIER_MAX} BY")


async def test_an_earlier_ref_another_item_holds_now_is_never_the_moved_items(
    monkeypatch,
) -> None:
    """A repository renamed and its name reused: M moved from a ref that a new item in a
    repository outside the scope holds now. From M's side the new item's edges are not
    M's, and from the other side an edge naming the new item does not resolve to M: the
    answers equal those without that edge."""
    reused = _item("github_issue", 9, repo=OTHER)
    edge = _edge("related_to", "github_issue", reused["id"], "github_issue", A["id"])

    def tracker(*edges: dict[str, Any]) -> Tracker:
        return Tracker(items=[A, M, reused], edges=list(edges), aliases=[(M["sid"], reused["sid"])])

    found, gate = await _edges(monkeypatch, tracker(edge), [M["sid"]])
    assert found == (await _edges(monkeypatch, tracker(), [M["sid"]]))[0] == []
    # the earlier refs read with M's row leave out those a row holds, in scope or not
    (ours,) = [s for s in gate.statements if "{refs:" in s.sql]
    for table in ("github_issues", "github_prs"):
        assert f".{table} FINAL WHERE source_id IN (SELECT earlier_source_id FROM " in ours.sql
    found, gate = await _edges(monkeypatch, tracker(edge), [A["sid"]])
    assert found == (await _edges(monkeypatch, tracker(), [A["sid"]]))[0] == []
    # the far end names M by an earlier form, and the read of the refs held binds no scope
    (held_read,) = [s for s in gate.statements if "{earlier:" in s.sql]
    assert held_read.params == {"earlier": [reused["sid"]]}
    assert "{scope_" not in held_read.sql


async def test_a_ref_two_items_moved_from_is_the_later_movers_from_both_sides(
    monkeypatch,
) -> None:
    """B and then M moved from one ref: an edge naming its earlier form resolves to M, the
    later move, one row per far end, and M reads it. From B's side it is not B's edge: B's
    answer equals the one without it."""
    edge = _edge(
        "fixes", "github_issue", A["id"], "github_issue", legacy_id("github_issue", MOVED_FROM)
    )

    def tracker(*edges: dict[str, Any]) -> Tracker:
        return Tracker(
            items=[A, B, M],
            edges=list(edges),
            aliases=[(M["sid"], MOVED_FROM), (B["sid"], MOVED_FROM)],
        )

    found, gate = await _edges(monkeypatch, tracker(edge), [A["sid"]])
    assert found == [("fixes", A["sid"], M["sid"], "out")]
    (moved,) = [s for s in gate.statements if "{far:" in s.sql]
    assert "ORDER BY moved_at DESC, source_id DESC LIMIT 1 BY far_id" in " ".join(moved.sql.split())
    found, _ = await _edges(monkeypatch, tracker(edge), [M["sid"]])
    assert found == [("fixes", M["sid"], A["sid"], "in")]
    found, gate = await _edges(monkeypatch, tracker(edge), [B["sid"]])
    assert found == (await _edges(monkeypatch, tracker(), [B["sid"]]))[0] == []
    # the earlier refs read with B's row are those no item moved from after it, by the
    # far end's order
    (ours,) = [s for s in gate.statements if "{refs:" in s.sql]
    assert "argMax(source_id, (moved_at, source_id)) AS last_mover" in ours.sql
    assert "HAVING last_mover IN {refs:Array(String)}" in ours.sql


async def test_one_link_held_under_two_forms_of_an_item_is_answered_once(monkeypatch) -> None:
    """A link written while B was private and again once it was public is one edge, its
    newest observation kept."""
    tracker = Tracker(
        items=[A, B],
        edges=[
            _edge(
                "related_to",
                "github_issue_private",
                legacy_id("github_issue_private", B["sid"]),
                "github_issue",
                A["id"],
            ),
            {
                **_edge("related_to", "github_issue", B["id"], "github_issue", A["id"]),
                "created_at": T1,
            },
        ],
    )
    gate = RecordingGate(set(), respond=tracker)
    monkeypatch.setattr(base, "_gate", gate)
    out = await TrackerSource(ORG, NS).edges_from(ORG, NS, [B["sid"]])
    assert [(e["src_kind"], e["dst_ref"], e["direction"], e["observed_at"]) for e in out] == [
        ("github_issue", A["sid"], "out", T1)
    ]


async def test_duplicates_of_a_pr_number_binds_its_forms_and_answers_each_issue_once(
    monkeypatch,
) -> None:
    """A number names an issue or a PR: the PR's row gives the forms its links are read
    under, and rows of one relation, direction and issue are one answer, whichever of
    those forms held the link."""
    tracker = _tracker()

    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [] if ".edges" in sql else tracker(sql, params)

    gate = RecordingGate(set(), respond=respond)
    monkeypatch.setattr(base, "_gate", gate)
    await TrackerSource(ORG, NS).duplicates_of(ORG, NS, number=3)
    (ours,) = [s for s in gate.statements if "upstream_id" in s.sql]
    assert ".github_issues " in ours.sql and ".github_prs " in ours.sql
    (dups,) = [s for s in gate.statements if ".edges" in s.sql]
    forms = id_forms("change", row_id=UUID(C["id"]), upstream_key="", source_id=C["sid"])
    assert dups.params["ids"] == sorted(str(f) for f in forms)
    assert "LIMIT 1 BY rel_type, direction, source_id" in dups.sql


async def test_a_case_reads_its_links_under_both_its_ids_and_resolves_a_moved_far_end(
    monkeypatch,
) -> None:
    """A case's edges and instance mentions are read under its row id and the id its writers
    derive, and one link held under both is answered once. A far end under an earlier form
    of a moved item resolves to the item's current ref."""
    sid = f"{ESCALATIONS}#5"
    row_id = "00000000-0000-0000-0000-00000000000c"  # the view's own id, not the derived one
    derived = str(legacy_id("support_case", sid))
    edges = [
        # read under the row id only, its far end resolved through `item_aliases` only
        _edge(
            "related_to",
            "support_case",
            row_id,
            "github_issue",
            legacy_id("github_issue", MOVED_FROM),
        ),
        _edge("caused_by", "github_pr", C["id"], "support_case", derived),
        _edge("caused_by", "github_pr", C["id"], "support_case", row_id),
    ]
    tracker = Tracker(items=[A, C, M], edges=[], aliases=[(M["sid"], MOVED_FROM)])

    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if ".support_cases" in sql and "{sid:String}" in sql:
            return [{"id": row_id, "source_id": sid, "title": "Billing outage"}]
        if ".rel_instance_mentions" in sql:
            return []
        if ".edges" in sql:
            ids = set(params["ids"])
            names = dict(zip(params["spellings"], params["names"], strict=True))
            out = []
            for e in edges:
                if e["from_id"] in ids or e["to_id"] in ids:
                    outward = e["from_id"] in ids
                    out.append(
                        {
                            "relation": names[e["rel_type"]],
                            "direction": "out" if outward else "in",
                            "other_type": e["to_type" if outward else "from_type"],
                            "other_id": e["to_id" if outward else "from_id"],
                        }
                    )
            return out
        return tracker(sql, params)

    gate = RecordingGate({CASES_NS}, respond=respond)
    monkeypatch.setattr(base, "_gate", gate)
    ctx = await TrackerSource(ORG, CASES_NS).escalation_context(ORG, CASES_NS, number=5)
    both = sorted([row_id, derived])
    (linked,) = [s for s in gate.statements if ".edges" in s.sql]
    (mentions,) = [s for s in gate.statements if ".rel_instance_mentions" in s.sql]
    assert linked.params["ids"] == mentions.params["ids"] == both
    assert [(x["rel_type"], x["direction"], x["source_id"]) for x in ctx["links"]] == [
        ("caused_by", "in", C["sid"]),
        ("references", "out", M["sid"]),
    ]


async def test_a_far_end_out_of_scope_is_dropped_as_if_its_edge_were_absent(monkeypatch) -> None:
    with_edge, _ = await _edges(monkeypatch, _tracker(), [C["sid"]])
    without, _ = await _edges(monkeypatch, _tracker(unlisted=False), [C["sid"]])
    assert with_edge == without == [("fixes", C["sid"], M["sid"], "out")]


async def test_without_item_aliases_no_alias_statement_is_sent(monkeypatch) -> None:
    described = _full_schema()
    described.pop("item_aliases")
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", described))
    found, gate = await _edges(monkeypatch, _tracker(), [C["sid"], M["sid"]])
    assert not [s for s in gate.statements if "item_aliases" in s.sql]
    # the moved item keeps only its current forms: the edge under its earlier one is unread
    assert found == []


async def test_on_ids_in_the_older_forms_the_answer_is_the_one_before(monkeypatch) -> None:
    """Every row and edge in the forms writers emit today: the answer equals what the
    reader that derived our ids from the refs answered (the literal list below)."""
    d = _item("github_issue", 6)
    tracker = Tracker(
        items=[A, C, d],
        edges=[
            _edge("fixes", "github_pr", C["id"], "github_issue", A["id"]),
            _edge("related_to", "github_issue", d["id"], "github_issue", A["id"]),
            _edge("related_to", "github_issue", A["id"], "github_issue", OUTSIDE["id"]),
        ],
    )
    gate = RecordingGate(set(), respond=tracker)
    monkeypatch.setattr(base, "_gate", gate)
    out = await TrackerSource(ORG, NS).edges_from(ORG, NS, [A["sid"]])
    assert out == [
        {
            "src_kind": "github_issue",
            "src_ref": "acme/zz-repo#1",
            "rel_type": "fixes",
            "dst_kind": "github_pr",
            "dst_ref": "acme/zz-repo#3",
            "direction": "in",
            "observed_at": T0,
        },
        {
            "src_kind": "github_issue",
            "src_ref": "acme/zz-repo#1",
            "rel_type": "references",
            "dst_kind": "github_issue",
            "dst_ref": "acme/zz-repo#6",
            "direction": "in",
            "observed_at": T0,
        },
    ]


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("server.tracker.domain.namespaces", "doc_id"),
        ("server.tracker.domain.namespaces", "item_kinds"),
        ("server.tracker.store.source.rows", "ids_of"),
    ],
)
def test_the_ids_derived_from_a_ref_alone_are_gone(module: str, name: str) -> None:
    with pytest.raises(AttributeError):
        getattr(importlib.import_module(module), name)


# an issue's or PR's id over its `source_id`, as `item_ids.end_forms_sql` renders it
_SOURCE_FORM = re.compile(r"concat\('(issue|change):', source_id\)")
_FAMILY_OF = {"github_issues": "issue", "github_prs": "change"}
# the readers that compare an issue or PR row with an edge end
_END_READERS = {
    "duplicate_gold",
    "duplicate_negatives",
    "duplicates_of",
    "edges_from",
    "escalation_context",
    "fix_prs_of_issue",
    "fix_prs_of_issues",
    "merged_pr_outcomes",
    "release_blockers_with_fixes",
}


def _without_upstream_ids() -> dict[str, dict[str, str]]:
    described = _full_schema()
    for table in _FAMILY_OF:
        described[table] = {c: f for c, f in described[table].items() if c != "upstream_id"}
    return described


async def _every_statement(monkeypatch) -> list[tuple[str, Captured]]:
    """Every statement each reader sends, on a standard and a restricted namespace."""
    out = []
    for ns in (NS, CASES_NS):
        for reader, call in CALLS:
            sent, _ = await capture(monkeypatch, ns, reader, restricted={CASES_NS}, call=call)
            out += [(reader, statement) for statement in sent]
    return out


def _item_tables(sql: str) -> set[str]:
    return set(re.findall(r"\bloom\.(github_issues|github_prs)\b", sql)) & set(_FAMILY_OF)


async def test_every_comparison_of_an_item_row_with_an_edge_end_reads_its_source_id_form(
    monkeypatch,
) -> None:
    """An edge row names its ends by `source_id`, and a row whose id follows `upstream_id`
    holds another id: every statement that compares an issue or PR row with an edge end,
    or resolves a far end by id, compares the row's `source_id` form too. A statement that
    compares a row's `id` alone fails here."""
    compared: set[str] = set()
    for reader, statement in await _every_statement(monkeypatch):
        sql = statement.sql
        if not (".edges" in sql or " AS end_id" in sql) or not _item_tables(sql):
            continue
        compared.add(reader)
        forms = set(_SOURCE_FORM.findall(sql))
        assert {_FAMILY_OF[t] for t in _item_tables(sql)} <= forms, (reader, sql)
    assert compared == _END_READERS


async def test_without_upstream_ids_no_statement_reads_a_source_id_form(monkeypatch) -> None:
    """A source whose issues and PRs hold no `upstream_id` has ids that follow `source_id`:
    its row's `id` is the form an edge names it by, and no statement computes another."""
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", _without_upstream_ids()))
    for reader, statement in await _every_statement(monkeypatch):
        assert not _SOURCE_FORM.search(statement.sql), reader


def test_with_no_report_yet_a_row_is_compared_under_both_forms() -> None:
    reports.reset_for_tests()
    source = TrackerSource(ORG, NS)
    assert _SOURCE_FORM.search(source._end_forms("github_issues"))
    assert source._end_forms("support_cases") == "[id]"


def test_the_dangling_edge_sample_matches_an_item_row_under_its_source_id_form() -> None:
    with_ids = _matched_sql(rc.diff(SOURCE, "loom", _full_schema()), "loom")
    assert set(_SOURCE_FORM.findall(with_ids)) == {"issue", "change"}
    without = _matched_sql(rc.diff(SOURCE, "loom", _without_upstream_ids()), "loom")
    assert not _SOURCE_FORM.search(without)
    # no alias shadows the `id` column the forms read
    assert not re.search(r"\bAS id\b", with_ids + without)
