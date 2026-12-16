"""The coding plugins' run ledger requests are ones the run wire models take.

`integrations/claude-code-plugin/tests/fixtures/run-ledger-wire.json` holds the bodies
the plugin builds from fixed inputs; its node tests hold the plugin to those bodies, and
this file holds the server to them."""

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from server.code.domain.index.remote import repo_id_of, repo_tag
from server.identity.api.models import NamespaceListMineInput
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.api.models_session_brief import SessionBriefSaveInput
from server.operations.arguments import TRANSPORT_KEYS
from server.operations.registry import OPERATIONS_BY_NAME
from server.tasks.api.models_run import (
    Overlap,
    RunActiveInput,
    RunActiveOutput,
    RunBeginInput,
    RunCompleteInput,
    RunIntentInput,
    RunIntentOutput,
    RunProgressInput,
)
from server.tasks.api.models_task import (
    TaskCountsInput,
    TaskCountsOutput,
    TaskListInput,
    TaskListOutput,
)
from server.tasks.store.repo import TASK_READ_FIELDS
from tests.unit.test_run_intent_transports import _health

_ROOT = Path(__file__).resolve().parents[2]
_PLUGIN = _ROOT / "integrations/claude-code-plugin"

_MODELS: dict[str, type[BaseModel]] = {
    "run.begin": RunBeginInput,
    "run.progress": RunProgressInput,
    "run.complete": RunCompleteInput,
    "run.intent": RunIntentInput,
    "session.brief_save": SessionBriefSaveInput,
    "decision.record": DecisionRecordInput,
    "namespace.list_mine": NamespaceListMineInput,
    "run.active": RunActiveInput,
    "task.counts": TaskCountsInput,
    "task.list": TaskListInput,
}


@cache
def _wire() -> dict[str, Any]:
    return json.loads((_PLUGIN / "tests/fixtures/run-ledger-wire.json").read_text())


def _model(key: str) -> type[BaseModel]:
    # `run.progress.stop` is a `run.progress` body; `run.begin` and `session.brief_save`
    # are their own ops, and `decision.record.in_session` is a `decision.record` body.
    return _MODELS[key.rsplit(".", 1)[0] if key.count(".") > 1 else key]


def _off_progress_keys() -> set[str]:
    """The keys the plugin's send gate lets out in an off session's run.progress."""
    gate = (_PLUGIN / "lib/off-record-gate.mjs").read_text()
    found = re.search(r"OFF_PROGRESS_KEYS = new Set\(\[([^\]]*)\]\)", gate)
    assert found, "lib/off-record-gate.mjs declares OFF_PROGRESS_KEYS"
    return set(re.findall(r'"([a-z_]+)"', found.group(1)))


@pytest.mark.parametrize("key", sorted(_wire()["requests"]))
def test_a_plugin_body_is_a_valid_request(key: str) -> None:
    body = _wire()["requests"][key]
    model = _model(key)
    # A field the server renames fails here, not in a user's session, where the server
    # would name it in ignored_args and drop it. `consumer` is the transports' own key.
    assert body.keys() - TRANSPORT_KEYS <= model.model_fields.keys()
    model.model_validate(body)


def test_off_bodies_carry_only_the_mark() -> None:
    off = _off_progress_keys()
    # The run it names, its turn and its wait: no text, no checkout.
    assert off <= {"org", "namespace", "session_id", "run_id", "turn_open", "waiting", "signal_seq"}
    assert off <= RunProgressInput.model_fields.keys()
    assert _wire()["requests"]["run.progress.off"].keys() <= off
    begin = RunBeginInput.model_validate(_wire()["requests"]["run.begin.off"])
    assert begin.presence == "off"
    assert begin.metadata["off_record"] is True
    assert not (begin.branch or begin.head_sha or begin.base_commit or begin.user_request)


def test_the_plugin_begins_a_run_with_its_presence_off() -> None:
    # The plugin names its choice on every begin: a begin that names none keeps the
    # stored one, so a retried begin would keep whatever an earlier one chose. These
    # begins come before any notice told the person who sees the run.
    for key in ("run.begin", "run.begin.off"):
        assert _wire()["requests"][key]["presence"] == "off"


def test_the_close_sends_again_the_checks_each_report_sent() -> None:
    # The same ids, so the server's one row a check id keeps the replay from adding any.
    progress = RunProgressInput.model_validate(_wire()["requests"]["run.progress.checks"])
    complete = RunCompleteInput.model_validate(_wire()["requests"]["run.complete"])
    assert progress.checks and complete.checks == progress.checks
    assert {check.source for check in progress.checks} == {"hook"}
    assert len({check.check_id for check in progress.checks}) == len(progress.checks)


def test_the_plugin_and_server_agree_on_the_repository_id() -> None:
    repo = _wire()["repo"]
    assert repo_id_of(repo["canonical"]) == repo["repo_id"]
    assert repo_tag(repo["remote"]).removeprefix("repo:") == repo["repo_id"]
    assert _wire()["requests"]["run.begin"]["repo"] == repo["canonical"]


