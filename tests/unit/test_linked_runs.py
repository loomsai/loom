"""`views_for_links`, the one builder of a `LinkedRun`: which linked runs a caller sees,
whole or as their presence, the caps applied after the tiers, what each flag adds, what a
run shown as presence is read for and keeps, and the parts a failed read leaves out."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import fail_closed
from server.code.app.repo_scope import Repository
from server.core import request_work
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.models_run import LinkedRun
from server.tasks.app import linked_runs, run_visibility
from server.tasks.app.linked_runs import views_for_links
from server.tasks.domain.run_visibility import (
    LINKED_PRESENCE_KEYS,
    PRESENCE_CHECK_KEYS,
    PRESENCE_REQUIREMENT_KEYS,
)
from server.tasks.store import runs as runs_store

T0 = datetime(2030, 3, 1, 12, 0, 0)
REPO_ID = "0123456789"
CODE_NS = "code-acme-api"
REPOSITORY = Repository(REPO_ID, "acme/api", CODE_NS)
# The free text of every run `_head` builds, which no presence row may hold.
FREE_TEXT = ("Ship the widget", "It ships", "It is tested", "Shipped", "/work/api")


def _link(pr: int, ns: str, run_id: str, **over: Any) -> dict[str, Any]:
    return {
        "pr_number": pr,
        "namespace": ns,
        "run_id": run_id,
        "link_source": "branch",
        "link_actor": "human:ana@x.io",
        "link_client": "claude-code",
        "link_presence": "on",
        **over,
    }


def _head(ns: str, run_id: str, minute: int = 0, **over: Any) -> dict[str, Any]:
    return {
        "namespace": ns,
        "run_id": run_id,
        "agent": "claude",
        "status": "completed",
        "goal_head": "Ship the widget",
        "started_at": T0 + timedelta(minutes=minute),
        "completed_at": None,
        "environment": "sdk-python",
        "cwd": "/work/api",
        "requirements": '[{"id": "R1", "text": "It ships"}, {"id": "R2", "text": "It is tested"}]',
        "summary": '{"done": "Shipped", "dropped": []}',
        "version": 1,
        **over,
    }


# What a presence read selects, as `LINKED_PRESENCE_HEAD_COLUMNS` names it.
_PRESENCE_COLUMNS = ("namespace", "run_id", "status", "started_at", "completed_at", "environment")


def _presence_head(head: dict[str, Any]) -> dict[str, Any]:
    """`head` as the presence read answers it: no free text, the requirement ids alone."""
    ids = [r["id"] for r in json.loads(head["requirements"] or "[]")]
    return {**{k: head[k] for k in _PRESENCE_COLUMNS}, "requirement_ids": ids}


class Reads:
    """The reads `views_for_links` makes, each recorded, any of them made to fail. The
    caller's grants: `readable` maps a namespace to its viewer verdict (True by default;
    None for one that could not be verified); the code registry holds `repository`, whose
    code namespace the caller reads, as its admin when `maintainer`."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        heads: list[dict[str, Any]],
        *,
        readable: dict[str, bool | None] | None = None,
        maintainer: bool = False,
        restricted: frozenset[str] = frozenset(),
        repository: Repository = REPOSITORY,
        fail: set[str] | None = None,
    ) -> None:
        self.heads = heads
        self.readable = readable or {}
        self.maintainer = maintainer
        self.restricted = restricted
        self.repository = repository
        self.fail = fail or set()
        self.head_pairs: list[tuple[str, str]] = []
        self.head_reads: list[tuple[tuple[str, ...], list[tuple[str, str]]]] = []
        self.decision_reads: list[tuple[str, list[str]]] = []
        degradations.begin()
        monkeypatch.setattr(settings, "run_presence_scope", "maintainers")
        monkeypatch.setattr(linked_runs, "get_client", lambda: object())
        monkeypatch.setattr(run_visibility, "row_reach", self.row_reach)
        monkeypatch.setattr(run_visibility, "may_be_restricted", self.may_be_restricted)
        monkeypatch.setattr(run_visibility, "repositories_by_id", self.registry)
        monkeypatch.setattr(linked_runs.runs_store, "run_heads", self.run_heads)
        monkeypatch.setattr(linked_runs.checks_store, "summaries", self.summaries)
        monkeypatch.setattr(linked_runs, "decisions_for_runs", self.decisions)

    async def row_reach(self, org: str, ns: str, role: Role) -> bool | None:
        if ns == self.repository.code_namespace:
            return self.maintainer or role is Role.VIEWER
        return False if role is Role.ADMIN else self.readable.get(ns, True)

    async def may_be_restricted(self, org: str, ns: str) -> bool:
        return ns in self.restricted

    def registry(self, org: str) -> dict[str, Repository]:
        return {self.repository.repo_id: self.repository}

    async def run_heads(
        self, ch: Any, org: str, pairs: Any, *, columns: Any, **kw: Any
    ) -> list[dict[str, Any]]:
        if "heads" in self.fail:
            raise RuntimeError("runs down")
        self.head_pairs = list(pairs)
        self.head_reads.append((tuple(columns), list(pairs)))
        found = [h for h in self.heads if (h["namespace"], h["run_id"]) in set(pairs)]
        if columns == runs_store.LINKED_PRESENCE_HEAD_COLUMNS:
            return [_presence_head(h) for h in found]
        assert columns == runs_store.RUN_HEAD_COLUMNS
        return found

    async def summaries(self, ch: Any, org: str, pairs: Any, **kw: Any) -> list[dict[str, Any]]:
        if "checks" in self.fail:
            raise RuntimeError("checks down")
        return [
            {
                "namespace": ns,
                "run_id": rid,
                "name": "pytest",
                "latest_result": "pass",
                "streak_n": 2,
                "failing_n": 0,
                "failing_since_ms": 0,
                "failures": 0,
                "last_ran_at": T0,
                "reqs": ["R1"],
                "last_fail": datetime(1970, 1, 1),
                "req_pass": (["R1"], [int((T0 - datetime(1970, 1, 1)).total_seconds() * 1000)]),
            }
            for ns, rid in pairs
        ]

    async def decisions(
        self, org: str, ns: str, run_ids: list[str], *, per_run: int
    ) -> dict[str, list[dict[str, Any]]]:
        if "decisions" in self.fail:
            raise RuntimeError("decisions down")
        self.decision_reads.append((ns, list(run_ids)))
        return {rid: [{"memory_key": f"d-{rid}", "namespace": ns}] for rid in run_ids}


