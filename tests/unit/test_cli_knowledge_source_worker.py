"""`loom knowledge source worker-*`: the flags each command parses, the op body and
timeout it sends, its output, and its exit code for each answered `status`."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from server.knowledge.api.ops_worker_setup import knowledge_source_worker_preview
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S
from tests.unit.cli_notes import NOTED, NOTES

WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10"
DIGEST = "ab" * 32
CONNECTION = "0d4e8b7c-1f2a-4b3c-8d9e-5f6a7b8c9d01"
SELECTION = [{"type": "resource", "id": "doc-1"}, {"type": "resource", "id": "doc-2"}]
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
PROFILE = ["--worker-id", WORKER, "--profile-digest", DIGEST]


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    return parser.parse_args(["source", *argv])


class Server(list[dict[str, Any]]):
    """The requests a command sends, each answered HTTP 200 with `answer`."""

    answer: dict[str, Any] = {"status": "ok"}


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> Server:
    server = Server()
    monkeypatch.setattr(cli, "connect", lambda args: (args.token, "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    # A person's call at a terminal, which declares session protection: what an
    # undeclared one adds to a refusal is `test_cli_session_protection.py`'s.
    monkeypatch.setattr(cli, "declares", lambda: True)

    def _post(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        # None: the command left `post_op`'s own default in place.
        server.append({"op": op, "body": body, "timeout": timeout})
        return 200, server.answer

    monkeypatch.setattr(cli, "post_op", _post)
    return server


def _selection(tmp_path: Path, value: Any = SELECTION) -> str:
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def _run(argv: list[str]) -> int:
    args = _parse(argv)
    return int(args.func(args))


PAGES = ["worker-profiles", "worker-accounts"]


@pytest.mark.parametrize("command", PAGES)
def test_a_page_sends_the_page_size_and_cursor(posted: Server, command: str) -> None:
    after = {"worker_id": WORKER, "profile_digest": DIGEST}
    argv = [command, *COMMON, "--limit", "5", "--after-json", json.dumps(after)]
    assert _run(argv) == 0
    assert posted == [
        {
            "op": "knowledge.source." + command.replace("-", "_"),
            "body": {"org": "acme", "namespace": "docs", "limit": 5, "after": after},
            "timeout": None,
        }
    ]


@pytest.mark.parametrize("command", PAGES)
def test_a_page_sends_neither_page_field_by_default(posted: Server, command: str) -> None:
    assert _run([command, *COMMON]) == 0
    assert posted[0]["body"] == {"org": "acme", "namespace": "docs"}


@pytest.mark.parametrize("command", PAGES)
def test_a_page_refuses_a_cursor_that_is_not_an_object(
    posted: Server, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert _run([command, *COMMON, "--after-json", "[1]"]) == 2 and posted == []
    assert "--after-json: not a JSON object" in capsys.readouterr().err


def test_approve_sends_its_modes_and_generation(posted: Server) -> None:
    argv = ["worker-approve", *COMMON, *PROFILE, "--mode", "live", "--mode", "snapshot"]
    assert _run([*argv, "--team-access", "--expected-generation", "7"]) == 0
    assert posted[0]["op"] == "knowledge.source.worker_approve"
    assert posted[0]["body"] == {
        "org": "acme",
        "namespace": "docs",
        "worker_id": WORKER,
        "profile_digest": DIGEST,
        "modes": ["live", "snapshot"],
        "team_access": True,
        "expected_generation": "7",
    }


def test_approve_revoke_sends_an_empty_mode_list(posted: Server) -> None:
    argv = ["worker-approve", *COMMON, *PROFILE, "--revoke", "--expected-generation", "3"]
    assert _run(argv) == 0
    assert posted[0]["body"]["modes"] == [] and posted[0]["body"]["team_access"] is False


@pytest.mark.parametrize("flags", [[], ["--mode", "live", "--revoke"]], ids=["neither", "both"])
def test_approve_needs_exactly_one_of_mode_and_revoke(flags: list[str]) -> None:
    with pytest.raises(SystemExit):
        _parse(["worker-approve", *COMMON, *PROFILE, *flags, "--expected-generation", "0"])


def test_approve_refuses_team_access_with_a_revocation(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["worker-approve", *COMMON, *PROFILE, "--revoke", "--team-access"]
    assert _run([*argv, "--expected-generation", "3"]) == 2 and posted == []
    assert "--team-access cannot go with --revoke" in capsys.readouterr().err


def test_the_preview_waits_as_long_as_its_op_lets_a_client() -> None:
    assert cli.PREVIEW_TIMEOUT_S == knowledge_source_worker_preview.client_timeout_s


def test_enroll_sends_the_account_and_its_generation(posted: Server) -> None:
    argv = ["worker-enroll", *COMMON, *PROFILE, "--connection-id", CONNECTION]
    assert _run([*argv, "--connection-generation", "12"]) == 0
    assert posted[0]["op"] == "knowledge.source.worker_enroll"
    assert posted[0]["body"] == {
        "org": "acme",
        "namespace": "docs",
        "worker_id": WORKER,
        "profile_digest": DIGEST,
        "connection_id": CONNECTION,
        "connection_generation": "12",
    }


def test_link_sends_the_source_and_the_callers_account(posted: Server) -> None:
    argv = ["worker-link", *COMMON, "--name", "wiki", "--connection-id", CONNECTION]
    assert _run(argv) == 0
    assert posted == [
        {
            "op": "knowledge.source.worker_link",
            "body": {
                "org": "acme",
                "namespace": "docs",
                "name": "wiki",
                "connection_id": CONNECTION,
            },
            "timeout": None,
        }
    ]


@pytest.mark.parametrize(
    ("flags", "reader"),
    [([], {}), (["--reader", "Erin@Corp.Example"], {"reader": "Erin@Corp.Example"})],
    ids=["self", "named"],
)
def test_unlink_sends_the_reader_only_when_named(
    posted: Server, flags: list[str], reader: dict[str, str]
) -> None:
    assert _run(["worker-unlink", *COMMON, "--name", "wiki", *flags]) == 0
    assert posted[0]["op"] == "knowledge.source.worker_unlink"
    assert posted[0]["body"] == {"org": "acme", "namespace": "docs", "name": "wiki", **reader}


@pytest.mark.parametrize(
    ("command", "flags"),
    [("worker-link", ["--connection-id", CONNECTION]), ("worker-unlink", ["--reader", "erin"])],
    ids=["link", "unlink"],
)
def test_a_refused_link_or_unlink_exits_1(posted: Server, command: str, flags: list[str]) -> None:
    posted.answer = {"status": "denied"}
    assert _run([command, *COMMON, "--name", "wiki", *flags]) == 1


def _source_argv(command: str, selection: str) -> list[str]:
    return [
        command,
        *COMMON,
        "--name",
        "wiki",
        *PROFILE,
        "--connection-id",
        CONNECTION,
        "--mode",
        "live",
        "--selection-file",
        selection,
    ]


def test_a_selected_refresh_preview_sends_its_interval(tmp_path: Path, posted: Server) -> None:
    argv = _source_argv("worker-preview", _selection(tmp_path))
    argv[argv.index("live")] = "selected_refresh"
    assert _run([*argv, "--interval-seconds", "3600"]) == 0
    body = posted[0]["body"]
    assert body["mode"] == "selected_refresh" and body["interval_seconds"] == 3600


def test_no_interval_is_sent_unless_given(tmp_path: Path, posted: Server) -> None:
    assert _run(_source_argv("worker-preview", _selection(tmp_path))) == 0
    assert "interval_seconds" not in posted[0]["body"]


def test_preview_sends_the_selection_and_waits_out_the_proof(
    tmp_path: Path, posted: Server
) -> None:
    assert _run(_source_argv("worker-preview", _selection(tmp_path))) == 0
    assert posted == [
        {
            "op": "knowledge.source.worker_preview",
            "body": {
                "org": "acme",
                "namespace": "docs",
                "name": "wiki",
                "worker_id": WORKER,
                "profile_digest": DIGEST,
                "connection_id": CONNECTION,
                "mode": "live",
                "team_access": False,
                "selection": SELECTION,
            },
            "timeout": PUBLISHER_WAIT_TIMEOUT_S,
        }
    ]


def test_register_sends_the_preview_fingerprint_and_evidence(
    tmp_path: Path, posted: Server
) -> None:
    preview = tmp_path / "preview.json"
    answer = {"status": "ok", "fingerprint": "cd" * 32, "evidence": "sealed", "selected": 2}
    preview.write_text(json.dumps(answer), encoding="utf-8")
    argv = _source_argv("worker-register", _selection(tmp_path))
    assert _run([*argv, "--team-access", "--preview-file", str(preview)]) == 0
    [sent] = posted
    assert sent["op"] == "knowledge.source.worker_register" and sent["timeout"] is None
    assert sent["body"]["selection"] == SELECTION and sent["body"]["team_access"] is True
    assert sent["body"]["fingerprint"] == "cd" * 32 and sent["body"]["evidence"] == "sealed"
    assert "selected" not in sent["body"] and "status" not in sent["body"]


SOURCE = "3b0c9e1a-7d2f-4a6b-8c5d-9e0f1a2b3c4d"
PREVIEWED = {"status": "ok", "fingerprint": "cd" * 32, "evidence": "sealed"}


def _previewed(tmp_path: Path) -> str:
    path = tmp_path / "preview.json"
    path.write_text(json.dumps(PREVIEWED), encoding="utf-8")
    return str(path)


def test_replaces_is_sent_on_the_preview_and_the_registration(
    tmp_path: Path, posted: Server
) -> None:
    """Fails when either command drops `--replaces`: the server would then check the
    name as a new source's and answer `name_taken`. Without the flag the field is not
    sent."""
    selection = _selection(tmp_path)
    assert _run([*_source_argv("worker-preview", selection), "--replaces", SOURCE]) == 0
    argv = [*_source_argv("worker-register", selection), "--preview-file", _previewed(tmp_path)]
    assert _run([*argv, "--replaces", SOURCE]) == 0
    assert _run(_source_argv("worker-preview", selection)) == 0
    preview, register, plain = posted
    assert preview["body"]["replaces"] == register["body"]["replaces"] == SOURCE
    assert register["body"]["fingerprint"] == "cd" * 32
    assert "replaces" not in plain["body"]


def test_the_preview_prints_the_counts_and_the_team_sentence(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a replacement's preview leaves out how many resources it adds, removes
    and keeps, how many stored copies go, or that the members link again; when those
    lines reach stdout, which `--preview-file` reads as JSON; or when the registration
    words `retiring` as the removal of every copy."""
    change = {"adds": 2, "removes": 1, "keeps": 3, "retiring": 1}
    posted.answer = {**PREVIEWED, **change, "team_links_end": True}
    argv = [*_source_argv("worker-preview", _selection(tmp_path)), "--replaces", SOURCE]
    assert _run(argv) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == posted.answer
    assert out.err.splitlines() == [
        "Adds 2, removes 1, keeps 3; 1 stored copies will be removed.",
        "Members who linked this source must link it again.",
    ]
    posted.answer = {**PREVIEWED, **change, "team_links_end": False}
    assert _run(argv) == 0
    assert capsys.readouterr().err.splitlines() == [
        "Adds 2, removes 1, keeps 3; 1 stored copies will be removed."
    ]
    register = [*_source_argv("worker-register", _selection(tmp_path)), "--replaces", SOURCE]
    register += ["--preview-file", _previewed(tmp_path)]
    sentences = {
        "retiring": "1 stored copies will be removed; the rest are kept.",
        "kept": "Stored copies are kept.",
        "none": "Nothing is stored for this source.",
    }
    for word, sentence in sentences.items():
        posted.answer = {"status": "ok", "copies": word, "retiring": int(word == "retiring")}
        assert _run(register) == 0
        out = capsys.readouterr()
        assert json.loads(out.out) == posted.answer and out.err.splitlines() == [sentence]


