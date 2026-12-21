"""`decision.pr_block`'s handler over stubbed reads: the repository, the runs, the
namespaces read, the record's writer, degraded parts, the length trim and the logs; and
the bound of its row facts read. CH-free."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import history, pr_decisions_state, run_links
from server.code.domain import pr_decisions as pd
from server.core.errors import NotFoundError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_decision import DecisionRow
from server.memory.api.models_pr_block import DecisionPrBlockInput, DecisionPrBlockOutput
from server.memory.app import decision as decision_app
from server.memory.app import pr_block as app
from server.memory.app.decision import AtKey
from server.memory.domain import pr_block as pb
from server.memory.domain.pr_block_select import KeyRowFacts
from server.memory.store import records
from server.memory.store.records import DecisionRecord
from server.tasks.app import branch_runs, linked_runs, repo_ref
from server.tasks.app.branch_runs import BranchRun
from server.tasks.domain.repo_ref import NO_REPO, RepoRef
from server.tasks.domain.run_visibility import Tier
from tests.unit import code_registry_fake
from tests.unit.ch_fake import RecordingCH

# The resolver itself, which the `world` fixture replaces with a stand-in.
_RESOLVE = repo_ref.resolve
RID = "0123456789"
NS = "coding"
T0 = datetime(2026, 3, 2, 9, 0)
TEAM = ("claude", "-", "-")


def _key(n: int) -> str:
    return f"decision:{n:016x}"


@dataclass
class World:
    """What every stubbed read answers, and the calls they took."""

    ref: RepoRef = field(default_factory=lambda: RepoRef(RID, ""))
    readable: Any = None
    links: list[dict[str, Any]] = field(default_factory=list)  # run_links.for_prs rows
    linked: list[tuple[str, str]] = field(default_factory=list)  # (ns, run) read whole
    erased: set[tuple[str, str]] = field(default_factory=set)  # (ns, run) the ledger lost
    run_prs: dict[tuple[str, str], list[tuple[int, datetime]]] = field(default_factory=dict)
    branch: list[BranchRun] = field(default_factory=list)
    keys: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # ns -> (run, key)
    left: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # ns -> departed
    at: dict[str, dict[str, AtKey]] = field(default_factory=dict)  # ns -> key -> AtKey
    facts: dict[str, list[KeyRowFacts]] = field(default_factory=dict)  # ns -> rows
    failing: set[str] = field(default_factory=set)  # namespaces whose read raises
    readable_nss: set[str] | None = None  # None: every namespace is readable
    switch: pd.PrDecisionsState | None = pd.DEFAULT  # the trunk's switches; None: unread
    calls: dict[str, list[Any]] = field(default_factory=dict)

    def note(self, name: str, value: Any) -> None:
        self.calls.setdefault(name, []).append(value)

    def decide(
        self,
        n: int,
        *,
        ns: str = NS,
        run: str = "r1",
        minutes: int = 0,
        writer: tuple[str, str, str] = TEAM,
        outcome: str = "",
        **row: Any,
    ) -> str:
        key = _key(n)
        if run:
            self.keys.setdefault(ns, []).append((run, key))
        made = (T0 + timedelta(minutes=minutes)).isoformat()
        decided = DecisionRow(
            memory_key=key,
            namespace=ns,
            scenario=f"Scenario {n}",
            outcome=outcome or f"Outcome {n}",
            reasoning=f"Because {n}",
            made_at=made,
            run_id=run,
        )
        self.at.setdefault(ns, {})[key] = AtKey(decided, writer)
        agent, user, session = writer
        facts: dict[str, Any] = {
            "memory_key": key,
            "agent": agent,
            "user_id": user,
            "session_id": session,
            "tags": (),
            "sensitivity": "low",
            "files": (),
            "live": True,
        }
        self.facts.setdefault(ns, []).append(KeyRowFacts(**(facts | row)))
        return key


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def resolve(org: str, ref: str) -> RepoRef:
        w.note("resolve", ref)
        return w.ref

    async def readable_repository(org: str, *, repo: str, namespace: str) -> Any:
        return w.readable

    async def for_prs(org: str, repo_id: str, prs: list[int]) -> list[dict[str, Any]]:
        return w.links

    async def link_tiers(org: str, repo_id: str, links: Any, *, scope: str) -> dict[Any, Tier]:
        w.note("link_tiers", list(links.values()))
        return {k: Tier.FULL if k[1:] in w.linked else Tier.PRESENCE for k in links}

    async def existing_run_ids(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
        return pairs - w.erased

    async def runs_on_branch(org: str, names: Any, *, repo_id: str, branch: str) -> Any:
        w.note("runs_on_branch", (list(names), branch))
        return w.branch

    async def readable_subset(org: str, namespace: str, names: list[str]) -> list[str]:
        out = list(dict.fromkeys([namespace, *names]))
        return [n for n in out if w.readable_nss is None or n in w.readable_nss]

    async def prs_of_runs(
        org: str, repo_id: str, pairs: Any, *, explicit_only: bool = False
    ) -> dict[Any, Any]:
        w.note("prs_of_runs", explicit_only)
        w.note("run_pairs", list(pairs))
        return {p: w.run_prs[p] for p in pairs if p in w.run_prs}

    async def merged_prs_files(org: str, ns: str, prs: Any) -> dict[int, list[str]]:
        w.note("merged_prs_files", list(prs))
        return {}

    async def run_decision_keys(org: str, ns: str, run_ids: Any, **_: Any) -> Any:
        if ns in w.failing:
            raise RuntimeError("timeout")
        return (
            [p for p in w.keys.get(ns, []) if p[0] in run_ids],
            [p for p in w.left.get(ns, []) if p[0] in run_ids],
        )

    async def key_row_facts(org: str, ns: str, keys: Any, *, scope: Any) -> list[KeyRowFacts]:
        w.note("key_row_facts", (ns, scope))
        return [f for f in w.facts.get(ns, []) if f.memory_key in keys]

    async def decisions_at_keys(org: str, ns: str, keys: Any) -> dict[str, AtKey]:
        w.note("decisions_at_keys", (ns, list(keys)))
        return {k: a for k, a in w.at.get(ns, {}).items() if k in keys}

    async def key_states(org: str, ns: str, keys: Any, **_: Any) -> dict[str, Any]:
        return {}

    async def read_state(org: str, trunk: str) -> pd.PrDecisionsState:
        w.note("read_state", trunk)
        if w.switch is None:
            raise RuntimeError("timeout")
        return w.switch

    monkeypatch.setattr(repo_ref, "resolve", resolve)
    monkeypatch.setattr(app, "readable_repository", readable_repository)
    monkeypatch.setattr(app, "registry_unread", lambda: False)
    monkeypatch.setattr(app, "readable_subset", readable_subset)
    monkeypatch.setattr(app, "existing_run_ids", existing_run_ids)
    monkeypatch.setattr(app, "decisions_at_keys", decisions_at_keys)
    monkeypatch.setattr(app, "key_states", key_states)
    monkeypatch.setattr(run_links, "for_prs", for_prs)
    monkeypatch.setattr(run_links, "prs_of_runs", prs_of_runs)
    monkeypatch.setattr(linked_runs, "link_tiers", link_tiers)
    monkeypatch.setattr(branch_runs, "runs_on_branch", runs_on_branch)
    monkeypatch.setattr(history, "merged_prs_files", merged_prs_files)
    monkeypatch.setattr(records, "run_decision_keys", run_decision_keys)
    monkeypatch.setattr(records, "key_row_facts", key_row_facts)
    monkeypatch.setattr(pr_decisions_state, "read_state", read_state)
    return w


def _call(**over: Any) -> DecisionPrBlockOutput:
    args: dict[str, Any] = {"org": "o", "namespace": NS, "repo": "github.com/acme/shop"}
    return asyncio.run(app.handle_decision_pr_block(DecisionPrBlockInput(**(args | over))))


def test_unresolvable_repo_is_404(world: World) -> None:
    world.ref = NO_REPO
    with pytest.raises(NotFoundError):
        _call(repo="me/shop")


def test_a_reference_that_names_no_repository_is_404_when_the_registry_holds_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the op serves a reference whose reduction holds an `@` in a part under
    an id taken from it: the resolver itself gives it none, and with no repository of
    that name in the registry the op answers its 404."""
    code_registry_fake.configure(monkeypatch)
    monkeypatch.setattr(repo_ref, "resolve", _RESOLVE)
    with pytest.raises(NotFoundError):
        _call(repo="ci:made/up/more@git.example/acme/api")


