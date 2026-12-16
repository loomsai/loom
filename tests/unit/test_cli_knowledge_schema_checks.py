"""`loom knowledge schema-checks list|run|show|set|detach`: the bodies and timeouts each
command sends, what it prints, which answers stop it, the waits it takes and its exit
code.

The scripted server answers a run from its target's own list of answers and every other
op from that op's list. Every 200 answer is built through the op's output model and
every body is checked against the op's input model, so a field the server renames fails
here."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_schema_checks as cli
from server.cli import knowledge_source
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
    RateLimitedError,
    ValidationError,
)
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.cli_notes import NOTED, NOTES

LIST = "knowledge.schema_checks.list"
RUN = "knowledge.schema_checks.run"
GET = "knowledge.schema_checks.get"
SET = "knowledge.schema_checks.set"
MEMORY_GET = "memory.get"
DOCUMENT_GET = "knowledge.get"
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
AT = "2030-01-02T03:04:05Z"

Answer = tuple[int, dict[str, Any]]
Target = tuple[str, str, str]


def _served(op: str, payload: dict[str, Any]) -> Answer:
    """A 200 answer as the op serves it."""
    model = OPERATIONS_BY_NAME[op].output_model
    return 200, json.loads(model.model_validate(payload).model_dump_json())


def _refused(error: LoomServerError) -> Answer:
    """A refusal as the HTTP transport serves the server's error."""
    return error.status_code, {"detail": error.to_detail()}


def _sendable(op: str, body: dict[str, Any]) -> None:
    """Fails on a body the op's input model refuses, and on a key the model does not
    name: a model ignores a key it does not know, so validation alone would let a
    renamed optional field through."""
    assert op in OPERATIONS_BY_NAME, f"an op the server does not serve: {op}"
    model = OPERATIONS_BY_NAME[op].input_model
    model.model_validate(body)
    assert set(body) <= set(model.model_fields), (
        f"{op} has no field {set(body) - set(model.model_fields)}"
    )


def _last(outcome: str) -> dict[str, Any]:
    return {
        "result_id": "r1",
        "outcome": outcome,
        "checked_at": AT,
        "of_current_content": True,
        "of_current_definition": True,
    }


def _summary(target: Target, state: str = "passed") -> dict[str, Any]:
    kind, key, agent = target
    ran = state in ("passed", "drift", "unable")
    return {
        "target_kind": kind,
        "target_key": key,
        "agent": agent,
        "source": "warehouse",
        "definition_id": "d1",
        "defined_at": AT,
        "of_current_content": state not in ("missing", "out_of_date"),
        "state": state,
        "last_result": _last(state) if ran else None,
    }


def _listed(
    targets: list[Target], states: list[str] | None = None, counts: dict[str, Any] | None = None
) -> Answer:
    states = states or ["passed"] * len(targets)
    items = [_summary(t, s) for t, s in zip(targets, states, strict=True)]
    return _served(LIST, {"items": items, "counts": counts or {"total": len(items)}})


def _ran(
    target: Target,
    outcome: str = "passed",
    reason: str | None = None,
    ok_count: int = 3,
    findings: list[dict[str, Any]] | None = None,
) -> Answer:
    kind, key, agent = target
    item = {
        **_summary(target, outcome),
        "objects": [{"database": "db", "table": "t", "column": "c"}],
        "defined_by": "admin",
    }
    result = {
        "result_id": "r1",
        "definition_id": "d1",
        "source": "warehouse",
        "outcome": outcome,
        "reason": reason,
        "checked_at": AT,
        "checked_by": "runner",
        "of_current_content": True,
        "of_current_definition": True,
        "target_version": 7,
        "target_version_text": "7",
        "ok_count": ok_count,
        "findings": findings or [],
    }
    return _served(RUN, {"item": item, "result": result})


def _finding(column: str, finding: str, expected: str = "", live: str = "") -> dict[str, Any]:
    return {
        "database": "db",
        "table": "events",
        "column": column,
        "finding": finding,
        "expected": expected,
        "live_type": live,
    }


CONFLICT = _refused(PreconditionFailedError("the check is attached to earlier content"))
DETACHED = _refused(ValidationError("a has no schema check"))
NO_ANSWER: Answer = (0, {"detail": "URLError: refused"})


def _named(status: int, body: dict[str, Any] | None = None) -> Answer:
    """An answer that is not about one target: no Loom answer, or a status with Loom's
    envelope and no wait."""
    if status == 0:
        return NO_ANSWER
    return status, body or {"detail": {"code": "SOME_CODE", "message": "refused"}}


