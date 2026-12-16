"""`loom knowledge query-history add|list|remove`: where the account's password is read
from, the body each command sends, what it prints and its exit code.

The scripted server validates each body with the op's input model and builds each 200
answer through the op's output model, so a field the server renames fails here. One
password, with a space inside it, is used in every case and looked for in both streams."""

from __future__ import annotations

import argparse
import getpass
import io
import json
import shlex
import sys
import warnings
from collections.abc import Callable
from typing import Any

import pytest
from annotated_types import Le

from server.cli import _client, knowledge_source
from server.cli import knowledge_query_history as cli
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_query_history import QueryHistoryAddInput, QueryHistoryListInput
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.cli_notes import NOTED, NOTES

ADD = "knowledge.query_history.add"
LIST = "knowledge.query_history.list"
REMOVE = "knowledge.query_history.remove"
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
SCOPE = {"org": "acme", "namespace": "docs"}
SOURCE = ["sales", "--host", "ch.example.test", "--user", "reader", "--database", "sales"]
AT = "2030-01-02T03:04:05Z"
PASSWORD = "open sesame"
VARIABLE = "QUERY_HISTORY_TEST_PASSWORD"
PROMPT = "Password of the source's account: "
NO_PASSWORD = (
    "no password was read from standard input. Pipe it, type it at the prompt, or name a "
    "variable with --password-env (a variable set to the empty string gives an empty "
    "password)."
)
NO_VARIABLE = (
    "--password-env names an environment variable that is not set. No flag takes the "
    "password itself: name a variable that holds it, or pipe it on standard input."
)
NO_HIDING = (
    "this terminal cannot hide what is typed, so no password was asked for. Use "
    "--password-env, or pipe the password on standard input."
)
DRAFTING_OFF = "Definition drafting from query history is off on this deployment."

Answer = tuple[int, dict[str, Any]]
Scripted = Answer | Callable[[dict[str, Any]], Answer]


def _served(op: str, payload: dict[str, Any]) -> Answer:
    """A 200 answer as the op serves it."""
    model = OPERATIONS_BY_NAME[op].output_model
    return 200, json.loads(model.model_validate(payload).model_dump_json())


def _refused(error: LoomServerError) -> Answer:
    """A refusal as the HTTP transport serves the server's error."""
    return error.status_code, {"detail": error.to_detail()}


def _source(
    name: str = "sales",
    host: str = "ch.example.test",
    port: int = 8443,
    databases: tuple[str, ...] = ("analytics", "sales"),
    query_log: bool = True,
) -> dict[str, Any]:
    return {
        "name": name,
        "source_id": f"id-{name}",
        "host": host,
        "port": port,
        "secure": True,
        "user": "reader",
        "databases": list(databases),
        "cluster": "",
        "query_log": query_log,
        "created_at": AT,
    }


def _stored(body: dict[str, Any]) -> Answer:
    """The answer to an add: the registration as the handler stores it, with the op's
    defaults for what the body leaves out, the databases sorted and repeats dropped."""
    sent = QueryHistoryAddInput.model_validate(body)
    row = sent.model_dump(exclude={"org", "namespace", "password"})
    row.update(source_id="id-1", databases=sorted(set(sent.databases)), created_at=AT)
    return _served(ADD, row)


def _behind(answer: Answer, ignored: bool = False) -> Answer:
    """`answer` as a server one release behind serves it: no `query_log` on a source,
    and for an add that sent the field, the transport's `ignored_args`."""
    status, out = answer
    out = json.loads(json.dumps(out))
    for source in [out, *out.get("sources", [])]:
        source.pop("query_log", None)
    return status, {**out, "ignored_args": ["query_log"]} if ignored else out


def _stored_behind(body: dict[str, Any]) -> Answer:
    return _behind(_stored({**body, "query_log": True}), ignored=True)


def _stored_as_drafting(body: dict[str, Any]) -> Answer:
    return _stored({**body, "query_log": True})


def _listed(*sources: dict[str, Any], enabled: bool = True) -> Answer:
    return _served(LIST, {"enabled": enabled, "sources": list(sources)})