def test_the_close_sends_again_the_commits_a_report_sent() -> None:
    # A sha the run holds is not stored again, so the close's range adds none.
    commit = RunProgressInput.model_validate(_wire()["requests"]["run.progress.commit"])
    complete = RunCompleteInput.model_validate(_wire()["requests"]["run.complete"])
    assert commit.commits and complete.commits == commit.commits
    # The report names the branch and HEAD the commit left the checkout at.
    assert (commit.branch, commit.head_sha) == (commit.commits[0].branch, commit.commits[0].sha)


def test_a_pull_request_report_names_its_branch() -> None:
    # The run's marker on the pull request takes the run's branch as the call leaves it.
    pr = RunProgressInput.model_validate(_wire()["requests"]["run.progress.pr"])
    assert pr.pr_number and pr.branch and not pr.commits


def test_a_brief_save_names_the_session_run() -> None:
    begin = _wire()["requests"]["run.begin"]
    brief = SessionBriefSaveInput.model_validate(_wire()["requests"]["session.brief_save"])
    assert (brief.run_id, brief.session_id) == (begin["run_id"], begin["session_id"])


def test_the_plugin_reads_run_intent_answers_the_server_gives() -> None:
    # The answer the plugin renders, and each overlap it words, are the server's shapes.
    RunIntentOutput.model_validate(_wire()["responses"]["run.intent"])
    rows = json.loads((_PLUGIN / "tests/fixtures/overlaps.json").read_text())["rows"]
    kinds = set()
    for row in rows:
        overlap = Overlap.model_validate(row["overlap"])
        kinds.add((overlap.kind, overlap.direction, overlap.hidden))
        # A hidden overlap names nothing of the other run.
        if overlap.hidden:
            assert overlap.model_dump(exclude_defaults=True).keys() <= {
                "kind",
                "direction",
                "path",
                "symbol",
                "hidden",
            }
    assert len(kinds) == len(rows) == 8


def test_the_health_keys_the_plugin_keeps_are_in_the_servers_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keys the plugin keeps from `GET /v1/health` (lib/run-flags.mjs) are in the
    answer the route serves, with the type the plugin reads."""
    answer = _health(monkeypatch).get("/v1/health").json()
    for key, value in _wire()["responses"]["health"].items():
        assert key in answer, key
        assert type(answer[key]) is type(value), key


def test_a_run_intent_body_names_the_repository_as_the_begin_does() -> None:
    begin = _wire()["requests"]["run.begin"]
    for key in ("run.intent.first_edit", "run.intent.diff"):
        intent = RunIntentInput.model_validate(_wire()["requests"][key])
        assert (intent.repo, intent.run_id, intent.session_id) == (
            begin["repo"],
            begin["run_id"],
            begin["session_id"],
        )
        # The branch is the run's last report's, never the call's.
        assert intent.branch == ""


def test_an_asked_decision_names_its_run_and_leaves_the_person_to_the_server() -> None:
    # The server makes an in-session decision the run's person's only from the run the
    # body names; the body names no person, so a captured answer cannot claim one. It
    # names no session either: a team decision keeps one live row under its key.
    begin = _wire()["requests"]["run.begin"]
    body = _wire()["requests"]["decision.record.in_session"]
    decision = DecisionRecordInput.model_validate(body)
    assert (decision.run_id, decision.session_id) == (begin["run_id"], "-")
    assert decision.answered_via == "in_session"
    assert decision.decision_maker == ""
    assert "user_id" not in body and "addressed_to" not in body


def test_the_plugin_reads_the_question_counts_the_server_gives() -> None:
    # The session start counts a question inbox's blocked rows marked for the caller.
    counts = TaskCountsOutput.model_validate(_wire()["responses"]["task.counts"]).counts
    assert {(row.status, row.for_me) for row in counts if row.inbox.startswith("questions-")} == {
        ("blocked", True),
        ("blocked", False),
    }


def test_the_plugin_reads_the_runs_and_questions_the_server_gives() -> None:
    # The listing script words these answers; the node tests hold it to the same rows.
    runs = RunActiveOutput.model_validate(_wire()["responses"]["run.active"])
    assert runs.runs and set(runs.namespaces_read) == {run.namespace for run in runs.runs}
    # Each column the listing asks for is one the server reads (an unknown one is
    # dropped without a word), and a row holds those and the identity columns only.
    fields = _wire()["requests"]["task.list.questions"]["fields"]
    assert set(fields) <= set(TASK_READ_FIELDS)
    questions = TaskListOutput.model_validate(_wire()["responses"]["task.list"])
    assert questions.tasks
    for task in questions.tasks:
        assert task.keys() <= {*fields, "org", "inbox", "task_id", "status", "version"}


def test_the_listing_script_calls_only_read_only_ops() -> None:
    """`bin/loom-runs.mjs` sends no op outside READ_OPS (its `read` throws first), and
    each of those is a read the server declares as one: the listing changes nothing."""
    claude = (_PLUGIN / "bin/loom-runs.mjs").read_text()
    codex = (_ROOT / "integrations/codex-plugin/bin/loom-runs.mjs").read_text()
    assert codex == claude
    found = re.search(r"READ_OPS = Object\.freeze\(\[([^\]]*)\]\)", claude)
    assert found, "bin/loom-runs.mjs declares READ_OPS"
    ops = re.findall(r'"([a-z_.]+)"', found.group(1))
    assert ops
    for op in ops:
        assert OPERATIONS_BY_NAME[op].read_only, op
