"""`loom knowledge source push status|enable|confirm|disable`: the request each sends,
the lines its text form prints, what stays on standard error, and its exit code."""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from server.cli.knowledge_source_push import SWITCH_OFF
from server.knowledge.api.models_source_push import PushStatusOutput
from server.settings import Settings
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.test_cli_knowledge_source import _answers, _run

SCOPE = ["--namespace", "docs", "--org", "acme", "--name", "decks"]
SENT = {"org": "acme", "namespace": "docs", "name": "decks"}
GENERATION = "0b6a7c1e-1d0b-4d5e-9a57-2a1c8a3f7b22"
FINGERPRINT = "ab" * 32
# The flags of each command after its scope.
FLAGS = {
    "status": [],
    "enable": [],
    "confirm": ["--generation", GENERATION, "--challenge-fingerprint", FINGERPRINT],
    "disable": [],
}
OPS = {
    "status": "knowledge.source.push_status",
    "enable": "knowledge.source.push_configure",
    "confirm": "knowledge.source.push_confirm",
    "disable": "knowledge.source.push_configure",
}
COMMANDS = tuple(FLAGS)
# Plainly not a provider's secret: the secret scan reads every tracked file.
SECRET = "fake-signing-secret"
TOKEN = "notion-token-for-test"
CALLBACK = (
    "https://loom.example.com/hooks/knowledge/docs/11111111-2222-4333-8444-555555555555/"
    f"{GENERATION}?org=acme"
)
# A newline, a carriage return, an escape, a tab, a C1 control and the two Unicode
# separators, and the line a terminal may print for them.
HOSTILE = "Tide\ntables\r\x1b[2Jlamp\troom\x9bK\u2028log\u2029book"
CALMED = "Tide tables  [2Jlamp room K log book"


def _argv(command: str, scope: list[str] | None = None) -> list[str]:
    return ["push", command, *(SCOPE if scope is None else scope), *FLAGS[command]]


def _answer(**fields: Any) -> dict[str, Any]:
    """What the three ops answer: every field not named here is the server's default."""
    return PushStatusOutput(**fields).model_dump()