def _removed(removed: bool) -> Answer:
    return _served(REMOVE, {"removed": removed})


class Server:
    """A server that records every call, validates its body with the op's input model
    and answers from the test's script. A call the test did not script fails."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: list[tuple[str, Scripted]] = []

    def answers(self, op: str, answer: Scripted) -> None:
        self.script.append((op, answer))

    def post(
        self, base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> Answer:
        OPERATIONS_BY_NAME[op].input_model.model_validate(body)
        # None: the command left `post_op`'s own default in place.
        self.calls.append({"op": op, "body": body, "timeout": timeout})
        assert self.script, f"a call the test did not script: {op}"
        expected, answer = self.script.pop(0)
        assert op == expected, f"the test scripted {expected}, the command called {op}"
        return answer(body) if callable(answer) else answer

    def bodies(self) -> list[dict[str, Any]]:
        return [call["body"] for call in self.calls]


class Stream(io.StringIO):
    """A standard input that answers `isatty()` as told."""

    def __init__(self, text: str = "", terminal: bool = False) -> None:
        super().__init__(text)
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal


class Unread:
    """A standard input the command must not touch."""

    def isatty(self) -> bool:
        raise AssertionError("standard input was asked whether it is a terminal")

    def read(self, size: int = -1) -> str:
        raise AssertionError("standard input was read")


class Unreadable(Stream):
    """A piped standard input whose read fails."""

    def read(self, size: int | None = -1) -> str:
        raise OSError("the pipe closed")


def _no_prompt(prompt: str = "", stream: Any = None) -> str:
    raise AssertionError("a password was asked for")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    scripted = Server()
    monkeypatch.setattr(knowledge_source, "connect", lambda args: (args.token, "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(knowledge_source, "post_op", scripted.post)
    monkeypatch.setattr(getpass, "getpass", _no_prompt)
    monkeypatch.setattr(sys, "stdin", Unread())
    monkeypatch.delenv(VARIABLE, raising=False)
    return scripted


def _piped(monkeypatch: pytest.MonkeyPatch, text: str = PASSWORD + "\n") -> None:
    monkeypatch.setattr(sys, "stdin", Stream(text))


def _asked(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], str]) -> list[str]:
    """Standard input a terminal, and a prompt that records its text and gives `answer()`."""
    prompts: list[str] = []

    def ask(prompt: str = "", stream: Any = None) -> str:
        prompts.append(prompt)
        return answer()

    monkeypatch.setattr(sys, "stdin", Stream(terminal=True))
    monkeypatch.setattr(getpass, "getpass", ask)
    return prompts


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_query_history_cli(parser.add_subparsers())
    return parser


def _go(argv: list[str]) -> int:
    args = _parser().parse_args(["query-history", *argv])
    return int(args.func(args))


def _add(*flags: str) -> int:
    return _go(["add", *SOURCE, *flags, *COMMON])


def _command(name: str) -> argparse.ArgumentParser:
    """The parser of `loom knowledge query-history <name>`."""
    group = next(a for a in _parser()._actions if isinstance(a, argparse._SubParsersAction))
    commands = group.choices["query-history"]._actions
    parsers = next(a for a in commands if isinstance(a, argparse._SubParsersAction))
    command: argparse.ArgumentParser = parsers.choices[name]
    return command


# ---- where the password is read from ---------------------------------------------------


@pytest.mark.parametrize(
    ("piped", "sent"),
    [
        (PASSWORD + "\n", PASSWORD),
        (PASSWORD + "\r\n", PASSWORD),
        (PASSWORD, PASSWORD),
        # Only the one line break is the pipe's: other whitespace is the password's.
        (f" {PASSWORD} \n", f" {PASSWORD} "),
        (PASSWORD + "\n\n", PASSWORD + "\n"),
    ],
    ids=["line-feed", "carriage-return-line-feed", "no-line-break", "spaces", "two-line-breaks"],
)
def test_add_reads_the_password_piped_on_standard_input(
    server: Server, monkeypatch: pytest.MonkeyPatch, piped: str, sent: str
) -> None:
    _piped(monkeypatch, piped)
    server.answers(ADD, _stored)
    assert _add() == 0
    assert server.calls == [
        {
            "op": ADD,
            "body": {
                **SCOPE,
                "name": "sales",
                "host": "ch.example.test",
                "user": "reader",
                "password": sent,
                "databases": ["sales"],
            },
            "timeout": None,
        }
    ]


@pytest.mark.parametrize("value", [PASSWORD, ""], ids=["set", "set-to-the-empty-string"])
def test_add_reads_the_password_from_the_named_variable(
    server: Server, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Standard input stays the fixture's, which fails the test when it is touched.
    monkeypatch.setenv(VARIABLE, value)
    server.answers(ADD, _stored)
    assert _add("--password-env", VARIABLE) == 0
    assert [body["password"] for body in server.bodies()] == [value]


@pytest.mark.parametrize(
    ("flags", "typed"),
    [
        (["--password-env", "A_VARIABLE_NOBODY_SET"], "A_VARIABLE_NOBODY_SET"),
        # argparse reads `--password` as an abbreviation of `--password-env`.
        (["--password", PASSWORD], PASSWORD),
        ([f"--password={PASSWORD}"], PASSWORD),
    ],
    ids=["unset", "the-password-after-the-abbreviation", "the-password-joined-to-it"],
)
def test_a_variable_that_is_not_set_is_refused_and_not_named(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    typed: str,
) -> None:
    monkeypatch.delenv(typed, raising=False)
    assert _add(*flags) == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [NO_VARIABLE] and streams.out == ""
    assert typed not in streams.err
    assert server.calls == []


def test_at_a_terminal_the_password_is_asked_without_echo(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = _asked(monkeypatch, lambda: PASSWORD)
    server.answers(ADD, _stored)
    assert _add() == 0
    assert prompts == [PROMPT]
    assert [body["password"] for body in server.bodies()] == [PASSWORD]
    streams = capsys.readouterr()
    assert PASSWORD not in streams.out + streams.err


def test_a_terminal_that_cannot_hide_typing_is_refused(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def echoing() -> str:
        # What `getpass` does before it reads with the echo on.
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, stacklevel=1)
        return PASSWORD

    prompts = _asked(monkeypatch, echoing)
    assert _add() == 2
    assert prompts == [PROMPT]
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [NO_HIDING] and streams.out == ""
    assert server.calls == []


def _raises_eof() -> str:
    raise EOFError


def _closed() -> io.StringIO:
    stream = io.StringIO(PASSWORD)
    stream.close()
    return stream


@pytest.mark.parametrize(
    "stdin",
    [
        lambda: Stream(""),
        lambda: io.TextIOWrapper(io.BytesIO(b"\xff\xfe\n"), encoding="utf-8"),
        # A stream that escapes such bytes, as standard input does in the C locale.
        lambda: io.TextIOWrapper(
            io.BytesIO(b"\xff\xfe\n"), encoding="utf-8", errors="surrogateescape"
        ),
        lambda: Unreadable(PASSWORD),
        _closed,
        lambda: None,
    ],
    ids=["empty", "not-utf-8", "not-utf-8-escaped", "unreadable", "closed", "missing"],
)
def test_no_password_piped_sends_nothing(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdin: Callable[[], Any],
) -> None:
    monkeypatch.setattr(sys, "stdin", stdin())
    assert _add() == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [NO_PASSWORD] and streams.out == ""
    assert server.calls == []


@pytest.mark.parametrize("answer", [_raises_eof, lambda: ""], ids=["end-of-input", "empty"])
def test_no_password_typed_sends_nothing(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: Callable[[], str],
) -> None:
    _asked(monkeypatch, answer)
    assert _add() == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [NO_PASSWORD] and streams.out == ""
    assert server.calls == []


def test_no_token_is_refused_before_the_password_is_read(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Standard input and the prompt stay the fixture's, which fail the test when touched.
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("", "none"))
    assert _go(["add", *SOURCE, "--namespace", "docs", "--server-url", "http://x"]) == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [
        "not signed in; run `loom login --server http://x`, or pass --org"
    ]
    assert streams.out == "" and server.calls == []


def test_no_flag_takes_the_password() -> None:
    parser = _command("add")
    options = [o for action in parser._actions for o in action.option_strings]
    assert [o for o in options if "password" in o] == ["--password-env"]
    assert "The password is read from standard input" in " ".join(parser.format_help().split())


# ---- add ---------------------------------------------------------------------------------


def test_add_sends_only_the_fields_given(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    _piped(monkeypatch)
    server.answers(ADD, _stored)
    flags = ["--port", "9440", "--insecure", "--cluster", "c1", "--database", "b"]
    assert _add(*flags, "--database", "a") == 0
    _piped(monkeypatch)
    server.answers(ADD, _stored)
    assert _add() == 0
    base = {**SCOPE, "name": "sales", "host": "ch.example.test", "user": "reader"}
    given, plain = server.bodies()
    assert given == {
        **base,
        "password": PASSWORD,
        # In the order typed: the server sorts them.
        "databases": ["sales", "b", "a"],
        "port": 9440,
        "secure": False,
        "cluster": "c1",
    }
    # The op's defaults stand for what the person did not set.
    assert plain == {**base, "password": PASSWORD, "databases": ["sales"]}


def test_add_prints_the_registration_as_stored(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _piped(monkeypatch)
    server.answers(ADD, _stored)
    assert _add("--database", "analytics", "--database", "sales") == 0
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [
        "registered\tsales\tch.example.test:8443\tanalytics, sales\tquery log read"
    ]
    assert streams.err == ""


def test_no_query_log_registers_for_schema_checks_only(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _piped(monkeypatch)
    server.answers(ADD, _stored)
    assert _add("--no-query-log") == 0
    assert [body["query_log"] for body in server.bodies()] == [False]
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [
        "registered\tsales\tch.example.test:8443\tsales\tschema checks only"
    ]
    assert streams.err == ""


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        # The answer names the field, so its note comes first, after the command's line.
        (_stored_behind, ["not applied by the server: query_log"]),
        (_stored_as_drafting, []),
    ],
    ids=["ignored", "stored-as-drafting"],
)
def test_a_no_query_log_the_server_did_not_apply_exits_1(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: Callable[[dict[str, Any]], Answer],
    named: list[str],
) -> None:
    _piped(monkeypatch)
    server.answers(ADD, answer)
    argv = ["add", "my source", "--host", "h", "--user", "u", "--database", "d", "--no-query-log"]
    assert _go([*argv, "--namespace", "team docs", "--org", "acme", "--token", "t"]) == 1
    streams = capsys.readouterr()
    assert streams.out.splitlines() == ["registered\tmy source\th:8443\td\tquery log read"]
    assert streams.err.splitlines() == [
        *named,
        "The server stored 'my source' as a drafting source: it does not know sources for "
        "schema checks only yet, so its query log is read to draft definitions. Remove it "
        "with: loom knowledge query-history remove 'my source' --namespace 'team docs' --apply "
        "--org acme",
    ]
    # The person decides: no remove is sent.
    assert [call["op"] for call in server.calls] == [ADD]
    # The removal acts on the server the run was given.
    _piped(monkeypatch)
    server.answers(ADD, answer)
    given = ["--namespace", "team docs", "--org", "acme", "--token", "t"]
    assert _go([*argv, *given, "--server-url", "https://staging.example"]) == 1
    printed = capsys.readouterr().err.splitlines()[-1].split("Remove it with: loom knowledge ")[1]
    again = _parser().parse_args(shlex.split(printed))
    assert (again.name, again.namespace, again.dry_run) == ("my source", "team docs", False)
    assert (again.server_url, again.org, again.token) == ("https://staging.example", "acme", None)


# ---- list --------------------------------------------------------------------------------

SALES = _source()
WAREHOUSE = _source("warehouse", "dw.example.test", 9440, ("dw",), query_log=False)


@pytest.mark.parametrize(
    ("enabled", "notes"), [(True, []), (False, [DRAFTING_OFF])], ids=["drafting-on", "drafting-off"]
)
def test_list_prints_one_line_a_source(
    server: Server, capsys: pytest.CaptureFixture[str], enabled: bool, notes: list[str]
) -> None:
    server.answers(LIST, _listed(SALES, WAREHOUSE, enabled=enabled))
    assert _go(["list", *COMMON]) == 0
    assert server.calls == [{"op": LIST, "body": {**SCOPE, "limit": 1000}, "timeout": None}]
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [
        "sales\tch.example.test:8443\tanalytics, sales\tquery log read",
        "warehouse\tdw.example.test:9440\tdw\tschema checks only",
    ]
    assert streams.err.splitlines() == notes


def test_a_source_served_without_its_form_is_a_drafting_source(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status, out = _behind(_listed(SALES, WAREHOUSE))
    # A row that is not an object is skipped.
    server.answers(LIST, (status, {**out, "sources": [None, *out["sources"], "warehouse"]}))
    assert _go(["list", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "sales\tch.example.test:8443\tanalytics, sales\tquery log read",
        "warehouse\tdw.example.test:9440\tdw\tquery log read",
    ]


def test_list_json_prints_the_answer_whole(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _listed(SALES, WAREHOUSE, enabled=False)
    server.answers(LIST, answer)
    assert _go(["list", "--json", *COMMON]) == 0
    assert server.bodies() == [{**SCOPE, "limit": 1000}]
    streams = capsys.readouterr()
    assert json.loads(streams.out) == answer[1]
    assert streams.err == ""
    # The op serves no password field for the command to print.
    assert not [key for source in answer[1]["sources"] for key in source if "password" in key]


def test_a_namespace_with_no_source_says_so(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers(LIST, _listed())
    assert _go(["list", *COMMON]) == 0
    streams = capsys.readouterr()
    assert streams.out.splitlines() == ["No query-history source is registered in docs."]
    assert streams.err == ""


def test_text_from_the_server_stays_on_its_line(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = _source("a\tb\nc\x1b[2Jd", "h\tost\x1b[1m\n", 8443, ("d\tb", "e\nf\x1b[0m"))
    server.answers(LIST, _listed(hostile))
    server.answers(LIST, _listed(hostile))
    assert _go(["list", *COMMON]) == 0
    assert _go(["remove", hostile["name"], *COMMON]) == 0
    cells = "a b c [2Jd\th ost [1m :8443\td b, e f [0m\tquery log read"
    assert capsys.readouterr().out.splitlines() == [cells, f"remove\t{cells}"]


# ---- remove ------------------------------------------------------------------------------


def test_remove_without_apply_prints_the_registration_and_sends_no_remove(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(3):
        server.answers(LIST, _listed(SALES, _source("warehouse 2"), WAREHOUSE))
    assert _go(["remove", "warehouse", *COMMON]) == 0
    assert _go(["remove", "warehouse", "--dry-run", *COMMON]) == 0
    # Only the exact name is the registration: no prefix and no other case.
    assert _go(["remove", "Sales", *COMMON]) == 0
    assert server.calls == [{"op": LIST, "body": {**SCOPE, "limit": 1000}, "timeout": None}] * 3
    streams = capsys.readouterr()
    line = "remove\twarehouse\tdw.example.test:9440\tdw\tschema checks only"
    assert streams.out.splitlines() == [
        line,
        line,
        "No query-history source named Sales is registered in docs.",
    ]
    assert streams.err == ""


@pytest.mark.parametrize(
    ("removed", "line"),
    [
        (True, "removed\tsales"),
        (False, "No query-history source named sales is registered in docs."),
    ],
    ids=["registered", "not-registered"],
)
def test_remove_apply_sends_the_name_and_reads_nothing(
    server: Server, capsys: pytest.CaptureFixture[str], removed: bool, line: str
) -> None:
    server.answers(REMOVE, _removed(removed))
    assert _go(["remove", "sales", "--apply", *COMMON]) == 0
    assert server.calls == [{"op": REMOVE, "body": {**SCOPE, "name": "sales"}, "timeout": None}]
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [line]
    assert streams.err == ""


# ---- what the server did not apply or could not read ------------------------------------


def _noted(answer: Answer) -> Answer:
    """`answer` with the two keys of a note beside its fields."""
    status, out = answer
    return status, out | NOTED


@pytest.mark.parametrize(
    ("argv", "op", "answer", "said"),
    [
        (["list"], LIST, _listed(SALES, enabled=False), [DRAFTING_OFF]),
        (["remove", "sales"], LIST, _listed(SALES), []),
        (["remove", "sales", "--apply"], REMOVE, _removed(True), []),
    ],
    ids=["list", "remove-dry-run", "remove-apply"],
)
def test_a_text_form_ends_with_the_answers_notes(
    server: Server,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    op: str,
    answer: Answer,
    said: list[str],
) -> None:
    """Fails when a command that words its answer drops the field the server did not
    apply or the part the answer is missing, prints either ahead of its own lines, or
    prints another standard output for an answer that carries them."""
    server.answers(op, answer)
    assert _go([*argv, *COMMON]) == 0
    plain = capsys.readouterr()
    assert plain.err.splitlines() == said
    server.answers(op, _noted(answer))
    assert _go([*argv, *COMMON]) == 0
    noted = capsys.readouterr()
    assert (noted.out, noted.err) == (plain.out, plain.err + NOTES)


def test_add_ends_with_the_answers_notes(
    server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an add that stored the source says nothing of a field the server did
    not apply or of a part its answer is missing."""
    _piped(monkeypatch)
    server.answers(ADD, lambda body: _noted(_stored(body)))
    assert _add() == 0
    streams = capsys.readouterr()
    assert streams.out.splitlines() == [
        "registered\tsales\tch.example.test:8443\tsales\tquery log read"
    ]
    assert streams.err == NOTES