@pytest.mark.parametrize("command", ["worker-preview", "worker-register"])
def test_a_denied_replacement_says_only_the_selection_changes(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Fails when a refused replacement prints the bare status: `denied` must say that
    every field but the selection is the source's own, `name_taken` that the server
    does not replace selections, and neither line is printed without `--replaces`."""
    argv = _source_argv(command, _selection(tmp_path))
    if command == "worker-register":
        argv += ["--preview-file", _previewed(tmp_path)]
    op = "knowledge.source." + command.replace("-", "_")
    said = {
        "denied": "Only the selection changes: the worker, profile, connection, mode, "
        "interval and team access must be the source's own.",
        "name_taken": "The server that answered does not replace selections yet. Try again.",
    }
    for status, line in said.items():
        posted.answer = {"status": status}
        assert _run([*argv, "--replaces", SOURCE]) == 1
        assert capsys.readouterr().err.splitlines() == [f"{op} → {status}", line]
        assert _run(argv) == 1
        assert capsys.readouterr().err.splitlines() == [f"{op} → {status}"]
    posted.answer = {"status": "stale"}
    assert _run([*argv, "--replaces", SOURCE]) == 1
    assert capsys.readouterr().err.splitlines() == [f"{op} → stale"]


def test_register_reads_the_preview_from_stdin(
    tmp_path: Path, posted: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    # worker-preview's answer piped straight into worker-register.
    answer = {"status": "ok", "fingerprint": "cd" * 32, "evidence": "sealed"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(answer)))
    argv = _source_argv("worker-register", _selection(tmp_path))
    assert _run([*argv, "--preview-file", "-"]) == 0
    assert posted[0]["body"]["evidence"] == "sealed"


def test_preview_reads_the_selection_from_stdin(
    posted: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(SELECTION)))
    assert _run(_source_argv("worker-preview", "-")) == 0
    assert posted[0]["body"]["selection"] == SELECTION


def test_a_selection_file_that_is_not_utf8_is_named(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "selection.json"
    path.write_bytes(b"\xff\xfe[]")
    assert _run(_source_argv("worker-preview", str(path))) == 2 and posted == []
    assert "(not UTF-8 JSON)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name",
    [
        "worker-profiles",
        "worker-approve",
        "worker-accounts",
        "worker-enroll",
        "worker-preview",
        "worker-register",
        "worker-link",
        "worker-unlink",
        "worker-disconnect",
        "live",
    ],
)
def test_each_worker_command_says_in_its_own_help_when_it_is_answered(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command's help leaves out that its op answers only a call that
    declares session protection, how a call declares, or still says it is refused."""
    with pytest.raises(SystemExit):
        _parse([name, "-h"])
    text = " ".join(capsys.readouterr().out.split())
    op = "knowledge.source." + name.replace("-", "_")
    assert (
        f"({op}; experimental; answered only to a call that declares session protection). "
        "A call declares at a terminal, or with LOOM_SESSION_PROTECTION=v1."
    ) in text
    assert "answered denied" not in text


@pytest.mark.parametrize(
    ("content", "error"),
    [
        ("not json", "--selection-file: cannot read"),
        ('{"type": "resource", "id": "x"}', "--selection-file: not a JSON list"),
        ("null", "--selection-file: not a JSON list"),
    ],
)
def test_a_bad_selection_file_is_refused_before_any_request(
    tmp_path: Path,
    posted: Server,
    capsys: pytest.CaptureFixture[str],
    content: str,
    error: str,
) -> None:
    path = tmp_path / "selection.json"
    path.write_text(content, encoding="utf-8")
    assert _run(_source_argv("worker-preview", str(path))) == 2 and posted == []
    assert error in capsys.readouterr().err


def test_a_missing_selection_file_is_named_in_one_line(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = str(tmp_path / "missing.json")
    assert _run(_source_argv("worker-preview", missing)) == 2 and posted == []
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith(f"--selection-file: cannot read {missing}")


@pytest.mark.parametrize(
    "answer", [{"status": "denied"}, {"fingerprint": "cd" * 32, "evidence": "e"}, ["ok"], None]
)
def test_register_refuses_a_preview_answer_that_is_not_ok(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str], answer: Any
) -> None:
    preview = tmp_path / "preview.json"
    preview.write_text(json.dumps(answer), encoding="utf-8")
    argv = _source_argv("worker-register", _selection(tmp_path))
    assert _run([*argv, "--preview-file", str(preview)]) == 2 and posted == []
    assert "--preview-file: not an ok worker-preview answer" in capsys.readouterr().err


def test_register_refuses_two_files_on_stdin(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run([*_source_argv("worker-register", "-"), "--preview-file", "-"]) == 2
    assert posted == [] and "cannot both read stdin" in capsys.readouterr().err


@pytest.mark.parametrize(
    "status", ["denied", "stale", "unavailable", "name_taken", "overloaded", "timeout"]
)
def test_a_refusal_prints_the_answer_and_exits_1(
    posted: Server, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    posted.answer = {"status": status}
    assert _run(["worker-profiles", *COMMON]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"status": status}
    assert out.err.strip() == f"knowledge.source.worker_profiles → {status}"


def test_a_refused_account_list_exits_1(posted: Server, capsys: pytest.CaptureFixture[str]) -> None:
    posted.answer = {"status": "denied", "profiles": []}
    assert _run(["worker-accounts", *COMMON]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == posted.answer
    assert out.err.strip() == "knowledge.source.worker_accounts → denied"


def test_an_ok_answer_prints_the_answer_and_exits_0(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = {"status": "ok", "approval_generation": "8"}
    posted.answer = answer
    argv = ["worker-approve", *COMMON, *PROFILE, "--revoke", "--expected-generation", "7"]
    assert _run(argv) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == answer and out.err == ""


def test_a_source_list_answer_without_a_status_still_exits_0(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    posted.answer = {"sources": []}
    assert _run(["list", *COMMON]) == 0
    assert json.loads(capsys.readouterr().out) == {"sources": []}


ACCOUNT = [*PROFILE, "--connection-id", CONNECTION]
PERSON = {
    "worker_id": WORKER,
    "profile_digest": DIGEST,
    "authorization": "person",
    "account_linked": False,
    "connect_url": "/connect/wiki",
}
# Each command that words its answer, with an `ok` answer of its op.
WORDED: list[tuple[list[str], dict[str, Any]]] = [
    (["worker-resources", *COMMON, *ACCOUNT], {"items": [{"id": "doc-1", "title": "One"}]}),
    (["worker-capabilities", *COMMON, *ACCOUNT], {"listing": "yes", "search": "no"}),
    (["worker-disconnect", *COMMON, *PROFILE], {"credential": "deleted", "copies": "kept"}),
    (["worker-connect", *COMMON], {"profiles": [PERSON]}),
    (["live", *COMMON, "--name", "wiki", "--resource", "doc-1"], {"document": {"text": "body"}}),
]
WORDED_IDS = ["resources", "capabilities", "disconnect", "connect", "live"]


def _twice(
    posted: Server,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
    code: int = 0,
    made: Path | None = None,
) -> tuple[Any, Any]:
    """What `argv` prints for `answer` and for `answer` with the two keys of a note; the
    file the first run made is removed before the second."""
    posted.answer = answer
    assert _run(argv) == code
    plain = capsys.readouterr()
    if made is not None:
        made.unlink()
    posted.answer = answer | NOTED
    assert _run(argv) == code
    return plain, capsys.readouterr()


@pytest.mark.parametrize(("argv", "answer"), WORDED, ids=WORDED_IDS)
def test_a_worker_command_that_words_its_answer_ends_with_the_notes(
    posted: Server, capsys: pytest.CaptureFixture[str], argv: list[str], answer: dict[str, Any]
) -> None:
    """Fails when a worker command or a live read that prints its answer in words drops
    the field the server did not apply or the part the answer is missing, prints either
    ahead of its own lines, or prints another standard output for an answer with them."""
    plain, noted = _twice(posted, capsys, argv, {"status": "ok", **answer})
    assert plain.out and (noted.out, noted.err) == (plain.out, plain.err + NOTES)


def test_a_disconnect_with_a_word_it_does_not_know_still_ends_with_the_notes(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the one line a disconnect prints for a `credential` word it does not
    know, the answer as JSON, is taken for the `--json` form and the notes are dropped."""
    posted.answer = {"status": "ok", "credential": "moved"} | NOTED
    assert _run(["worker-disconnect", *COMMON, *PROFILE]) == 0
    printed = capsys.readouterr()
    assert printed.out == json.dumps(posted.answer, sort_keys=True) + "\n"
    assert printed.err == NOTES


def test_a_saved_preview_ends_with_the_notes(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `worker-preview --save`, which prints a summary and keeps the answer in
    its file, drops the notes after the summary or after the status of a preview that
    was not saved."""
    save = tmp_path / "saved.json"
    argv = [*_source_argv("worker-preview", _selection(tmp_path)), "--save", str(save)]
    plain, noted = _twice(posted, capsys, argv, PREVIEWED, made=save)
    assert plain.out.splitlines()[-1] == f"saved: {save}"
    assert (noted.out, noted.err) == (plain.out, NOTES)
    # The file holds the answer whole, both keys included.
    assert json.loads(save.read_text(encoding="utf-8")) == PREVIEWED | NOTED
    save.unlink()
    plain, noted = _twice(posted, capsys, argv, {"status": "stale"}, code=1)
    assert plain.out == noted.out == "status: stale\n" and not save.exists()
    assert noted.err == NOTES + "knowledge.source.worker_preview → stale\n"


@pytest.mark.parametrize("command", ["worker-resources", "worker-capabilities", "live"])
def test_the_json_form_of_a_worker_command_prints_the_answer_and_no_note(
    posted: Server, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Fails when `--json`, whose standard output is the answer with both keys in it,
    prints them as lines too."""
    argv, answer = next(row for row in WORDED if row[0][0] == command)
    posted.answer = {"status": "ok", **answer} | NOTED
    assert _run([*argv, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == posted.answer and printed.err == ""


def test_the_notes_come_before_the_line_of_a_status_that_is_not_ok(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal answered as a 200 loses its notes, prints them after its
    status line, or exits 0."""
    for argv, _answer in WORDED:
        posted.answer = {"status": "denied"} | NOTED
        assert _run(argv) == 1
        printed = capsys.readouterr()
        op = "worker_accounts" if argv[0] == "worker-connect" else argv[0].replace("-", "_")
        assert printed.err == NOTES + f"knowledge.source.{op} → denied\n", argv


def test_a_preview_and_a_registration_print_the_answer_and_no_note(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `worker-preview` without `--save` or `worker-register`, whose standard
    output is the answer itself, also prints its two keys as lines."""
    selection = _selection(tmp_path)
    register = [*_source_argv("worker-register", selection), "--preview-file", _previewed(tmp_path)]
    for argv in (_source_argv("worker-preview", selection), register):
        posted.answer = PREVIEWED | NOTED | {"mirrored": True}
        assert _run(argv) == 0
        printed = capsys.readouterr()
        assert json.loads(printed.out) == posted.answer
        assert printed.err == "This answer holds text from a private source.\n"
