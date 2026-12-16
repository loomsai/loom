"""Unit tests of `run --stage required-suite` of the knowledge factory example: a
required regression suite holds the acceptance of a proposal without results, after a
failed result and with a passing result for other text, and admits it with a passing
result for the exact text, on a scripted server that also plays the three suite
operations and the acceptance check of a required suite. No ClickHouse and no server."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.knowledge.api.models_suites import KnowledgeSuitesPublishInput
from server.knowledge.domain import suites as suite_rules
from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    actor,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    refusal,
    run,
    scripted_server,
    stage,
    tokens,
)

MODULE = "knowledge_factory_stage_required_suite.py"
STAGE = "required-suite"
SELECTED = ("--stage", STAGE)
PUBLISH, SUBMIT, RESULTS = (
    f"knowledge.suites.{name}" for name in ("publish", "submit_results", "results")
)
SET, GET, PROPOSALS, DECIDE, SEARCH = (
    f"memory.{name}" for name in ("set", "get", "proposals", "proposal_decide", "search")
)
# The calls of one passing stage, in order, with the role that sends each.
CALLS = [
    (PUBLISH, REVIEWER),
    (SET, CURATOR),
    (GET, REPORTER),
    (SEARCH, REPORTER),
    (PROPOSALS, REVIEWER),
    (RESULTS, REVIEWER),
    (DECIDE, REVIEWER),
    (SUBMIT, REVIEWER),
    (RESULTS, REVIEWER),
    (DECIDE, REVIEWER),
    (SUBMIT, REVIEWER),
    (RESULTS, REVIEWER),
    (SET, CURATOR),
    (PROPOSALS, REVIEWER),
    (RESULTS, REVIEWER),
    (DECIDE, REVIEWER),
    (SUBMIT, REVIEWER),
    (RESULTS, REVIEWER),
    (DECIDE, REVIEWER),
    (GET, REPORTER),
    (SEARCH, REPORTER),
]
# The read of the suite operations: a lag serves it, as the reads of the shared server,
# from the state before the last write.
OWN_READS = frozenset({RESULTS})
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
SUITE, KEY, CASE_ID = "kf-report-rounding", "note/report-rounding", "rounding-of-a-rate"
CURATOR_AGENT = "kf-curator"
ROW = f"{TEAM}|{CURATOR_AGENT}|{KEY}"
CHECKS_REQUIRED = "checks_required"
# What a held acceptance says of the checks, by their state.
WHY = {
    "missing": "no results for this content",
    "failed": "1 case failed for this content",
    "outdated": "its results are for other content or an earlier revision",
}
# What this server gets wrong of a required suite, beside the faults of the shared one.
NO_RESULTS_NEEDED = "an acceptance needs no results"
ANY_TEXT = "an acceptance reads the results of another text"
NOT_REQUIRED = "a publish ignores required"
Fault = Callable[[ScriptedLoom], Any]


def set_state(candidate: list[str]) -> str:
    """What one result set says: failed with a failed case, missing with one that could
    not run and none failed, and satisfied otherwise."""
    if "fail" in candidate:
        return "failed"
    return "missing" if "unavailable" in candidate else "satisfied"


class SuiteLoom(ScriptedLoom):
    """The scripted server with `knowledge.suites.publish`, `submit_results` and
    `results`, and the acceptance check of a required suite: an acceptance of a
    proposal on a key such a suite covers is answered, decides nothing and names the
    code `checks_required` unless the newest result set for the exact pending content
    at the suite's revision is satisfied. A proposal over a key that holds an accepted
    fact is refused, and `memory.proposals` lists the keys a call names. `wrong` also
    names what this server gets wrong of a suite, and `admitted` holds, for each
    acceptance of the stage that decided a key, the number of calls sent before it."""

    def __init__(self) -> None:
        super().__init__()
        self.state["suites"] = {}
        self.state["result_sets"] = {}
        self.before = copy.deepcopy(self.state)
        self.admitted: list[int] = []

    def answer(self, op: str, who: dict[str, Any], call: dict[str, Any]) -> Any:
        before = self.before
        answered = super().answer(op, who, call)
        if op in OWN_READS:
            self.before = before
        return answered

    def covering(self, namespace: str, key: str) -> Any:
        """The suite of the namespace that covers `key`; None when no suite does."""
        for held in self.state["suites"].values():
            prefixed = any(key.startswith(prefix) for prefix in held["memory_key_prefixes"])
            if held["namespace"] == namespace and (key in held["memory_keys"] or prefixed):
                return held
        return None

    def suite_checks(
        self, namespace: str, key: str, sha256: str, *, any_text: bool = False
    ) -> dict[str, Any]:
        """What the suite that covers `key` says of one content: the state of its newest
        result set at the suite's revision, `missing` for a key with no set and
        `outdated` for one whose only sets are for other content."""
        held = self.covering(namespace, key)
        if held is None:
            return {"covered": False, "suite": "", "revision": 0, "required": False, "state": ""}
        sets = self.state["result_sets"].get(f"{namespace}|{key}", [])
        current = [found for found in sets if found["revision"] == held["revision"]]
        own = [found for found in current if any_text or found["sha256"] == sha256]
        state = set_state(own[-1]["candidate"]) if own else ("outdated" if sets else "missing")
        names = {name: held[name] for name in ("suite", "revision", "required")}
        return {"covered": True, **names, "state": state}

    def on_knowledge_suites_publish(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The suite's next revision on the one a call expects; a suite that moved past
        it answers a conflict and stores nothing."""
        name = f"{body['namespace']}|{body['suite']}"
        held = self.state["suites"].get(name)
        revision = held["revision"] if held else 0
        if body["expected_revision"] != revision:
            kept = {"revision": revision, "required": bool(held and held["required"])}
            return 200, {"written": False, "conflict": True, **kept}
        required = bool(body.get("required")) and NOT_REQUIRED not in self.wrong
        covers = {n: body[n] for n in ("memory_keys", "memory_key_prefixes", "cases")}
        names = {"namespace": body["namespace"], "suite": body["suite"]}
        kept = {"revision": revision + 1, "required": required}
        self.state["suites"][name] = {**names, **covers, **kept}
        return 200, {"written": True, "conflict": False, **kept}

    def on_knowledge_suites_submit_results(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """One result set for one content of a key the suite covers, at the suite's
        revision, with an outcome for every case and a model named."""
        held = self.state["suites"].get(f"{body['namespace']}|{body['suite']}")
        if held is None:
            return 404, refusal("RESOURCE_NOT_FOUND")
        if body["revision"] != held["revision"]:
            return 409, refusal("PRECONDITION_FAILED")
        sent = sorted(outcome["case_id"] for outcome in body["outcomes"])
        whole = sent == sorted(case["case_id"] for case in held["cases"])
        covers = self.covering(body["namespace"], body["memory_key"]) is held
        if not (covers and whole and body["config"].get("model")):
            return 422, refusal("VALIDATION_FAILED")
        candidate = [outcome["candidate"] for outcome in body["outcomes"]]
        stored = {"sha256": body["content_sha256"], "revision": held["revision"]}
        sets = self.state["result_sets"].setdefault(f"{body['namespace']}|{body['memory_key']}", [])
        sets.append({**stored, "candidate": candidate, "runner": actor(who)})
        counts = {
            name: candidate.count(outcome)
            for name, outcome in (
                ("passed", "pass"),
                ("failed", "fail"),
                ("unavailable", "unavailable"),
            )
        }
        return 200, {"state": set_state(candidate), **counts}

    def on_knowledge_suites_results(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        found = self.suite_checks(body["namespace"], body["memory_key"], body["content_sha256"])
        return 200, found

    def on_memory_set(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """A proposal over a key that holds an accepted fact under any agent of the
        namespace is refused."""
        rows = self.state["rows"].items()
        held = [row for name, row in rows if name.startswith(body["namespace"] + "|")]
        facts = [row for row in held if row["memory_key"] == body["memory_key"]]
        if body.get("proposed") and any(row["status"] == "active" for row in facts):
            return 409, refusal("KEY_HOLDS_FACT")
        return super().on_memory_set(who, body, call)

    def on_memory_proposals(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        status, answer = super().on_memory_proposals(who, body, call)
        keys = body.get("memory_keys") or []
        listed = [row for row in answer["proposals"] if not keys or row["memory_key"] in keys]
        return status, {**answer, "proposals": listed}

    def on_memory_proposal_decide(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """An acceptance by a person of a pending key a required suite covers is held
        while the checks of the pending content are not satisfied: the call answers,
        the key stays proposed and its result names `checks_required` with a sentence.
        Any other decision is the shared server's, each decided key with an empty code."""
        gated = body["decision"] == "accept" and not who["sa"]
        held = []
        for name, row in self.state["rows"].items() if gated else []:
            key = row["memory_key"]
            pending = key in body["memory_keys"] and row["status"] == "proposed"
            if not name.startswith(body["namespace"] + "|") or not pending:
                continue
            any_text = ANY_TEXT in self.wrong
            found = self.suite_checks(
                body["namespace"], key, row["content_sha256"], any_text=any_text
            )
            unmet = found["required"] and found["state"] != "satisfied"
            if unmet and NO_RESULTS_NEEDED not in self.wrong:
                why = f"suite {found['suite']} (revision {found['revision']}) is required: "
                result = {"memory_key": key, "decided": False, "status": "proposed"}
                held.append(
                    {**result, "code": CHECKS_REQUIRED, "reason": why + WHY[found["state"]]}
                )
        if held:
            # The stage decides one key in a call, so a held key is the whole answer.
            assert len(body["memory_keys"]) == 1, body["memory_keys"]
            return 200, {"decided": 0, "results": held}
        status, answer = super().on_memory_proposal_decide(who, body, call)
        if status == 200:
            for result in answer["results"]:
                result.update({"code": ""} if result["decided"] else {})
            if answer["decided"] and gated and call["stage"] == STAGE:
                self.admitted.append(len(self.calls) - 1)
        return status, answer

    def on_erasure_request(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        status, answer = super().on_erasure_request(who, body, call)
        if status == 200:
            for table in ("suites", "result_sets"):
                kept = self.state[table].items()
                scope = body["scope_value"] + "|"
                self.state[table] = {k: v for k, v in kept if not k.startswith(scope)}
        return status, answer


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def module(kf: ModuleType) -> ModuleType:
    """The stage's module as the entry loads it: the one a run of the stage runs."""
    return kf.sibling(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> SuiteLoom:
    loom = scripted_server(patch, SuiteLoom)
    assert isinstance(loom, SuiteLoom)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> SuiteLoom:
    return fresh(kf, monkeypatch)


async def run_stage(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, flags=SELECTED)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def staged(loom: ScriptedLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls the stage sent, all of them or those of `op`."""
    return [call for call in loom.calls if call["stage"] == STAGE and op in ("", call["op"])]


def wrong(what: str) -> Fault:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def answered(**body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def overlay(kf: ModuleType) -> dict[str, Any]:
    """What the flag adds to the default loop's expected result."""
    name = OVERLAYS[kf.DEFAULT_CASE][" ".join(SELECTED)]
    assert name == kf.sibling(MODULE).FIXTURE_FILES[-1]
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


def notes(kf: ModuleType) -> dict[str, Any]:
    """The suite, the key, the case and the two texts of the fixture."""
    return dict(json.loads((kf.FIXTURE / "stage-required-suite/notes.json").read_text()))


def empty(loom: SuiteLoom) -> bool:
    """Whether the server holds no row, suite or result set."""
    state = loom.state
    return not state["rows"] and not state["suites"] and not state["result_sets"]


# ---- the passing run -------------------------------------------------------------------


async def test_the_required_suite_stage_passes_and_its_entry_reads_exercised(
    kf: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with monkeypatch.context() as patch:
        server = fresh(kf, patch)
        code, result = await run_stage(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    over = overlay(kf)
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == overlaid(expected, over)
    assert json.loads(printed.out) == result
    said = printed.err.splitlines()
    held = f"  {STAGE}: text {{}} not accepted ({CHECKS_REQUIRED}): suite {SUITE} (revision 1)"
    lines = [line for line in said if line.startswith(f"  {STAGE}: text ")]
    assert lines == [
        f"{held.format('a')} is required: {WHY['missing']}",
        f"{held.format('a')} is required: {WHY['failed']}",
        f"{held.format('b')} is required: {WHY['outdated']}",
        f"  {STAGE}: text b accepted",
    ]
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    assert entry["suite"] == {"name": SUITE, "revision": 1, "required": True}
    # Four acceptances in order: three held, each with the server's sentence, and one
    # admitted. The entry holds the sentence as the server gave it.
    attempts = entry["attempts"]
    assert [(a["text"], a["results_state"], a["decided"], a["code"]) for a in attempts] == [
        ("a", "missing", False, CHECKS_REQUIRED),
        ("a", "failed", False, CHECKS_REQUIRED),
        ("b", "outdated", False, CHECKS_REQUIRED),
        ("b", "satisfied", True, ""),
    ]
    assert [a["reason"].partition(": ")[2] for a in attempts] == [*WHY.values(), ""]
    row = server.state["rows"][ROW]
    assert entry["served"] == {"key": KEY, "sha256": row["content_sha256"]}
    assert (row["value"], row["status"]) == (notes(kf)["text_b"], "active")
    exercised = {"kind": "extension", "exercised": True, "gates_qualified": False}
    assert result["coverage"]["required_suite"] == exercised
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == ["required_suite"]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS

    # A run without the flag names the flag, calls no suite operation and loads no module.
    loaded: list[str] = []
    sibling = kf.sibling
    monkeypatch.setattr(kf, "sibling", lambda name: loaded.append(name) or sibling(name))
    server = fresh(kf, monkeypatch)
    code, result = await run(kf, tmp_path / "default.json")
    assert code == 0 and result["stages_selected"] == [] and loaded == []
    assert result["coverage"]["required_suite"] == {
        **exercised,
        "exercised": False,
        "needs": "--stage required-suite",
    }
    assert STAGE not in [found["stage"] for found in result["stages"]]
    assert not staged(server) and not server.state["suites"]
    assert not [call["op"] for call in server.calls if call["op"].startswith("knowledge.suites.")]
    # A run of another case reads it as a flag of the default loop.
    assert kf.coverage("two-source", [])["required_suite"]["needs"] == "--case correction"


async def test_the_stage_sends_what_the_fixture_holds_and_the_hash_the_reviewer_read(
    kf: ModuleType, module: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    code, _ = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    held = notes(kf)
    (published,) = [call["body"] for call in staged(server, PUBLISH)]
    sent = {name: published[name] for name in module.NEEDS[PUBLISH]}
    assert sent == {
        "suite": SUITE,
        "expected_revision": 0,
        "memory_keys": [KEY],
        "memory_key_prefixes": [],
        "cases": [held["case"]],
        "required": True,
    }
    # The two texts, each as a proposal of the curator under the one key.
    writes = [call["body"] for call in staged(server, SET)]
    assert [(b["memory_key"], b["value"], b["proposed"]) for b in writes] == [
        (KEY, held["text_a"], True),
        (KEY, held["text_b"], True),
    ]
    first, second = (version["content_sha256"] for version in server.state["history"][ROW])
    assert first != second
    # Every acceptance names the hash the reviewer's list held when it was sent, and
    # every result set the suite's revision, the key, that hash and the scripted model.
    decides = [call["body"] for call in staged(server, DECIDE)]
    assert [b["approved_sha256"] for b in decides] == [
        {KEY: sha} for sha in (first, first, second, second)
    ]
    assert all((b["memory_keys"], b["decision"]) == ([KEY], "accept") for b in decides)
    assert not [b for b in decides if "reason" in b]
    submits = [call["body"] for call in staged(server, SUBMIT)]
    assert [(b["content_sha256"], b["outcomes"]) for b in submits] == [
        (first, [{"case_id": CASE_ID, "candidate": "fail"}]),
        (first, [{"case_id": CASE_ID, "candidate": "pass"}]),
        (second, [{"case_id": CASE_ID, "candidate": "pass"}]),
    ]
    for body in submits:
        assert (body["suite"], body["revision"], body["memory_key"]) == (SUITE, 1, KEY)
        assert body["config"] == {"model": "scripted"} == module.CONFIG
    reads = [call["body"] for call in staged(server, RESULTS)]
    assert [b["content_sha256"] for b in reads] == [first, first, first, second, second]
    assert all(b["memory_key"] == KEY for b in reads)
    assert all(call["body"]["memory_keys"] == [KEY] for call in staged(server, PROPOSALS))
    # The reader reads the curator's row, and searches for each text as it is written.
    for call in staged(server, GET):
        assert (call["body"]["agent"], call["body"]["memory_key"]) == (CURATOR_AGENT, KEY)
    queries = [call["body"]["query"] for call in staged(server, SEARCH)]
    assert queries == [held["text_a"]["note"], held["text_b"]["note"]]
    # The three result sets are the reviewer's, and the accepted row the curator's.
    sets = server.state["result_sets"][f"{TEAM}|{KEY}"]
    assert [found["runner"] for found in sets] == [f"human:{REVIEWER}"] * 3
    assert server.state["rows"][ROW]["actor"] == f"process:{CURATOR}"


async def test_the_stage_has_no_mcp_half(kf: ModuleType, server: SuiteLoom, tmp_path: Path) -> None:
    flags = ("--transport", "mcp", *SELECTED)
    code, result = await run(kf, tmp_path / "result.json", flags=flags)
    assert code == 0 and result["status"] == "passed"
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, kf.MCP_STAGE, STAGE]
    # Every post to `/mcp` is the MCP stage's, and no call of this stage went through a tool.
    assert server.posts and {post["stage"] for post in server.posts} == {kf.MCP_STAGE}
    assert not [call for call in staged(server) if call.get("tool")]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS


# ---- failures ---------------------------------------------------------------------------

# The call of the default loop after which a fault of the stage is scripted: the last
# one before the stage, so the loop's own proposals are decided by a server without it.
BEFORE_THE_STAGE = ("evidence", "run.get", 1)


async def admitted_early(
    kf: ModuleType, server: SuiteLoom, path: Path, text: str, failing: str, decides: int
) -> dict[str, Any]:
    """The entry of a stage whose acceptance of `text` the server admitted where the
    stage expects it held: the stage fails `failing` and stops after that acceptance,
    its `decides`-th."""
    code, result = await run_stage(kf, path)
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {failing}
    assert entry["detail"] == f"the acceptance of text {text} was admitted"
    assert len(staged(server, DECIDE)) == decides and staged(server)[-1]["op"] == DECIDE
    assert entry["attempts"][-1]["decided"] is True and len(entry["attempts"]) == decides
    assert entry["served"] == {}
    return entry


async def test_an_acceptance_without_results_that_is_admitted_fails_the_stage(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    server.script[BEFORE_THE_STAGE] = wrong(NO_RESULTS_NEEDED)
    name = "acceptance_without_results_refused"
    entry = await admitted_early(kf, server, tmp_path / "result.json", "a", name, 1)
    assert entry["attempts"][0]["results_state"] == "missing"
    assert not staged(server, SUBMIT)


async def test_an_acceptance_after_a_failed_result_that_is_admitted_fails_the_stage(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    # The first acceptance is held, and the server needs no results from the failed set on.
    server.script[(STAGE, SUBMIT, 1)] = wrong(NO_RESULTS_NEEDED)
    name = "acceptance_after_a_failed_result_refused"
    entry = await admitted_early(kf, server, tmp_path / "result.json", "a", name, 2)
    assert [found["results_state"] for found in entry["attempts"]] == ["missing", "failed"]
    assert len(staged(server, SUBMIT)) == 1


async def test_a_passing_result_for_other_text_does_not_admit_the_proposal(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    # The server admits the second text on the first text's passing result.
    server.script[BEFORE_THE_STAGE] = wrong(ANY_TEXT)
    name = "acceptance_with_results_for_other_text_refused"
    entry = await admitted_early(kf, server, tmp_path / "result.json", "b", name, 3)
    # The results read named the second text's own state, which holds no set.
    assert entry["attempts"][-1]["results_state"] == "outdated"
    assert len(staged(server, SUBMIT)) == 2
    assert server.state["rows"][ROW]["value"] == notes(kf)["text_b"]


async def test_a_note_served_before_its_acceptance_fails_the_stage(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    server.script[BEFORE_THE_STAGE] = wrong("search serves proposals")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {"suite_note_not_served_before_acceptance"}
    assert entry["detail"] == "failed checks: suite_note_not_served_before_acceptance"


async def test_a_publish_that_answers_not_required_fails_the_stage(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    server.script[BEFORE_THE_STAGE] = wrong(NOT_REQUIRED)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"required_suite_published"}
    assert entry["detail"] == f"{PUBLISH} published no required revision 1 of {SUITE}"
    assert entry["suite"] == {"name": SUITE, "revision": 1, "required": False}
    # Nothing is proposed under a suite that would hold no acceptance.
    assert [call["op"] for call in staged(server)] == [PUBLISH] and ROW not in server.state["rows"]


ADMITS_EARLY = [
    ("", None, None),
    ("without results", BEFORE_THE_STAGE, NO_RESULTS_NEEDED),
    ("after a failed result", (STAGE, SUBMIT, 1), NO_RESULTS_NEEDED),
    ("with results for other text", BEFORE_THE_STAGE, ANY_TEXT),
]


@pytest.mark.parametrize(
    "after,fault",
    [row[1:] for row in ADMITS_EARLY],
    ids=[row[0] or "the passing run" for row in ADMITS_EARLY],
)
async def test_the_stage_never_proposes_over_an_accepted_key(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path, after: Any, fault: str | None
) -> None:
    if fault:
        server.script[after] = wrong(fault)
    code, _ = await run_stage(kf, tmp_path / "result.json")
    assert code == (1 if fault else 0)
    # One acceptance of the stage was admitted, and no proposal was sent after it: the
    # server would refuse one, and the key holds a fact the stage did not show.
    (at,) = server.admitted
    assert server.calls[at]["op"] == DECIDE and server.state["rows"][ROW]["status"] == "active"
    later = [call for call in server.calls[at + 1 :] if call["stage"] == STAGE]
    assert not [call for call in later if call["op"] == SET]
    assert all(call["body"].get("proposed") for call in staged(server, SET))
    # The scripted server refuses such a proposal, as the server does.
    body = {"namespace": TEAM, "agent": CURATOR_AGENT, "memory_key": KEY, "proposed": True}
    who = {"sub": CURATOR, "sa": True}
    status, answer = server.on_memory_set(who, {**body, "value": {"note": "Another."}}, {})
    assert (status, answer["detail"]["code"]) == (409, "KEY_HOLDS_FACT")


async def test_a_list_that_does_not_hold_the_rewritten_text_sends_no_acceptance(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    # Every read of the list after the rewrite is served the first text's hash.
    server.script[(STAGE, SET, 2)] = lambda loom: loom.lag(REVIEWER, PROPOSALS, 100)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == "the reviewer's list does not hold the text the curator proposed"
    # The first text has passing results: an acceptance of the hash the list held
    # would name it, so none is sent and the key stays proposed.
    assert len(staged(server, DECIDE)) == 2 and not server.admitted
    assert len(staged(server, PROPOSALS)) == 1 + kf.VISIBILITY_READS
    assert server.state["rows"][ROW]["status"] == "proposed"


async def test_a_fixture_file_that_does_not_load_fails_the_stage_before_its_first_call(
    kf: ModuleType,
    module: ModuleType,
    server: SuiteLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "FOLDER", tmp_path / "absent")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == "the fixture of the stage did not load: FileNotFoundError"
    assert not staged(server) and all(e["status"] == "passed" for e in result["stages"][:-1])


# ---- every check has a fault -----------------------------------------------------------


def a_failed_set(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a passing result set: the answer says that a case failed."""
    return answered(state="failed", passed=0, failed=1, unavailable=0)


def stored_as_a_fact(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after the rewrite: the answer says the text is stored as a fact."""
    return answered(memory_key=KEY, content_sha256="0" * 64, status="active")


def changed(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after the last acceptance: the answer says the key was not decided."""
    result = {"memory_key": KEY, "decided": False, "status": "proposed", "code": "changed"}
    return answered(decided=0, results=[result])


def another_actor(loom: ScriptedLoom) -> None:
    """Scripted after the last acceptance: the accepted row names the reviewer."""
    loom.state["rows"][ROW]["actor"] = f"human:{REVIEWER}"


FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    (
        "a publish that ignores required",
        BEFORE_THE_STAGE,
        wrong(NOT_REQUIRED),
        {"required_suite_published"},
    ),
    (
        "a proposal stored as a fact",
        BEFORE_THE_STAGE,
        wrong("proposals are active"),
        {"suite_note_proposed"},
    ),
    (
        "a proposal a search serves",
        BEFORE_THE_STAGE,
        wrong("search serves proposals"),
        {"suite_note_not_served_before_acceptance"},
    ),
    (
        "an acceptance admitted without results",
        BEFORE_THE_STAGE,
        wrong(NO_RESULTS_NEEDED),
        {"acceptance_without_results_refused"},
    ),
    (
        "an acceptance admitted after a failed result",
        (STAGE, SUBMIT, 1),
        wrong(NO_RESULTS_NEEDED),
        {"acceptance_after_a_failed_result_refused"},
    ),
    (
        "a passing set answered as failed",
        (STAGE, SUBMIT, 2),
        a_failed_set,
        {"passing_result_recorded_for_text_a"},
    ),
    (
        "a rewrite stored as a fact",
        (STAGE, SET, 2),
        stored_as_a_fact,
        {"proposal_rewritten_to_text_b"},
    ),
    (
        "an acceptance admitted on another text's results",
        BEFORE_THE_STAGE,
        wrong(ANY_TEXT),
        {"acceptance_with_results_for_other_text_refused"},
    ),
    (
        "an acceptance with passing results that decides nothing",
        (STAGE, DECIDE, 4),
        changed,
        {"acceptance_with_results_for_the_exact_text_admitted"},
    ),
    (
        "an accepted row that names another actor",
        (STAGE, DECIDE, 4),
        another_actor,
        {"reader_served_text_b"},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_stage_required_suite_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: SuiteLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Any,
    failing: set[str],
) -> None:
    path = tmp_path / "result.json"
    server.script[after] = change
    code, result = await run_stage(kf, path)
    assert failed(result) == failing, fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # A write is sent once whatever the server got wrong.
    counts = {op: len(staged(server, op)) for op in (PUBLISH, SET, SUBMIT, DECIDE)}
    assert counts[PUBLISH] == 1 and counts[SET] <= 2 and counts[SUBMIT] <= 3 and counts[DECIDE] <= 4
    assert await clean(kf, server, path) == 0 and empty(server)


def test_every_check_of_the_stage_required_suite_expected_result_has_a_fault(
    kf: ModuleType,
) -> None:
    over = overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 10


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_stage_required_suite_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    code, _ = await run_stage(kf, tmp_path / "result.json")
    sent = staged(server)
    assert code == 0 and {call["op"] for call in sent} == set(module.NEEDS)
    assert set(module.NEEDS) == {op for op, _ in CALLS}
    # What the SDK puts under the fields of a call.
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    assert IDENTITY <= identity
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for, and
        # every field preflight asked for is one a call of the stage sends.
        named = {name for call in sent if call["op"] == op for name in call["body"]}
        assert named - identity <= set(fields) <= named, op
    # The probe asked for the stage's operations beside the loop's, with every field
    # either names of the five they share.
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert asked.keys() == {*kf.NEEDS, *module.NEEDS}
    shared = (SET, GET, PROPOSALS, DECIDE, SEARCH)
    for op in shared:
        assert set(asked[op]) == set(kf.NEEDS[op]) | set(module.NEEDS[op])
    # The search is the reporter's of the loop: the fields that search sends.
    assert set(module.NEEDS[SEARCH]) == {"query", *kf.SEARCH} - IDENTITY
    assert set(module.NEEDS[SEARCH]) < set(kf.NEEDS[SEARCH])
    # The loop lists every proposal of the namespace, and the stage those of its key.
    assert kf.NEEDS[PROPOSALS] == [] and asked[PROPOSALS] == ["memory_keys"]
    assert set(module.NEEDS) - set(kf.NEEDS) == {PUBLISH, SUBMIT, RESULTS}
    assert server.ops("ops.capabilities")


async def test_every_call_of_stage_required_suite_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0
    for call in staged(server):
        body, op = call["body"], call["op"]
        # Every call is in the team namespace of the run's org, in no session and is no
        # one user's.
        scope = (body["org"], body["namespace"], body["user_id"], body["session_id"])
        assert scope == (ORG, TEAM, "-", "-"), op
        assert call["subject"] in (REVIEWER, CURATOR, REPORTER), op
        # Every call that names a suite or a key names the fixture's.
        assert body.get("suite", SUITE) == SUITE and body.get("memory_key", KEY) == KEY, op
        assert body.get("memory_keys", [KEY]) == [KEY], op
        assert not call["run"], op
    # The key is no key of the default loop, and the suite and its result sets are the
    # team namespace's.
    loop_keys = {call["body"].get("memory_key") for call in server.calls if call["stage"] != STAGE}
    assert KEY not in loop_keys
    assert list(server.state["suites"]) == [f"{TEAM}|{SUITE}"]
    assert list(server.state["result_sets"]) == [f"{TEAM}|{KEY}"]
    # The cleanup erased the suite, its result sets and the note with the namespace.
    assert await clean(kf, server, path) == 0 and empty(server)


async def test_stage_required_suite_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    await run_stage(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    searches = staged(server, SEARCH)
    assert len(searches) == 2
    for call in searches:
        body = call["body"]
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["search_mode"], body["bodies"]) == ("rrf", "unit")
    # No case is run: the stage reads no case of the suite, and every result set names
    # the scripted model.
    assert "knowledge.suites.get" not in {call["op"] for call in server.calls}
    assert all(call["body"]["config"] == {"model": "scripted"} for call in staged(server, SUBMIT))


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_stage_required_suite_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, STAGE)["status"] == "not_run" and not staged(server)


AFTER_THE_PROBE = [
    (STAGE, op, 1 + sum(1 for found, _ in CALLS[:at] if found == op))
    for at, (op, _) in enumerate(CALLS)
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_stage_required_suite_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    # A build that does not serve the op: a 404 without a code.
    server.script[at] = not_routed()
    code, result = await run_stage(kf, path)
    entry, op = stage(result, STAGE), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{op} as ") and entry["detail"].endswith("404")
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # The result file lists what the run created, and `cleanup` removes it.
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert empty(server)


async def test_the_default_run_passes_when_only_an_op_of_stage_required_suite_is_missing(
    kf: ModuleType, module: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    only = set(module.NEEDS) - set(kf.NEEDS)
    assert only == {PUBLISH, SUBMIT, RESULTS}
    server.lacks_ops |= only
    # The loop does not send the field of the list that only the stage names.
    server.lacks_fields.add((PROPOSALS, "memory_keys"))
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_stage_required_suite_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path
) -> None:
    def after_the_publish(loom: SuiteLoom) -> None:
        # The first results read reaches a replica without the suite.
        loom.lag(REVIEWER, RESULTS, 1)

    def after_a_proposal(loom: SuiteLoom) -> None:
        # The reader's first read and the reviewer's first list reach a replica that
        # holds the key as it was before the write.
        loom.lag(REPORTER, GET, 1)
        loom.lag(REVIEWER, PROPOSALS, 1)

    def after_a_result_set(loom: SuiteLoom) -> None:
        # The first results read reaches a replica without the set.
        loom.lag(REVIEWER, RESULTS, 1)

    def after_the_admission(loom: SuiteLoom) -> None:
        # The reader's first read and its first search reach a replica that holds the
        # row as a proposal.
        loom.lag(REPORTER, GET, 1)
        loom.lag(REPORTER, SEARCH, 1)

    server.script[(STAGE, PUBLISH, 1)] = after_the_publish
    for number in (1, 2):
        server.script[(STAGE, SET, number)] = after_a_proposal
    for number in (1, 2, 3):
        server.script[(STAGE, SUBMIT, number)] = after_a_result_set
    server.script[(STAGE, DECIDE, 4)] = after_the_admission
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(check["passed"] for check in result["checks"])
    for lagged in server.lagging.values():
        assert lagged[1] == 0
    # One more read for each lag that hid a write, and each write once. The reader
    # reads nothing between the second proposal and the admission, whose lag takes the
    # place of that proposal's.
    counts = {op: len(staged(server, op)) for op in module_ops()}
    passing = {op: sum(1 for found, _ in CALLS if found == op) for op in module_ops()}
    more = {RESULTS: 4, GET: 2, PROPOSALS: 2, SEARCH: 1}
    assert counts == {op: passing[op] + more.get(op, 0) for op in module_ops()}
    states = [found["results_state"] for found in stage(result, STAGE)["attempts"]]
    assert states == ["missing", "failed", "outdated", "satisfied"]


def module_ops() -> list[str]:
    return list(load_example(MODULE).NEEDS)


# Each write of the stage, as the script names it, with the read that settles it and
# the subject that sends both, and whether the server acts on it: an acceptance the
# suite holds changes nothing, so an answer of it that is lost settles nothing.
WRITES = [
    ((STAGE, PUBLISH, 1), RESULTS, REVIEWER, True),
    ((STAGE, SET, 1), GET, CURATOR, True),
    ((STAGE, DECIDE, 1), GET, REVIEWER, False),
    ((STAGE, SUBMIT, 1), RESULTS, REVIEWER, True),
    ((STAGE, DECIDE, 2), GET, REVIEWER, False),
    ((STAGE, SUBMIT, 2), RESULTS, REVIEWER, True),
    ((STAGE, SET, 2), GET, CURATOR, True),
    ((STAGE, DECIDE, 3), GET, REVIEWER, False),
    ((STAGE, SUBMIT, 3), RESULTS, REVIEWER, True),
    ((STAGE, DECIDE, 4), GET, REVIEWER, True),
]


@pytest.mark.parametrize(
    "at,settles,subject,acts", WRITES, ids=[" ".join(map(str, row[0][1:])) for row in WRITES]
)
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_stage_required_suite_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType,
    server: SuiteLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    at: tuple[str, str, int],
    settles: str,
    subject: str,
    acts: bool,
    how: str,
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_stage(kf, path)
    entry, (_, op, number) = stage(result, STAGE), at
    passing = sum(1 for found, _ in CALLS if found == op)
    # A write the server made is shown by a read: the read settles it, and the stage
    # goes on. A 503 here is an answer of a server that did not act.
    settled = acts and how != "a 503"
    assert (code, result["status"], entry["status"]) == (
        (0, "passed", "passed") if settled else (1, "failed", "failed")
    )
    # The write is sent once: the stage sends as many of its op as a passing run, or
    # none after the one that got no usable answer.
    assert len(staged(server, op)) == (passing if settled else number)
    said = f"  {op} got no usable answer; a read shows the write\n"
    assert (said in capsys.readouterr().err) == settled
    if settled:
        assert comparable(stage(result, STAGE)) == overlay(kf)["stages"][0]
    else:
        role = {REVIEWER: "reviewer", CURATOR: "curator"}[subject]
        assert entry["detail"].startswith(f"{op} as {role} got no usable answer")
        # The read that settles a write is repeated for the whole wait, by the role that
        # sent the write, and nothing follows it.
        later = server.calls[server.calls.index(staged(server, op)[-1]) + 1 :]
        reads = [call for call in later if call["stage"] == STAGE]
        assert [call["op"] for call in reads] == [settles] * kf.VISIBILITY_READS
        assert {call["subject"] for call in reads} == {subject}
        # An acceptance that got no usable answer admitted nothing here.
        assert not server.admitted or op != DECIDE
    assert await clean(kf, server, path) == 0 and empty(server)


async def test_a_failure_at_each_call_of_stage_required_suite_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_stage(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of the stage in a passing run, as the script names it.
    each: list[tuple[str, str, int]] = []
    for call in staged(passing):
        key = (STAGE, call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert each == AFTER_THE_PROBE and len(each) == len(set(each)) == len(CALLS)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_stage(kf, path)
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, STAGE)["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert empty(loom), failing


async def test_no_token_reaches_the_result_or_a_stream_in_stage_required_suite(
    kf: ModuleType, server: SuiteLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err


# ---- the fixture -------------------------------------------------------------------------


def test_the_fixture_of_the_stage_is_a_suite_the_server_accepts_and_two_texts_that_differ(
    kf: ModuleType, module: ModuleType
) -> None:
    held = notes(kf)
    assert set(held) == {"suite", "memory_key", "case", "text_a", "text_b"}
    assert (held["suite"], held["memory_key"]) == (SUITE, KEY)
    assert set(held["case"]) == {"case_id", "kind", "prompt", "expectation"}
    assert (held["case"]["case_id"], held["case"]["kind"]) == (CASE_ID, "expect")
    # The publish the stage sends is one the wire model and the suite's rules take.
    body = {"suite": SUITE, "expected_revision": 0, "memory_keys": [KEY], "required": True}
    sent = {**body, "memory_key_prefixes": [], "cases": [held["case"]]}
    parsed = KnowledgeSuitesPublishInput(org=ORG, namespace=TEAM, **sent)
    suite_rules.check_cases([case.model_dump() for case in parsed.cases])
    for name in ("text_a", "text_b"):
        assert set(held[name]) == {"note"} and held[name]["note"].endswith(".")
    assert held["text_a"] != held["text_b"]
    # The key is the stage's own: no other file of the example names it.
    others = [path for path in kf.FIXTURE.rglob("*") if path.is_file()]
    others = [path for path in others if path.parent.name != "stage-required-suite"]
    others += [path for path in kf.FIXTURE.parent.glob("knowledge_factory*.py")]
    assert others and not [path.name for path in others if KEY in path.read_text()]
    assert module.FIXTURE_FILES == (
        "stage-required-suite/notes.json",
        "stage-required-suite/expected.json",
    )


def test_the_fixture_of_the_stage_names_no_namespace_person_or_figure(kf: ModuleType) -> None:
    fixture, _ = kf.load_fixture()
    figures = {
        str(value)
        for name in fixture
        if name.startswith("numbers/")
        for value in fixture[name].values()
    }
    reports = fixture["expected.json"]["reports"].values()
    figures |= {str(value) for report in reports for value in report.values() if value != ""}
    figures -= {report["title"] for report in reports}
    assert len(figures) >= 6
    text = (kf.FIXTURE / "stage-required-suite/notes.json").read_text()
    assert not [figure for figure in figures if figure in text]
    # No namespace of a run, no subject of a token and no address.
    assert not re.search(r"kf-team|kf-reporter-|sa:|@|https?://|personal-", text)
