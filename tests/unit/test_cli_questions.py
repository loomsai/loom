"""`loom questions` (the Python SDK's command): what `list` prints over the namespaces a
person reads, how a short id finds an open or a recently closed question, what `show`
prints of a question and of what an answer does, what `answer` and `dismiss` send, the
consumer that decides how an answer is recorded, and the exit codes.

The server is an `httpx.MockTransport` holding question tasks. Every body is read
through its operation's input model, and every task it serves through `TaskPayload`."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import cli
from loom.cli_person import AGENT_MARKERS, ANSWER_NOTES

from server.cli.login import SDK_COMMANDS
from server.identity.api.models import NamespaceListMineInput
from server.tasks.api.models_question import QuestionAnswerInput, QuestionAnswerOutput
from server.tasks.api.models_run import RunGetInput
from server.tasks.api.models_task import (
    TaskCountsInput,
    TaskGetInput,
    TaskListInput,
    TaskPayload,
    TaskReasonInput,
)
from tests.unit.test_cli_curator import _wired

ME = "human:sam"
MAYA = "human:maya"
# The namespace a token with no claims sends, as the command's session reads it.
TOKEN_NAMESPACE = "local"
OPTIONS = [
    {"id": "a", "label": "Exponential backoff", "why": "Fewer duplicate charges"},
    {"id": "b", "label": "Fixed 30 s", "why": "Simpler to reason about"},
    {"id": "c", "label": "No retry", "why": ""},
]
INPUTS: dict[str, Any] = {
    "namespace.list_mine": NamespaceListMineInput,
    "task.counts": TaskCountsInput,
    "task.list": TaskListInput,
    "task.get": TaskGetInput,
    "task.cancel": TaskReasonInput,
    "question.answer": QuestionAnswerInput,
    "run.get": RunGetInput,
}
# The ops the gate admits only for a writer of the namespace the body names.
WRITES = ("question.answer", "task.cancel")
MEMBERSHIPS = [
    {"namespace": "team", "role": "writer"},
    {"namespace": "billing", "role": "viewer"},
    {"namespace": "code-acme", "role": "viewer", "kind": "code"},
]
FINAL = ANSWER_NOTES["final"]


def _id(n: int, start: str = "1a2b3c4d") -> str:
    return f"{start}-0000-4000-8000-{n:012d}"


def task(
    n: int,
    *,
    start: str = "1a2b3c4d",
    namespace: str = "team",
    inbox: str = "",
    status: str = "blocked",
    addressed_to: str = "",
    outcome: dict[str, Any] | None = None,
    options: list[dict[str, str]] | None = None,
    question: str = "Which retry policy should the billing job use?",
    created_at: str = "2026-12-15T11:00:00Z",
) -> dict[str, Any]:
    """A question task as `task.get` and `task.list` serve it."""
    row = {
        "task_id": _id(n, start),
        "org": "dev",
        "inbox": inbox or f"questions-{namespace}",
        "namespace": namespace,
        "kind": "question",
        "priority": 2,
        "disclosure": "internal",
        "status": status,
        "blocked_on": "human" if status == "blocked" else "",
        "title": question[:200],
        "brief": {
            "v": 1,
            "question": question,
            "context": "The job charges cards nightly.",
            "options": options or OPTIONS,
            "recommended": "a",
            "recommended_reason": "The upstream rate-limits bursts.",
            "links": {"files": ["billing/retry.py"], "pr_number": 812, "urls": []},
            "run_id": "cc-run-1",
            "run_namespace": namespace,
            "addressed_to": addressed_to,
            "asked_via": "mcp",
            "precedents": [{"memory_key": "q-retry", "namespace": "team", "similarity": 0.91}],
        },
        "q_addressed_to": addressed_to,
        "from_agent": "claude-code",
        "outcome": outcome or {},
        "created_at": created_at,
        "updated_at": created_at,
        "version": 1,
    }
    TaskPayload.model_validate(row)
    return row


def answered(n: int, **more: Any) -> dict[str, Any]:
    outcome = {
        "choice": "b",
        "decision_key": "q-retry",
        "decision_namespace": "team",
        "decision_record_id": "r1",
        "answered_via": "cli",
        "answered_at": "2026-12-15T11:59:00Z",
    }
    return task(n, status="done", outcome=outcome, **more)


class _Server:
    """A deployment holding `tasks`: it lists them by inbox, status and whom they are for
    (`ME` is the caller), counts the open ones per namespace, gets one by id, and answers
    `question.answer` and `task.cancel` with `answer` and `cancel` (a body or a `(status,
    body)` pair). `for_me` False answers a `for_me` list as a server a release behind:
    every question, with the field named in `ignored_args`.

    The caller reads the token's namespace and those of its memberships: a call sent
    from another is refused, as the transport's gate refuses it; the count leaves another
    out, and an inbox of another answers 404, as for an inbox that is not there. `task.get`
    serves every task, as it serves a question to the one who asked it. As the gate does,
    `question.answer` and `task.cancel` sent from a namespace the caller only views are
    refused for the writer role."""

    def __init__(
        self,
        tasks: list[dict[str, Any]],
        *,
        ops: tuple[str, ...] = ("question.answer",),
        memberships: list[dict[str, Any]] | None = None,
        answer: Any = None,
        cancel: Any = None,
        run_status: str = "active",
        for_me: bool = True,
        unread: tuple[str, ...] = (),
    ) -> None:
        self.tasks, self.ops, self.for_me, self.unread = tasks, ops, for_me, unread
        self.memberships = MEMBERSHIPS if memberships is None else memberships
        self.answer, self.cancel, self.run_status = answer, cancel, run_status
        self.readable = {TOKEN_NAMESPACE, *(row["namespace"] for row in self.memberships)}
        self.viewed = {row["namespace"] for row in self.memberships if row["role"] == "viewer"}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body in self.calls if name == op]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            return httpx.Response(200, json={"ops": [{"name": name} for name in self.ops]})
        body = json.loads(request.content)
        self.calls.append((op, body))
        INPUTS[op].model_validate(body)
        if body["namespace"] not in self.readable:
            return self._role_refused("viewer")
        if op in WRITES and body["namespace"] in self.viewed:
            return self._role_refused("writer")
        reply = getattr(self, "_" + op.replace(".", "_"))(body)
        status, answer = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=answer)

    def _role_refused(self, role: str) -> httpx.Response:
        refusal = {"code": "AUTH_INSUFFICIENT", "message": f"role {role} required"}
        return httpx.Response(403, json={"detail": refusal})

    def _namespace_list_mine(self, body: dict[str, Any]) -> Any:
        return {"rows": self.memberships}

    def _open(self, row: dict[str, Any]) -> bool:
        return row["status"] == "blocked"

    def _task_counts(self, body: dict[str, Any]) -> Any:
        read = [
            ns
            for ns in body["question_namespaces"]
            if ns in self.readable and ns not in self.unread
        ]
        rows = [
            {"namespace": t["namespace"], "inbox": t["inbox"], "for_me": True, "n": 1}
            for t in self.tasks
            if self._open(t) and t["namespace"] in read
        ]
        return {"counts": [], "questions": rows, "question_namespaces_read": read}

    def _task_list(self, body: dict[str, Any]) -> Any:
        inbox = body["inbox"]
        if not any(t["inbox"] == inbox and t["namespace"] in self.readable for t in self.tasks):
            return 404, {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "no such inbox"}}
        rows = [
            t
            for t in self.tasks
            if t["inbox"] == inbox and (not body.get("statuses") or t["status"] in body["statuses"])
        ]
        ignored = []
        if body.get("for_me"):
            if self.for_me:
                rows = [t for t in rows if t["q_addressed_to"] in ("", ME)]
            else:
                ignored = ["for_me"]
        rows.sort(key=lambda t: t["created_at"], reverse=bool(body.get("newest_first")))
        if body.get("fields"):
            # The fields asked for, and the identity columns that always ride along.
            kept = {*body["fields"], "org", "inbox", "task_id", "status", "version"}
            rows = [{k: v for k, v in t.items() if k in kept} for t in rows]
        limit = body["limit"]
        return {"tasks": rows[:limit], "truncated": len(rows) > limit, "ignored_args": ignored}

    def _task_get(self, body: dict[str, Any]) -> Any:
        found = next((t for t in self.tasks if t["task_id"] == body["task_id"]), None)
        return {"found": found is not None, "task": found}

    def _question_answer(self, body: dict[str, Any]) -> Any:
        return self.answer(body) if callable(self.answer) else self.answer

    def _task_cancel(self, body: dict[str, Any]) -> Any:
        return self.cancel

    def _run_get(self, body: dict[str, Any]) -> Any:
        return {"found": True, "run": {"run_id": body["run_id"], "status": self.run_status}}


@pytest.fixture(autouse=True)
def piped(monkeypatch: pytest.MonkeyPatch) -> None:
    """No agent's shell around the command, whatever runs the tests; its output is
    captured, so no terminal. A test that wants one says so (`_at_terminal`)."""
    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("loom.cli_questions.ago", lambda at, **_: "5 min ago")


class _Tty:
    def isatty(self) -> bool:
        return True


def _at_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standard input and the captured standard output answer as a terminal."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", _Tty())


Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def questions(capsys: pytest.CaptureFixture[str]) -> Run:
    def run(*argv: str) -> tuple[int, str, str]:
        code = cli.main(["questions", *argv])
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return run


def test_the_command_is_registered() -> None:
    assert "questions" in cli.COMMANDS and "questions" in SDK_COMMANDS


def test_a_server_without_question_answer_exits_2(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], ops=()))
    for argv in ([], ["show", _id(1)], ["answer", _id(1), "a"], ["dismiss", _id(1)]):
        code, out, err = questions(*argv)
        assert (code, out) == (2, "")
        assert err == "loom questions: the server does not serve question.answer\n"
    assert server.calls == []


# ------------------------------------------------------------------- list


def test_list_reads_the_fleet_and_prints_yours_and_anyones(
    monkeypatch, tmp_path, questions
) -> None:
    tasks = [
        task(1, created_at="2026-12-15T10:00:00Z"),
        task(2, start="9f8e7d6c", namespace="billing", addressed_to=ME, question="Ship it?"),
        task(3, start="5a5a5a5a", addressed_to=MAYA, question="Rename the table?"),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, err = questions()
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "ID        ASKED      FOR         INBOX              QUESTION",
        "1a2b3c4d  5 min ago  For anyone  questions-team     Which retry policy should the "
        "billing job use?",
        "9f8e7d6c  5 min ago  For you     questions-billing  Ship it?",
        "Questions for you and for anyone; --all lists every question.",
        "Read one with loom questions show <ID>.",
    ]
    # The code namespace holds no questions; the token's namespace is no membership, so
    # the fleet leaves it out.
    assert server.sent("task.counts")[0]["question_namespaces"] == ["billing", "team"]
    assert all(body["for_me"] is True for body in server.sent("task.list"))


def test_all_adds_a_teammates_question_and_still_marks_yours(
    monkeypatch, tmp_path, questions
) -> None:
    tasks = [
        task(1),
        task(2, start="9f8e7d6c", addressed_to=ME, question="Ship it?"),
        task(3, start="5a5a5a5a", addressed_to=MAYA, question="Rename the table?"),
    ]
    _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, _ = questions("--all")
    assert code == 0
    rows = out.splitlines()
    assert rows[0].split() == ["ID", "ASKED", "FOR", "INBOX", "QUESTION"]
    fors = {row[:8]: row[21:33].strip() for row in rows[1:4]}
    assert fors == {"1a2b3c4d": "For anyone", "9f8e7d6c": "For you", "5a5a5a5a": "For maya"}
    assert "Questions for you and for anyone" not in out
    code, list_out, _ = questions("list", "--all")
    assert (code, list_out) == (0, out)


def test_list_says_when_none_wait(monkeypatch, tmp_path, questions) -> None:
    _wired(monkeypatch, tmp_path, _Server([answered(1)]))
    assert questions() == (0, "No questions wait for you.\n", "")
    assert questions("--all") == (0, "No open questions in the namespaces you read.\n", "")


def test_a_person_with_no_namespace_reads_nothing(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], memberships=[]))
    assert questions() == (0, "No questions wait for you.\n", "")
    assert [op for op, _ in server.calls] == ["namespace.list_mine"]


def test_named_namespaces_replace_the_fleet(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1), task(2, namespace="billing")]))
    code, out, _ = questions("--namespace", "billing")
    assert code == 0 and "questions-billing" in out and "questions-team" not in out
    assert "namespace.list_mine" not in [op for op, _ in server.calls]
    assert server.sent("task.counts")[0]["question_namespaces"] == ["billing"]
    assert out.splitlines()[-1] == "Read one with loom questions show <ID> --namespace billing."


def test_namespaces_named_before_and_after_the_subcommand_are_all_read(
    monkeypatch, tmp_path, questions
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1), task(2, namespace="billing")]))
    code, out, _ = questions("--namespace", "billing", "list", "--namespace", "team")
    assert code == 0 and "questions-billing" in out and "questions-team" in out
    assert server.sent("task.counts")[0]["question_namespaces"] == ["billing", "team"]
    assert out.splitlines()[-1] == (
        "Read one with loom questions show <ID> --namespace billing --namespace team."
    )


@pytest.mark.parametrize(
    ("memberships", "said"),
    [
        (MEMBERSHIPS, "More questions wait than the 100 listed: --namespace narrows the list."),
        ([{"namespace": "team", "role": "writer"}], "More questions wait than the 100 listed."),
    ],
)
def test_a_cut_list_says_how_many_it_shows(
    monkeypatch, tmp_path, questions, memberships: list[dict[str, str]], said: str
) -> None:
    # Naming fewer namespaces shortens the list only where more than one was read.
    tasks = [task(n, created_at=_minute(n)) for n in range(101)]
    _wired(monkeypatch, tmp_path, _Server(tasks, memberships=memberships))
    code, out, _ = questions()
    lines = out.splitlines()
    assert (code, len(lines)) == (0, 104) and lines[101] == said


def test_an_unreadable_namespace_and_an_older_server_are_named_on_stderr(
    monkeypatch, tmp_path, questions
) -> None:
    server = _Server([task(1), task(2, start="5a5a5a5a", addressed_to=MAYA)], for_me=False)
    server.unread = ("billing",)
    _wired(monkeypatch, tmp_path, server)
    code, out, err = questions()
    assert code == 0 and "For maya" in out
    assert err.splitlines() == ["This server lists every question.", "Could not read billing"]


def test_a_named_namespace_you_cannot_read_is_named_and_the_others_are_read(
    monkeypatch, tmp_path, questions
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)]))
    named = ("--namespace", "typo", "--namespace", "team")
    code, out, err = questions(*named)
    assert code == 0 and out.startswith("ID ") and "\n1a2b3c4d  " in out
    assert err == "Could not read typo\n"
    assert server.sent("task.counts")[0]["question_namespaces"] == ["typo", "team"]
    # Every read is sent from the token's namespace, never from a name given unchecked.
    assert {body["namespace"] for _, body in server.calls} == {TOKEN_NAMESPACE}
    assert questions("show", "1a2b", *named)[0] == 0
    assert server.sent("task.get")[-1]["namespace"] == TOKEN_NAMESPACE


def test_all_against_a_server_that_cannot_tell_whose_questions_says_so(
    monkeypatch, tmp_path, questions
) -> None:
    tasks = [task(1, addressed_to=ME), task(2, start="5a5a5a5a", addressed_to=MAYA)]
    _wired(monkeypatch, tmp_path, _Server(tasks, for_me=False))
    code, out, err = questions("--all")
    assert code == 0 and "For sam" in out and "For maya" in out and "For you" not in out
    assert err == "This server cannot tell which questions are for you.\n"


def test_all_marks_yours_when_the_for_me_read_is_cut(monkeypatch, tmp_path, questions) -> None:
    # Yours is the oldest of 501 open questions for you and for anyone: the inbox's one
    # `for_me` read is cut at 500 and still names it.
    tasks = [task(0, start="7e7e7e7e", addressed_to=ME, created_at=_minute(0))]
    tasks += [task(n, created_at=_minute(n)) for n in range(1, 501)]
    server = _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, err = questions("--all")
    assert (code, err) == (0, "")
    assert out.splitlines()[1].startswith("7e7e7e7e  5 min ago  For you ")
    (read,) = [b for b in server.sent("task.list") if b.get("for_me")]
    assert read["limit"] == 500


def test_all_as_json_reads_nothing_about_whom_questions_are_for(
    monkeypatch, tmp_path, questions
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1, addressed_to=MAYA)]))
    code, out, err = questions("--all", "--json")
    assert (code, err) == (0, "") and json.loads(out)["questions"][0]["addressed_to"] == MAYA
    assert not any(body.get("for_me") for body in server.sent("task.list"))


def test_a_cut_fleet_says_so(monkeypatch, tmp_path, questions) -> None:
    rows = [{"namespace": f"ns-{n:02d}", "role": "viewer"} for n in range(25)]
    _wired(monkeypatch, tmp_path, _Server([task(1, namespace="ns-00")], memberships=rows))
    code, out, _ = questions()
    assert code == 0 and "Showing 20 of 25 namespaces" in out.splitlines()


def test_list_json_prints_the_composed_answer(monkeypatch, tmp_path, questions) -> None:
    _wired(monkeypatch, tmp_path, _Server([task(1)]))
    code, out, _ = questions("--json")
    answer = json.loads(out)
    assert code == 0 and [q["question_id"] for q in answer["questions"]] == [_id(1)]
    assert answer["inboxes_read"] == ["questions-team"] and answer["for_me_applied"] is True


# ------------------------------------------------------------------- ids


def test_a_short_id_names_one_open_question(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1), task(2, start="9f8e7d6c")]))
    code, out, _ = questions("show", "9F8E")
    assert code == 0 and out.startswith("Which retry policy")
    assert server.sent("task.get")[-1]["task_id"] == _id(2, "9f8e7d6c")


def _minute(n: int) -> str:
    return f"2026-12-15T{8 + n // 60:02d}:{n % 60:02d}:00Z"


def test_a_short_id_reaches_an_open_question_past_a_listings_cut(
    monkeypatch, tmp_path, questions
) -> None:
    # 120 older questions for maya, then 30 for the caller: a listing for the caller
    # prints all 30, while one of every question, cut to the 100 oldest, holds none.
    tasks = [task(n, addressed_to=MAYA, created_at=_minute(n)) for n in range(120)]
    tasks += [
        task(
            n, start="7e7e7e7e" if n == 149 else "6d6d6d6d", addressed_to=ME, created_at=_minute(n)
        )
        for n in range(120, 150)
    ]
    server = _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, _ = questions()
    assert code == 0 and "\n7e7e7e7e  " in out
    code, out, _ = questions("show", "7e7e7e7e")
    assert code == 0 and server.sent("task.get")[-1]["task_id"] == _id(149, "7e7e7e7e")
    (opened,) = [b for b in server.sent("task.list") if b["fields"] and "title" in b["fields"]]
    assert (opened["inbox"], opened["statuses"], opened["limit"]) == (
        "questions-team",
        ["blocked"],
        500,
    )
    assert not opened.get("for_me")
    # Found among the open questions: no closed one is read.
    assert all(body["statuses"] == ["blocked"] for body in server.sent("task.list"))


def test_an_id_that_names_several_exits_2_listing_them(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1), task(2, question="Pin it?")]))
    code, out, err = questions("show", "1a2b3c4d")
    assert (code, out) == (2, "")
    assert err.splitlines() == [
        "1a2b3c4d  open  Which retry policy should the billing job use?",
        "1a2b3c4d  open  Pin it?",
        "Pass more characters of the id.",
    ]
    assert server.sent("task.get") == []


def test_an_id_that_names_none_exits_1(monkeypatch, tmp_path, questions) -> None:
    _wired(monkeypatch, tmp_path, _Server([task(1)]))
    code, out, err = questions("show", "ffff")
    assert (code, out) == (1, "")
    assert err.startswith("No question you can read starts with ffff. A short id matches")
    assert "an older question needs its full id." in err


def test_an_id_under_four_characters_exits_2(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)]))
    assert questions("show", "1a2") == (2, "", "Pass at least 4 characters of the id.\n")
    assert server.sent("task.get") == []


def test_a_question_answered_a_moment_ago_is_found_among_the_closed(
    monkeypatch, tmp_path, questions
) -> None:
    tasks = [answered(1), task(2, start="5a5a5a5a", namespace="billing", inbox="questions-x")]
    server = _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, _ = questions("show", "1a2b3c4d")
    assert code == 0
    assert "Answer: Fixed 30 s, answered in a terminal. Recorded as decision q-retry in team." in (
        out.splitlines()
    )
    assert "Status: answered, asked 5 min ago in questions-team" in out
    closed = [b for b in server.sent("task.list") if b["statuses"] != ["blocked"]]
    # One read an inbox known: the one the open read listed, then each default inbox.
    assert [b["inbox"] for b in closed] == ["questions-x", "questions-billing", "questions-team"]
    assert all(b["newest_first"] and b["limit"] == 100 for b in closed)
    assert all(set(b["statuses"]) == {"done", "cancelled", "wont_do", "failed"} for b in closed)
    # Each read names the fields a match needs, as the open read does: no whole question.
    (opened,) = [b for b in server.sent("task.list") if b["statuses"] == ["blocked"]]
    assert all(b["fields"] == opened["fields"] for b in closed) and "brief" not in opened["fields"]
    # The open inboxes come from one count of the fleet's question namespaces, never from
    # a count of a namespace's every inbox.
    assert [b["question_namespaces"] for b in server.sent("task.counts")] == [["billing", "team"]]
    # A closed question takes no answer: no note, no command to answer it.
    assert FINAL not in out and "loom questions answer" not in out


def test_an_id_that_names_several_closed_questions_lists_their_statuses(
    monkeypatch, tmp_path, questions
) -> None:
    settled = answered(2, question="Pin it?")
    settled["outcome"]["settled_by_precedent"] = True
    _wired(monkeypatch, tmp_path, _Server([answered(1), settled]))
    code, out, err = questions("show", "1a2b3c4d")
    assert (code, out) == (2, "")
    assert err.splitlines() == [
        "1a2b3c4d  answered              Which retry policy should the billing job use?",
        "1a2b3c4d  settled_by_precedent  Pin it?",
        "Pass more characters of the id.",
    ]


def test_a_full_id_is_read_as_given(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)]))
    assert questions("show", _id(1))[0] == 0
    assert "task.counts" not in [op for op, _ in server.calls]


# ------------------------------------------------------------------- show


def test_show_numbers_the_options_with_their_ids(monkeypatch, tmp_path, questions) -> None:
    _wired(monkeypatch, tmp_path, _Server([task(1)]))
    code, out, err = questions("show", "1a2b3c4d")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Which retry policy should the billing job use?",
        "The job charges cards nightly.",
        "Options (answer with the number or the id):",
        "  1. [a] Exponential backoff (recommended)",
        "       Fewer duplicate charges",
        "  2. [b] Fixed 30 s",
        "       Simpler to reason about",
        "  3. [c] No retry",
        "Recommended because: The upstream rate-limits bursts.",
        "Files: billing/retry.py",
        "Pull request: #812",
        "Precedents: q-retry in team (similarity 0.91)",
        "For anyone",
        "Status: open, asked 5 min ago in questions-team",
        f"{ANSWER_NOTES['anyone']} {FINAL}",
        "Answer: loom questions answer 1a2b3c4d <number or id> [--note N]; recommended and "
        "other --text T also work.",
    ]


@pytest.mark.parametrize(
    ("addressed_to", "for_me", "whom", "note"),
    [
        (ME, True, "For you", f"{ANSWER_NOTES['you']} {FINAL}"),
        (
            MAYA,
            True,
            "For maya",
            f"{ANSWER_NOTES['other'].replace('<person>', 'maya')} {FINAL}",
        ),
        (MAYA, False, "For maya", FINAL),
    ],
)
def test_show_says_what_an_answer_to_an_addressed_question_does(
    monkeypatch, tmp_path, questions, addressed_to: str, for_me: bool, whom: str, note: str
) -> None:
    server = _wired(
        monkeypatch, tmp_path, _Server([task(1, addressed_to=addressed_to)], for_me=for_me)
    )
    code, out, _ = questions("show", _id(1))
    assert code == 0 and whom in out.splitlines() and note in out.splitlines()
    (read,) = [b for b in server.sent("task.list") if b.get("fields")]
    assert read == {
        **read,
        "inbox": "questions-team",
        "kinds": ["question"],
        "statuses": ["blocked"],
        "for_me": True,
        "fields": ["task_id"],
        "limit": 500,
    }


def test_show_of_a_question_asked_into_an_inbox_you_do_not_read_says_it_is_final(
    monkeypatch, tmp_path, questions
) -> None:
    # The caller's run asked it into a namespace the caller does not read: `task.get`
    # serves it to its asker, while a list of its inbox answers 404.
    server = _wired(monkeypatch, tmp_path, _Server([task(1, namespace="ops", addressed_to=MAYA)]))
    code, out, err = questions("show", _id(1))
    assert (code, err) == (0, "")
    assert "For maya" in out.splitlines() and FINAL in out.splitlines()
    assert ANSWER_NOTES["other"].replace("<person>", "maya") not in out
    assert [b["inbox"] for b in server.sent("task.list")] == ["questions-ops"]


def test_show_claims_nothing_about_whom_when_the_for_me_read_is_cut(
    monkeypatch, tmp_path, questions
) -> None:
    # 500 older questions for anyone fill the one `for_me` read of the inbox, so it cannot
    # tell whether the newest, sam's, is for the caller.
    tasks = [task(n, start="0f0f0f0f", created_at=_minute(n)) for n in range(500)]
    tasks.append(task(500, addressed_to=ME, created_at=_minute(500)))
    _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, _ = questions("show", _id(500))
    assert code == 0 and "For sam" in out.splitlines() and FINAL in out.splitlines()
    assert ANSWER_NOTES["other"].replace("<person>", "sam") not in out


def test_show_of_yours_within_a_cut_for_me_read_says_it_is_for_you(
    monkeypatch, tmp_path, questions
) -> None:
    tasks = [task(0, addressed_to=ME, created_at=_minute(0))]
    tasks += [task(n, start="0f0f0f0f", created_at=_minute(n)) for n in range(1, 501)]
    _wired(monkeypatch, tmp_path, _Server(tasks))
    code, out, _ = questions("show", _id(0))
    assert code == 0 and "For you" in out.splitlines()
    assert f"{ANSWER_NOTES['you']} {FINAL}" in out.splitlines()


def test_show_in_an_agents_shell_says_an_answer_from_there_is_the_agents(
    monkeypatch, tmp_path, questions
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    _wired(monkeypatch, tmp_path, _Server([task(1)]))
    code, out, _ = questions("show", _id(1))
    assert code == 0
    assert f"An answer from an agent's shell is recorded as the agent's. {FINAL}" in (
        out.splitlines()
    )
    assert ANSWER_NOTES["anyone"] not in out


def test_show_names_an_ended_asking_run(monkeypatch, tmp_path, questions) -> None:
    server = _wired(
        monkeypatch, tmp_path, _Server([task(1, namespace="billing")], run_status="completed")
    )
    code, out, _ = questions("show", _id(1))
    assert code == 0 and "Asking run ended" in out.splitlines()
    assert server.sent("run.get")[0]["namespace"] == "billing"
    assert server.sent("run.get")[0]["run_id"] == "cc-run-1"


def test_show_of_a_task_that_is_no_question_exits_1(monkeypatch, tmp_path, questions) -> None:
    other = task(1)
    other["kind"] = "review"
    _wired(monkeypatch, tmp_path, _Server([other]))
    assert questions("show", _id(1)) == (1, "", "No question you can read has this id\n")
    _wired(monkeypatch, tmp_path, _Server([]))
    assert questions("show", _id(2)) == (1, "", "No question you can read has this id\n")


def test_show_json_prints_the_task(monkeypatch, tmp_path, questions) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)]))
    code, out, _ = questions("show", _id(1), "--json")
    assert code == 0 and json.loads(out) == {"found": True, "task": task(1)}
    assert "run.get" not in [op for op, _ in server.calls]


# ------------------------------------------------------------------- answer


def _recorded(body: dict[str, Any]) -> Any:
    label = next((o["label"] for o in OPTIONS if o["id"] == body["choice"]), body["choice"])
    answer = {
        "question_id": body["question_id"],
        "status": "answered",
        "answer": {
            "choice": body["choice"],
            "label": label,
            "decision_key": "q-retry",
            "decision_namespace": body["namespace"],
        },
    }
    QuestionAnswerOutput.model_validate(answer)
    return answer


@pytest.mark.parametrize(
    ("choice", "sent"),
    [("2", "b"), ("b", "b"), ("recommended", "recommended"), ("other", "other")],
)
def test_answer_sends_the_choice_named(
    monkeypatch, tmp_path, questions, choice: str, sent: str
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], answer=_recorded))
    code, out, _ = questions("answer", "1a2b3c4d", choice, "--text", "Twice", "--note", "Why")
    assert code == 0
    # The reads go from billing, the fleet's first; the answer to the question's team.
    assert server.sent("task.get")[0]["namespace"] == "billing"
    (body,) = server.sent("question.answer")
    assert (body["choice"], body["namespace"], body["question_id"]) == (sent, "team", _id(1))
    assert (body["text"], body["note"]) == ("Twice", "Why")
    assert out.startswith("Answered 1a2b3c4d: ") and out.endswith(
        "Recorded as decision q-retry in team.\n"
    )


def test_an_option_whose_id_is_a_number_wins_over_the_number(
    monkeypatch, tmp_path, questions
) -> None:
    options = [{"id": "1", "label": "One"}, {"id": "2", "label": "Two"}, {"id": "x", "label": "X"}]
    server = _wired(monkeypatch, tmp_path, _Server([task(1, options=options)], answer=_recorded))
    assert questions("answer", _id(1), "2")[0] == 0
    assert server.sent("question.answer")[0]["choice"] == "2"
    assert questions("answer", _id(1), "3")[0] == 0
    assert server.sent("question.answer")[1]["choice"] == "x"


@pytest.mark.parametrize("choice", ["9", "0", "d", "²"])
def test_a_choice_that_names_no_option_exits_2(
    monkeypatch, tmp_path, questions, choice: str
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], answer=_recorded))
    code, out, err = questions("answer", _id(1), choice)
    assert (code, out) == (2, "")
    assert err == "Pick 1 to 3, an option id, recommended or other.\n"
    assert server.sent("question.answer") == []


def test_an_answer_at_a_persons_terminal_is_the_clis(monkeypatch, tmp_path, questions) -> None:
    _at_terminal(monkeypatch)
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], answer=_recorded))
    assert questions("answer", "1a2b", "recommended")[0] == 0
    (body,) = server.sent("question.answer")
    assert (body["choice"], body["namespace"], body["consumer"]) == (
        "recommended",
        "team",
        "loom-cli",
    )


@pytest.mark.parametrize("agent_shell", [True, False], ids=["CLAUDECODE=1", "piped stdout"])
def test_an_answer_from_an_agents_shell_or_a_pipe_is_the_agents(
    monkeypatch, tmp_path, questions, agent_shell: bool
) -> None:
    if agent_shell:
        _at_terminal(monkeypatch)
        monkeypatch.setenv("CLAUDECODE", "1")
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], answer=_recorded))
    assert questions("answer", "1a2b", "recommended")[0] == 0
    assert server.sent("question.answer")[0]["consumer"] == "loom-cli-agent"


def test_a_question_a_teammate_answered_first_exits_1(monkeypatch, tmp_path, questions) -> None:
    taken = {
        "detail": {
            "code": "QUESTION_ANSWERED",
            "message": "the question is already answered",
            "decision_key": "q-retry",
            "decision_namespace": "team",
        }
    }
    _wired(monkeypatch, tmp_path, _Server([task(1)], answer=(409, taken)))
    code, out, err = questions("answer", "1a2b3c4d", "recommended", "--server", "http://x.test")
    assert (code, out) == (1, "")
    assert err == (
        "Already answered: decision q-retry in team. loom questions show 1a2b3c4d "
        "--server http://x.test prints the answer.\n"
    )


@pytest.mark.parametrize(
    ("status", "detail", "code", "said"),
    [
        (
            409,
            {"code": "QUESTION_DISMISSED", "message": "dismissed"},
            1,
            "This question was dismissed.\n",
        ),
        (
            404,
            {"code": "RESOURCE_NOT_FOUND", "message": "no"},
            1,
            "No question you can read has this id\n",
        ),
        (
            403,
            {"code": "POLICY_FORBIDDEN", "message": "the history policy refuses it"},
            2,
            "loom questions: the history policy refuses it (POLICY_FORBIDDEN)\n",
        ),
        (
            422,
            {"code": "VALIDATION_FAILED", "message": "other needs text"},
            2,
            "loom questions: other needs text (VALIDATION_FAILED)\n",
        ),
    ],
)
def test_answer_refusals(
    monkeypatch, tmp_path, questions, status: int, detail: dict[str, str], code: int, said: str
) -> None:
    _wired(monkeypatch, tmp_path, _Server([task(1)], answer=(status, {"detail": detail})))
    assert questions("answer", _id(1), "other") == (code, "", said)


# ------------------------------------------------------------------- dismiss


def test_dismiss_cancels_the_task_in_its_namespace(monkeypatch, tmp_path, questions) -> None:
    cancelled = {"task": task(1, status="cancelled"), "seq": 2}
    server = _wired(monkeypatch, tmp_path, _Server([task(1)], cancel=cancelled))
    assert questions("dismiss", "1a2b3c4d") == (0, "Dismissed 1a2b3c4d.\n", "")
    (body,) = server.sent("task.cancel")
    assert (body["task_id"], body["namespace"], body["reason"]) == (
        _id(1),
        "team",
        "dismissed from the command line",
    )
    assert questions("dismiss", _id(1), "--reason", "Settled in review.")[0] == 0
    assert server.sent("task.cancel")[1]["reason"] == "Settled in review."


def test_dismissing_a_closed_question_exits_1_with_its_status(
    monkeypatch, tmp_path, questions
) -> None:
    closed = {"detail": {"code": "TASK_TERMINAL", "message": "finished", "state": "done"}}
    _wired(monkeypatch, tmp_path, _Server([answered(1)], cancel=(409, closed)))
    assert questions("dismiss", _id(1)) == (1, "", "This question is already answered.\n")


def test_dismissing_a_question_gone_since_it_was_read_exits_1(
    monkeypatch, tmp_path, questions
) -> None:
    missing = {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "task not found"}}
    _wired(monkeypatch, tmp_path, _Server([task(1)], cancel=(404, missing)))
    assert questions("dismiss", _id(1)) == (1, "", "No question you can read has this id\n")


@pytest.mark.parametrize(
    ("argv", "op", "said"),
    [
        (["answer", "1a2b", "a"], "question.answer", "Answering"),
        (["dismiss", "1a2b"], "task.cancel", "Dismissing"),
    ],
)
def test_a_question_you_only_view_exits_1_naming_the_role_it_needs(
    monkeypatch, tmp_path, questions, argv: list[str], op: str, said: str
) -> None:
    # The caller views billing: the gate refuses the write sent there for the writer role.
    server = _wired(monkeypatch, tmp_path, _Server([task(1, namespace="billing")]))
    assert questions(*argv) == (1, "", f"{said} needs the writer role on billing.\n")
    assert [body["namespace"] for body in server.sent(op)] == ["billing"]


@pytest.mark.parametrize("argv", [["answer", "1a2b", "a"], ["dismiss", "1a2b"]])
def test_a_role_refusal_a_retry_can_fix_is_the_servers(
    monkeypatch, tmp_path, questions, argv: list[str]
) -> None:
    # The gate could not read the grants: the caller may hold the writer role.
    unverified = {
        "detail": {
            "code": "AUTH_INSUFFICIENT",
            "message": "the grants could not be read",
            "category": "dependency",
            "retryable": True,
        }
    }
    reply = (403, unverified)
    _wired(monkeypatch, tmp_path, _Server([task(1)], answer=reply, cancel=reply))
    said = "loom questions: the grants could not be read (AUTH_INSUFFICIENT)\n"
    assert questions(*argv) == (2, "", said)
