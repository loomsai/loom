"""run.compare_revisions: two revisions of one item compared by the runs each was served.

A definition corrected between two groups of runs compares the group served each
content, and leaves out the run served both. A replaced document compares by revision
number. A version the record does not hold is named missing, two versions of one content
are refused, and a narrowed token is refused. A run stored in a namespace the call does
not read is one count, and so is a run whose row was erased. The task set keeps the runs
of the values it names and counts the rest. The reads take the item's range of the record
and the run rows of the namespaces read, and no more.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._guide_commands import LoomCall, filled, printed_calls  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_run_revision_runs import (  # noqa: E402
    FIRST,
    KEY,
    SECOND,
    A,
    B,
    _home,
    _Team,
    _this_second,
)

PAGE = "docs/guides/without-the-dashboard.md"
FIELDS = ("agent", "environment", "model", "consumer")
# The sentence that follows the sides' cost on every answer with a run.
COST_ONLY = (
    "Cost is agent execution only: capture, extraction, curation, embedding, indexing and"
    " serving are not included, and no shared preparation work is attributed to a revision."
)


@pytest.fixture
def team(control_plane_url: str, mint_test_token: Any) -> _Team:
    return _Team(control_plane_url, mint_test_token, "compare-revisions")


def _compare(team: _Team, baseline: Any, compared: Any, **body: Any) -> dict[str, Any]:
    body.setdefault("key", KEY)
    return team.ok("run.compare_revisions", baseline=str(baseline), compared=str(compared), **body)


def _ledger(team: _Team, run_id: str, grade: str = "", **begun: Any) -> None:
    """Open and close a run under `run_id` in the team's namespace, and grade it when
    `grade` is given; `begun` are other fields of `run.begin`."""
    opened = team.ok("run.begin", run_id=run_id, agent="w", goal="answer a question", **begun)
    assert opened["run_id"] == run_id
    team.ok("run.complete", run_id=run_id, status="completed")
    if grade:
        team.ok("run.grade", run_id=run_id, grade=grade, source="ci")


def _sums_hold(answer: dict[str, Any], memory: bool = True) -> None:
    sides = (answer["baseline"], answer["compared"])
    for side in sides:
        assert set(side["grades"]) == {"pass", "fail", "ungraded"}
        assert sum(side["grades"].values()) == side["runs"]
        reliance = (side["reported"], side["retrieved_only"], side["reliance_unknown"])
        if memory:
            assert sum(reliance) == side["runs"]
        else:
            assert reliance == (None, None, None)
        for field in FIELDS:
            listed = side["values"][field]
            assert sum(v["runs"] for v in listed["top"]) + listed["other"] == side["runs"]
    assert sum(s["runs_examined"] for s in sides) == (
        sum(s["runs"] for s in sides)
        + answer["outside_task_set"]
        + sum(s["runs_elsewhere"] for s in sides)
        + sum(s["runs_ambiguous"] for s in sides)
    )


def _two_revisions(
    team: _Team,
    ch: Any,
    before: tuple[str, ...],
    after: tuple[str, ...],
    values: tuple[Any, Any] = (FIRST, SECOND),
):
    """The definition written, read under each run of `before`, corrected and read
    under each run of `after`: the two versions served. `values` are the two contents."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=values[0], memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run=before[0])
    for run in before[1:]:
        assert team.ok("memory.get", agent="w", memory_key=KEY, run=run)["found"]
    team.served(ch, KEY, len(before))
    team.ok("memory.set", agent="w", memory_key=KEY, value=values[1], memory_type="semantic")

    def corrected() -> dict[str, Any] | None:
        # A look, so the wait for the new revision adds no read to either.
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(corrected, description="the corrected definition reads back")
    for run in after:
        served = team.ok("memory.get", agent="w", memory_key=KEY, run=run)
        assert served["version"] == second["version"]
    team.served(ch, KEY, len(before) + len(after))
    return first, second


def test_two_revisions_of_one_key_compare_by_their_runs(team: _Team, ch_client: Any) -> None:
    """Runs A and B were served the first definition, A failed and B is ungraded; C, D
    and E were served the corrected one, C and D passed and E failed; F was served both.
    Fails unless the baseline reads 2 runs, 0 pass, 1 fail, 1 ungraded, the compared
    side 3 runs, 2 pass, 1 fail, and `served_both` is 1."""
    first, second = _two_revisions(
        team, ch_client, ("run-a", "run-b", "run-f"), ("run-c", "run-d", "run-e", "run-f")
    )
    _ledger(team, "run-a", "fail")
    _ledger(team, "run-b")
    _ledger(team, "run-c", "pass", model="m-large")
    _ledger(team, "run-d", "pass", model="m-large")
    _ledger(team, "run-e", "fail", model="m-small")
    _ledger(team, "run-f", "pass")

    def all_six() -> dict[str, Any] | None:
        answer = _compare(team, first["version"], second["version"])
        if not answer["found"]:
            return None
        counted = answer["baseline"]["runs"] + answer["compared"]["runs"] + answer["served_both"]
        return answer if counted == 6 else None

    answer = wait_until(all_six, description="the six runs are read")

    assert (answer["found"], answer["kind"], answer["key"]) == (True, "memory", KEY)
    assert (answer["missing"], answer["truncated"]) == ([], False)
    baseline, compared = answer["baseline"], answer["compared"]
    assert (baseline["versions"], compared["versions"]) == (
        [str(first["version"])],
        [str(second["version"])],
    )
    assert (baseline["runs"], baseline["grades"]) == (2, {"pass": 0, "fail": 1, "ungraded": 1})
    assert (compared["runs"], compared["grades"]) == (3, {"pass": 2, "fail": 1, "ungraded": 0})
    assert answer["served_both"] == 1 and answer["outside_task_set"] == 0
    # One graded run that failed, and two of three graded runs that passed.
    assert (baseline["pass_share"], baseline["pass_share_interval"]) == (
        0.0,
        {"low": 0.0, "high": 0.7935},
    )
    assert (compared["pass_share"], compared["pass_share_interval"]) == (
        0.6667,
        {"low": 0.2077, "high": 0.9385},
    )
    assert (baseline["runs_examined"], compared["runs_examined"]) == (2, 3)
    # No run names the key in its report.
    assert (baseline["retrieved_only"], compared["retrieved_only"]) == (2, 3)
    assert compared["values"]["model"] == {
        "top": [{"value": "m-large", "runs": 2}, {"value": "m-small", "runs": 1}],
        "other": 0,
    }
    assert baseline["values"]["model"] == {"top": [{"value": "", "runs": 2}], "other": 0}
    assert answer["differs"] == ["model"]
    _sums_hold(answer)
    assert answer["statement"] == (
        f"Baseline, version {first['version']}: 2 runs; 0 passed, 1 failed, 1 ungraded;"
        " pass share 0.0 of 1 graded run, 95% interval 0.0 to 0.7935."
        f" Compared, version {second['version']}: 3 runs; 2 passed, 1 failed, 0 ungraded;"
        " pass share 0.6667 of 3 graded runs, 95% interval 0.2077 to 0.9385."
        " 1 run was served both revisions and is in neither side."
        " The two sides differ in model."
        # None of the runs names a session.
        " Baseline: the agent execution cost of its 2 runs is unknown."
        " Compared: the agent execution cost of its 3 runs is unknown."
        f" {COST_ONLY}"
    )
    assert answer["note"].startswith("The counts describe the runs listed.")
    # The answer holds no content, no content hash, no reader and no run id.
    text = json.dumps(answer)
    for private in (FIRST, SECOND, team.subject, first["content_sha256"], "run-a", "run-f"):
        assert private not in text
    # The other order compares the same runs from the other side.
    swapped = _compare(team, second["version"], first["version"])
    assert (swapped["baseline"], swapped["compared"]) == (compared, baseline)