@pytest.mark.asyncio
async def test_a_run_is_listed_whole_to_a_reader_and_left_out_for_anyone_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Reads(
        monkeypatch,
        [_head("open", "r1"), _head("closed", "r2"), _head("unverified", "r3")],
        readable={"closed": False, "unverified": None},
    )
    links = [_link(7, "open", "r1"), _link(7, "closed", "r2"), _link(7, "unverified", "r3")]
    got = await views_for_links("o", REPO_ID, links)
    assert got.hidden == 2 and got.causes == ()
    (view,) = got.by_pr[7]
    assert view == {
        "run_id": "r1",
        "namespace": "open",
        "pr_number": 7,
        "agent": "claude",
        "client": "claude-code",
        "started_by": "human:ana@x.io",
        "started_at": "2030-03-01T12:00:00.000Z",
        "outcome": "completed",
        "presence_only": False,
        "link_source": "branch",
        "goal": "Ship the widget",
    }


@pytest.mark.asyncio
async def test_the_link_rows_columns_are_taken_as_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    got = await views_for_links(
        "o", REPO_ID, [_link(3, "ns", "r1", link_source="trailer", link_client="", link_actor="")]
    )
    (view,) = got.by_pr[3]
    # No client on the link: the run row's environment.
    assert (view["link_source"], view["client"], view["started_by"]) == (
        "trailer",
        "sdk-python",
        "",
    )