class Scripted:
    """A server that records every call and answers each target from its own list of
    answers, and a sleep that records each wait."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sleeps: list[float] = []
        self.lists: list[Answer] = []
        self.runs: dict[Target, list[Answer]] = {}
        # One list of answers an op, popped in order.
        self.answers: dict[str, list[Answer]] = {GET: [], SET: [], MEMORY_GET: [], DOCUMENT_GET: []}
        self.in_flight = 0
        self.overlapped = False
        self.threads: set[int] = set()

    def post(
        self, base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> Answer:
        self.in_flight += 1
        self.overlapped = self.overlapped or self.in_flight > 1
        self.threads.add(threading.get_ident())
        # None: the command left `post_op`'s own default in place.
        self.calls.append({"op": op, "body": body, "timeout": timeout})
        _sendable(op, body)
        try:
            if op == LIST:
                return self.lists.pop(0)
            if op == RUN:
                target = (body["target_kind"], body["target_key"], body.get("agent", "-"))
                answers = self.runs[target]
                assert answers, f"a call the test did not script: {target}"
                return answers.pop(0)
            assert op in self.answers, f"an op the command should not call: {op}"
            assert self.answers[op], f"a call the test did not script: {op}"
            return self.answers[op].pop(0)
        finally:
            self.in_flight -= 1

    def ops(self) -> list[str]:
        return [c["op"] for c in self.calls]

    def targets(
        self, *scripts: tuple[Target, list[Answer]], states: list[str] | None = None
    ) -> None:
        """List these targets, in this order, and answer each from its own script."""
        self.runs = {target: list(answers) for target, answers in scripts}
        self.lists = [_listed([target for target, _ in scripts], states)]

    def run_calls(self) -> list[Target]:
        return [
            (c["body"]["target_kind"], c["body"]["target_key"], c["body"].get("agent", "-"))
            for c in self.calls
            if c["op"] == RUN
        ]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Scripted:
    scripted = Scripted()
    monkeypatch.setattr(knowledge_source, "connect", lambda args: (args.token, "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", scripted.post)
    monkeypatch.setattr(cli, "_sleep", scripted.sleeps.append)
    return scripted


def _go(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_schema_checks_cli(parser.add_subparsers())
    args = parser.parse_args(["schema-checks", *argv])
    return int(args.func(args))


def _all() -> int:
    return _go(["run", "--all", *COMMON])


A: Target = ("memory", "a", "-")
B: Target = ("memory", "b", "bot")
C: Target = ("document", "docs://c", "-")
D: Target = ("document", "docs://d", "-")


def test_list_prints_one_line_a_check_and_the_served_counts(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    # Under a filter the counts cover every attached check, so they differ from the items.
    counts = {"total": 9, "by_state": {"drift": 1, "never_run": 2, "passed": 6}}
    server.lists = [_listed([A, B], ["drift", "never_run"], counts)]
    assert _go(["list", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "drift\tmemory\ta\t-\twarehouse\t2030-01-02T03:04:05Z",
        "never_run\tmemory\tb\tbot\twarehouse\t-",
        "total 9\tdrift 1\tnever_run 2\tpassed 6",
    ]


def test_list_sends_the_states_it_was_given(server: Scripted) -> None:
    server.lists = [_listed([]), _listed([])]
    assert _go(["list", "--state", "drift", "--state", "unable", *COMMON]) == 0
    assert _go(["list", *COMMON]) == 0
    scope = {"org": "acme", "namespace": "docs"}
    assert server.calls == [
        {"op": LIST, "body": {**scope, "state": ["drift", "unable"]}, "timeout": None},
        {"op": LIST, "body": scope, "timeout": None},
    ]


def test_a_namespace_with_no_check_lists_the_count_line_only(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.lists = [_listed([])]
    assert _go(["list", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == ["total 0"]


def test_a_key_with_a_control_character_is_printed_escaped(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile: Target = ("memory", "a\tb\nc\x1b[2Jd", "-")
    server.lists = [_listed([hostile])]
    server.runs = {hostile: [_ran(hostile)]}
    assert _go(["list", *COMMON]) == 0
    assert _go(["run", hostile[1], "--kind", "memory", *COMMON]) == 0
    escaped = "a\\tb\\nc\\x1b[2Jd"
    assert capsys.readouterr().out.splitlines() == [
        f"passed\tmemory\t{escaped}\t-\twarehouse\t2030-01-02T03:04:05Z",
        "total 1",
        f"passed\tmemory\t{escaped}\t-\t3\tr1",
    ]


def test_run_sends_the_target_and_the_ops_timeout(server: Scripted) -> None:
    server.runs = {B: [_ran(B)], A: [_ran(A)]}
    assert _go(["run", "b", "--kind", "memory", "--agent", "bot", *COMMON]) == 0
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    scope = {"org": "acme", "namespace": "docs", "target_kind": "memory"}
    assert server.calls == [
        {"op": RUN, "body": {**scope, "target_key": "b", "agent": "bot"}, "timeout": 135},
        # Without --agent the op's default applies.
        {"op": RUN, "body": {**scope, "target_key": "a"}, "timeout": 135},
    ]
    assert cli.RUN_TIMEOUT_S == OPERATIONS_BY_NAME[RUN].client_timeout_s == 135


def test_all_runs_every_listed_target_in_the_lists_order(server: Scripted) -> None:
    states = ["missing", "passed", "out_of_date", "never_run"]
    server.targets((C, [CONFLICT]), (D, [_ran(D)]), (A, [CONFLICT]), (B, [_ran(B)]), states=states)
    assert _all() == 4
    assert server.calls[0] == {
        "op": LIST,
        "body": {"org": "acme", "namespace": "docs"},
        "timeout": None,
    }
    assert [c["op"] for c in server.calls] == [LIST, RUN, RUN, RUN, RUN]
    assert server.run_calls() == [C, D, A, B]
    scope = {"org": "acme", "namespace": "docs"}
    assert server.calls[4]["body"] == {
        **scope,
        "target_kind": "memory",
        "target_key": "b",
        "agent": "bot",
    }
    assert {c["timeout"] for c in server.calls[1:]} == {cli.RUN_TIMEOUT_S}


UNABLE_A = _ran(A, "unable", reason="timeout", ok_count=0)
DRIFT_B = _ran(B, "drift", findings=[_finding("id", "column_missing")])


@pytest.mark.parametrize(
    ("scripts", "code"),
    [
        ([(A, [_ran(A)]), (B, [_ran(B)])], 0),
        ([(C, [_ran(C)]), (A, [UNABLE_A])], 3),
        ([(A, [UNABLE_A]), (C, [CONFLICT])], 4),
        ([(C, [CONFLICT]), (B, [DRIFT_B]), (A, [UNABLE_A])], 5),
        ([(B, [DRIFT_B]), (C, [_named(401)])], 5),
        ([(A, [_ran(A)]), (C, [NO_ANSWER])], 1),
    ],
    ids=["passed", "unable", "not-run", "drift", "drift-then-401", "passed-then-no-answer"],
)
def test_the_exit_code_is_the_worst_outcome(
    server: Scripted, scripts: list[tuple[Target, list[Answer]]], code: int
) -> None:
    server.targets(*scripts)
    assert _all() == code


def test_a_409_is_reported_for_its_target_and_the_loop_goes_on(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.targets((A, [CONFLICT]), (B, [_ran(B)]))
    assert _all() == 4
    assert capsys.readouterr().out.splitlines() == [
        "not_run\tmemory\ta\t-\t"
        "HTTP 409 PRECONDITION_FAILED: the check is attached to earlier content",
        "passed\tmemory\tb\tbot\t3\tr1",
        "listed 2\tpassed 1\tunable 0\tnot_run 1\tdrift 0\tunanswered 0",
    ]
    assert server.run_calls() == [A, B]


def test_a_check_detached_since_the_list_is_not_run(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.targets((A, [DETACHED]), (B, [_ran(B)]))
    assert _all() == 4
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "not_run\tmemory\ta\t-\tHTTP 422 VALIDATION_FAILED: a has no schema check"
    assert server.run_calls() == [A, B]


WAITS = [
    OverloadedError("this check ran a moment ago", retry_after_s=7),
    BackendUnavailableError("the write fence stayed busy", retry_after_s=7),
    RateLimitedError("over the namespace's rate", retry_after_s=7),
]


@pytest.mark.parametrize("error", WAITS, ids=[e.code for e in WAITS])
def test_a_503_waits_the_seconds_it_names_once(
    server: Scripted, capsys: pytest.CaptureFixture[str], error: LoomServerError
) -> None:
    server.runs = {A: [_refused(error), _ran(A)]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    assert server.sleeps == [7]
    assert server.run_calls() == [A, A]

    server.sleeps.clear()
    server.calls.clear()
    capsys.readouterr()
    server.targets((A, [_refused(error), _refused(error)]), (B, [_ran(B)]))
    assert _all() == 4
    assert server.sleeps == [7]
    assert server.run_calls() == [A, A, B]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"not_run\tmemory\ta\t-\tHTTP {error.status_code} {error.code}: ")
    assert out[1] == "passed\tmemory\tb\tbot\t3\tr1"


def test_a_wait_of_less_than_a_second_is_one_second(server: Scripted) -> None:
    server.runs = {A: [_refused(OverloadedError("busy", retry_after_s=0)), _ran(A)]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    assert server.sleeps == [1]


PAGE = "<html>Service Unavailable: POST /v1/knowledge.schema_checks.run for a</html>"


@pytest.mark.parametrize(
    "answer",
    [(503, {"detail": PAGE}), (503, {"detail": {"code": "OVERLOADED", "message": "draining"}})],
    ids=["a-string-detail", "no-seconds"],
)
def test_a_refusal_that_names_no_seconds_stops_the_loop(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer
) -> None:
    server.targets((A, [answer]), (B, [_ran(B)]))
    assert _all() == 1
    assert server.sleeps == []
    assert server.run_calls() == [A]
    streams = capsys.readouterr()
    assert "html" not in streams.out + streams.err
    assert streams.err.startswith(f"{RUN} → HTTP 503 ")
    assert streams.out.splitlines() == [
        "listed 2\tpassed 0\tunable 0\tnot_run 0\tdrift 0\tunanswered 2"
    ]


def test_the_waits_of_one_command_stop_at_the_budget(server: Scripted) -> None:
    older = _refused(OverloadedError("not every replica records schema checks", retry_after_s=30))
    six: list[Target] = [("memory", f"k{n}", "-") for n in range(6)]
    server.targets(*[(target, [older, older]) for target in six])
    assert _all() == 4
    assert server.sleeps == [30, 30, 30, 30]
    assert sum(server.sleeps) == cli.WAIT_BUDGET_S
    calls = server.run_calls()
    assert [calls.count(target) for target in six] == [2, 2, 2, 2, 1, 1]


@pytest.mark.parametrize("status", [0, 401, 403, 404, 500])
def test_an_answer_that_is_not_about_one_target_stops_the_loop(
    server: Scripted, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    # A build without the op answers 404 with a string detail.
    answer = (404, {"detail": "Not Found"}) if status == 404 else _named(status)
    server.targets((A, [_ran(A)]), (B, [answer]), (C, [_ran(C)]), (D, [_ran(D)]))
    assert _all() == 1
    assert server.run_calls() == [A, B]
    streams = capsys.readouterr()
    (line,) = streams.err.splitlines()
    assert line.startswith(f"{RUN} → ")
    assert "stopped at memory b (agent bot)" in line
    assert "2 targets not called" in line
    assert streams.out.splitlines() == [
        "passed\tmemory\ta\t-\t3\tr1",
        "listed 4\tpassed 1\tunable 0\tnot_run 0\tdrift 0\tunanswered 3",
    ]


def test_one_target_that_gets_no_target_answer_exits_1(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs = {A: [_refused(AuthInsufficientError("writer needed on docs"))]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 1
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [
        f"{RUN} → HTTP 403 AUTH_INSUFFICIENT: writer needed on docs; stopped at memory a (agent -)"
    ]


def test_drift_prints_each_finding_and_unable_prints_its_reason(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    drift = [
        _finding("id", "column_missing", expected="UInt"),
        _finding("at", "type_changed", expected="DateTime", live="String"),
    ]
    refused = [_finding("secret", "not_granted")]
    server.targets(
        (A, [_ran(A, "drift", ok_count=1, findings=drift)]),
        (B, [_ran(B, "unable", reason="access_refused", ok_count=2, findings=refused)]),
        (C, [_ran(C, "unable", reason="timeout", ok_count=0)]),
    )
    assert _all() == 5
    assert capsys.readouterr().out.splitlines() == [
        "drift\tmemory\ta\t-\t2\tr1",
        "  column_missing\tdb.events.id\tUInt\t",
        "  type_changed\tdb.events.at\tDateTime\tString",
        "unable\tmemory\tb\tbot\taccess_refused\tr1",
        "  not_granted\tdb.events.secret\t\t",
        "unable\tdocument\tdocs://c\t-\ttimeout\tr1",
        "listed 3\tpassed 0\tunable 2\tnot_run 0\tdrift 1\tunanswered 0",
    ]


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        ((200, {"item": {}, "result": {"outcome": "skipped"}}), "skipped"),
        ((200, {"item": {}}), ""),
        ((200, {"result": "passed"}), ""),
    ],
    ids=["an-unknown-outcome", "no-result", "a-result-that-is-no-object"],
)
def test_an_outcome_this_build_does_not_know_is_never_exit_0(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer, shown: str
) -> None:
    server.runs = {A: [answer]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 4
    assert capsys.readouterr().out.splitlines() == [f"not_run\tmemory\ta\t-\t{shown}"]


def test_no_check_attached_exits_0_and_runs_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.lists = [_listed([])]
    assert _all() == 0
    assert [c["op"] for c in server.calls] == [LIST]
    assert capsys.readouterr().out.splitlines() == ["No schema check is attached in docs."]


LIST_FAILURES = [
    _named(403),
    _named(500),
    NO_ANSWER,
    (200, {"detail": "a page"}),
    (200, {"items": ["memory"]}),
]
LIST_FAILURE_IDS = ["403", "500", "no-answer", "a-200-with-no-items", "items-that-are-no-checks"]


@pytest.mark.parametrize("answer", LIST_FAILURES, ids=LIST_FAILURE_IDS)
@pytest.mark.parametrize("command", [["list"], ["run", "--all"]], ids=["list", "run-all"])
def test_a_failed_list_exits_1_and_runs_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer, command: list[str]
) -> None:
    server.lists = [answer]
    assert _go([*command, *COMMON]) == 1
    assert [c["op"] for c in server.calls] == [LIST]
    streams = capsys.readouterr()
    assert streams.out == ""
    (line,) = streams.err.splitlines()
    if answer[0] in (0, 200):
        assert line.startswith(f"{LIST} → no Loom answer: ")
    else:
        assert line == f"{LIST} → HTTP {answer[0]} SOME_CODE: refused"


def test_a_list_refused_with_a_wait_is_read_once_more(server: Scripted) -> None:
    server.lists = [_refused(OverloadedError("a head is unsettled", retry_after_s=1)), _listed([])]
    assert _go(["list", *COMMON]) == 0
    assert server.sleeps == [1]
    assert [c["op"] for c in server.calls] == [LIST, LIST]


@pytest.mark.parametrize(
    "argv",
    [
        ["run"],
        ["run", "a", "--kind", "memory", "--all"],
        ["run", "a"],
        ["run", "--all", "--kind", "memory"],
        ["run", "--all", "--agent", "bot"],
    ],
    ids=["neither", "both", "no-kind", "kind-with-all", "agent-with-all"],
)
def test_a_wrong_command_line_is_refused_before_any_request(
    server: Scripted, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert _go([*argv, *COMMON]) == 2
    assert server.calls == []
    streams = capsys.readouterr()
    assert streams.out == ""
    assert len(streams.err.splitlines()) == 1


@pytest.mark.parametrize(
    "command",
    [
        ["list"],
        ["run", "--all"],
        ["run", "a", "--kind", "memory"],
        ["show", "a", "--kind", "memory"],
        ["set", "a", "--kind", "memory", "--from", "FILE"],
        ["set", "a", "--kind", "memory", "--from", "FILE", "--apply"],
        ["detach", "a", "--kind", "memory"],
        ["detach", "a", "--kind", "memory", "--apply"],
    ],
    ids=lambda command: " ".join(a for a in command if a.startswith("--") or a == command[0]),
)
def test_an_agent_without_a_token_is_refused(
    server: Scripted, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]
) -> None:
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: True)
    path = _file(tmp_path, DECLARED)
    assert _go([*(path if a == "FILE" else a for a in command), *COMMON]) == 2
    assert server.calls == []


def test_the_token_is_never_printed(server: Scripted, capsys: pytest.CaptureFixture[str]) -> None:
    secret = "eyJhbGciOiJub25lIn0.c2VjcmV0.c2ln"
    flags = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", secret]
    server.runs = {A: [CONFLICT]}
    assert _go(["run", "a", "--kind", "memory", *flags]) == 4
    # A proxy's page that echoes the request it refused.
    page = f"<html>POST /v1/{RUN} Authorization: Bearer {secret}</html>"
    server.targets((A, [(502, {"detail": page})]), (B, [_ran(B)]))
    assert _go(["run", "--all", *flags]) == 1
    streams = capsys.readouterr()
    assert secret not in streams.out + streams.err
    assert f"{RUN} → HTTP 502 Bad Gateway; stopped at memory a (agent -)" in streams.err


def test_five_hundred_targets_with_refusals_and_a_server_that_stops_answering(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = _refused(OverloadedError("this check ran a moment ago", retry_after_s=10))

    def script(n: int) -> tuple[Target, list[Answer]]:
        target: Target = ("memory", f"k{n:03d}", "-")
        if n == 400:
            return target, [NO_ANSWER]
        if n % 11 == 0:
            return target, [CONFLICT]
        if n % 13 == 0:
            return target, [_ran(target, "drift", findings=[_finding("id", "column_missing")])]
        if n % 7 == 0:
            return target, [refused, _ran(target)]
        return target, [_ran(target)]

    scripts = [script(n) for n in range(1, 501)]
    server.targets(*scripts)
    assert _all() == 5
    assert [c["op"] for c in server.calls].count(LIST) == 1
    assert not server.overlapped
    assert server.threads == {threading.get_ident()}
    calls = server.run_calls()
    # No call follows the one that got no answer, and the calls are in the list's order.
    assert calls[-1] == scripts[399][0]
    assert calls == sorted(calls)
    assert {c for c in calls} == {target for target, _ in scripts[:400]}
    # Twelve waits of ten seconds; after them a refused target gets one call.
    assert server.sleeps == [10] * 12
    assert sum(server.sleeps) == cli.WAIT_BUDGET_S
    assert len(server.calls) == 413
    streams = capsys.readouterr()
    assert streams.out.splitlines()[-1] == (
        "listed 500\tpassed 299\tunable 0\tnot_run 72\tdrift 28\tunanswered 101"
    )
    assert "stopped at memory k400 (agent -)" in streams.err
    assert "100 targets not called" in streams.err


@pytest.mark.parametrize("argv", [["list"], ["run", "--all"], ["run", "a", "--kind", "memory"]])
def test_a_tokenless_401_says_to_sign_in_once(
    server: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """Fails when a 401 to a call sent without a token ends the command with the refusal
    alone, or says to sign in more than once."""
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("", "none"))
    unauthorized: Answer = (401, {"detail": {"code": "AUTH_REQUIRED", "message": "no token"}})
    server.lists, server.runs = [unauthorized], {A: [unauthorized]}
    assert _go([*argv, "--namespace", "docs", "--org", "acme", "--server-url", "http://x"]) == 1
    shown = capsys.readouterr()
    err = shown.err.splitlines()
    assert err[0] == "not signed in; run `loom login --server http://x`" and len(err) == 2
    assert err[1].startswith("knowledge.schema_checks.") and "HTTP 401 AUTH_REQUIRED" in err[1]
    assert shown.out == "" and len(server.calls) == 1


# ---- show, set and detach ------------------------------------------------------

SHA = "ab" * 32
OTHER_SHA = "cd" * 32
EARLIER = "2030-01-01T03:04:05Z"
SCOPE = {"org": "acme", "namespace": "docs"}
TARGET_A = {"target_kind": "memory", "target_key": "a"}
GUIDE: Target = ("document", "docs://guide", "-")
SHOW_A = ["show", "a", "--kind", "memory", *COMMON]
DETACH_A = ["detach", "a", "--kind", "memory", *COMMON]
NO_CHECK_A = "No schema check is attached to memory a (agent -) in docs."

# The declaration as the server stores it: sorted by database, table and column.
OBJECTS = [
    {"database": "db", "table": "events", "column": "at", "type": "DateTime"},
    {"database": "db", "table": "events", "column": "id", "type": ""},
]
# The same declaration as a person writes it: another order, no `type` on a column that
# must only exist.
DECLARED = {
    "source": "warehouse",
    "objects": [
        {"database": "db", "table": "events", "column": "id"},
        {"database": "db", "table": "events", "column": "at", "type": "DateTime"},
    ],
}
DECLARED_AS_SENT = [
    {"database": "db", "table": "events", "column": "id", "type": ""},
    {"database": "db", "table": "events", "column": "at", "type": "DateTime"},
]


def _column(column: str, type_: str | None = None) -> dict[str, str]:
    entry = {"database": "db", "table": "events", "column": column}
    return entry if type_ is None else {**entry, "type": type_}


def _item(
    target: Target,
    state: str = "passed",
    objects: list[dict[str, str]] | None = None,
    **over: Any,
) -> dict[str, Any]:
    """An attached check as `get` and `set` serve it."""
    return {
        **_summary(target, state),
        "objects": OBJECTS if objects is None else objects,
        "defined_by": "user:ana",
        **over,
    }


def _got(
    item: dict[str, Any] | None,
    results: list[dict[str, Any]] | None = None,
    next_before: str | None = None,
) -> Answer:
    payload = {"found": item is not None, "item": item, "results": results or []}
    return _served(GET, {**payload, "next_before": next_before})


NOT_ATTACHED = _got(None)


def _result(result_id: str, outcome: str, checked_at: str = AT, **over: Any) -> dict[str, Any]:
    return {
        "result_id": result_id,
        "definition_id": "d1",
        "source": "warehouse",
        "outcome": outcome,
        "checked_at": checked_at,
        "checked_by": "sa:runner",
        "of_current_content": True,
        "of_current_definition": True,
        "target_version": 7,
        "target_version_text": "7",
        "ok_count": 0,
        **over,
    }


def _memory(agent: str = "-", user_id: str = "-", session_id: str = "-", sha: str = SHA) -> Answer:
    """`memory.get`'s answer for a row: the server serves the identity of the row."""
    row = {"agent": agent, "user_id": user_id, "session_id": session_id, "content_sha256": sha}
    return _served(MEMORY_GET, {"found": True, **row})