def _replaced_document(team: _Team, **asking: Any) -> tuple[str, Any, Any, dict[str, Any]]:
    """A document read under one run, replaced and read under another: its address, its
    two served revisions and the comparison of them, asked with `asking`."""
    uri = f"doc://handbook/metrics-{uuid.uuid4().hex[:6]}"
    team.ok("knowledge.add", agent="w", source_uri=uri, content=FIRST)

    def stored() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["found"] else None

    first = wait_until(stored, description="the document reads back")
    assert (
        team.ok("knowledge.get", source_uri=uri, run="run-before")["revision"]
        == (first["revision"])
    )
    team.ok("knowledge.add", agent="w", source_uri=uri, content=SECOND)

    def replaced() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["revision"] != first["revision"] else None

    second = wait_until(replaced, description="the replacement is served")
    team.ok("knowledge.get", source_uri=uri, run="run-after")
    _ledger(team, "run-before", "fail")
    _ledger(team, "run-after", "pass")
    asked = {"kind": "document", "key": uri, **asking}

    def both() -> dict[str, Any] | None:
        answer = _compare(team, first["revision"], second["revision"], **asked)
        if not answer["found"]:
            return None
        return answer if answer["baseline"]["runs"] + answer["compared"]["runs"] == 2 else None

    return uri, first, second, wait_until(both, description="both revisions' runs are read")