def test_list_json_prints_the_answer_and_no_note(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json`, whose standard output is the answer with both keys, prints
    them as lines too."""
    answer = _noted(_listed(SALES, WAREHOUSE))
    server.answers(LIST, answer)
    assert _go(["list", "--json", *COMMON]) == 0
    streams = capsys.readouterr()
    assert json.loads(streams.out) == answer[1] and streams.err == ""


# ---- refusals ----------------------------------------------------------------------------

NO_ANSWER: Answer = (0, {"detail": "URLError: refused"})
FORBIDDEN = _refused(AuthInsufficientError("admin needed on docs"))
BUSY = _refused(OverloadedError("query-history sources are being changed", retry_after_s=1))
# A request validation list quotes the input it refused.
TOO_LONG: Answer = (
    422,
    {
        "detail": [
            {
                "type": "string_too_long",
                "loc": ["body", "password"],
                "msg": "String should have at most 4096 characters",
                "input": PASSWORD,
            }
        ]
    },
)
ADD_REFUSALS = [
    (
        _refused(ValidationError("the source refused the login")),
        "HTTP 422 VALIDATION_FAILED: the source refused the login",
    ),
    (
        _refused(ValidationError("the source could not be reached")),
        "HTTP 422 VALIDATION_FAILED: the source could not be reached",
    ),
    (
        _refused(ValidationError("the source has no readable query log")),
        "HTTP 422 VALIDATION_FAILED: the source has no readable query log",
    ),
    (FORBIDDEN, "HTTP 403 AUTH_INSUFFICIENT: admin needed on docs"),
    (BUSY, "HTTP 503 OVERLOADED: query-history sources are being changed"),
    (
        TOO_LONG,
        "HTTP 422 validation_error: body.password: String should have at most 4096 characters",
    ),
    (NO_ANSWER, "no Loom answer: URLError: refused"),
]
ADD_REFUSAL_IDS = ["login", "unreachable", "no-query-log", "403", "503", "422-list", "no-answer"]


@pytest.mark.parametrize(("answer", "line"), ADD_REFUSALS, ids=ADD_REFUSAL_IDS)
def test_a_refused_add_prints_the_servers_sentence_and_exits_1(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: Answer,
    line: str,
) -> None:
    _piped(monkeypatch)
    server.answers(ADD, answer)
    assert _add() == 1
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [f"{ADD} → {line}"] and streams.out == ""
    # Printed as served: not waited out and not sent again.
    assert [call["op"] for call in server.calls] == [ADD]


@pytest.mark.parametrize(
    ("argv", "op", "answer", "line"),
    [
        (["list"], LIST, FORBIDDEN, "HTTP 403 AUTH_INSUFFICIENT: admin needed on docs"),
        (["list", "--json"], LIST, NO_ANSWER, "no Loom answer: URLError: refused"),
        # The dry run reads the admin-only list.
        (["remove", "sales"], LIST, FORBIDDEN, "HTTP 403 AUTH_INSUFFICIENT: admin needed on docs"),
        (
            ["remove", "sales", "--apply"],
            REMOVE,
            BUSY,
            "HTTP 503 OVERLOADED: query-history sources are being changed",
        ),
    ],
    ids=["list", "list-json", "remove", "remove-apply"],
)
def test_a_refused_list_or_remove_prints_the_servers_sentence_and_exits_1(
    server: Server,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    op: str,
    answer: Answer,
    line: str,
) -> None:
    server.answers(op, answer)
    assert _go([*argv, *COMMON]) == 1
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [f"{op} → {line}"] and streams.out == ""
    assert [call["op"] for call in server.calls] == [op]


@pytest.mark.parametrize(
    ("flags", "answer"),
    [
        ([], _stored),
        (["--no-query-log"], _stored),
        (["--no-query-log"], _stored_behind),
        (["--no-query-log"], _stored_as_drafting),
        *[([], answer) for answer, _line in ADD_REFUSALS],
    ],
    ids=["stored", "schema-checks-only", "ignored", "stored-as-drafting", *ADD_REFUSAL_IDS],
)
@pytest.mark.parametrize("read", ["piped", "variable", "typed"])
def test_the_password_is_in_no_output(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    answer: Scripted,
    read: str,
) -> None:
    if read == "piped":
        _piped(monkeypatch)
    elif read == "variable":
        monkeypatch.setenv(VARIABLE, PASSWORD)
        flags = [*flags, "--password-env", VARIABLE]
    else:
        _asked(monkeypatch, lambda: PASSWORD)
    server.answers(ADD, answer)
    _add(*flags)
    # The request body is the one place that holds it.
    assert [body["password"] for body in server.bodies()] == [PASSWORD]
    streams = capsys.readouterr()
    assert PASSWORD not in streams.out + streams.err


@pytest.mark.parametrize(
    "argv",
    [
        ["add", *SOURCE],
        ["list"],
        ["list", "--json"],
        ["remove", "sales"],
        ["remove", "sales", "--apply"],
    ],
    ids=["add", "list", "list-json", "remove", "remove-apply"],
)
def test_an_agent_without_a_token_is_refused(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    # Standard input and the prompt stay the fixture's: nothing is read for a refused agent.
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("", _client.AGENT_SOURCE))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", _client.refused_for_agent)
    assert _go([*argv, *COMMON]) == 2
    streams = capsys.readouterr()
    assert streams.err.splitlines() == [f"ERROR: {_client.AGENT_NO_TOKEN}"] and streams.out == ""
    assert server.calls == []


# ---- what the command repeats of the ops -------------------------------------------------


def test_the_numbers_the_command_repeats_are_the_ops() -> None:
    port = next(a for a in _command("add")._actions if a.dest == "port")
    default = QueryHistoryAddInput.model_fields["port"].default
    assert f"(default: {default})" in str(port.help)
    scope = {"org": "acme", "namespace": "docs"}
    assert QueryHistoryListInput(**scope, limit=cli.LIST_LIMIT).limit == cli.LIST_LIMIT
    with pytest.raises(ValueError, match="less than or equal to 1000"):
        QueryHistoryListInput(**scope, limit=cli.LIST_LIMIT + 1)
    # A namespace holds no more registrations than the list asks for, so no list is cut.
    field = type(settings).model_fields["knowledge_query_history_max_sources"]
    bounds = [m.le for m in field.metadata if isinstance(m, Le)]
    assert bounds and max(bounds) <= cli.LIST_LIMIT