ACTIVE = _answer(
    enabled=True,
    status="active",
    provider="gdrive",
    generation=GENERATION,
    callback_url=CALLBACK,
    channels=3,
    expires_at=1772956800.0,
    last_delivery_at="2026-03-01T08:00:12+00:00",
)
ACTIVE_TEXT = f"""status: active
provider: gdrive
generation: {GENERATION}
callback_url: {CALLBACK}
channels: 3
expires_at: 2026-03-08T08:00:00+00:00
last_delivery_at: 2026-03-01T08:00:12+00:00
"""
PENDING_LINEAR = _answer(
    enabled=True, status="pending", provider="linear", generation=GENERATION, callback_url=CALLBACK
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    return parser


def _subparser(*path: str) -> argparse.ArgumentParser:
    """The parser of `loom knowledge source <path>`."""
    parser = _parser()
    for name in ("source", *path):
        choices = next(
            action.choices
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        parser = choices[name]
    return parser


def test_status_sends_the_name_and_prints_the_setup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `status` sends another body, prints a key out of order or under
    another name, an expiry as a raw number, or anything on standard error."""
    sent = _answers(monkeypatch, 200, ACTIVE)
    assert _run(_argv("status")) == 0
    assert sent == [{"op": OPS["status"], **SENT, "reveal_challenge": False}]
    out, err = capsys.readouterr()
    assert out == ACTIVE_TEXT and err == ""


def test_a_value_that_is_empty_absent_or_zero_prints_no_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an empty text, a 0 or a boolean count prints a line, when a field
    the command does not name is printed, when an active setup with no delivery says
    nothing of it, or when a time the calendar refuses stops the command."""
    off = {"enabled": True, "status": "disabled", "provider": "linear", "generation": ""}
    _answers(monkeypatch, 200, off | {"callback_url": "", "channels": 0, "expires_at": 0})
    assert _run(_argv("status")) == 0
    assert capsys.readouterr().out == "status: disabled\nprovider: linear\n"
    # A boolean is no count and no time, and a later server's field is not this build's.
    _answers(monkeypatch, 200, off | {"channels": True, "expires_at": True, "later": "kept"})
    assert _run(_argv("status")) == 0
    assert capsys.readouterr().out == "status: disabled\nprovider: linear\n"
    active = {"enabled": True, "status": "active", "provider": "gdrive"}
    _answers(monkeypatch, 200, active | {"last_delivery_at": ""})
    assert _run(_argv("status")) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "last_delivery_at: none yet"
    # A server one release behind answers no such key.
    _answers(monkeypatch, 200, active)
    assert _run(_argv("status")) == 0
    assert "last_delivery_at" not in capsys.readouterr().out
    # Only an active setup waits for a delivery.
    _answers(monkeypatch, 200, off | {"last_delivery_at": ""})
    assert _run(_argv("status")) == 0
    assert "last_delivery_at" not in capsys.readouterr().out
    _answers(monkeypatch, 200, active | {"expires_at": 1e20})
    assert _run(_argv("status")) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "expires_at: 1e+20"


def test_the_switch_off_line_is_the_first_line_and_no_next_step_follows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when output read alone shows a setup of a deployment that answers no
    notification, when the switch prints as a field of the source, or when a next step
    is offered that the server would refuse."""
    answer = PENDING_LINEAR | {"enabled": False}
    _answers(monkeypatch, 200, answer)
    assert _run(_argv("status")) == 0
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0] == SWITCH_OFF and "status: pending" in lines[1:]
    assert not [line for line in lines if line.startswith("enabled")]
    assert err == ""
    assert _run([*_argv("status"), "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == answer and err == f"{SWITCH_OFF}\n"
    # An answer without the switch is not one that says it is on.
    _answers(monkeypatch, 200, {"status": "pending", "provider": "linear"})
    assert _run(_argv("status")) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == SWITCH_OFF and err == ""


def test_the_switch_line_names_the_setting() -> None:
    """Fails when the line names a variable no setting reads."""
    assert "LOOM_KNOWLEDGE_SOURCE_PUSH_ENABLED=true" in SWITCH_OFF
    assert "knowledge_source_push_enabled" in Settings.model_fields


def test_the_challenge_is_printed_only_with_reveal_challenge(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a verification token an answer holds reaches a terminal that did not
    ask for it, or when the flag is not sent."""
    answer = _answer(
        enabled=True,
        status="pending",
        provider="notion",
        generation=GENERATION,
        challenge_fingerprint=FINGERPRINT,
        verification_token=TOKEN,
    )
    sent = _answers(monkeypatch, 200, answer)
    assert _run(_argv("status")) == 0
    out, err = capsys.readouterr()
    assert sent[-1]["reveal_challenge"] is False and TOKEN not in out + err
    assert _run([*_argv("status"), "--reveal-challenge"]) == 0
    out, err = capsys.readouterr()
    assert sent[-1]["reveal_challenge"] is True
    assert f"verification_token: {TOKEN}" in out.splitlines() and TOKEN not in err
    for command in ("enable", "confirm", "disable"):
        assert _run(_argv(command)) == 0
        out, err = capsys.readouterr()
        assert "status: pending" in out and TOKEN not in out + err, command


def test_enable_and_disable_send_the_switch_and_print_the_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the two commands send the same switch, when either names an agent, a
    user or a session, or when the state the op answered is not printed."""
    sent = _answers(monkeypatch, 200, PENDING_LINEAR)
    assert _run(_argv("enable")) == 0
    assert sent == [{"op": OPS["enable"], **SENT, "enabled": True}]
    assert capsys.readouterr().out == (
        f"status: pending\nprovider: linear\ngeneration: {GENERATION}\ncallback_url: {CALLBACK}\n"
    )
    sent = _answers(monkeypatch, 200, _answer(enabled=True, provider="linear"))
    assert _run(_argv("disable")) == 0
    assert sent == [{"op": OPS["disable"], **SENT, "enabled": False}]
    out, err = capsys.readouterr()
    assert out == "status: disabled\nprovider: linear\n" and err == ""


# A namespace the shell would split, and how a printed command names the source in it.
TEAM = ["--namespace", "team docs", "--org", "acme", "--name", "decks"]
WHERE = "--namespace 'team docs' --name decks"
# The server the runner gives every run and the org of `TEAM`, last in a printed command.
GIVEN = "--server-url http://x --org acme"
ENABLE_AGAIN = f"loom knowledge source push enable {WHERE} {GIVEN}"
NEXT_STEPS = {
    "linear": (
        {"status": "pending", "provider": "linear", "generation": GENERATION},
        "Next: create a webhook in Linear with the callback_url, subscribed to Documents "
        "and Projects, then confirm with a file that holds its signing secret (- reads "
        f"standard input): loom knowledge source push confirm {WHERE} "
        f"--generation {GENERATION} --signing-secret-file FILE {GIVEN}",
    ),
    "notion-unverified": (
        {"status": "pending", "provider": "notion", "generation": GENERATION},
        "Next: add the callback_url to the Notion connection, subscribed to the page, "
        "database and data source events. When Notion has sent its verification token, "
        f"read it: loom knowledge source push status {WHERE} --reveal-challenge {GIVEN}",
    ),
    "notion-verified": (
        {
            "status": "pending",
            "provider": "notion",
            "generation": GENERATION,
            "challenge_fingerprint": FINGERPRINT,
        },
        "Next: verify the token in Notion (push status --reveal-challenge prints it), "
        f"then confirm: loom knowledge source push confirm {WHERE} "
        f"--generation {GENERATION} --challenge-fingerprint {FINGERPRINT} {GIVEN}",
    ),
    "pending-other": (
        {"status": "pending", "provider": "gdrive", "generation": GENERATION},
        f"Next: the setup did not finish. Start a new one: {ENABLE_AGAIN}",
    ),
    "obsolete": (
        {"status": "obsolete", "provider": "notion", "generation": GENERATION},
        "Next: the source's credential or items changed after this setup. Start a new "
        f"one: {ENABLE_AGAIN}",
    ),
    "expired": (
        {"status": "expired", "provider": "gdrive", "generation": GENERATION, "channels": 2},
        f"Next: a channel passed its expiry without a renewal. Start a new setup: {ENABLE_AGAIN}",
    ),
}
NO_STEP = {
    "active": ({"status": "active", "provider": "linear", "generation": GENERATION}, ""),
    "disabled": ({"status": "disabled", "provider": "notion"}, ""),
    "unknown": ({"status": "paused", "provider": "linear", "generation": GENERATION}, ""),
}


@pytest.mark.parametrize(
    ("fields", "line"), [pytest.param(*case, id=name) for name, case in NEXT_STEPS.items()]
)
def test_each_next_step_command_parses(
    fields: dict[str, Any],
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a printed line names a command or a flag the family does not have,
    loses the namespace to the shell, or leaves out the server or the org the run was
    given, so the next step acts where the shell resolves."""
    _answers(monkeypatch, 200, _answer(enabled=True, **fields))
    assert _run(_argv("status", TEAM)) == 0
    printed = capsys.readouterr().err
    assert printed == f"{line}\n"
    command = shlex.split(printed.split("loom knowledge ", 1)[1])
    args = _parser().parse_args(command)
    assert (args.namespace, args.name) == ("team docs", "decks")
    assert (args.server_url, args.org, args.profile) == ("http://x", "acme", None)
    assert args.push_command == command[2]


@pytest.mark.parametrize(
    ("fields", "line"),
    [pytest.param(*case, id=name) for name, case in (NEXT_STEPS | NO_STEP).items()],
)
def test_each_state_prints_its_next_step(
    fields: dict[str, Any],
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a state that needs a person's next act names none or another's, when
    a settled state names one, when a command or the JSON form leaves the line out, or
    when it lands on standard output."""
    answer = _answer(enabled=True, **fields)
    _answers(monkeypatch, 200, answer)
    expected = f"{line}\n" if line else ""
    for command in COMMANDS:
        assert _run(_argv(command, TEAM)) == 0
        out, err = capsys.readouterr()
        assert err == expected and "Next:" not in out, command
        assert _run([*_argv(command, TEAM), "--json"]) == 0
        out, err = capsys.readouterr()
        assert json.loads(out) == answer and err == expected, command


class _Unread:
    def read(self) -> str:
        pytest.fail("standard input was read")


def test_confirm_sends_the_fingerprint_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a Notion confirmation waits on standard input or sends a signing
    secret beside its fingerprint."""
    sent = _answers(monkeypatch, 200, ACTIVE | {"provider": "notion"})
    monkeypatch.setattr(sys, "stdin", _Unread())
    assert _run(_argv("confirm")) == 0
    assert sent == [
        {
            "op": OPS["confirm"],
            **SENT,
            "generation": GENERATION,
            "challenge_fingerprint": FINGERPRINT,
        }
    ]
    assert capsys.readouterr().out.startswith("status: active\nprovider: notion\n")


def _by_secret(path: str) -> list[str]:
    return ["push", "confirm", *SCOPE, "--generation", GENERATION, "--signing-secret-file", path]


def test_confirm_reads_the_signing_secret_from_a_file_and_from_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the secret is sent with the file's spaces or newline, when `-` does
    not read standard input, when a pipe the shell names is not read, or when a
    fingerprint is sent beside the secret."""
    sent = _answers(monkeypatch, 200, ACTIVE | {"provider": "linear"})
    held = tmp_path / "secret"
    held.write_text(f" {SECRET}\n", encoding="utf-8")
    assert _run(_by_secret(str(held))) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SECRET}\n"))
    assert _run(_by_secret("-")) == 0
    # What `<(command)` hands a command: a path that names a pipe, not a regular file.
    reader, writer = os.pipe()
    os.write(writer, f"{SECRET}\n".encode())
    os.close(writer)
    try:
        assert _run(_by_secret(f"/dev/fd/{reader}")) == 0
    finally:
        os.close(reader)
    body = {"op": OPS["confirm"], **SENT, "generation": GENERATION, "signing_secret": SECRET}
    assert sent == [body, body, body]


def test_the_signing_secret_is_never_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the secret reaches either stream: in an answer's text, in its JSON,
    in a refusal that echoes the request, or when no server answered."""
    held = tmp_path / "held"
    held.write_text(SECRET, encoding="utf-8")
    echoed = {
        "detail": [
            {
                "type": "string_too_long",
                "loc": ["body", "signing_secret"],
                "msg": "String should have at most 512 characters",
                "input": SECRET,
            }
        ]
    }
    for status, answer, code in (
        (200, ACTIVE | {"provider": "linear"}, 0),
        (422, echoed, 1),
        (0, {"detail": "connection refused"}, 1),
    ):
        for form in ([], ["--json"]):
            sent = _answers(monkeypatch, status, answer)
            assert _run([*_by_secret(str(held)), *form]) == code
            out, err = capsys.readouterr()
            assert sent[-1]["signing_secret"] == SECRET
            assert SECRET not in out + err, (status, form)


def test_a_secret_file_that_cannot_be_read_or_is_empty_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a confirmation is sent with no secret, or when a secret typed in
    place of a file's path is sent as the secret or printed."""
    sent = _answers(monkeypatch, 200, ACTIVE)
    missing = str(tmp_path / "missing")
    assert _run(_by_secret(missing)) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == "--signing-secret-file: cannot read the file it names\n"
    # A path that exists and cannot be read is named, with the reader's reason.
    assert _run(_by_secret(str(tmp_path))) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == f"--signing-secret-file: cannot read {tmp_path} (Is a directory)\n"
    blank = tmp_path / "blank"
    blank.write_text("  \n", encoding="utf-8")
    assert _run(_by_secret(str(blank))) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == f"--signing-secret-file: {blank} holds no secret\n"
    # The flag's value is a path, whatever it looks like: under the flag's own name,
    # under the shorter spelling the parser completes, and longer than a file's name.
    monkeypatch.chdir(tmp_path)
    shorter = [*_by_secret(SECRET)[:-2], "--signing-secret", SECRET]
    for argv in (_by_secret(SECRET), shorter, _by_secret(SECRET * 20)):
        assert _run(argv) == 2
        out, err = capsys.readouterr()
        assert "--signing-secret-file: cannot read" in err and SECRET not in out + err
    assert sent == []


def test_confirm_needs_a_generation_and_exactly_one_proof(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a confirmation can be sent without the generation that fences it,
    with no proof, or with two, and when a second option could carry a secret."""
    sent = _answers(monkeypatch, 200, ACTIVE)
    confirm = ["push", "confirm", *SCOPE]
    fingerprint = ["--challenge-fingerprint", FINGERPRINT]
    for argv, named in (
        ([*confirm, *fingerprint], ["--generation"]),
        (
            [*confirm, "--generation", GENERATION],
            ["--challenge-fingerprint", "--signing-secret-file", "is required"],
        ),
        (
            [*confirm, "--generation", GENERATION, *fingerprint, "--signing-secret-file", "-"],
            ["not allowed with argument"],
        ),
    ):
        with pytest.raises(SystemExit) as refused:
            _run(argv)
        err = capsys.readouterr().err
        assert refused.value.code == 2 and sent == []
        assert all(text in err for text in named), err
    options = [
        option
        for action in _subparser("push", "confirm")._actions
        for option in action.option_strings
    ]
    assert [option for option in options if "secret" in option] == ["--signing-secret-file"]


REFUSALS = (
    (422, "BAD_CONFIG", "an operator must enable source push on this deployment"),
    (404, "SOURCE_NOT_FOUND", "no source named decks"),
    (403, "AUTH_INSUFFICIENT", "admin role required on namespace docs"),
)


@pytest.mark.parametrize("command", COMMANDS)
def test_a_refusal_prints_the_code_and_message_and_exits_1(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal or a server that did not answer exits 0, prints on
    standard output, or loses the server's code or message."""
    op = OPS[command]
    for status, code, message in REFUSALS:
        _answers(monkeypatch, status, {"detail": {"code": code, "message": message}})
        assert _run(_argv(command)) == 1
        out, err = capsys.readouterr()
        assert out == "" and err == f"{op} → HTTP {status} {code}: {message}\n"
    _answers(monkeypatch, 0, {"detail": "connection refused"})
    assert _run(_argv(command)) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == f"{op} → no Loom answer: connection refused\n"


def test_text_a_server_sent_stays_on_its_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when text a provider or a writer chose can break its line, move the
    cursor or start an escape sequence, or can split the command of a next step."""
    answer = _answer(
        enabled=True,
        status="active",
        provider=HOSTILE,
        generation=HOSTILE,
        callback_url=HOSTILE,
        verification_token=HOSTILE,
    )
    _answers(monkeypatch, 200, answer)
    assert _run([*_argv("status"), "--reveal-challenge"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "status: active",
        f"provider: {CALMED}",
        f"generation: {CALMED}",
        f"callback_url: {CALMED}",
        f"verification_token: {CALMED}",
        "last_delivery_at: none yet",
    ]
    assert err == ""
    _answers(monkeypatch, 200, PENDING_LINEAR | {"generation": HOSTILE})
    assert _run(_argv("status")) == 0
    err = capsys.readouterr().err
    assert err.splitlines() == [err[:-1]]
    command = shlex.split(err.split("loom knowledge ", 1)[1])
    assert command[command.index("--generation") + 1] == CALMED
    secret = command.index("--signing-secret-file")
    assert command[secret:] == [command[secret], "FILE", *shlex.split(GIVEN)]


@pytest.mark.parametrize("command", COMMANDS)
def test_every_command_needs_a_name_and_a_namespace(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command can be sent without the source it acts on, or when the
    group alone is anything but a usage error that names what is missing."""
    sent = _answers(monkeypatch, 200, ACTIVE)
    for scope, flag in (
        (["--namespace", "docs", "--org", "acme"], "--name"),
        (["--org", "acme", "--name", "decks"], "--namespace"),
    ):
        with pytest.raises(SystemExit) as refused:
            _run(_argv(command, scope))
        assert refused.value.code == 2 and sent == []
        assert flag in capsys.readouterr().err
    with pytest.raises(SystemExit) as refused:
        _parser().parse_args(["source", "push"])
    err = capsys.readouterr().err
    assert refused.value.code == 2 and "invalid choice" not in err and "push_command" in err


@pytest.mark.parametrize("command", COMMANDS)
def test_the_text_ends_with_the_notes_and_the_json_form_prints_none(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a push command's text drops the field the server did not apply or the
    part the answer is missing, prints either ahead of its next-step line, or when
    `--json`, whose standard output is the answer with both keys, prints them as lines."""
    _answers(monkeypatch, 200, PENDING_LINEAR)
    assert _run(_argv(command)) == 0
    plain = capsys.readouterr()
    assert plain.err.startswith("Next: ") and plain.err.count("\n") == 1
    _answers(monkeypatch, 200, PENDING_LINEAR | NOTED)
    assert _run(_argv(command)) == 0
    noted = capsys.readouterr()
    assert (noted.out, noted.err) == (plain.out, plain.err + NOTES)
    assert _run([*_argv(command), "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == PENDING_LINEAR | NOTED
    assert printed.err == plain.err