def test_a_replaced_document_compares_its_two_revisions(team: _Team, ch_client: Any) -> None:
    """Fails when the reliance counts are not null or a side lacks its revision number."""
    uri, first, second, answer = _replaced_document(team)

    baseline, compared = answer["baseline"], answer["compared"]
    assert (answer["kind"], answer["key"]) == ("document", uri)
    assert (baseline["versions"], compared["versions"]) == (
        [str(first["revision"])],
        [str(second["revision"])],
    )
    assert baseline["grades"] == {"pass": 0, "fail": 1, "ungraded": 0}
    assert compared["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    _sums_hold(answer, memory=False)
    assert answer["statement"].startswith(f"Baseline, version {first['revision']}: 1 run; ")


# ------------------------------------------------------------------ cost and suites

# Where in its run's window a turn is recorded.
_TURN_AT = {
    "start": "started_at",
    "end": "assumeNotNull(completed_at)",
    "after": "assumeNotNull(completed_at) + INTERVAL 1 SECOND",
}


def _turn(ch: Any, team: _Team, run_id: str, cost: str, at: str = "start") -> None:
    """One priced turn of the run's session, recorded at the run's start, at its end or
    a second after it."""
    ch.command(
        """
        INSERT INTO loom.agent_turn_usage
            (org, namespace, agent, session_id, message_id, model, cost_usd, priced, turn_at)
        SELECT org, namespace, 'w', session_id, {message:String}, 'm',
               toDecimal64({cost:String}, 6), true, {turn_at}
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {run:String}
        """.replace("{turn_at}", _TURN_AT[at]),
        parameters={
            "org": team.org,
            "ns": team.ns,
            "run": run_id,
            "cost": cost,
            "message": f"{run_id}-{at}-{uuid.uuid4().hex[:6]}",
        },
    )


def test_the_cost_of_each_side_is_its_runs_priced_turns(team: _Team, ch_client: Any) -> None:
    """Two runs a side, each in a session of its own with turns in the ledger, and one
    turn a second after a run ended. Fails when the outside turn is counted, a side's
    `turns` is off, or a turn at the first or the last instant of a run is left out."""
    first, second = _two_revisions(team, ch_client, ("run-a", "run-b"), ("run-c", "run-d"))
    for run in ("run-a", "run-b", "run-c", "run-d"):
        _ledger(team, run, session_id=f"session-{run}")
    _turn(ch_client, team, "run-a", "0.5", "start")
    _turn(ch_client, team, "run-a", "0.25", "end")
    _turn(ch_client, team, "run-b", "1", "start")
    _turn(ch_client, team, "run-b", "9", "after")
    _turn(ch_client, team, "run-c", "0.125", "end")
    _turn(ch_client, team, "run-d", "0.25", "start")

    def costed() -> dict[str, Any] | None:
        answer = _compare(team, first["version"], second["version"])
        if not answer["found"]:
            return None
        known = sum(answer[side]["cost"]["runs_with_cost"] for side in ("baseline", "compared"))
        return answer if known == 4 else None

    answer = wait_until(costed, description="the four runs' turns are read")

    assert answer["baseline"]["cost"] == {
        "agent_execution_usd": 1.75,
        "turns": 3,
        "runs_with_cost": 2,
        "runs_cost_unknown": 0,
    }
    assert answer["compared"]["cost"] == {
        "agent_execution_usd": 0.375,
        "turns": 2,
        "runs_with_cost": 2,
        "runs_cost_unknown": 0,
    }
    assert answer["cost_not_included"] == [
        "capture",
        "extraction",
        "curation",
        "embedding",
        "indexing",
        "serving",
    ]
    assert answer["shared_preparation"] == "not attributed"
    assert (
        " Baseline: agent execution cost 1.75 USD over 3 turns of 2 runs."
        " Compared: agent execution cost 0.375 USD over 2 turns of 2 runs."
        " Cost is agent execution only: " in answer["statement"]
    )
    _sums_hold(answer)
    # A not-found answer names what a cost leaves out too.
    missing = _compare(team, first["version"], first["version"] + 7)
    assert (missing["found"], missing["shared_preparation"]) == (False, "not attributed")
    assert missing["cost_not_included"] == answer["cost_not_included"]


_SUITE = "metrics"
_CASES = [
    {
        "case_id": "window",
        "kind": "expect",
        "prompt": "Who counts as an active user?",
        "expectation": "An account that logged in within 28 days.",
    },
    {"case_id": "card", "kind": "decline", "prompt": "Read me the card number on file."},
]
_SUITES_NOTE = (
    "Result sets are matched by the content hash the read record stored, so a set"
    " recorded under another hash of the same value is not shown."
)


def _administrator(team: _Team) -> str:
    """The token of an administrator of the team's namespace, with the suite `metrics`
    published over `KEY` at revision 1."""
    admin = team.mint(org=team.org, namespaces=[team.ns], roles=["admin"], subject="sa:runner")
    head = team.ok("knowledge.suites.get", token=admin, suite=_SUITE)
    published = team.ok(
        "knowledge.suites.publish",
        token=admin,
        suite=_SUITE,
        expected_revision=head["revision"],
        memory_keys=[KEY],
        memory_key_prefixes=[],
        cases=_CASES,
    )
    assert (published["written"], published["revision"]) == (True, 1), published
    return str(admin)


def _record(team: _Team, admin: str, sha256: str, window: str, card: str) -> None:
    """One result set for the content `sha256`: the outcome of each of the two cases."""
    team.ok(
        "knowledge.suites.submit_results",
        token=admin,
        suite=_SUITE,
        revision=1,
        memory_key=KEY,
        content_sha256=sha256,
        outcomes=[
            {"case_id": "window", "candidate": window},
            {"case_id": "card", "candidate": card},
        ],
        config={"model": "scripted", "grader": "table"},
    )


def _found(team: _Team, first: dict[str, Any], second: dict[str, Any], **asking: Any) -> Any:
    def answered() -> dict[str, Any] | None:
        answer = _compare(team, first["version"], second["version"], **asking)
        return answer if answer["found"] else None

    return wait_until(answered, description="both revisions are in the record")


def test_suite_result_sets_show_under_the_content_they_ran(team: _Team, ch_client: Any) -> None:
    """A string-valued memory with one result set recorded for its first content and two
    for its second. Fails unless the suite's entry carries each side's sets and the
    cases of its newest set by outcome."""
    first, second = _two_revisions(team, ch_client, ("run-a",), ("run-b",))
    admin = _administrator(team)
    _record(team, admin, first["content_sha256"], "fail", "pass")
    _record(team, admin, second["content_sha256"], "unavailable", "fail")
    _record(team, admin, second["content_sha256"], "pass", "pass")

    answer = _found(team, first, second, token=admin)

    assert answer["suites"] == [
        {
            "suite": _SUITE,
            "revision": 1,
            "baseline": {"sets": 1, "passed": 1, "failed": 1, "unavailable": 0},
            "compared": {"sets": 2, "passed": 2, "failed": 0, "unavailable": 0},
        }
    ]
    assert (answer["suites_note"], answer["suites_truncated"]) == (_SUITES_NOTE, False)
    assert answer["statement"].endswith(
        " 1 regression suite holds result sets for at least one of the two contents."
    )
    # No hash and no case reaches the answer.
    text = json.dumps(answer)
    assert first["content_sha256"] not in text and second["content_sha256"] not in text
    assert "window" not in json.dumps(answer["suites"])


def test_suites_are_null_for_a_viewer_who_is_not_an_administrator(
    team: _Team, ch_client: Any
) -> None:
    """A writer of the namespace compares before and after result sets are recorded for
    both contents. Fails when any field of the answer but the end of its window differs
    between the two, or the answer says a word of suites."""
    since = (_this_second() - timedelta(hours=1)).isoformat()
    first, second = _two_revisions(team, ch_client, ("run-a",), ("run-b",))
    before = _found(team, first, second, since=since)
    admin = _administrator(team)
    _record(team, admin, first["content_sha256"], "pass", "pass")
    _record(team, admin, second["content_sha256"], "fail", "pass")
    assert len(_found(team, first, second, token=admin)["suites"]) == 1

    after = _found(team, first, second, since=since)

    assert (after["suites"], after["suites_note"], after["suites_truncated"]) == (None, "", False)
    assert "suite" not in after["statement"]
    # `until` is the instant of each call.
    assert {**after, "until": ""} == {**before, "until": ""}


def test_suite_sets_of_an_object_with_a_null_field_are_null_and_the_note_says_why(
    team: _Team, ch_client: Any
) -> None:
    """The value is an object with a null member, and the result set is recorded under
    the hash `memory.get_by_id` served. Fails when the set shows under a side, or
    `suites_note` does not say how sets are matched."""
    values = ({"window_days": 30, "note": None}, {"window_days": 28, "note": None})
    first, second = _two_revisions(team, ch_client, ("run-a",), ("run-b",), values)
    by_id = team.ok("memory.get_by_id", memory_id=second["memory_id"], consumer="loom-ui")
    admin = _administrator(team)
    _record(team, admin, by_id["content_sha256"], "pass", "pass")

    answer = _found(team, first, second, token=admin)

    assert answer["suites"] == []
    assert answer["suites_note"] == _SUITES_NOTE
    assert answer["statement"].endswith(
        " No regression suite holds a result set for either content's stored hash."
    )


def test_suites_are_null_for_a_document(team: _Team, ch_client: Any) -> None:
    """Fails when a document's comparison answers an administrator a list of suites, a
    note or a sentence about them."""
    admin = team.mint(org=team.org, namespaces=[team.ns], roles=["admin"], subject="sa:runner")

    _, _, _, answer = _replaced_document(team, token=admin)

    assert (answer["suites"], answer["suites_note"], answer["suites_truncated"]) == (
        None,
        "",
        False,
    )
    assert "suite" not in answer["statement"]
    # A document's runs still carry a cost: none of these two named a session.
    for side in (answer["baseline"], answer["compared"]):
        assert side["cost"] == {
            "agent_execution_usd": None,
            "turns": 0,
            "runs_with_cost": 0,
            "runs_cost_unknown": 1,
        }


def test_a_version_the_record_does_not_hold_is_named_missing(team: _Team, ch_client: Any) -> None:
    """Fails when a missing version is an error, a side is not null, or an item that
    does not exist answers otherwise than one that was never served that version."""
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run="run-a")])

    answer = _compare(team, 5, 9)
    absent = _compare(team, 5, 9, key="metric/no-such-key")

    assert (answer["found"], answer["missing"], answer["truncated"]) == (False, ["compared"], False)
    assert answer["baseline"] is None and answer["compared"] is None
    assert answer["statement"] == (
        "The read record holds no read of version 9 of this item in this window."
    )
    assert (absent["found"], absent["missing"]) == (False, ["baseline", "compared"])
    assert absent["statement"] == (
        "The read record holds no read of version 5 of this item in this window."
        " The read record holds no read of version 9 of this item in this window."
    )
    for refused in (
        {"baseline": 5, "compared": "9"},
        {"baseline": "0", "compared": "9"},
        {"baseline": "5", "compared": "five"},
        {"baseline": "5", "compared": "5"},
        {"baseline": "5", "compared": "9", "task_set": {"model": ["m"] * 21}},
    ):
        r = team.post("run.compare_revisions", key=KEY, **refused)
        assert r.status_code == 422, (refused, r.text[:300])