def test_unreadable_repo_is_served_as_unindexed(world: World) -> None:
    world.links = [
        {"pr_number": 7, "namespace": NS, "run_id": "r1", "link_source": "explicit"},
        {"pr_number": 7, "namespace": NS, "run_id": "r2", "link_source": "trailer"},
    ]
    world.linked = [(NS, "r1")]
    world.decide(1)
    out = _call(pr_number=7)
    (links,) = world.calls["link_tiers"]
    assert [link["run_id"] for link in links] == ["r1"]  # explicit links only
    assert world.calls["prs_of_runs"] == [True]  # and the PRs the runs linked themselves
    assert "merged_prs_files" not in world.calls
    assert out.runs == ["r1"] and out.runs_from == ["linked"]
    assert [d.key for d in out.decisions] == [_key(1)] and out.forge == "github"


def test_offers_off_answers_no_block(world: World) -> None:
    """Fails when a repository whose maintainers turned offers off is offered a block, or
    the answer reads a decision before it says so."""
    world.readable = SimpleNamespace(namespace="code-acme", cfg=SimpleNamespace(pr_source="github"))
    world.switch = pd.PrDecisionsState(offers=False)
    world.links = [{"pr_number": 7, "namespace": NS, "run_id": "r1", "link_source": "explicit"}]
    world.linked = [(NS, "r1")]
    world.decide(1)
    out = _call(pr_number=7)
    assert out.inactive_because == ["offers_off"]
    assert out.block == "" and out.decisions == [] and out.degraded == []
    assert out.forge == "github"
    assert world.calls["read_state"] == ["code-acme"]
    for read in ("link_tiers", "prs_of_runs", "key_row_facts", "decisions_at_keys"):
        assert read not in world.calls, read