@pytest.mark.asyncio
async def test_the_caps_apply_after_the_readability_filter_in_key_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hidden = [f"hidden-{i}" for i in range(6)]
    heads = [_head(ns, "r", minute=i) for i, ns in enumerate(hidden)]
    heads += [_head("seen", "r", minute=30), _head("seen", "r0", minute=10)]
    heads += [_head("seen", f"x{i}", minute=i) for i in range(4)]
    reads = Reads(monkeypatch, heads, readable={ns: False for ns in hidden})
    links = [_link(1, ns, "r") for ns in hidden] + [_link(1, "seen", "r"), _link(1, "seen", "r0")]
    links += [_link(2, "seen", f"x{i}") for i in range(4)]
    first = await views_for_links("o", REPO_ID, links, per_pr=5, most=4)
    # Six unreadable runs on PR 1 never push its readable ones out.
    assert [v["run_id"] for v in first.by_pr[1]] == ["r0", "r"]  # by start
    assert [v["run_id"] for v in first.by_pr[2]] == ["x0", "x1"]
    # Of six readable runs, the bound in all leaves out two of PR 2, and nothing is unread.
    assert (first.hidden, first.left_out, first.causes) == (6, {2: 2}, ())
    again = await views_for_links("o", REPO_ID, list(reversed(links)), per_pr=5, most=4)
    assert again.by_pr == first.by_pr
    assert reads.head_pairs == [("seen", "r"), ("seen", "r0"), ("seen", "x0"), ("seen", "x1")]
    # the bound a pull request counts too
    assert (await views_for_links("o", REPO_ID, links, per_pr=1, most=20)).left_out == {1: 1, 2: 3}


@pytest.mark.asyncio
async def test_an_erased_run_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    got = await views_for_links("o", REPO_ID, [_link(4, "ns", "r1"), _link(4, "ns", "gone")])
    assert [v["run_id"] for v in got.by_pr[4]] == ["r1"]


@pytest.mark.asyncio
async def test_each_flag_adds_only_its_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    links = [_link(5, "ns", "r1")]
    plain = (await views_for_links("o", REPO_ID, links)).by_pr[5][0]
    assert not {"summary", "requirements", "checks", "decisions"} & set(plain)
    summed = (await views_for_links("o", REPO_ID, links, with_summary=True)).by_pr[5][0]
    assert summed["summary"] == {"done": "Shipped", "dropped": []}
    assert summed["requirements"] == [
        {"id": "R1", "covered": True, "text": "It ships"},
        {"id": "R2", "covered": False, "text": "It is tested"},
    ]
    assert "checks" not in summed and "decisions" not in summed
    checked = (await views_for_links("o", REPO_ID, links, with_checks=True)).by_pr[5][0]
    assert [c["name"] for c in checked["checks"]] == ["pytest"] and "summary" not in checked
    decided = (await views_for_links("o", REPO_ID, links, decisions_per_run=3)).by_pr[5][0]
    assert [d["memory_key"] for d in decided["decisions"]] == ["d-r1"]


@pytest.mark.asyncio
async def test_decision_runs_reads_the_first_runs_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = Reads(monkeypatch, [_head("ns", "r1"), _head("ns", "r2", minute=1)])
    got = await views_for_links(
        "o",
        REPO_ID,
        [_link(6, "ns", "r1"), _link(6, "ns", "r2")],
        decisions_per_run=2,
        decision_runs=1,
    )
    assert got.causes == ("decisions_cut",)
    assert reads.decision_reads == [("ns", ["r1"])]
    first, second = got.by_pr[6]
    assert "decisions" in first and "decisions" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part", "cause"), [("checks", "checks_unread"), ("decisions", "decisions_unread")]
)
async def test_a_failed_optional_read_leaves_its_part_out_with_a_cause(
    monkeypatch: pytest.MonkeyPatch, part: str, cause: str
) -> None:
    Reads(monkeypatch, [_head("ns", "r1")], fail={part})
    got = await views_for_links(
        "o", REPO_ID, [_link(1, "ns", "r1")], with_checks=True, decisions_per_run=2
    )
    assert got.causes == (cause,)
    (view,) = got.by_pr[1]
    assert ("checks" in view) == (part != "checks")
    assert ("decisions" in view) == (part != "decisions")


@pytest.mark.asyncio
async def test_a_failed_run_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [], fail={"heads"})
    with pytest.raises(RuntimeError, match="runs down"):
        await views_for_links("o", REPO_ID, [_link(1, "ns", "r1")])


def test_a_linked_run_without_a_goal_serializes_without_the_key() -> None:
    run = LinkedRun.model_validate({"run_id": "r1", "namespace": "ns", "pr_number": 2})
    dumped = run.model_dump(mode="json")
    assert "goal" not in dumped and "summary" not in dumped and dumped["pr_number"] == 2


# ------------------------------------------------------------------ linked-run presence