def _document(key: str, sha: str | None = SHA) -> Answer:
    text = {"content": "the first line", "line_count": 40, "content_sha256": sha}
    return _served(DOCUMENT_GET, {"found": True, "source_uri": key, **text})


NO_MEMORY = _served(MEMORY_GET, {"found": False})
NO_DOCUMENT = _served(DOCUMENT_GET, {"found": False, "source_uri": "docs://c"})


def _wrote(item: dict[str, Any] | None, changed: bool = True) -> Answer:
    return _served(SET, {"changed": changed, "item": item})


def _file(tmp_path: Path, value: Any) -> str:
    path = tmp_path / "check.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return str(path)


def _set(path: str, *flags: str, key: str = "a", kind: str = "memory") -> int:
    return _go(["set", key, "--kind", kind, "--from", path, *flags, *COMMON])


def test_show_prints_the_check_its_columns_and_each_result_with_its_id(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    drift = _finding("at", "type_changed", "DateTime", "String")
    results = [
        _result("r2", "drift", ok_count=1, findings=[drift]),
        _result("r1", "passed", EARLIER, ok_count=2, of_current_definition=False),
    ]
    item = _item(GUIDE, "drift", defined_at="2030-01-01T00:00:00Z")
    server.answers[GET] = [_got(item, results, EARLIER)]
    assert _go(["show", "docs://guide", "--kind", "document", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "drift\tdocument\tdocs://guide\t-\twarehouse\t2030-01-02T03:04:05Z",
        "defined\t2030-01-01T00:00:00Z\tuser:ana\td1",
        "objects\t2",
        "  db.events.at\tDateTime",
        "  db.events.id\t",
        "results\t2",
        "  r2\t2030-01-02T03:04:05Z\tdrift\t1\tsa:runner\tcurrent",
        "    type_changed\tdb.events.at\tDateTime\tString",
        "  r1\t2030-01-01T03:04:05Z\tpassed\t2\tsa:runner\tearlier definition",
        "older\t2030-01-01T03:04:05Z",
    ]
    body = {**SCOPE, "target_kind": "document", "target_key": "docs://guide"}
    assert server.calls == [{"op": GET, "body": body, "timeout": None}]


def test_show_sends_the_page_asked_and_says_where_older_results_start(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    unable = _result(
        "r3", "unable", reason="timeout", of_current_content=False, of_current_definition=False
    )
    server.answers[GET] = [_got(_item(B, "never_run"), [unable])]
    page = ["--agent", "bot", "--before", EARLIER, "--limit", "2"]
    assert _go(["show", "b", "--kind", "memory", *page, *COMMON]) == 0
    assert server.calls[0]["body"] == {
        **SCOPE,
        "target_kind": "memory",
        "target_key": "b",
        "agent": "bot",
        "before": EARLIER,
        "limit": 2,
    }
    out = capsys.readouterr().out.splitlines()
    assert out[5:] == [
        "results\t1",
        "  r3\t2030-01-02T03:04:05Z\tunable\ttimeout\tsa:runner\t"
        "earlier content, earlier definition",
    ]
    assert not [line for line in out if line.startswith("older")]


def test_show_json_prints_the_answer_whole(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    found = _got(_item(A), [_result("r1", "passed", ok_count=2)], EARLIER)
    for answer in (found, NOT_ATTACHED):
        server.answers[GET] = [answer]
        assert _go([*SHOW_A, "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == answer[1]


@pytest.mark.parametrize(
    ("argv", "op", "answer"),
    [
        (SHOW_A, GET, NOT_ATTACHED),
        (DETACH_A, GET, NOT_ATTACHED),
        ([*DETACH_A, "--apply"], SET, _wrote(None, changed=False)),
    ],
    ids=["show", "detach", "detach-apply"],
)
def test_a_target_with_no_check_is_said_and_exits_0(
    server: Scripted, capsys: pytest.CaptureFixture[str], argv: list[str], op: str, answer: Answer
) -> None:
    server.answers[op] = [answer]
    assert _go(argv) == 0
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [NO_CHECK_A]
    assert streams.err == ""
    assert server.ops() == [op]


def test_set_attaches_with_the_hash_of_the_memory_it_read(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _file(tmp_path, DECLARED)
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [_wrote(_item(A, "never_run"))]
    assert _set(path, "--apply") == 0
    fields = ["content_sha256", "agent", "user_id", "session_id"]
    declared = {"if_match_sha256": SHA, "source": "warehouse", "objects": DECLARED_AS_SENT}
    assert server.calls == [
        {"op": GET, "body": {**SCOPE, **TARGET_A, "limit": 1}, "timeout": None},
        {
            "op": MEMORY_GET,
            "body": {**SCOPE, "agent": "-", "memory_key": "a", "fields": fields},
            "timeout": None,
        },
        {"op": SET, "body": {**SCOPE, **TARGET_A, **declared}, "timeout": None},
    ]
    assert capsys.readouterr().out.splitlines() == [
        "attached\tmemory\ta\t-\twarehouse\td1\tnever_run",
        "  added\tdb.events.at\tDateTime",
        "  added\tdb.events.id\t",
    ]

    server.calls.clear()
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory(agent="bot")]
    server.answers[SET] = [_wrote(_item(B, "never_run"))]
    assert _set(path, "--apply", "--agent", "bot", key="b") == 0
    assert server.ops() == [GET, MEMORY_GET, SET]
    assert [c["body"]["agent"] for c in server.calls] == ["bot", "bot", "bot"]
    assert capsys.readouterr().out.splitlines()[0] == (
        "attached\tmemory\tb\tbot\twarehouse\td1\tnever_run"
    )


def test_set_reads_a_documents_hash_with_one_line_of_its_text(
    server: Scripted, tmp_path: Path
) -> None:
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[DOCUMENT_GET] = [_document("docs://c")]
    server.answers[SET] = [_wrote(_item(C, "never_run"))]
    assert _set(_file(tmp_path, DECLARED), "--apply", key="docs://c", kind="document") == 0
    assert server.calls[1] == {
        "op": DOCUMENT_GET,
        "body": {**SCOPE, "source_uri": "docs://c", "lines": {"start": 1, "end": 1}},
        "timeout": None,
    }
    assert server.calls[2]["body"]["if_match_sha256"] == SHA
    assert server.ops() == [GET, DOCUMENT_GET, SET]


def test_set_without_apply_prints_the_difference_and_writes_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stored = [_column("at", "DateTime"), _column("id", ""), _column("old", "String")]
    declared = [
        _column("at", "Nullable(DateTime)"),
        _column("id", "UInt"),
        _column("new", "String"),
    ]
    server.answers[GET] = [_got(_item(A, objects=stored))]
    server.answers[MEMORY_GET] = [_memory()]
    assert _set(_file(tmp_path, {"source": "lake", "objects": declared})) == 0
    assert capsys.readouterr().out.splitlines() == [
        "change\tmemory\ta\t-\tlake",
        "  source\twarehouse\tlake",
        "  type\tdb.events.id\t\tUInt",
        "  added\tdb.events.new\tString",
        "  removed\tdb.events.old\tString",
    ]
    assert server.ops() == [GET, MEMORY_GET]


def test_a_wrapper_around_a_type_is_no_change(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    wrapped = [_column("id"), _column("at", " LowCardinality(Nullable(DateTime)) ")]
    server.answers[GET] = [_got(_item(A))]
    server.answers[MEMORY_GET] = [_memory()]
    assert _set(_file(tmp_path, {"source": "warehouse", "objects": wrapped})) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged\tmemory\ta\t-\twarehouse"]

    # A line prints a type as it would be stored.
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    more = [_column("new", "Nullable(String)")]
    assert _set(_file(tmp_path, {"source": "warehouse", "objects": more})) == 0
    assert capsys.readouterr().out.splitlines() == [
        "attach\tmemory\ta\t-\twarehouse",
        "  added\tdb.events.new\tString",
    ]


def test_set_binds_a_check_of_earlier_content_to_the_content_as_it_is_now(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _file(tmp_path, DECLARED)
    server.answers[GET] = [_got(_item(A, "out_of_date"))]
    server.answers[MEMORY_GET] = [_memory()]
    assert _set(path) == 0
    assert capsys.readouterr().out.splitlines() == [
        "change\tmemory\ta\t-\twarehouse",
        "  content\tcurrent",
    ]
    assert SET not in server.ops()

    server.answers[GET] = [_got(_item(A, "out_of_date"))]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [_wrote(_item(A, "never_run", definition_id="d2"))]
    assert _set(path, "--apply") == 0
    assert capsys.readouterr().out.splitlines() == [
        "changed\tmemory\ta\t-\twarehouse\td2\tnever_run",
        "  content\tcurrent",
    ]
    assert server.calls[-1]["op"] == SET
    assert server.calls[-1]["body"]["if_match_sha256"] == SHA


def test_set_that_declares_what_is_stored_says_unchanged(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _file(tmp_path, DECLARED)
    server.answers[GET] = [_got(_item(A))]
    server.answers[MEMORY_GET] = [_memory()]
    assert _set(path) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged\tmemory\ta\t-\twarehouse"]
    assert server.ops() == [GET, MEMORY_GET]

    server.answers[GET] = [_got(_item(A))]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [_wrote(_item(A), changed=False)]
    assert _set(path, "--apply") == 0
    assert capsys.readouterr().out.splitlines() == [
        "unchanged\tmemory\ta\t-\twarehouse\td1\tpassed"
    ]


def test_set_reads_the_answer_of_show_json(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    server.answers[GET] = [_got(_item(A, "out_of_date"), [_result("r1", "passed")], EARLIER)]
    assert _go([*SHOW_A, "--json"]) == 0
    shown = capsys.readouterr().out
    # Kept for another target: the file's own target is not read.
    for path in (_file(tmp_path, shown), "-"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(shown))
        server.calls.clear()
        server.answers[GET] = [NOT_ATTACHED]
        server.answers[MEMORY_GET] = [_memory(agent="bot")]
        server.answers[SET] = [_wrote(_item(B, "never_run"))]
        assert _set(path, "--apply", "--agent", "bot", key="b") == 0
        assert server.calls[-1]["body"] == {
            **SCOPE,
            "target_kind": "memory",
            "target_key": "b",
            "agent": "bot",
            "if_match_sha256": SHA,
            "source": "warehouse",
            "objects": OBJECTS,
        }


TWICE = {"source": "warehouse", "objects": [_column("id"), _column("at"), _column("id", "UInt")]}
NO_DECLARATIONS = [
    ("[]", "--from: expected a JSON object that holds source and objects"),
    ("{not json", None),
    ({"objects": [_column("id")]}, "--from: source must be the name of a registered source"),
    (
        {"source": "warehouse", "objects": []},
        "--from: objects must list at least one column; detach removes a check",
    ),
    (
        {"source": "warehouse", "objects": [_column("id"), {"database": "db", "table": "events"}]},
        "--from: objects[1] needs database, table and column as text",
    ),
    (
        {"source": "warehouse", "objects": ["db.events.id"]},
        "--from: objects[0] needs database, table and column as text",
    ),
    (
        {"source": "warehouse", "objects": [{**_column("id"), "type": 3}]},
        "--from: objects[0] needs database, table and column as text",
    ),
    (TWICE, "--from: objects[2]: db.events.id is declared twice"),
]
NO_DECLARATION_IDS = [
    "a-list",
    "no-json",
    "no-source",
    "no-objects",
    "no-column",
    "an-entry-that-is-no-object",
    "a-type-that-is-no-text",
    "twice",
]


@pytest.mark.parametrize(("written", "line"), NO_DECLARATIONS, ids=NO_DECLARATION_IDS)
@pytest.mark.parametrize("apply", [[], ["--apply"]], ids=["dry-run", "apply"])
def test_a_file_that_is_no_declaration_is_refused_before_any_request(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    written: Any,
    line: str | None,
    apply: list[str],
) -> None:
    path = _file(tmp_path, written)
    assert _set(path, *apply) == 2
    assert server.calls == []
    streams = capsys.readouterr()
    assert streams.out == ""
    (shown,) = streams.err.splitlines()
    assert shown == (line or f"--from: cannot read {path} (not UTF-8 JSON)")


def test_a_missing_file_and_a_kind_with_no_content_read_are_refused_before_any_request(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    missing = str(tmp_path / "none.json")
    assert _set(missing, "--apply") == 2
    assert capsys.readouterr().err.splitlines() == [
        f"--from: cannot read {missing} (No such file or directory)"
    ]
    assert _set(_file(tmp_path, DECLARED), "--apply", kind="table") == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == ["--kind: set binds the content of a memory or a document"]
    assert streams.out == ""
    assert server.calls == []


NO_HASH = "{} was served without a content hash, so no check binds it. Nothing was saved."
NOT_SHARED = (
    "no live {} is shared in docs; a check binds content the namespace shares. Nothing was saved."
)
UNBOUND = [
    ("memory", "a", [], NO_MEMORY, NOT_SHARED.format("memory a (agent -)")),
    ("memory", "a", [], _memory(agent="bot"), NOT_SHARED.format("memory a (agent -)")),
    (
        "memory",
        "b",
        ["--agent", "bot"],
        _memory(agent="bot", session_id="s1"),
        NOT_SHARED.format("memory b (agent bot)"),
    ),
    ("memory", "a", [], _memory(user_id="ana"), NOT_SHARED.format("memory a (agent -)")),
    ("memory", "a", [], _memory(sha=""), NO_HASH.format("memory a (agent -)")),
    ("document", "docs://c", [], NO_DOCUMENT, NOT_SHARED.format("document docs://c (agent -)")),
    (
        "document",
        "docs://c",
        [],
        _document("docs://c", sha=None),
        NO_HASH.format("document docs://c (agent -)"),
    ),
]
UNBOUND_IDS = [
    "memory-not-found",
    "another-agents-row",
    "another-sessions-row",
    "one-users-row",
    "an-empty-hash",
    "document-not-found",
    "a-null-hash",
]


@pytest.mark.parametrize(("kind", "key", "flags", "content", "line"), UNBOUND, ids=UNBOUND_IDS)
@pytest.mark.parametrize("apply", [[], ["--apply"]], ids=["dry-run", "apply"])
def test_content_with_no_hash_to_bind_is_not_written(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
    key: str,
    flags: list[str],
    content: Answer,
    line: str,
    apply: list[str],
) -> None:
    read = MEMORY_GET if kind == "memory" else DOCUMENT_GET
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[read] = [content]
    assert _set(_file(tmp_path, DECLARED), *flags, *apply, key=key, kind=kind) == 1
    assert server.ops() == [GET, read]
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [line]


def test_content_that_changed_while_the_command_ran_is_not_written_again(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _file(tmp_path, DECLARED)
    changed = PreconditionFailedError(
        "the content changed since it was read", current_sha256=OTHER_SHA
    )
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [_refused(changed)]
    assert _set(path, "--apply") == 1
    assert server.ops() == [GET, MEMORY_GET, SET]
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [
        f"{SET} → HTTP 409 PRECONDITION_FAILED: the content changed since it was read",
        "The content changed while the command ran. Nothing was saved. Run the command again.",
    ]

    server.calls.clear()
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [(409, {"detail": {"code": "CONFLICT", "message": "busy"}})]
    assert _set(path, "--apply") == 1
    assert server.ops() == [GET, MEMORY_GET, SET]
    assert capsys.readouterr().err.splitlines() == [f"{SET} → HTTP 409 CONFLICT: busy"]


def test_detach_without_apply_names_the_check_and_writes_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers[GET] = [_got(_item(B, "drift"))]
    assert _go(["detach", "b", "--kind", "memory", "--agent", "bot", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == ["detach\tmemory\tb\tbot\twarehouse\t2"]
    body = {**SCOPE, "target_kind": "memory", "target_key": "b", "agent": "bot", "limit": 1}
    assert server.calls == [{"op": GET, "body": body, "timeout": None}]


def test_detach_sends_no_object_no_hash_and_no_source(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers[SET] = [_wrote(None), _wrote(None)]
    assert _go([*DETACH_A, "--apply"]) == 0
    assert (
        _go(["detach", "docs://c", "--kind", "document", "--agent", "bot", "--apply", *COMMON]) == 0
    )
    document = {"target_kind": "document", "target_key": "docs://c", "agent": "bot"}
    assert server.calls == [
        {"op": SET, "body": {**SCOPE, **TARGET_A, "objects": []}, "timeout": None},
        {"op": SET, "body": {**SCOPE, **document, "objects": []}, "timeout": None},
    ]
    assert capsys.readouterr().out.splitlines() == [
        "detached\tmemory\ta\t-",
        "detached\tdocument\tdocs://c\tbot",
    ]


TWICE_REFUSED = "objects[1].column: db.events.id is declared twice"
REFUSALS = [
    (
        _refused(AuthInsufficientError("admin needed on docs")),
        "HTTP 403 AUTH_INSUFFICIENT: admin needed on docs",
    ),
    (_refused(ValidationError(TWICE_REFUSED)), f"HTTP 422 VALIDATION_FAILED: {TWICE_REFUSED}"),
    # A build without the op answers 404 with a string detail.
    ((404, {"detail": "Not Found"}), "HTTP 404 Not Found"),
    (NO_ANSWER, "no Loom answer: URLError: refused"),
]
# The command, and the calls it makes up to the one that is refused.
REFUSED_AT = [
    (["show", "a", "--kind", "memory"], [GET]),
    (["detach", "a", "--kind", "memory"], [GET]),
    (["detach", "a", "--kind", "memory", "--apply"], [SET]),
    (["set", "a", "--kind", "memory", "--from", "FILE", "--apply"], [GET]),
    (["set", "a", "--kind", "memory", "--from", "FILE", "--apply"], [GET, MEMORY_GET]),
    (["set", "a", "--kind", "memory", "--from", "FILE", "--apply"], [GET, MEMORY_GET, SET]),
    (["set", "a", "--kind", "memory", "--from", "FILE"], [GET, MEMORY_GET]),
]
REFUSED_AT_IDS = [
    "show",
    "detach",
    "detach-apply",
    "set-at-the-check",
    "set-at-the-content",
    "set-at-the-write",
    "set-dry-run-at-the-content",
]


@pytest.mark.parametrize(("refusal", "said"), REFUSALS, ids=["403", "422", "404", "no-answer"])
@pytest.mark.parametrize(("command", "ops"), REFUSED_AT, ids=REFUSED_AT_IDS)
def test_a_refusal_prints_the_servers_line_and_exits_1(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    refusal: Answer,
    said: str,
    command: list[str],
    ops: list[str],
) -> None:
    served = {GET: NOT_ATTACHED, MEMORY_GET: _memory()}
    for op in ops[:-1]:
        server.answers[op] = [served[op]]
    server.answers[ops[-1]] = [refusal]
    path = _file(tmp_path, DECLARED)
    assert _go([*(path if a == "FILE" else a for a in command), *COMMON]) == 1
    # No call follows the refused one.
    assert server.ops() == ops
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [f"{ops[-1]} → {said}"]


NOT_THE_OPS = [
    (SHOW_A, GET, {"detail": "a page"}),
    (SHOW_A, GET, {"found": True}),
    (SHOW_A, GET, {"found": "yes", "item": {}}),
    (["set", "a", "--kind", "memory", "--from", "FILE", "--apply", *COMMON], SET, {"item": {}}),
    (
        ["set", "a", "--kind", "memory", "--from", "FILE", "--apply", *COMMON],
        SET,
        {"changed": True, "item": None},
    ),
    ([*DETACH_A, "--apply"], SET, {"item": None}),
]
NOT_THE_OPS_IDS = [
    "show-no-found",
    "show-found-no-item",
    "show-found-no-boolean",
    "set-no-changed",
    "set-no-item",
    "detach-no-changed",
]


@pytest.mark.parametrize(("argv", "op", "answer"), NOT_THE_OPS, ids=NOT_THE_OPS_IDS)
def test_a_200_that_is_not_the_ops_answer_is_a_failure(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    argv: list[str],
    op: str,
    answer: dict[str, Any],
) -> None:
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[op] = [(200, answer)]
    path = _file(tmp_path, DECLARED)
    assert _go([path if a == "FILE" else a for a in argv]) == 1
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [f"{op} → no Loom answer: the answer holds no check"]


@pytest.mark.parametrize(
    "command",
    [
        ["show", "a", "--kind", "memory"],
        ["set", "a", "--kind", "memory", "--from", "FILE", "--apply"],
        ["detach", "a", "--kind", "memory"],
        ["detach", "a", "--kind", "memory", "--apply"],
    ],
    ids=["show", "set", "detach", "detach-apply"],
)
def test_a_401_with_no_token_says_to_sign_in_once(
    server: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    command: list[str],
) -> None:
    """Fails when a command posts past `_Calls.send`: a 401 to a call sent without a
    token then ends the command with the refusal alone."""
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("", "none"))
    unauthorized: Answer = (401, {"detail": {"code": "AUTH_REQUIRED", "message": "no token"}})
    server.answers[GET], server.answers[SET] = [unauthorized], [unauthorized]
    path = _file(tmp_path, DECLARED)
    argv = [path if a == "FILE" else a for a in command]
    assert _go([*argv, "--namespace", "docs", "--org", "acme", "--server-url", "http://x"]) == 1
    shown = capsys.readouterr()
    err = shown.err.splitlines()
    assert err[0] == "not signed in; run `loom login --server http://x`" and len(err) == 2
    assert err[1].startswith("knowledge.schema_checks.") and "HTTP 401 AUTH_REQUIRED" in err[1]
    assert shown.out == "" and len(server.calls) == 1


def test_a_named_wait_is_waited_once_by_set(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    older = _refused(OverloadedError("not every replica records schema checks", retry_after_s=1))
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    server.answers[SET] = [older, _wrote(_item(A, "never_run"))]
    assert _set(_file(tmp_path, DECLARED), "--apply") == 0
    assert server.sleeps == [1]
    assert server.ops() == [GET, MEMORY_GET, SET, SET]
    assert server.calls[2]["body"] == server.calls[3]["body"]
    assert capsys.readouterr().out.splitlines()[0].startswith("attached\tmemory\ta\t-\t")


def test_text_from_the_server_and_the_file_stays_on_its_line(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    hostile, escaped = "a\tb\nc\x1b[2Jd", "a\\tb\\nc\\x1b[2Jd"
    key: Target = ("memory", hostile, "-")
    objects = [{"database": "db", "table": "events", "column": hostile, "type": hostile}]
    finding = _finding(hostile, "type_changed", hostile, hostile)
    result = _result("r1", "drift", findings=[finding], checked_by=hostile)
    server.answers[GET] = [_got(_item(key, "drift", objects, defined_by=hostile), [result])]
    assert _go(["show", hostile, "--kind", "memory", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"drift\tmemory\t{escaped}\t-\twarehouse\t2030-01-02T03:04:05Z",
        f"defined\t2030-01-02T03:04:05Z\t{escaped}\td1",
        "objects\t1",
        f"  db.events.{escaped}\t{escaped}",
        "results\t1",
        f"  r1\t2030-01-02T03:04:05Z\tdrift\t1\t{escaped}\tcurrent",
        f"    type_changed\tdb.events.{escaped}\t{escaped}\t{escaped}",
    ]

    declared = {"source": hostile, "objects": objects}
    server.answers[GET] = [NOT_ATTACHED, NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory(), NO_MEMORY]
    assert _set(_file(tmp_path, declared), key=hostile) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"attach\tmemory\t{escaped}\t-\t{escaped}",
        f"  added\tdb.events.{escaped}\t{escaped}",
    ]
    # The error stream: a target that holds no content, and a file's own names.
    assert _set(_file(tmp_path, declared), key=hostile) == 1
    twice = {"source": "warehouse", "objects": objects * 2}
    assert _set(_file(tmp_path, twice), key=hostile) == 2
    assert capsys.readouterr().err.splitlines() == [
        NOT_SHARED.format(f"memory {escaped} (agent -)"),
        f"--from: objects[1]: db.events.{escaped} is declared twice",
    ]


def test_neither_the_token_nor_the_content_hash_is_printed(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    secret = "eyJhbGciOiJub25lIn0.c2VjcmV0.c2ln"
    flags = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", secret]
    command = ["set", "a", "--kind", "memory", "--from", _file(tmp_path, DECLARED), *flags]
    changed = PreconditionFailedError(
        "the content changed since it was read", current_sha256=OTHER_SHA
    )
    for apply, wrote, code in (
        ([], [], 0),
        (["--apply"], [_wrote(_item(A, "never_run"))], 0),
        (["--apply"], [_refused(changed)], 1),
    ):
        server.answers[GET] = [NOT_ATTACHED]
        server.answers[MEMORY_GET] = [_memory()]
        server.answers[SET] = wrote
        assert _go([*command, *apply]) == code
    assert OTHER_SHA in json.dumps(_refused(changed))
    streams = capsys.readouterr()
    for hidden in (secret, SHA, OTHER_SHA):
        assert hidden not in streams.out + streams.err
    assert "HTTP 409 PRECONDITION_FAILED" in streams.err


def test_the_memory_read_asks_for_fields_the_op_serves(server: Scripted, tmp_path: Path) -> None:
    server.answers[GET] = [NOT_ATTACHED]
    server.answers[MEMORY_GET] = [_memory()]
    assert _set(_file(tmp_path, DECLARED)) == 0
    fields = server.calls[1]["body"]["fields"]
    assert fields and set(fields) <= set(OPERATIONS_BY_NAME[MEMORY_GET].output_model.model_fields)


def test_run_prints_the_result_id(server: Scripted, capsys: pytest.CaptureFixture[str]) -> None:
    drift = _ran(B, "drift", findings=[_finding("id", "column_missing")])
    # An answer that holds no result id leaves the cell empty.
    bare: Answer = (200, {"item": {}, "result": {"outcome": "passed", "ok_count": 2}})
    server.targets(
        (A, [_ran(A)]),
        (B, [drift]),
        (C, [_ran(C, "unable", reason="timeout", ok_count=0)]),
        (D, [CONFLICT]),
        (GUIDE, [bare]),
    )
    assert _all() == 5
    assert capsys.readouterr().out.splitlines() == [
        "passed\tmemory\ta\t-\t3\tr1",
        "drift\tmemory\tb\tbot\t1\tr1",
        "  column_missing\tdb.events.id\t\t",
        "unable\tdocument\tdocs://c\t-\ttimeout\tr1",
        "not_run\tdocument\tdocs://d\t-\t"
        "HTTP 409 PRECONDITION_FAILED: the check is attached to earlier content",
        "passed\tdocument\tdocs://guide\t-\t2\t",
        "listed 5\tpassed 2\tunable 1\tnot_run 1\tdrift 1\tunanswered 0",
    ]


# ---- what the server did not apply or could not read ---------------------------


def _noted(answer: Answer, **keys: Any) -> Answer:
    """`answer` with `keys` beside its fields, or with the two keys of a note."""
    status, out = answer
    return status, out | (keys or NOTED)


Mark = Callable[[Answer], Answer]


def _script_list(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.lists = [mark(_listed([A, B], ["drift", "never_run"]))]
    return ["list", *COMMON]


def _script_run(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.runs = {A: [mark(DRIFT_A)]}
    return ["run", "a", "--kind", "memory", *COMMON]


def _script_show(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.answers[GET] = [mark(_got(_item(A), [_result("r1", "passed", ok_count=2)]))]
    return SHOW_A


def _script_set(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.answers[GET] = [mark(NOT_ATTACHED)]
    server.answers[MEMORY_GET] = [mark(_memory())]
    return ["set", "a", "--kind", "memory", "--from", path, *COMMON]


def _script_set_apply(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.answers[SET] = [mark(_wrote(_item(A, "never_run")))]
    return [*_script_set(server, mark, path), "--apply"]


def _script_detach(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.answers[GET] = [mark(_got(_item(A, "drift")))]
    return DETACH_A


def _script_detach_apply(server: Scripted, mark: Mark, path: str) -> list[str]:
    server.answers[SET] = [mark(_wrote(None))]
    return [*DETACH_A, "--apply"]


DRIFT_A = _ran(A, "drift", findings=[_finding("id", "column_missing")])
NOTED_COMMANDS = [
    (_script_list, 0),
    (_script_run, 5),
    (_script_show, 0),
    (_script_set, 0),
    (_script_set_apply, 0),
    (_script_detach, 0),
    (_script_detach_apply, 0),
]
NOTED_COMMAND_IDS = ["list", "run", "show", "set", "set-apply", "detach", "detach-apply"]


@pytest.mark.parametrize(("script", "code"), NOTED_COMMANDS, ids=NOTED_COMMAND_IDS)
def test_each_command_ends_with_its_answers_notes(
    server: Scripted,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    script: Callable[[Scripted, Mark, str], list[str]],
    code: int,
) -> None:
    """Fails when a command drops the field the server did not apply or the part an
    answer is missing, prints a line twice that two of its answers share, or prints
    another standard output or exit code for answers that carry them."""
    path = _file(tmp_path, DECLARED)
    assert _go(script(server, lambda answer: answer, path)) == code
    plain = capsys.readouterr()
    assert plain.out and plain.err == ""
    assert _go(script(server, _noted, path)) == code
    assert capsys.readouterr() == (plain.out, NOTES)


def test_set_prints_the_notes_of_the_check_the_content_and_the_write(
    server: Scripted, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Fails when `set` leaves out the notes of one of its three answers: the content
    read prints no cell, and its hash is what the write is bound to."""
    wrote = _wrote(_item(A, "never_run"))
    server.answers[GET] = [_noted(NOT_ATTACHED, degraded=["the check"])]
    server.answers[MEMORY_GET] = [_noted(_memory(), degraded=["the content"])]
    server.answers[SET] = [_noted(wrote, ignored_args=["zz_field"], degraded=["the write"])]
    assert _set(_file(tmp_path, DECLARED), "--apply") == 0
    assert capsys.readouterr().err.splitlines() == [
        "degraded: the check",
        "degraded: the content",
        "not applied by the server: zz_field",
        "degraded: the write",
    ]


def test_run_all_prints_each_note_once_after_the_tally_line(server: Scripted) -> None:
    """Fails when a loop prints a note once a target, prints the notes ahead of the
    tally line, or leaves out the list's."""
    server.targets((A, [_noted(_ran(A))]), (B, [_noted(_ran(B), degraded=["zz_part", "b"])]))
    server.lists = [_noted(server.lists[0], degraded=["the list", "zz_part"])]
    both = io.StringIO()
    with contextlib.redirect_stdout(both), contextlib.redirect_stderr(both):
        assert _all() == 0
    assert both.getvalue().splitlines()[2:] == [
        "listed 2\tpassed 2\tunable 0\tnot_run 0\tdrift 0\tunanswered 0",
        "degraded: the list",
        "degraded: zz_part",
        "not applied by the server: zz_field",
        "degraded: b",
    ]


def test_a_stopped_run_prints_the_notes_of_the_answers_it_got(server: Scripted) -> None:
    """Fails when a loop that stops loses the notes of the targets it ran, prints them
    ahead of the line that says where it stopped, or prints a refusal's keys as notes."""
    refusal = {"detail": {"code": "SOME_CODE", "message": "refused"}, "degraded": ["refused"]}
    server.targets((A, [_noted(_ran(A))]), (B, [_named(500, refusal)]), (C, [_ran(C)]))
    both = io.StringIO()
    with contextlib.redirect_stdout(both), contextlib.redirect_stderr(both):
        assert _all() == 1
    lines = both.getvalue().splitlines()
    assert lines[1].startswith(f"{RUN} → ") and "stopped at memory b (agent bot)" in lines[1]
    assert lines[2:] == [
        "listed 3\tpassed 1\tunable 0\tnot_run 0\tdrift 0\tunanswered 2",
        *NOTES.splitlines(),
    ]


def test_show_json_prints_the_answer_and_no_note(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show --json`, whose standard output is the answer with both keys,
    prints them as lines too."""
    answer = _noted(_got(_item(A), [_result("r1", "passed", ok_count=2)]))
    server.answers[GET] = [answer]
    assert _go([*SHOW_A, "--json"]) == 0
    streams = capsys.readouterr()
    assert json.loads(streams.out) == answer[1] and streams.err == ""