def test_switch_unread_degrades(world: World) -> None:
    """Fails when a switch read that failed passes as on without saying so, or stops the
    answer."""
    world.readable = SimpleNamespace(namespace="code-acme", cfg=SimpleNamespace(pr_source=""))
    world.switch = None
    out = _call(run_id="r1")
    assert "switch_unread" in out.degraded
    assert out.inactive_because == []


def test_unreadable_repo_reads_no_switch(world: World) -> None:
    """Fails when the switch of a repository the caller cannot read is read: the answer
    would say what its maintainers chose."""
    world.switch = pd.PrDecisionsState(offers=False)
    out = _call(run_id="r1")
    assert "read_state" not in world.calls
    assert out.inactive_because == []


def test_a_readable_trunk_reads_every_link_of_the_runs(world: World) -> None:
    world.readable = SimpleNamespace(namespace="code-acme", cfg=SimpleNamespace(pr_source=""))
    _call(run_id="r1")
    assert world.calls["prs_of_runs"] == [False]


def test_runs_seen_only_as_presence_take_no_linked_place(world: World) -> None:
    """Five runs the caller sees only as presence, in namespaces that sort first, leave
    the five linked places to the runs it reads whole."""
    world.readable = SimpleNamespace(namespace="code-acme", cfg=SimpleNamespace(pr_source=""))
    world.links = [
        {"pr_number": 7, "namespace": ns, "run_id": rid, "link_source": "explicit"}
        for ns, rid in [*((f"a{i}", f"p{i}") for i in range(5)), (NS, "r1")]
    ]
    world.linked = [(NS, "r1")]
    world.decide(1)
    out = _call(pr_number=7)
    assert out.runs == ["r1"] and out.runs_from == ["linked"]
    assert [d.key for d in out.decisions] == [_key(1)]