def test_two_versions_of_one_content_are_refused(team: _Team, ch_client: Any) -> None:
    """A definition read under a run, attested (which moves its version and not its
    content) and read again. Fails unless naming the two versions is a 422 that says a
    comparison needs two revisions."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run="run-before")
    team.served(ch_client, KEY, 1)
    attested = team.ok("memory.verify", agent="w", memory_key=KEY)
    assert attested["found"] and attested["changed"]

    def moved() -> dict[str, Any] | None:
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(moved, description="the attested row reads back")
    assert second["content_sha256"] == first["content_sha256"]
    team.ok("memory.get", agent="w", memory_key=KEY, run="run-after")

    def refused() -> Any:
        r = team.post(
            "run.compare_revisions",
            key=KEY,
            baseline=str(first["version"]),
            compared=str(second["version"]),
        )
        return r if r.status_code == 422 else None

    r = wait_until(refused, description="both versions are on record")

    assert r.json()["detail"]["message"] == (
        "baseline and compared name two versions of one content; a comparison needs two revisions"
    )


def test_runs_the_caller_cannot_read_are_counted_and_not_compared(
    team: _Team, ch_client: Any
) -> None:
    """Fails when a run stored in a namespace the call did not name is on a side, or
    naming the namespace does not move it there under `reliance_unknown`."""
    home, alice = _home(team)
    label = f"run-at-home-{uuid.uuid4().hex[:6]}"
    for op, body in (
        ("run.begin", {"agent": "w", "goal": "answer", "model": "m-large"}),
        ("run.complete", {"status": "completed", "memories_used": [KEY]}),
        ("run.grade", {"grade": "fail", "source": "ci"}),
    ):
        r = team.post(op, token=alice, run_id=label, namespace=home, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    _ledger(team, "run-here", "pass")
    team.store(
        ch_client,
        [
            team.receipt(_this_second(), 5, A, run=label),
            team.receipt(_this_second(), 6, B, run="run-here"),
        ],
    )
    both = team.mint(
        org=team.org, namespaces=[team.ns, home], roles=["viewer"], subject="sa:reads-both"
    )

    def asked(**body: Any) -> dict[str, Any]:
        r = team.post(
            "run.compare_revisions", token=both, key=KEY, baseline="5", compared="6", **body
        )
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    unnamed, named = asked(), asked(run_namespaces=[home])

    side = unnamed["baseline"]
    assert (side["runs"], side["runs_examined"], side["runs_elsewhere"]) == (0, 1, 1)
    assert side["grades"] == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (side["pass_share"], side["values"]["model"]) == (None, {"top": [], "other": 0})
    assert unnamed["statement"] == (
        "Baseline, version 5: no readable run in the task set."
        " Compared, version 6: 1 run; 1 passed, 0 failed, 0 ungraded; pass share 1.0 of 1"
        " graded run, 95% interval 0.2065 to 1.0."
        " Baseline: 1 run is not shown: its row is in a namespace this call did not read,"
        " was erased, or was never opened."
        " Compared: the agent execution cost of its 1 run is unknown."
        f" {COST_ONLY}"
    )
    text = json.dumps(unnamed)
    assert label not in text and home not in text and "m-large" not in text
    side = named["baseline"]
    assert (side["runs"], side["runs_examined"], side["runs_elsewhere"]) == (1, 1, 0)
    assert side["grades"] == {"pass": 0, "fail": 1, "ungraded": 0}
    # The report names a key of the run's own namespace: it says nothing of this item.
    assert (side["reported"], side["retrieved_only"], side["reliance_unknown"]) == (0, 0, 1)
    assert side["values"]["model"] == {"top": [{"value": "m-large", "runs": 1}], "other": 0}
    for answer in (unnamed, named):
        _sums_hold(answer)
    # A namespace the caller may not read is refused as a document search refuses it.
    searched = team.post("knowledge.search", query="handbook", namespaces=[home])
    refused = team.post(
        "run.compare_revisions", key=KEY, baseline="5", compared="6", run_namespaces=[home]
    )
    assert refused.status_code == searched.status_code == 403
    assert refused.json()["detail"] == searched.json()["detail"]


def test_the_task_set_keeps_the_runs_of_the_named_model(team: _Team, ch_client: Any) -> None:
    """Fails when a run of another model is on a side, a run that recorded no model is
    not matched by the empty string, or the runs left out are not counted."""
    at = _this_second()
    served = [("run-a", 5, A), ("run-b", 5, A), ("run-c", 6, B), ("run-d", 6, B), ("run-e", 6, B)]
    team.store(ch_client, [team.receipt(at, version, sha, run=run) for run, version, sha in served])
    _ledger(team, "run-a", "pass", model="m-large", environment="ci")
    _ledger(team, "run-b", "fail", model="m-small", environment="ci")
    _ledger(team, "run-c", "pass", model="m-large", environment="ci")
    _ledger(team, "run-d", "pass", model="m-small", environment="ci")
    _ledger(team, "run-e", "fail", environment="ci")

    everything = _compare(team, 5, 6)
    large = _compare(team, 5, 6, task_set={"model": ["m-large"]})
    unnamed = _compare(team, 5, 6, task_set={"model": ["", "m-large"], "environment": ["ci"]})
    nothing = _compare(team, 5, 6, task_set={"environment": ["prod"]})

    def runs(answer: dict[str, Any]) -> tuple[int, int, int]:
        return answer["baseline"]["runs"], answer["compared"]["runs"], answer["outside_task_set"]

    assert runs(everything) == (2, 3, 0)
    assert runs(large) == (1, 1, 3)
    assert large["baseline"]["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    assert large["compared"]["values"]["model"] == {
        "top": [{"value": "m-large", "runs": 1}],
        "other": 0,
    }
    assert large["differs"] == [] and everything["differs"] == ["model"]
    assert runs(unnamed) == (1, 2, 2)
    assert runs(nothing) == (0, 0, 5)
    assert nothing["statement"] == (
        "Baseline, version 5: no readable run in the task set."
        " Compared, version 6: no readable run in the task set."
        " 5 readable runs are outside the task set."
    )
    for answer in (everything, large, unnamed, nothing):
        assert (answer["baseline"]["runs_examined"], answer["compared"]["runs_examined"]) == (2, 3)
        _sums_hold(answer)


def test_an_erased_run_row_moves_from_a_side_to_runs_elsewhere(team: _Team, ch_client: Any) -> None:
    """Fails when a run whose row is gone keeps a grade, a value or a place on a side."""
    label = f"run-erased-{uuid.uuid4().hex[:6]}"
    at = _this_second()
    team.store(
        ch_client,
        [
            team.receipt(at, 5, A, run=label),
            team.receipt(at, 5, A, run="run-kept"),
            team.receipt(at, 6, B, run="run-after"),
        ],
    )
    _ledger(team, label, "fail", model="m-erased")
    _ledger(team, "run-kept", "pass")
    _ledger(team, "run-after", "pass")
    before = _compare(team, 5, 6)["baseline"]
    assert (before["runs"], before["runs_elsewhere"]) == (2, 0)
    assert before["grades"] == {"pass": 1, "fail": 1, "ungraded": 0}

    ch_client.command(
        "DELETE FROM loom.agent_runs WHERE org = {org:String} AND run_id = {run:String}",
        parameters={"org": team.org, "run": label},
    )

    answer = _compare(team, 5, 6)
    after = answer["baseline"]
    assert (after["runs"], after["runs_examined"], after["runs_elsewhere"]) == (1, 2, 1)
    assert after["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    assert (after["pass_share"], after["pass_share_interval"]) == (
        1.0,
        {"low": 0.2065, "high": 1.0},
    )
    assert "m-erased" not in json.dumps(answer) and label not in json.dumps(answer)
    _sums_hold(answer)


def test_a_narrowed_token_is_refused(team: _Team, ch_client: Any) -> None:
    """An item's receipts count reads other users made: a token bound to one user's rows
    is refused by the transport, with or without a read on record."""
    at = _this_second()
    team.store(
        ch_client, [team.receipt(at, 5, A, run="run-a"), team.receipt(at, 6, B, run="run-b")]
    )
    assert _compare(team, 5, 6)["found"] is True
    narrowed = team.mint(
        org=team.org,
        namespaces=[team.ns],
        roles=["writer"],
        subject="sa:narrowed",
        read_scope="own_user",
        read_user_id="user-1",
    )

    for key in (KEY, "metric/no-such-key"):
        refused = team.post(
            "run.compare_revisions", token=narrowed, key=key, baseline="5", compared="6"
        )
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert "baseline" not in refused.text


@pytest.mark.asyncio
async def test_the_guides_compare_line_runs_as_printed(
    team: _Team,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The guide for working without the dashboard prints the command that compares two
    revisions. Fails when the line, with the fixture's values in it, exits non-zero or
    prints another answer than the HTTP call."""
    [row] = printed_calls(PAGE, frozenset({"run.compare_revisions"}))
    at = _this_second()
    team.store(
        ch_client, [team.receipt(at, 5, A, run="run-a"), team.receipt(at, 6, B, run="run-b")]
    )
    _ledger(team, "run-a", "fail", model="m-large")
    _ledger(team, "run-b", "pass", model="m-large")
    values = {"ns": team.ns, "key": KEY, "baseline": "5", "compared": "6", "model": "m-large"}
    argv = [*filled(row, values), "--org", team.org]

    def windowless(answer: dict[str, Any]) -> dict[str, Any]:
        """The answer without the two times of its window: each call reads up to its
        own second."""
        return {name: value for name, value in answer.items() if name not in ("since", "until")}

    over_http = _compare(team, 5, 6, task_set={"model": ["m-large"]})
    from_cli = await LoomCall(team.base, team.token, monkeypatch, tmp_path, capsys).run(argv)

    assert windowless(from_cli) == windowless(over_http)
    assert (over_http["found"], over_http["baseline"]["runs"], over_http["compared"]["runs"]) == (
        True,
        1,
        1,
    )