def _assert_presence_only(view: dict[str, Any]) -> None:
    """A presence row: the allow-listed keys alone, each check and requirement reduced to
    its own, and none of the run's free text."""
    assert view["presence_only"] is True
    assert set(view) <= LINKED_PRESENCE_KEYS, set(view) - LINKED_PRESENCE_KEYS
    for check in view.get("checks", []):
        assert set(check) <= PRESENCE_CHECK_KEYS
    for requirement in view.get("requirements", []):
        assert set(requirement) <= PRESENCE_REQUIREMENT_KEYS
    text = json.dumps(view)
    assert not [t for t in FREE_TEXT if t in text], text


@pytest.mark.asyncio
async def test_a_maintainer_sees_the_presence_of_a_run_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run of a namespace the caller does not read, which chose presence, is listed
    to the repository's maintainer with its person, client, start, outcome, link, checks
    and requirement coverage: read with no free text and given no decisions."""
    reads = Reads(
        monkeypatch,
        [_head("open", "r1"), _head("closed", "r2", minute=1)],
        readable={"closed": False},
        maintainer=True,
    )
    links = [_link(7, "open", "r1"), _link(7, "closed", "r2")]
    got = await views_for_links(
        "o", REPO_ID, links, with_checks=True, with_summary=True, decisions_per_run=3
    )
    whole, shown = got.by_pr[7]
    assert (whole["run_id"], whole["presence_only"], got.hidden) == ("r1", False, 0)
    assert whole["goal"] and whole["decisions"] and whole["requirements"][0]["text"]
    assert shown == {
        "run_id": "r2",
        "namespace": "closed",
        "pr_number": 7,
        "client": "claude-code",
        "started_by": "human:ana@x.io",
        "started_at": "2030-03-01T12:01:00.000Z",
        "outcome": "completed",
        "presence_only": True,
        "link_source": "branch",
        "requirements": [{"id": "R1", "covered": True}, {"id": "R2", "covered": False}],
        "checks": [{"name": "pytest", "latest": "pass", "streak": 2}],
    }
    _assert_presence_only(shown)
    # One read each: the run read whole, the run shown as presence with no free text.
    assert reads.head_reads == [
        (runs_store.RUN_HEAD_COLUMNS, [("open", "r1")]),
        (runs_store.LINKED_PRESENCE_HEAD_COLUMNS, [("closed", "r2")]),
    ]
    assert reads.decision_reads == [("open", ["r1"])], "no decision is read for presence"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flags",
    [{}, {"with_checks": True}, {"with_summary": True}, {"decisions_per_run": 2}],
)
async def test_a_presence_row_keeps_only_allow_listed_keys_whatever_the_flags(
    monkeypatch: pytest.MonkeyPatch, flags: dict[str, Any]
) -> None:
    reads = Reads(monkeypatch, [_head("closed", "r2")], readable={"closed": False}, maintainer=True)
    (shown,) = (await views_for_links("o", REPO_ID, [_link(2, "closed", "r2")], **flags)).by_pr[2]
    _assert_presence_only(shown)
    assert ("checks" in shown) == bool(flags.get("with_checks"))
    assert ("requirements" in shown) == bool(flags.get("with_summary"))
    assert reads.decision_reads == []


@pytest.mark.asyncio
async def test_only_a_maintainer_sees_presence_under_the_default_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader of the code index who does not maintain the repository sees the run at
    tier HIDDEN, which lists nothing: the answer equals one with no linked run, and the
    run is counted in `hidden` alone. Under scope `readers` it sees the presence."""
    reads = Reads(monkeypatch, [_head("closed", "r2")], readable={"closed": False})
    links = [_link(3, "closed", "r2")]
    got = await views_for_links("o", REPO_ID, links, with_checks=True, with_summary=True)
    assert (got.by_pr, got.hidden, got.left_out, got.causes) == ({}, 1, {}, ())
    assert reads.head_reads == [], "nothing of a run left out is read"
    monkeypatch.setattr(settings, "run_presence_scope", "readers")
    (shown,) = (await views_for_links("o", REPO_ID, links)).by_pr[3]
    _assert_presence_only(shown)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["presence_off", "trailer_only", "restricted", "scope_off", "other_repository"]
)
async def test_a_run_its_link_or_the_deployment_keeps_from_presence_is_left_out(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Even to a maintainer, a run is left out and only counted when its link carries no
    presence (its person chose none, or only a trailer linked it), its namespace may be
    restricted, the scope is `off`, or the repository is not one the caller maintains."""
    Reads(
        monkeypatch,
        [_head("closed", "r2")],
        readable={"closed": False},
        maintainer=True,
        restricted=frozenset({"closed"}) if case == "restricted" else frozenset(),
    )
    over: dict[str, Any] = {}
    if case == "presence_off":
        over = {"link_presence": "off"}
    elif case == "trailer_only":
        over = {"link_presence": "off", "link_source": "trailer", "link_actor": ""}
    elif case == "scope_off":
        monkeypatch.setattr(settings, "run_presence_scope", "off")
    repo = "fedcba9876" if case == "other_repository" else REPO_ID
    got = await views_for_links("o", repo, [_link(4, "closed", "r2", **over)])
    assert (got.by_pr, got.hidden) == ({}, 1)


@pytest.mark.asyncio
async def test_a_run_linked_to_two_pull_requests_takes_each_links_presence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that named PR 5 itself and that only a trailer links to PR 6 is presence on
    PR 5 and left out on PR 6."""
    Reads(monkeypatch, [_head("closed", "r2")], readable={"closed": False}, maintainer=True)
    links = [
        _link(5, "closed", "r2", link_source="explicit"),
        _link(6, "closed", "r2", link_source="trailer", link_presence="off"),
    ]
    got = await views_for_links("o", REPO_ID, links)
    assert list(got.by_pr) == [5] and got.hidden == 1
    _assert_presence_only(got.by_pr[5][0])


@pytest.mark.asyncio
async def test_presence_rows_take_their_place_in_the_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-PR and total bounds count the runs listed at either tier, in key order,
    after the runs left out: those at tier NONE never push a listed one out."""
    heads = [_head("a-none", "r"), _head("b-seen", "r", minute=1), _head("c-full", "r", minute=2)]
    heads += [_head("d-seen", "r", minute=3)]
    Reads(
        monkeypatch,
        heads,
        readable={"a-none": False, "b-seen": False, "d-seen": False},
        maintainer=True,
    )
    links = [_link(1, "a-none", "r", link_presence="off")]
    links += [_link(1, ns, "r") for ns in ("b-seen", "c-full", "d-seen")]
    got = await views_for_links("o", REPO_ID, links, per_pr=2)
    assert [(v["namespace"], v["presence_only"]) for v in got.by_pr[1]] == [
        ("b-seen", True),
        ("c-full", False),
    ]
    assert (got.hidden, got.left_out) == (1, {1: 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("maintainer", [False, True])
async def test_a_grant_that_could_not_be_verified_never_shows_the_run_whole(
    monkeypatch: pytest.MonkeyPatch, maintainer: bool
) -> None:
    """An unverified grant on the run's namespace counts as no: a maintainer sees the run
    as presence, anyone else nothing. Either way it is named in `degraded`, and the
    request, which asked for the pull request's runs, counts as the server's."""
    Reads(monkeypatch, [_head("closed", "r2")], readable={"closed": None}, maintainer=maintainer)
    request_work.begin()
    got = await views_for_links("o", REPO_ID, [_link(8, "closed", "r2")])
    if maintainer:
        assert [(v["run_id"], v["presence_only"]) for v in got.by_pr[8]] == [("r2", True)]
    else:
        assert (got.by_pr, got.hidden) == ({}, 1)
    assert any(d.startswith("identity: run_visibility_unverified") for d in degradations.current())
    assert fail_closed.answered_unverified()


@pytest.mark.asyncio
async def test_a_verified_refusal_does_not_mark_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Reads(monkeypatch, [_head("closed", "r2")], readable={"closed": False})
    request_work.begin()
    got = await views_for_links("o", REPO_ID, [_link(8, "closed", "r2")])
    assert (got.by_pr, got.hidden) == ({}, 1)
    assert not fail_closed.answered_unverified()


def test_a_linked_run_without_an_agent_serializes_without_the_key() -> None:
    run = LinkedRun.model_validate({"run_id": "r1", "namespace": "ns", "presence_only": True})
    assert "agent" not in run.model_dump(mode="json")