def test_an_erased_linked_run_takes_no_linked_place(world: World) -> None:
    """Five runs erased since they were linked, in namespaces that sort first, leave the
    linked places to the run the ledger still holds."""
    world.readable = SimpleNamespace(namespace="code-acme", cfg=SimpleNamespace(pr_source=""))
    gone = [(f"a{i}", f"e{i}") for i in range(5)]
    world.links = [
        {"pr_number": 7, "namespace": ns, "run_id": rid, "link_source": "explicit"}
        for ns, rid in [*gone, (NS, "r1")]
    ]
    world.linked, world.erased = [*gone, (NS, "r1")], set(gone)
    world.decide(1)
    out = _call(pr_number=7)
    assert out.runs == ["r1"] and [d.key for d in out.decisions] == [_key(1)]


def test_a_block_runs_prs_are_read_in_each_namespace_read(world: World) -> None:
    """A run the sent block names by id alone has its PRs looked up in every namespace
    read, its links in two of them merged in link order: a decision made after the asked
    PR was linked belongs to the next PR the run linked."""
    hour = timedelta(hours=1)
    world.run_prs = {(NS, "r9"): [(7, T0 - hour), (8, T0 + hour)], ("team", "r9"): [(9, T0)]}
    later = world.decide(1, run="r9")
    early = world.decide(2, run="r9", minutes=-120)
    body = "Intro.\n\n" + pb.render_empty(["r9"]).text + "\n"
    out = _call(pr_number=7, body=body, namespaces=["team"])
    assert out.runs_from == ["block"] and world.calls["run_pairs"] == [[(NS, "r9"), ("team", "r9")]]
    assert [d.key for d in out.decisions] == [early] and later not in out.block
    assert out.elsewhere.count == 1 and out.elsewhere.prs == [9]


def test_a_pr_a_block_run_linked_in_two_namespaces_counts_at_its_first_link(world: World) -> None:
    """A block-named run that linked PR 5 in two namespaces holds it at its first link: a
    decision made after the run linked PR 7 belongs to PR 7, the run's latest PR, not to
    PR 5 through its later link in the other namespace."""
    hour = timedelta(hours=1)
    world.run_prs = {
        (NS, "r9"): [(5, T0 - 2 * hour), (7, T0 - hour)],
        ("team", "r9"): [(5, T0 + hour)],
    }
    key = world.decide(1, run="r9")
    body = "Intro.\n\n" + pb.render_empty(["r9"]).text + "\n"
    out = _call(pr_number=5, body=body, namespaces=["team"])
    assert not out.decisions and key not in out.block
    assert out.elsewhere.count == 1 and out.elsewhere.prs == [7]


def test_unread_runs_are_named_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> Any:
        raise RuntimeError("timeout")

    monkeypatch.setattr(run_links, "for_prs", fails)
    monkeypatch.setattr(branch_runs, "runs_on_branch", fails)
    out = _call(pr_number=7, branch="feat/x")
    assert out.degraded == ["runs_unread"] and out.runs == []


def test_reserved_run_id_is_ignored(world: World) -> None:
    out = _call(run_id="mcp-" + "a" * 40)
    assert out.ignored_args == ["run_id"] and out.runs == []


def test_branch_fallback_ignores_block_runs(world: World) -> None:
    body = "Intro.\n\n" + pb.render_empty(["r9"]).text + "\n"
    world.branch = [BranchRun(NS, "r1", T0)]
    out = _call(body=body, branch="feat/x")
    assert world.calls["runs_on_branch"] == [([NS], "feat/x")]
    assert out.runs == ["r1", "r9"] and out.runs_from == ["branch", "block"]


def test_offer_hash_equals_bodyless_hash(world: World) -> None:
    world.decide(1, run="r1")
    world.decide(2, run="r1", minutes=5)
    bodyless = _call(run_id="r1")
    applied = _call(run_id="r1", body="Intro.\n")
    assert bodyless.hash and applied.offer_hash == bodyless.hash == bodyless.offer_hash
    resent = _call(run_id="r1", body=applied.body)
    assert resent.changed is False and resent.offer_hash == bodyless.hash


def test_offer_hash_ignores_branch_runs(world: World) -> None:
    world.branch = [BranchRun(NS, "r1", T0)]
    world.decide(1, run="r1")
    for body in (None, "Intro.\n"):
        out = _call(branch="feat/x", body=body)
        assert out.offer_hash == "" and [d.key for d in out.decisions] == [_key(1)]
    assert _call().offer_hash == ""