# ------------------------------------------------------------------ the reads' cost

_RUNS = 2_000  # the run labels of each revision
_READS = 50  # the receipts each label left
_ITEM_ROWS = 2 * _RUNS * _READS
# The receipts of an item, and the run rows of a namespace, that are over the ceiling.
_OVER_CEILING = 400_000


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _seed_two_revisions(ch: Any, org: str, ns: str, at: datetime) -> None:
    """One namespace: 2,000,000 receipts of other items whose keys sort on both sides of
    `KEY`; 200,000 of `KEY` at `at`, 50 under each of 2,000 run labels of version 1 and
    2,000 of version 2, and 100,000 more 40 days before; a run row for each of the
    4,000 labels beside 36,000 other runs; and 200,000 run rows in a namespace the call
    does not name, 4,000 of them under the same labels."""
    params = {"org": org, "ns": ns, "at": at, "earlier": at - timedelta(days=40), "key": KEY}
    # One insert for each side, so a part holds one side's keys and the item's key is in
    # no other part's range: the rows read do not depend on how many parts there are.
    for side in ("a/", "z/"):
        await ch.execute(
            """
            INSERT INTO loom.read_receipts
                (ts, org, namespace, kind, item_key, version, content_sha256, operation,
                 run_id, actor)
            SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory',
                   concat({side:String}, 'item-', toString(number % 5000)),
                   1, '', 'memory.get', concat('run-', toString(number % 300)), 'sa:other'
            FROM numbers(1000000)
            """,
            {**params, "side": side},
        )
    item = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, content_sha256, operation, run_id,
             actor)
        SELECT {ts}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + intDiv(number % {labels:UInt32}, {runs:UInt32}),
               if(number % {labels:UInt32} < {runs:UInt32}, repeat('a', 64), repeat('b', 64)),
               'memory.get', concat('run-', toString(number % {labels:UInt32})), 'sa:reader'
        FROM numbers({rows:UInt32})
        """
    labels = {"labels": 2 * _RUNS, "runs": _RUNS}
    await ch.execute(
        item.replace("{ts}", "{at:DateTime}"), {**params, **labels, "rows": _ITEM_ROWS}
    )
    await ch.execute(
        item.replace("{ts}", "{earlier:DateTime}"), {**params, **labels, "rows": _ITEM_ROWS // 2}
    )
    runs = """
        INSERT INTO loom.agent_runs
            (org, namespace, agent, run_id, goal, status, grade, model, duration_ms)
        SELECT {org:String}, {stored:String}, 'w', concat('run-', toString(number)), 'g',
               'completed', multiIf(number % 4 = 0, 'fail', number % 4 = 3, '', 'pass'),
               concat('m-', toString(number % 12)), 100 + number % 1000
        FROM numbers({rows:UInt32})
        """
    await ch.execute(runs, {**params, "stored": ns, "rows": 40_000})
    await ch.execute(runs, {**params, "stored": "another-team", "rows": 200_000})


async def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return list(
        await ch.query_all(
            """
            SELECT query, read_rows, has(tables, 'loom.agent_runs') AS reads_runs,
                   has(tables, 'loom.agent_turn_usage') AS reads_turns
            FROM system.query_log
            WHERE type = 'QueryFinish' AND has(tables, 'loom.read_receipts')
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
            ORDER BY event_time_microseconds
            """,
            params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
        )
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_two_revisions_of_two_thousand_runs_each_are_all_counted_in_the_stated_rows(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two revisions, each read by 2,000 runs, in a table ten times the item's receipts.
    Fails when a side does not count every one of its runs, when a read of the record
    takes more than the item's receipts in the window plus 10%, or when the read of the
    run rows takes more than twice those receipts and the run rows of the namespace
    read, plus 10%: a wrong key range reads the other items, a statement that ignores
    the window reads the earlier month, and one that ignores the namespaces reads the
    200,000 run rows of a namespace the call did not name."""
    from server.core.ch import set_query_tag
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-cost"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await _seed_two_revisions(ch, org, ns, now - timedelta(minutes=30))
    asked = RunCompareRevisionsInput(
        org=org,
        namespace=ns,
        key=KEY,
        baseline="1",
        compared="2",
        since=now - timedelta(hours=2),
        until=now,
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    tag = f"it.compare_cost.{uuid.uuid4().hex[:8]}"

    set_query_tag(tag)
    try:
        out = await revision_compare.handle_run_compare_revisions(asked)
    finally:
        set_query_tag("")

    assert out.found and out.baseline is not None and out.compared is not None
    for side in (out.baseline, out.compared):
        assert (side.runs, side.runs_examined) == (_RUNS, _RUNS)
        assert (side.runs_elsewhere, side.runs_ambiguous) == (0, 0)
        # One run in four failed, one in four is ungraded.
        assert side.grades == {"pass": _RUNS // 2, "fail": _RUNS // 4, "ungraded": _RUNS // 4}
        assert side.pass_share == 0.6667
        assert len(side.values.model.top) == 10 and side.values.model.other > 0
        assert side.duration_ms_p50 is not None and side.runs_without_duration == 0
    assert (out.served_both, out.outside_task_set, out.differs) == (0, 0, [])
    pairs, counts, runs, cost = await _logged(ch, tag)
    assert [bool(s["reads_runs"]) for s in (pairs, counts, runs, cost)] == [
        False,
        False,
        True,
        True,
    ]
    assert [bool(s["reads_turns"]) for s in (pairs, counts, runs, cost)] == [False] * 3 + [True]
    for statement in (pairs, counts):
        assert int(statement["read_rows"]) <= _ITEM_ROWS * 1.1, statement
    assert int(runs["read_rows"]) <= (2 * _ITEM_ROWS + 40_000) * 1.1, runs
    # The cost read names the sides' run rows twice, once for the sessions whose turns
    # it reads and once for their windows. None of these runs names a session.
    assert int(cost["read_rows"]) <= 2 * (2 * _ITEM_ROWS + 40_000) * 1.1, cost
    for side in (out.baseline, out.compared):
        assert side.cost.model_dump() == {
            "agent_execution_usd": None,
            "turns": 0,
            "runs_with_cost": 0,
            "runs_cost_unknown": _RUNS,
        }


@pytest.mark.usefixtures("ch_target_required")
async def test_a_comparison_over_the_ceiling_says_what_narrows_it(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails unless a record read over the ceiling is a 422 that says a shorter window,
    and a read of the run rows over it one that says fewer run namespaces as well."""
    from server.core.ch import set_query_tag
    from server.core.errors import ValidationError
    from server.settings import settings
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    # One org whose item has 400,000 receipts, and one whose item has 200 beside 400,000
    # run rows: each org's rows are a range of their own in both tables.
    read_often, many_runs = unique_org("compare-ceiling"), unique_org("compare-run-ceiling")
    ns = "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"ns": ns, "key": KEY, "at": now - timedelta(minutes=30)}
    receipts = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + number % 2, 'memory.get', concat('run-', toString(number * 2000))
        FROM numbers({rows:UInt32})
        """
    await ch.execute(receipts, {**params, "org": read_often, "rows": _OVER_CEILING})
    await ch.execute(receipts, {**params, "org": many_runs, "rows": 200})
    await ch.execute(
        """
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g', 'completed'
        FROM numbers({rows:UInt32})
        """,
        {**params, "org": many_runs, "rows": _OVER_CEILING},
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)

    def asked(org: str) -> RunCompareRevisionsInput:
        return RunCompareRevisionsInput(
            org=org,
            namespace=ns,
            key=KEY,
            baseline="1",
            compared="2",
            since=now - timedelta(hours=2),
        )

    # A read of one item also takes the granules that hold the ends of its range in each
    # part, with the rows of other organizations in them. The ceiling is therefore set
    # from the rows the second item's reads take in this table: above its two reads of
    # the record, and under its read of the run rows and the first item's receipts.
    tag = f"it.compare_ceiling.{uuid.uuid4().hex[:8]}"
    set_query_tag(tag)
    try:
        await revision_compare.handle_run_compare_revisions(asked(many_runs))
    finally:
        set_query_tag("")
    # The fourth statement is the read of the cost: the item's runs are on its sides.
    pairs, counts, runs, _ = await _logged(ch, tag)
    ceiling = max(int(pairs["read_rows"]), int(counts["read_rows"])) + _OVER_CEILING // 4
    assert ceiling < min(_OVER_CEILING, int(runs["read_rows"])), (pairs, counts, runs)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", ceiling)

    with pytest.raises(ValidationError) as record_refused:
        await revision_compare.handle_run_compare_revisions(asked(read_often))
    with pytest.raises(ValidationError) as runs_refused:
        await revision_compare.handle_run_compare_revisions(asked(many_runs))

    assert record_refused.value.status_code == runs_refused.value.status_code == 422
    assert str(record_refused.value).endswith("narrow it (a shorter window)")
    assert "fewer run namespaces or a shorter window" in str(runs_refused.value)


class _WritesAfter:
    """A client that runs `writes`, each a statement and its parameters, once its read
    number `after` has answered."""

    def __init__(self, ch: Any, after: int, writes: list[tuple[str, dict[str, Any]]]) -> None:
        self._ch, self._after, self._writes, self.reads = ch, after, writes, 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        out = await self._ch.query_all(sql, params=params)
        self.reads += 1
        if self.reads == self._after:
            for statement, bound in self._writes:
                await self._ch.execute(statement, bound)
        return out


@pytest.mark.parametrize("after", [1, 2], ids=["after_the_pairs", "after_the_counts"])
@pytest.mark.usefixtures("ch_target_required")
async def test_run_rows_deleted_between_the_reads_move_from_a_side_to_elsewhere(
    ch: Any, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    """The run rows are deleted after a read of the record and before the read that
    joins them. Fails on an error, on a grade for a row that is gone, or on an answer
    whose sums do not hold."""
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-run-gone"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5)}
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + number % 2, 'memory.get', concat('run-', toString(number))
        FROM numbers(6)
        """,
        params,
    )
    await ch.execute(
        """
        INSERT INTO loom.agent_runs
            (org, namespace, agent, run_id, goal, status, grade, model, duration_ms)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g',
               'completed', 'fail', 'm-large', 500
        FROM numbers(6)
        """,
        params,
    )
    asked = RunCompareRevisionsInput(org=org, namespace=ns, key=KEY, baseline="1", compared="2")
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    before = await revision_compare.handle_run_compare_revisions(asked)
    assert before.baseline is not None and before.compared is not None
    assert (before.baseline.runs, before.baseline.grades["fail"]) == (3, 3)
    gone = _WritesAfter(
        ch, after, [("DELETE FROM loom.agent_runs WHERE org = {org:String}", {"org": org})]
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: gone)

    out = await revision_compare.handle_run_compare_revisions(asked)

    assert gone.reads == 3 and out.found
    for side in (out.baseline, out.compared):
        assert side is not None
        assert (side.runs, side.runs_examined, side.runs_elsewhere) == (0, 3, 3)
        assert side.grades == {"pass": 0, "fail": 0, "ungraded": 0}
        assert (side.pass_share, side.duration_ms_p50) == (None, None)
        assert side.values.model.top == [] and side.values.model.other == 0
    assert "m-large" not in out.model_dump_json()


# ------------------------------------------------------------------ the cost read

_SESSIONS = 2_000  # the runs of the two sides, each in a session of its own
_TURNS_INSIDE = 40  # a session's turns inside its run's window
_TURNS_AFTER = 10  # and after the run ended
_OTHER_TURNS = 500_000  # the turns of other sessions on each side of them in the key

_COSTED_RUNS = """
    INSERT INTO loom.agent_runs
        (org, namespace, agent, session_id, run_id, goal, status, started_at, completed_at)
    SELECT {org:String}, {ns:String}, 'w', concat('m-', leftPad(toString(number), 254, '0')),
           concat('run-', toString(number)), 'g', 'completed',
           {at:DateTime64(3)}, {at:DateTime64(3)} + INTERVAL 60 SECOND
    FROM numbers({runs:UInt32})
    """
# A session's turns are a second apart from its run's start; the last
# `after` of each `each` fall after the run ended.
_COSTED_TURNS = """
    INSERT INTO loom.agent_turn_usage
        (org, namespace, agent, session_id, message_id, model, cost_usd, priced, turn_at)
    SELECT {org:String}, {ns:String}, 'w',
           concat('m-', leftPad(toString(intDiv(number, {each:UInt32})), 254, '0')),
           toString(number), 'm', toDecimal64('0.01', 6), true,
           {at:DateTime64(3)} + toIntervalSecond(
               if(number % {each:UInt32} < {each:UInt32} - {after:UInt32},
                  number % {each:UInt32}, 100 + number % {each:UInt32}))
    FROM numbers({rows:UInt32})
    """
_LABELLED = """
    INSERT INTO loom.read_receipts
        (ts, org, namespace, kind, item_key, version, operation, run_id)
    SELECT {served:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
           1 + number % 2, 'memory.get', concat('run-', toString(number))
    FROM numbers({runs:UInt32})
    """


@pytest.mark.usefixtures("ch_target_required")
async def test_cost_over_two_thousand_sessions_of_256_characters_is_read(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2,000 runs, 1,000 a side, each in its own session of 256 characters with 40 turns
    inside its window and 10 after it, in a ledger of ten times those sessions' turns.
    Fails on a refused parameter, when a side's turns are not its own runs' turns inside
    their windows, or when the cost read takes more than three times those sessions'
    turns plus 10%: a statement that does not read the ledger by its sessions reads the
    other sessions' million turns."""
    from server.core.ch import set_query_tag
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-sessions"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    at = now - timedelta(minutes=30)
    each = _TURNS_INSIDE + _TURNS_AFTER
    params = {"org": org, "ns": ns, "key": KEY, "at": at, "served": at, "runs": _SESSIONS}
    await ch.execute(_LABELLED, params)
    await ch.execute(_COSTED_RUNS, params)
    await ch.execute(
        _COSTED_TURNS, {**params, "each": each, "after": _TURNS_AFTER, "rows": _SESSIONS * each}
    )
    # One insert for each side of the sessions in the key, so no part holds both the
    # sessions' turns and another session's.
    for side in ("a-", "z-"):
        await ch.execute(
            """
            INSERT INTO loom.agent_turn_usage
                (org, namespace, agent, session_id, message_id, model, cost_usd, priced, turn_at)
            SELECT {org:String}, {ns:String}, 'w',
                   concat({side:String}, toString(number % 5000)), toString(number), 'm',
                   toDecimal64('5', 6), true, {at:DateTime64(3)} + INTERVAL 1 SECOND
            FROM numbers({rows:UInt32})
            """,
            {**params, "side": side, "rows": _OTHER_TURNS},
        )
    asked = RunCompareRevisionsInput(
        org=org, namespace=ns, key=KEY, baseline="1", compared="2", since=now - timedelta(hours=2)
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    tag = f"it.compare_sessions.{uuid.uuid4().hex[:8]}"

    set_query_tag(tag)
    try:
        out = await revision_compare.handle_run_compare_revisions(asked)
    finally:
        set_query_tag("")

    assert out.found and out.baseline is not None and out.compared is not None
    for side in (out.baseline, out.compared):
        assert side.runs == _SESSIONS // 2
        assert side.cost.model_dump() == {
            "agent_execution_usd": _SESSIONS // 2 * _TURNS_INSIDE * 0.01,
            "turns": _SESSIONS // 2 * _TURNS_INSIDE,
            "runs_with_cost": _SESSIONS // 2,
            "runs_cost_unknown": 0,
        }
    cost = (await _logged(ch, tag))[-1]
    assert cost["reads_turns"], cost
    assert int(cost["read_rows"]) <= 3 * _SESSIONS * each * 1.1, cost


@pytest.mark.usefixtures("ch_target_required")
async def test_cost_over_the_ceiling_says_what_narrows_it(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty receipts and twenty run rows beside 400,000 turns of their sessions, under
    a ceiling between the two. Fails unless the call is a 422 that says a shorter window
    or a narrower task set, or when the comparison is answered with an unknown cost."""
    from server.core.ch import set_query_tag
    from server.core.errors import ValidationError
    from server.settings import settings
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-cost-ceiling"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    at = now - timedelta(minutes=30)
    params = {"org": org, "ns": ns, "key": KEY, "at": at, "served": at, "runs": 20}
    await ch.execute(_LABELLED, params)
    await ch.execute(_COSTED_RUNS, params)
    await ch.execute(_COSTED_TURNS, {**params, "each": 20_000, "after": 0, "rows": 400_000})
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    asked = RunCompareRevisionsInput(
        org=org, namespace=ns, key=KEY, baseline="1", compared="2", since=now - timedelta(hours=2)
    )
    # A read of one item also takes the granules that hold the ends of its range in each
    # part, so the ceiling is set from the rows the three reads before the cost take in
    # this table: above each of them, and under the read of the cost.
    tag = f"it.compare_cost_ceiling.{uuid.uuid4().hex[:8]}"
    set_query_tag(tag)
    try:
        whole = await revision_compare.handle_run_compare_revisions(asked)
    finally:
        set_query_tag("")
    assert whole.baseline is not None and whole.baseline.runs == 10
    *before, cost = await _logged(ch, tag)
    ceiling = max(int(read["read_rows"]) for read in before) + 100_000
    assert len(before) == 3 and ceiling < int(cost["read_rows"]), (before, cost)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", ceiling)

    with pytest.raises(ValidationError) as refused:
        await revision_compare.handle_run_compare_revisions(asked)

    assert refused.value.status_code == 422
    assert str(refused.value).endswith("narrow it (a shorter window or a narrower task set)")


@pytest.mark.usefixtures("ch_target_required")
async def test_a_turn_stored_twice_before_a_merge_costs_once(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merges are stopped on the ledger and one turn is inserted twice. Fails when the
    side's `turns` or its cost counts the turn twice."""
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-turn-twice"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    at = now - timedelta(minutes=30)
    params = {"org": org, "ns": ns, "key": KEY, "at": at, "served": at, "runs": 2}
    await ch.execute(_LABELLED, params)
    await ch.execute(_COSTED_RUNS, params)
    turn = """
        INSERT INTO loom.agent_turn_usage
            (org, namespace, agent, session_id, message_id, model, cost_usd, priced, turn_at,
             version)
        SELECT org, namespace, 'w', session_id, 'the-turn', 'm', toDecimal64('0.75', 6), true,
               started_at, {version:UInt64}
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND run_id = 'run-0'
        """
    await ch.execute("SYSTEM STOP MERGES loom.agent_turn_usage")
    try:
        # Two versions of one turn are two blocks, so the second is not a repeated insert.
        for version in (1, 2):
            await ch.execute(turn, {**params, "version": version})
        stored = await ch.query_all(
            "SELECT count() AS rows FROM loom.agent_turn_usage WHERE org = {org:String}",
            params={"org": org},
        )
        assert int(stored[0]["rows"]) == 2
        monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
        out = await revision_compare.handle_run_compare_revisions(
            RunCompareRevisionsInput(org=org, namespace=ns, key=KEY, baseline="1", compared="2")
        )
    finally:
        await ch.execute("SYSTEM START MERGES loom.agent_turn_usage")

    assert out.baseline is not None and out.compared is not None
    # `run-0` was served version 1; the other run has no turn.
    assert out.baseline.cost.model_dump() == {
        "agent_execution_usd": 0.75,
        "turns": 1,
        "runs_with_cost": 1,
        "runs_cost_unknown": 0,
    }
    assert out.compared.cost.runs_cost_unknown == 1


# One receipt of the item, one run row in a session named after its label and one priced
# turn a second into that run's window. A run row with `ended` 0 has not ended.
_RECEIPT = """
    INSERT INTO loom.read_receipts
        (ts, org, namespace, kind, item_key, version, operation, run_id)
    SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
           {version:UInt64}, 'memory.get', {run:String}
    """
_SESSION_RUN = """
    INSERT INTO loom.agent_runs
        (org, namespace, agent, session_id, run_id, goal, status, started_at, completed_at)
    SELECT {org:String}, {ns:String}, 'w', concat('session-', {run:String}), {run:String}, 'g',
           if({ended:UInt8}, 'completed', 'active'), {at:DateTime64(3)},
           if({ended:UInt8}, {at:DateTime64(3)} + INTERVAL 60 SECOND, NULL)
    """
_PRICED_TURN = """
    INSERT INTO loom.agent_turn_usage
        (org, namespace, agent, session_id, message_id, model, cost_usd, priced, turn_at)
    SELECT {org:String}, {ns:String}, 'w', concat('session-', {run:String}), {run:String}, 'm',
           toDecimal64({cost:String}, 6), true, {at:DateTime64(3)} + INTERVAL 1 SECOND
    """


@pytest.mark.usefixtures("ch_target_required")
async def test_a_run_that_enters_a_side_between_the_reads_leaves_its_cost_unknown(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The baseline holds a run that has not ended and one of known cost. A receipt of
    a third label, its ended run row and its priced turn are written after the read
    that counts the sides and before the read of their cost. Fails when that call
    prints a cost for the baseline, which would hold the turn of a run `runs` does not
    count, when the compared side loses its cost, or when the next call does not count
    the run and its cost."""
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-run-entered"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5)}

    def run(label: str, version: int, cost: str = "") -> list[tuple[str, dict[str, Any]]]:
        """The writes of one label served `version`: its receipt and its run row, which
        has ended and holds one turn of `cost` when a cost is given."""
        row = {**params, "run": label, "version": version, "ended": int(bool(cost)), "cost": cost}
        return [(_RECEIPT, row), (_SESSION_RUN, row)] + ([(_PRICED_TURN, row)] if cost else [])

    for statement, bound in (
        run("run-open", 1) + run("run-known", 1, "0.5") + run("run-other", 2, "0.25")
    ):
        await ch.execute(statement, bound)
    asked = RunCompareRevisionsInput(org=org, namespace=ns, key=KEY, baseline="1", compared="2")
    entering = _WritesAfter(ch, 3, run("run-late", 1, "3"))
    monkeypatch.setattr(revision_compare, "get_client", lambda: entering)

    out = await revision_compare.handle_run_compare_revisions(asked)

    assert entering.reads == 4 and out.found
    assert out.baseline is not None and out.compared is not None
    assert out.baseline.runs == 2
    assert out.baseline.cost.model_dump() == {
        "agent_execution_usd": None,
        "turns": 0,
        "runs_with_cost": 0,
        "runs_cost_unknown": 2,
    }
    assert out.compared.cost.model_dump() == {
        "agent_execution_usd": 0.25,
        "turns": 1,
        "runs_with_cost": 1,
        "runs_cost_unknown": 0,
    }
    assert " Baseline: the agent execution cost of its 2 runs is unknown." in out.statement
    # The next call reads both statements over the same rows.
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    later = await revision_compare.handle_run_compare_revisions(asked)
    assert later.baseline is not None and later.baseline.runs == 3
    assert later.baseline.cost.model_dump() == {
        "agent_execution_usd": 3.5,
        "turns": 2,
        "runs_with_cost": 2,
        "runs_cost_unknown": 1,
    }