def test_key_row_facts_gets_the_request_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = object()
    monkeypatch.setattr(app, "request_scope", lambda: scope)
    world.decide(1, ns=NS)
    world.decide(2, ns="team")
    _call(run_id="r1", namespaces=["team"])
    assert {ns for ns, _ in world.calls["key_row_facts"]} == {NS, "team"}
    assert all(seen is scope for _, seen in world.calls["key_row_facts"])


def test_the_served_records_writer_comes_with_the_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D's one active record was written by B's user-scoped row: the team row A holds at
    the same key does not clear B's text, and the writer comes with the record read."""
    monkeypatch.setattr(app, "decisions_at_keys", decision_app.decisions_at_keys)
    key = _key(1)
    world.keys[NS] = [("r1", key)]
    world.facts[NS] = [
        KeyRowFacts(key, "a", "-", "-", (), "low", (), True),
        KeyRowFacts(key, "b", "bob", "-", (), "low", (), True),
    ]

    async def active(org: str, ns: str, keys: Any, **_: Any) -> list[DecisionRecord]:
        record = '{"scenario": "S", "outcome": "B text", "reasoning": "R", "run_id": "r1"}'
        return [DecisionRecord(key, record, T0, False, "rec-1", ("b", "bob", "-"))]

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("read the writer again")

    monkeypatch.setattr(decision_app, "active_decision_records", active)
    monkeypatch.setattr(decision_app, "decision_record_versions", never)
    monkeypatch.setattr(decision_app, "decisions_for_runs", never)
    monkeypatch.setattr("server.memory.app.decision_trust.trust_fields", never)
    out = _call(run_id="r1")
    assert out.withheld.private == 1 and out.decisions == [] and "B text" not in out.block
    assert [k.key for k in out.withheld.private_keys] == [key]


def test_a_decisions_files_are_its_writers_rows(world: World) -> None:
    """D's record was written by the team row, whose files miss PR 7's paths; bob's
    user-scoped row at D names one of them. D goes to PR 8, the run's other PR: another
    identity's row neither places the record nor shows which paths it names."""
    hour = timedelta(hours=1)
    world.run_prs = {(NS, "r1"): [(7, T0 - hour), (8, T0 + hour)]}
    key = world.decide(1, files=("b/y.py",))
    world.facts[NS].append(KeyRowFacts(key, "b", "bob", "-", (), "low", ("a/x.py",), True))
    out = _call(run_id="r1", pr_number=7, pr_files=["a/x.py"])
    assert out.decisions == [] and out.withheld.private == 0
    assert out.elsewhere.count == 1 and out.elsewhere.prs == [8]


def test_namespace_failure_keeps_sent_entries(world: World) -> None:
    k1 = world.decide(1, ns="team")
    sent = _call(run_id="r1", namespaces=["team"], body="Intro.\n")
    assert [d.key for d in sent.decisions] == [k1] and sent.body is not None
    world.failing = {"team"}
    world.decide(2, ns=NS)
    out = _call(run_id="r1", namespaces=["team"], body=sent.body)
    assert out.degraded == ["decisions_unread:1"]
    (fold,) = (e.raw for e in pb.find_block(sent.body).entries)  # type: ignore[union-attr]
    assert fold in out.block and _key(2) in out.block


def test_unread_decisions_are_counted_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The team namespace's read fails, then the states of the departed keys of the
    namespace read: one `decisions_unread` entry counts both."""

    async def fails(*_: Any, **__: Any) -> Any:
        raise RuntimeError("timeout")

    monkeypatch.setattr(app, "key_states", fails)
    world.left[NS] = [("r1", _key(9))]
    world.failing = {"team"}
    out = _call(run_id="r1", namespaces=["team"])
    assert out.decisions == [] and out.degraded == ["decisions_unread:2"]


def test_successors_are_read_once_a_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sent decisions, each superseded, the first listed twice in the marker: one read
    of both successors, and each sent key removed once with its successor's line."""
    k1, k2 = world.decide(1), world.decide(2, minutes=1)
    sent = _call(run_id="r1", body="Intro.\n").body or ""
    world.facts[NS] = [f._replace(live=False) for f in world.facts[NS]]
    s1, s2 = world.decide(3, run=""), world.decide(4, run="")
    succ = {k1: s1, k2: s2}

    async def key_states(org: str, ns: str, keys: Any, **_: Any) -> dict[str, Any]:
        return {
            k: SimpleNamespace(departure="superseded", successor_key=succ[k], live=False)
            for k in keys
        }

    monkeypatch.setattr(app, "key_states", key_states)
    world.calls.clear()
    out = _call(run_id="r1", body=sent.replace(f"keys={k1},", f"keys={k1},{k1},", 1))
    assert (NS, [s1, s2]) in world.calls["decisions_at_keys"]
    assert len(world.calls["decisions_at_keys"]) == 2  # the namespace's keys, the successors'
    assert [(r.key, r.why, r.successor_line) for r in out.removed] == [
        (k1, "superseded", "Outcome 3"),
        (k2, "superseded", "Outcome 4"),
    ]


def test_a_failed_successor_read_degrades_and_still_removes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of a superseded sent decision's successor fails: the answer names it in
    `decisions_unread`, and the sent key is still removed, with no successor line."""
    k1 = world.decide(1)
    sent = _call(run_id="r1", body="Intro.\n").body or ""
    world.facts[NS] = [f._replace(live=False) for f in world.facts[NS]]
    s1 = world.decide(2, run="")

    async def key_states(org: str, ns: str, keys: Any, **_: Any) -> dict[str, Any]:
        return {
            k: SimpleNamespace(departure="superseded", successor_key=s1, live=False) for k in keys
        }

    async def decisions_at_keys(org: str, ns: str, keys: Any) -> dict[str, AtKey]:
        if s1 in keys:
            raise RuntimeError("timeout")
        return {k: a for k, a in world.at.get(ns, {}).items() if k in keys}

    monkeypatch.setattr(app, "key_states", key_states)
    monkeypatch.setattr(app, "decisions_at_keys", decisions_at_keys)
    out = _call(run_id="r1", body=sent)
    assert out.degraded == ["decisions_unread:1"]
    assert [(r.key, r.why, r.successor_line) for r in out.removed] == [(k1, "superseded", "")]


def test_a_cut_row_read_leaves_the_namespace_unread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice of row facts that reaches its bound may miss a writer's row: the namespace
    is read as unread, so its sent entries are kept word for word and nothing of it is
    judged on part of its rows."""
    world.decide(1, ns="team")
    sent = _call(run_id="r1", namespaces=["team"], body="Intro.\n").body or ""

    async def cut(org: str, ns: str, keys: Any, *, scope: Any) -> list[KeyRowFacts]:
        raise records.RowsCutError("cut")

    monkeypatch.setattr(records, "key_row_facts", cut)
    out = _call(run_id="r1", namespaces=["team"], body=sent)
    assert out.degraded == ["decisions_unread:2"] and out.removed == [] and not out.changed
    assert out.decisions == [] and out.body == sent


def test_key_row_facts_refuses_a_slice_at_its_bound() -> None:
    row = {
        "memory_key": _key(1),
        "agent": "claude",
        "user_id": "-",
        "session_id": "-",
        "tags": [],
        "sensitivity": "low",
        "files": [],
        "live": 1,
    }
    keys = [_key(1)]
    under = RecordingCH().on("SELECT memory_key, agent", [row] * (records.KEY_ROW_FACTS_LIMIT - 1))
    read = records.key_row_facts("o", NS, keys, scope=WHOLE_NAMESPACE, ch=under)
    assert len(asyncio.run(read)) == records.KEY_ROW_FACTS_LIMIT - 1
    full = RecordingCH().on("SELECT memory_key, agent", [row] * records.KEY_ROW_FACTS_LIMIT)
    with pytest.raises(records.RowsCutError):
        asyncio.run(records.key_row_facts("o", NS, keys, scope=WHOLE_NAMESPACE, ch=full))


def test_length_trim_drops_new_entries_then_refuses(world: World) -> None:
    for n in range(1, 4):
        world.decide(n, minutes=n)
    full = len(_call(run_id="r1").block)
    body = "x" * (pb.MAX_BODY_CHARS - full - 2)  # one character too many with all three
    out = _call(run_id="r1", body=body)
    assert out.degraded == [] and out.changed and out.more == 1
    assert len(out.body or "") <= pb.MAX_BODY_CHARS
    assert [d.key for d in out.decisions] == [_key(2), _key(3)]  # the oldest dropped
    # The shown decisions grow: with the new one dropped, the sent ones still do not fit.
    for n in (2, 3):
        world.at[NS][_key(n)].row.outcome = f"Outcome {n} " + "longer " * 40
    refused = _call(run_id="r1", body=out.body)
    assert refused.degraded == ["body_too_long"] and refused.body == out.body
    assert not refused.changed and refused.body_chars == len(body) + 3


def test_length_trim_refuses_rather_than_drop_the_last_entry(world: World) -> None:
    """A body with no block, one character too long for a block of one entry: the answer
    says the body is too long, never that nothing was recorded."""
    world.decide(1)
    one = len(_call(run_id="r1").block)
    body = "x" * (pb.MAX_BODY_CHARS - one - 2)
    out = _call(run_id="r1", body=body)
    assert out.degraded == ["body_too_long"] and out.body == body and not out.changed
    assert [d.key for d in out.decisions] == [_key(1)] and out.more == 0


def test_length_trim_empties_the_block_to_remove_a_private_entry(world: World) -> None:
    """The sent block's one entry turned private, and the new entry does not fit: the
    emptied block, which does, removes the private one, and its last line counts both."""
    world.decide(1)
    one = len(_call(run_id="r1").block)
    applied = _call(run_id="r1", body="x" * (pb.MAX_BODY_CHARS - one - 3)).body or ""
    assert len(applied) <= pb.MAX_BODY_CHARS
    world.facts[NS] = [f._replace(sensitivity="high") for f in world.facts[NS]]
    world.decide(2, minutes=1, outcome="Outcome 2 " + "longer " * 40)
    out = _call(run_id="r1", body=applied)
    assert out.degraded == [] and out.changed and out.more == 1 and out.decisions == []
    assert [(r.key, r.why) for r in out.removed] == [(_key(1), "private")]
    assert "\nNot shown here: 1 more decision, 1 kept private. In ClickHouse Loom: run r1.\n" in (
        out.block
    )
    assert pb.empty_line(["r1"]) not in out.block and len(out.body or "") <= pb.MAX_BODY_CHARS


def test_broken_markers(world: World) -> None:
    world.decide(1)
    body = "Intro.\n<!-- loom:decisions-start v1 keys= sha256=000000000000 -->\nno end\n"
    out = _call(run_id="r1", body=body)
    assert out.degraded == ["block_markers_broken"] and out.body == body and not out.changed


def test_logs_hold_no_body_text(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.decide(1)
    with caplog.at_level(logging.DEBUG):
        _call(run_id="r1", body="Zanzibar quokka migration notes.\n")
    assert caplog.records and not any(
        w in caplog.text for w in ("Zanzibar", "quokka", "Outcome 1", "Scenario 1")
    )


def test_merged_lists_at_the_read_cap_are_partial(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stored(org: str, ns: str, prs: Any) -> dict[int, list[str]]:
        return {8: [f"a/{i}" for i in range(599)], 9: [f"b/{i}" for i in range(600)]}

    monkeypatch.setattr(history, "merged_prs_files", stored)
    run_prs = {"r1": [(8, T0), (9, T0)]}
    degraded: list[str] = []
    inp = DecisionPrBlockInput(org="o", namespace=NS, pr_number=7, pr_files=["c/x"])
    paths, complete = asyncio.run(app._pr_paths("o", "code-acme", inp, run_prs, degraded))
    assert set(paths) == {7, 8, 9} and complete == {7, 8}
    partial = inp.model_copy(update={"pr_files_complete": False})
    _, complete = asyncio.run(app._pr_paths("o", "code-acme", partial, run_prs, degraded))
    assert complete == {8} and degraded == []
