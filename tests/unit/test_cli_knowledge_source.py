"""`loom knowledge source add|update`: the op body each builds from its flags, and the
refusals it answers on its own, before any request."""

from __future__ import annotations

import argparse
import json
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from tests.unit.cli_commands import session_of
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.login_session import empty_home, jwt, sign_in

LINK = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    def _call(args: Any, op: str, body: dict[str, Any], **_how: Any) -> int:
        seen.append((op, body))
        return 0

    monkeypatch.setattr(cli, "_call", _call)
    return seen


def _args(**kw: Any) -> SimpleNamespace:
    base = {"name": "decks", "kind": "gdrive", "credential_file": "", "dry_run": False}
    base |= {"item_json": [], "link": [], "include": [], "remove_item_json": [], "remove_link": []}
    base |= {"no_mining": False, "mining": None, "paused": None, "read_again": []}
    base |= {"meeting_id": [], "recording_links": False}
    base |= {"retention_days": None, "retention_scope": None}
    return SimpleNamespace(**(base | kw))


def test_add_sends_its_links_and_the_credential_read_from_its_file(
    tmp_path: Path, calls: list[Any]
) -> None:
    key = tmp_path / "key.json"
    key.write_text(' {"k": 1}\n', encoding="utf-8")
    assert cli._cmd_add(_args(credential_file=str(key), link=[LINK], include=["pdf"])) == 0
    assert calls == [
        (
            "knowledge.source.add",
            {
                "name": "decks",
                "kind": "gdrive",
                "credential": '{"k": 1}',
                "dry_run": False,
                "links": [LINK],
                "include": ["pdf"],
            },
        )
    ]


def test_add_sends_links_and_items_together(tmp_path: Path, calls: list[Any]) -> None:
    key = tmp_path / "key.json"
    key.write_text("k", encoding="utf-8")
    args = _args(credential_file=str(key), link=[LINK], item_json=['{"type": "file", "id": "x"}'])
    assert cli._cmd_add(args) == 0
    [(_, body)] = calls
    assert body["items"] == [{"type": "file", "id": "x"}] and body["links"] == [LINK]


def test_add_names_a_credential_file_it_cannot_read(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    assert cli._cmd_add(_args(credential_file=str(missing), link=[LINK])) == 2
    assert "--credential-file: cannot read" in capsys.readouterr().err and calls == []


def test_update_sends_what_it_adds_and_removes(calls: list[Any]) -> None:
    args = _args(
        item_json=['{"type": "file", "id": "f1"}'],
        remove_link=[LINK],
        include=["docs"],
    )
    assert cli._cmd_update(args) == 0
    assert calls == [
        (
            "knowledge.source.update",
            {
                "name": "decks",
                "add_items": [{"type": "file", "id": "f1"}],
                "add_links": [],
                "remove_items": [],
                "remove_links": [LINK],
                "include": ["docs"],
            },
        )
    ]


@pytest.mark.parametrize("value", ["[1, 2]", "not json", '"a string"'])
def test_an_item_that_is_not_a_json_object_is_refused(
    value: str, tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    key = tmp_path / "key.json"
    key.write_text("k", encoding="utf-8")
    assert cli._cmd_add(_args(credential_file=str(key), item_json=[value])) == 2
    assert "not a JSON object" in capsys.readouterr().err and calls == []


def test_add_names_a_credential_file_that_is_not_text(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    key = tmp_path / "key.p12"
    key.write_bytes(b"\xff\xfe\x00")
    assert cli._cmd_add(_args(credential_file=str(key), link=[LINK])) == 2
    assert "not UTF-8 text" in capsys.readouterr().err and calls == []


def test_a_bad_remove_item_names_its_own_flag(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli._cmd_update(_args(remove_item_json=["[1]"])) == 2 and calls == []
    assert "--remove-item-json: not a JSON object" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "answer", "line"),
    [
        (
            422,
            {"detail": {"code": "BAD_LINK", "message": "unreadable links: x"}},
            "knowledge.source.list → HTTP 422 BAD_LINK: unreadable links: x",
        ),
        (
            0,
            {"detail": "URLError: refused"},
            "knowledge.source.list → no Loom answer: URLError: refused",
        ),
        (502, {"detail": "<html>login</html>"}, "knowledge.source.list → HTTP 502 Bad Gateway"),
        (
            422,
            {"detail": [{"loc": ["body", "links"], "msg": "List should have at most 300 items"}]},
            "knowledge.source.list → HTTP 422 validation_error: body.links: "
            "List should have at most 300 items",
        ),
        # What the server answers for an op: the errors listed on an object, with the
        # count of those it left out.
        (
            422,
            {
                "detail": {
                    "code": "VALIDATION_FAILED",
                    "message": "Input validation failed",
                    "errors": [
                        {"loc": ["links"], "msg": "List should have at most 300 items"},
                        {"loc": ["name"], "msg": "Field required"},
                    ],
                    "errors_more": 3,
                }
            },
            "knowledge.source.list → HTTP 422 VALIDATION_FAILED: links: "
            "List should have at most 300 items; and 4 more not listed",
        ),
    ],
)
def test_a_failed_call_prints_one_line_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    answer: dict[str, Any],
    line: str,
) -> None:
    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: (status, answer))
    args = SimpleNamespace(token=None, org="acme", namespace="docs", server_url="http://x")
    assert cli._cmd_list(args) == 1
    assert capsys.readouterr().err.strip() == line


def test_list_prints_the_rule_the_server_answered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rule = {
        "reader_policy": "source_permission_checked",
        "reason": "",
        "stores_copy": True,
        "later_matches": None,
        "limits": ["groups_not_expanded", "link_shares_not_read"],
    }
    answer = {"sources": [{"name": "decks", "kind": "gdrive", "access_rule": rule}]}
    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: (200, answer))
    args = SimpleNamespace(token=None, org="acme", namespace="docs", server_url="http://x")
    assert cli._cmd_list(args) == 0
    # The answer is printed whole, so the rule shows with every code the server sent.
    assert json.loads(capsys.readouterr().out)["sources"][0]["access_rule"] == rule


def test_add_with_nothing_to_read_is_refused_before_reading_the_credential(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    # No key file at all: the refusal comes first.
    assert cli._cmd_add(_args(credential_file="/nonexistent/key.json")) == 2 and calls == []
    assert "give --link or --item-json" in capsys.readouterr().err


def test_a_bad_item_is_refused_before_the_credential_is_read(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args(credential_file="/nonexistent/key.json", item_json=["[1]"])
    assert cli._cmd_add(args) == 2 and calls == []
    assert "not a JSON object" in capsys.readouterr().err


def test_assign_sends_each_id_as_an_item_and_no_credential(calls: list[Any]) -> None:
    args = SimpleNamespace(
        name="notes",
        worker_subject="sa:fleet:scout",
        reader="pages",
        ref="notes-1",
        generation=3,
        profile_digest="ab" * 32,
        selection="selected",
        item=["page-1", "page-2"],
        changed_since=False,
        max_documents=None,
        paused=True,
        dry_run=False,
    )
    assert cli._cmd_assign(args) == 0
    assert calls == [
        (
            "knowledge.source.worker_assign",
            {
                "name": "notes",
                "worker_subject": "sa:fleet:scout",
                "reader": "pages",
                "ref": "notes-1",
                "generation": 3,
                "profile_digest": "ab" * 32,
                "selection": "selected",
                "changed_since": False,
                "items": [{"id": "page-1"}, {"id": "page-2"}],
                "paused": True,
            },
        )
    ]
    # The server's default stands unless a bound is given.
    args.max_documents = 50
    assert cli._cmd_assign(args) == 0
    assert calls[-1][1]["max_documents"] == 50


def _run(argv: list[str]) -> int:
    """The exit status of `loom knowledge source <argv>`, as the parser dispatches it."""
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", *argv, "--server-url", "http://x", "--token", "t"])
    return int(args.func(args))


def test_the_mining_flags_send_the_switch_and_no_flag_sends_none(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A flag that sent nothing would leave mining on; an update without a flag that sent
    a value would change a switch nobody named."""
    key = tmp_path / "key.json"
    key.write_text("k", encoding="utf-8")
    add = ["add", "--namespace", "docs", "--name", "decks", "--kind", "gdrive", "--link", LINK]
    add += ["--credential-file", str(key)]
    assert _run(add) == 0 and "mine_decisions" not in calls[-1][1]
    assert _run([*add, "--no-mining"]) == 0 and calls[-1][1]["mine_decisions"] is False
    update = ["update", "--namespace", "docs", "--name", "decks"]
    assert _run([*update, "--link", LINK]) == 0 and "mine_decisions" not in calls[-1][1]
    assert _run([*update, "--no-mining"]) == 0 and calls[-1][1]["mine_decisions"] is False
    assert _run([*update, "--mining"]) == 0 and calls[-1][1]["mine_decisions"] is True
    sent = len(calls)
    with pytest.raises(SystemExit) as refused:
        _run([*update, "--mining", "--no-mining"])
    assert refused.value.code == 2 and len(calls) == sent
    assert "not allowed with" in capsys.readouterr().err


def test_remove_without_confirm_sends_nothing(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    named = ["remove", "--namespace", "fleet-scout", "--name", "notes"]
    with pytest.raises(SystemExit) as refused:
        _run(named)
    assert refused.value.code == 2 and calls == []
    assert "--confirm" in capsys.readouterr().err
    # With the name typed again the op gets it as `confirm`, to compare for itself.
    assert _run([*named, "--confirm", "notes"]) == 0
    assert calls == [
        (
            "knowledge.source.remove",
            {"name": "notes", "confirm": "notes", "delete_documents": False},
        )
    ]
    # A mismatch is the op's to refuse, and --delete-documents is sent as given.
    assert _run([*named, "--confirm", "other", "--delete-documents"]) == 0
    assert calls[-1][1] == {"name": "notes", "confirm": "other", "delete_documents": True}


def test_exclude_sends_each_address_and_remove_lets_them_back(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `exclude` sends its addresses under the wrong list, drops a repeated
    `--id`, sends both lists, or calls the op with no address."""
    named = ["exclude", "--namespace", "fleet-scout", "--name", "notes"]
    first, second = "source-doc:1:" + "a" * 64, "source-doc:1:" + "b" * 64
    assert _run([*named, "--id", first, "--id", second]) == 0
    assert _run([*named, "--id", first, "--remove"]) == 0
    assert calls == [
        ("knowledge.source.exclude", {"name": "notes", "add": [first, second]}),
        ("knowledge.source.exclude", {"name": "notes", "remove": [first]}),
    ]
    with pytest.raises(SystemExit) as refused:
        _run(named)
    assert refused.value.code == 2 and len(calls) == 2
    assert "--id" in capsys.readouterr().err


def _answers(
    monkeypatch: pytest.MonkeyPatch, status: int, answer: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every call answers `answer`; what each sent is returned."""
    sent: list[dict[str, Any]] = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append({"op": op, **body})
        return status, answer

    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", post_op)
    return sent


SYNC_NOW = ["sync-now", "--namespace", "docs", "--org", "acme", "--name", "decks"]
START = "2026-01-01T00:02:00+00:00"
NEXT_PASS = (
    "starts: at the sync worker's next pass (an assigned source: at its worker subject's "
    "next claim)"
)


@pytest.mark.parametrize(
    ("answer", "starts"),
    [
        # A set time is printed as the server sent it.
        ({"name": "decks", "enabled": True, "starts_after": START}, f"starts: after {START}"),
        # An empty one is no time: the request waits for the pass.
        ({"name": "decks", "enabled": True, "starts_after": ""}, NEXT_PASS),
        # With sync off no time is a start, though the server answered one.
        (
            {"name": "decks", "enabled": False, "starts_after": START},
            "starts: once sync is enabled on the server; the request is recorded and nothing "
            "runs until then",
        ),
    ],
)
def test_sync_now_prints_the_start(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    starts: str,
) -> None:
    sent = _answers(monkeypatch, 200, answer)
    assert _run([*SYNC_NOW, "--full"]) == 0
    assert sent == [
        {
            "op": "knowledge.source.sync_now",
            "org": "acme",
            "namespace": "docs",
            "name": "decks",
            "full": True,
        }
    ]
    enabled = "yes" if answer["enabled"] else "no"
    assert capsys.readouterr().out.splitlines() == [
        "source: decks",
        f"sync enabled on the server: {enabled}",
        starts,
    ]
    # Without --full the request asks for the changed documents only.
    assert _run(SYNC_NOW) == 0 and sent[-1]["full"] is False


def test_sync_now_accept_absent_sends_a_full_acceptance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--accept-absent` sends no acceptance or one that is not a full
    request, when a call without the flag sends the field, when an accepted loss is
    answered with the sentence that the copies are kept, when the sentence of an
    accepted request tells a source worker's registration of a retirement, when a
    server that did not read the field is not named or the field is not, or when a
    source that keeps no copies is told of a retirement."""
    kept = {"name": "decks", "enabled": True, "copies": "kept"}
    sent = _answers(monkeypatch, 200, kept)
    assert _run([*SYNC_NOW, "--accept-absent"]) == 0
    assert (sent[-1]["full"], sent[-1]["accept_absent"]) == (True, True)
    printed = capsys.readouterr()
    assert printed.err == ""
    # `kept` is the answer of an assigned source and of a registration alike.
    assert printed.out.splitlines()[3:] == [
        "An assigned source's next full sync pass retires every copy its listing no "
        "longer names; a source worker's registration keeps its copies."
    ]
    assert _run(SYNC_NOW) == 0 and "accept_absent" not in sent[-1]
    assert capsys.readouterr().out.splitlines()[3:] == ["Stored copies are kept."]
    _answers(monkeypatch, 200, kept | {"ignored_args": ["accept_absent"]})
    assert _run([*SYNC_NOW, "--accept-absent"]) == 0
    printed = capsys.readouterr()
    # A server that did not read the field accepted nothing: its own sentence stands.
    assert printed.out.splitlines()[3:] == ["Stored copies are kept."]
    assert printed.err.splitlines() == [
        "The server that answered holds no retirement: --accept-absent was not read, and "
        "the request is a full sync.",
        "not applied by the server: accept_absent",
    ]
    # A source the sync worker reads answers no `copies` word and holds no retirement.
    _answers(monkeypatch, 200, {"name": "decks", "enabled": True})
    assert _run([*SYNC_NOW, "--accept-absent"]) == 0
    assert capsys.readouterr().out.splitlines()[3:] == []


def test_list_names_each_held_retirement_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a source whose sync pass held a retirement is not named with its two
    counts and the command that accepts it, when a source that holds none or an answer
    without the fields is named, or when stdout is no longer the op's answer."""
    held = {"name": "wiki notes", "sync": {"status": "ok", "absent_held": 500, "copies": 1000}}
    fine = {"name": "decks", "sync": {"status": "ok", "absent_held": 0, "copies": 0}}
    answer = {"sources": [held, fine, {"name": "older", "sync": {"status": "ok"}}]}
    _answers(monkeypatch, 200, answer)
    assert _run(["list", "--namespace", "team docs", "--org", "acme"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    line = (
        "HELD wiki notes: 500 of 1000 documents are no longer listed and were not retired. "
        "Check the source, then accept the loss: loom knowledge source sync-now "
        "--namespace 'team docs' --name 'wiki notes' --accept-absent "
        "--server-url http://x --org acme"
    )
    assert printed.err.splitlines() == [line]
    # The command prints the op's answer as JSON: the mark of private source text is
    # in that answer, and no line of the commands that word theirs is added to it.
    _answers(monkeypatch, 200, answer | {"mirrored": True})
    assert _run(["list", "--namespace", "team docs", "--org", "acme"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer | {"mirrored": True}
    assert printed.err.splitlines() == [line]


def test_sync_now_against_a_server_without_the_field_prints_the_next_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _answers(monkeypatch, 200, {"name": "decks", "enabled": True})
    assert _run(SYNC_NOW) == 0
    assert capsys.readouterr().out.splitlines()[-1] == NEXT_PASS


def test_sync_now_prints_a_refusal_as_the_other_source_commands_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"detail": {"code": "SOURCE_NOT_FOUND", "message": "no document source 'decks'"}}
    _answers(monkeypatch, 404, refusal)
    assert _run(SYNC_NOW) == 1
    printed = capsys.readouterr()
    line = "knowledge.source.sync_now → HTTP 404 SOURCE_NOT_FOUND: no document source 'decks'"
    assert printed.err.strip() == line and printed.out == ""


UPDATE = ["update", "--namespace", "docs", "--org", "acme", "--name", "handbook"]


def test_pause_and_resume_send_the_flag_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a pause sends an item, link or include key beside `paused` (the server
    refuses a worker source any other change), or when the two flags are accepted together."""
    sent = _answers(monkeypatch, 200, {"name": "handbook", "copies": "kept"})
    assert _run([*UPDATE, "--pause"]) == 0
    assert _run([*UPDATE, "--resume"]) == 0
    call = {"op": "knowledge.source.update", "org": "acme", "namespace": "docs"}
    assert sent == [
        {**call, "name": "handbook", "paused": True},
        {**call, "name": "handbook", "paused": False},
    ]
    assert capsys.readouterr().out.splitlines() == [
        "handbook: paused. Stored copies are kept and are not served while it is paused.",
        "handbook: resumed. Stored copies are kept.",
    ]
    with pytest.raises(SystemExit) as refused:
        _run([*UPDATE, "--pause", "--resume"])
    assert refused.value.code == 2 and len(sent) == 2


@pytest.mark.parametrize(
    "other",
    [
        ["--link", LINK],
        ["--item-json", '{"type": "file", "id": "f1"}'],
        ["--remove-link", LINK],
        ["--remove-item-json", '{"type": "file", "id": "f1"}'],
        ["--include", "pdf"],
        ["--no-mining"],
    ],
)
def test_pause_with_an_item_flag_is_an_argument_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], other: list[str]
) -> None:
    """Fails when a pause beside another change reaches the server, or drops the change."""
    sent = _answers(monkeypatch, 200, {"name": "handbook", "copies": "kept"})
    for flag in ("--pause", "--resume"):
        assert _run([*UPDATE, flag, *other]) == 2
    assert sent == []
    assert "--pause and --resume are given alone" in capsys.readouterr().err


WITHHELD, DELETED = "2030-01-02T00:00:00+00:00", "2030-01-09T00:00:00+00:00"
EXPIRING = (
    f"Its copies are withheld after {WITHHELD} and deleted on {DELETED} unless it is "
    "resumed and verified."
)


@pytest.mark.parametrize(
    ("copies", "sentence"),
    [
        ({"copies": "kept"}, "Stored copies are kept."),
        (
            {"copies": "expiring", "copies_withheld_at": WITHHELD, "copies_delete_at": DELETED},
            EXPIRING,
        ),
        ({"copies": "retiring"}, "Its stored copies will be removed."),
        ({"copies": "none"}, "Nothing is stored for this source."),
        # A word a later server sends is printed as sent; an empty one prints nothing.
        ({"copies": "archived"}, "archived"),
        ({"copies": ""}, ""),
    ],
)
def test_each_copies_word_prints_its_sentence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    copies: dict[str, str],
    sentence: str,
) -> None:
    """Fails when a word prints another word's sentence, when `remove` puts the sentence
    on standard output (its JSON would not parse), or when an empty word prints a line."""
    answer = {"name": "handbook", "enabled": True, "starts_after": "", **copies}
    _answers(monkeypatch, 200, answer)
    assert _run([*UPDATE, "--resume"]) == 0
    assert capsys.readouterr().out.strip() == f"handbook: resumed. {sentence}".strip()
    assert _run(["sync-now", *UPDATE[1:]]) == 0
    shown = capsys.readouterr().out.splitlines()
    assert shown[3:] == ([sentence] if sentence else []) and len(shown[:3]) == 3
    assert _run(["remove", *UPDATE[1:], "--confirm", "handbook"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert printed.err.strip() == sentence


def test_a_paused_refusal_names_the_resume_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the refusal leaves its reader without the command that resumes the
    source, or names another source or namespace in it."""
    message = (
        "source 'handbook' is paused; resume it with knowledge.source.update "
        "(paused: false), then ask again"
    )
    _answers(monkeypatch, 409, {"detail": {"code": "SOURCE_PAUSED", "message": message}})
    assert _run(["sync-now", *UPDATE[1:]]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [
        f"knowledge.source.sync_now → HTTP 409 SOURCE_PAUSED: {message}",
        "Resume it: loom knowledge source update --name handbook --namespace docs --resume "
        "--server-url http://x --org acme",
    ]


@pytest.mark.parametrize("command", [["sync-now"], ["update", "--pause"], ["update", "--resume"]])
def test_a_server_that_cannot_pause_says_not_changed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    """Fails when the refusal of a server that manages no worker source reads as a
    change, or tells its reader that a retry cannot help while a rollout is under way."""
    refusal = {"code": "SOURCE_WORKER_OWNED", "message": "retrying does not change that"}
    _answers(monkeypatch, 422, {"detail": refusal})
    assert _run([command[0], *UPDATE[1:], *command[1:]]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.strip() == (
        "Not changed: the server that answered does not pause or refresh worker sources "
        "yet. Try again."
    )
    # An item change the server refuses for a worker source keeps the server's line.
    assert _run([*UPDATE, "--link", LINK]) == 1
    assert "HTTP 422 SOURCE_WORKER_OWNED" in capsys.readouterr().err


ASSIGN = ["assign", "--namespace", "fleet-scout", "--org", "acme", "--name", "notes"]
ASSIGN += ["--worker-subject", "sa:fleet:scout", "--reader", "pages", "--ref", "notes-1"]
ASSIGN += ["--generation", "3", "--profile-digest", "ab" * 32, "--selection", "selected"]
ASSIGN += ["--item", "page-1", "--item", "page-2"]
PREVIEWED = {
    "name": "notes",
    "source_id": "",
    "created": True,
    "changed": True,
    "access_rule": {"reader_policy": "collection_wide", "reason": "", "stores_copy": True},
    "stores_copy": True,
    "includes_later_matches": False,
    "item_count": 2,
}


def test_dry_run_calls_the_preview_operation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--dry-run` sends the assignment, sends the preview another body than
    the assignment gets, or sends both."""
    sent = _answers(monkeypatch, 200, PREVIEWED)
    assert _run([*ASSIGN, "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Nothing was written."
    assert _run(ASSIGN) == 0
    preview, assignment = sent
    assert preview.pop("op") == "knowledge.source.worker_assign_preview"
    assert assignment.pop("op") == "knowledge.source.worker_assign"
    assert preview == assignment
    assert preview["items"] == [{"id": "page-1"}, {"id": "page-2"}] and "dry_run" not in preview


@pytest.mark.parametrize(
    ("status", "answer", "code", "line"),
    [
        (404, {"detail": "Not Found"}, 2, "This server cannot preview; nothing was written."),
        (
            405,
            {"detail": "Method Not Allowed"},
            2,
            "This server cannot preview; nothing was written.",
        ),
        (404, {}, 2, "This server cannot preview; nothing was written."),
        (
            404,
            {"detail": {"code": "NAMESPACE_NOT_FOUND", "message": "no namespace 'fleet-scout'"}},
            1,
            "knowledge.source.worker_assign_preview → HTTP 404 NAMESPACE_NOT_FOUND: "
            "no namespace 'fleet-scout'",
        ),
        (
            403,
            {"detail": {"code": "SOURCE_MANAGED_BY_REGISTRANT", "message": "managed by host"}},
            1,
            "knowledge.source.worker_assign_preview → HTTP 403 SOURCE_MANAGED_BY_REGISTRANT: "
            "managed by host",
        ),
    ],
    ids=["no-such-path", "no-such-method", "no-detail", "coded-404", "refusal"],
)
def test_an_unknown_operation_is_reported_as_nothing_written(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    answer: dict[str, Any],
    code: int,
    line: str,
) -> None:
    """Fails when a server that does not serve the preview reads as a refusal of the
    assignment, when a refusal a serving server coded reads as an absent operation, or
    when either sends the assignment after it."""
    sent = _answers(monkeypatch, status, answer)
    assert _run([*ASSIGN, "--dry-run"]) == code
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.strip() == line
    assert [call["op"] for call in sent] == ["knowledge.source.worker_assign_preview"]
    # The assignment itself keeps its one line for the same answer.
    assert _run(ASSIGN) == 1
    assert "cannot preview" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "lines"),
    [
        (
            PREVIEWED,
            [
                "Would create source notes.",
                "Read by: every reader of the namespace.",
                "A copy is stored.",
                "Later matches are not included: only the items named are read.",
                "Items named: 2.",
                "Nothing was written.",
            ],
        ),
        (
            PREVIEWED
            | {"created": False, "source_id": "id-1", "includes_later_matches": True}
            | {"item_count": 1},
            [
                "Would change source notes (id id-1).",
                "Read by: every reader of the namespace.",
                "A copy is stored.",
                "Later matches are included: the worker lists the container on each pass.",
                "Items named: 1.",
                "Nothing was written.",
            ],
        ),
        (
            PREVIEWED
            | {"created": False, "changed": False, "source_id": "id-1", "stores_copy": False}
            | {"access_rule": {"reader_policy": "unavailable", "reason": "auth_off"}},
            [
                "Source notes (id id-1) is already as sent: the assignment would write nothing.",
                "Read by: unavailable (auth_off).",
                "No copy is stored.",
                "Later matches are not included: only the items named are read.",
                "Items named: 2.",
                "Nothing was written.",
            ],
        ),
        (
            PREVIEWED | {"access_rule": {"reader_policy": "not_stated"}},
            [
                "Would create source notes.",
                "Read by: not_stated.",
                "A copy is stored.",
                "Later matches are not included: only the items named are read.",
                "Items named: 2.",
                "Nothing was written.",
            ],
        ),
    ],
    ids=["new", "change", "as-sent-other-policy", "policy-without-reason"],
)
def test_each_answer_prints_its_sentences(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    lines: list[str],
) -> None:
    """Fails when a previewed answer prints as JSON, drops one of its six facts, or
    words a policy other than `collection_wide` as every reader of the namespace."""
    _answers(monkeypatch, 200, answer)
    assert _run([*ASSIGN, "--dry-run"]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == lines and printed.err == ""


SUITE_LIST = ["list", "--namespace", "docs", "--org", "acme"]
RECORD_RESULTS = (
    "record passing results for a hash with: loom call knowledge.suites.submit_results "
    "--namespace docs --org acme --server http://x --data @results.json "
    "(source_uri, content_sha256); the next sync writes the file"
)


def _suite_held(uri: str, sha: str, state: str = "missing") -> dict[str, Any]:
    """One file a required suite holds, as a source's status serves it."""
    counts = {"passed": 0, "failed": 1 if state == "failed" else 0, "unavailable": 0}
    held = {"source_uri": uri, "suite": "finance", "revision": 3, "state": state}
    return held | counts | {"content_sha256": sha}


def test_source_list_prints_the_held_files_with_their_hashes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when stdout is no longer the op's answer alone, when a source with held
    files is not named with their count, when a listed file lacks its address, hash,
    suite or state, when the files past the listed ones are not counted, when the
    command that records results is missing or printed once a source, or when a source
    that holds none, or an answer without the fields, prints a line."""
    first, second = "51" * 32, "a7" * 32
    files = [_suite_held("drive/refunds.md", first), _suite_held("drive/tax.md", second, "failed")]
    decks = {"name": "decks", "sync": {"status": "ok", "checks_held": files}}
    decks["sync"]["checks_held_total"] = 5
    wiki = {"name": "wiki", "sync": {"status": "ok", "checks_held": files[:1]}}
    wiki["sync"]["checks_held_total"] = 1
    fine = {"name": "notes", "sync": {"status": "ok", "checks_held": [], "checks_held_total": 0}}
    older = {"name": "older", "sync": {"status": "ok"}}
    answer = {"sources": [decks, fine, wiki, older]}
    _answers(monkeypatch, 200, answer)
    assert _run(SUITE_LIST) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert printed.err.splitlines() == [
        "decks: 5 file(s) held by a required regression suite",
        f"  drive/refunds.md  {first}  suite finance revision 3  missing",
        f"  drive/tax.md  {second}  suite finance revision 3  failed",
        "  and 3 more",
        "wiki: 1 file(s) held by a required regression suite",
        f"  drive/refunds.md  {first}  suite finance revision 3  missing",
        RECORD_RESULTS,
    ]
    # No held file anywhere: stderr stays empty and stdout is the answer.
    answer = {"sources": [fine, older]}
    _answers(monkeypatch, 200, answer)
    assert _run(SUITE_LIST) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer and printed.err == ""


def test_source_list_prints_no_state_the_server_did_not_serve(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a held file served with no state (a token narrowed below the
    namespace) is printed with one, or loses its address, hash or suite, or when an
    address that holds a line break or an escape character breaks its line."""
    sha = "51" * 32
    unserved = dict.fromkeys(("passed", "failed", "unavailable"))
    narrowed = _suite_held("drive/refunds.md", sha, "") | unserved
    sync = {"status": "ok", "checks_held": [narrowed], "checks_held_total": 1}
    _answers(monkeypatch, 200, {"sources": [{"name": "decks", "sync": sync}]})
    assert _run(SUITE_LIST) == 0
    assert capsys.readouterr().err.splitlines() == [
        "decks: 1 file(s) held by a required regression suite",
        f"  drive/refunds.md  {sha}  suite finance revision 3",
        RECORD_RESULTS,
    ]
    sync["checks_held"] = [narrowed | {"source_uri": "drive/a\n\x1b[2Jb.md"}]
    assert _run(SUITE_LIST) == 0
    assert capsys.readouterr().err.split("\n")[1:3] == [
        f"  drive/a  [2Jb.md  {sha}  suite finance revision 3",
        RECORD_RESULTS,
    ]


def _parsed(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    return parser.parse_args(["source", *argv])


def _held_answer() -> dict[str, Any]:
    """A listing with one source that holds a retirement and one file a suite holds."""
    sync = {"status": "ok", "absent_held": 500, "copies": 1000}
    sync |= {"checks_held": [_suite_held("drive/refunds.md", "51" * 32)], "checks_held_total": 1}
    return {"sources": [{"name": "wiki notes", "sync": sync}]}


def test_the_commands_a_listing_prints_carry_the_options_the_run_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command that accepts a held retirement, or the call that records
    results, printed by a run given a server, a profile and an org, leaves one of them
    out: run as printed it acts on the server, session or org the shell resolves. Fails
    too when the call names no namespace, so it writes to the token's first."""
    home = empty_home(monkeypatch, tmp_path)
    sign_in(home, work=("https://staging.example", jwt({"org": "other"})))
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: (200, _held_answer()))
    given = ["--server-url", "https://staging.example", "--profile", "work", "--org", "acme"]
    args = _parsed(["list", "--namespace", "team docs", *given])
    assert args.func(args) == 0
    held, _, _, record = capsys.readouterr().err.splitlines()
    again = _parsed(shlex.split(held.split("accept the loss: ")[1])[3:])
    assert (again.server_url, again.profile, again.org) == (given[1], given[3], given[5])
    assert (again.namespace, again.name, again.accept_absent) == ("team docs", "wiki notes", True)
    call = record.split("with: ")[1].split(" (source_uri")[0]
    assert call == (
        "loom call knowledge.suites.submit_results --namespace 'team docs' --org acme "
        "--server https://staging.example --profile work --data @results.json"
    )
    # `loom call` reads the file `--data @` names when it parses.
    (tmp_path / "results.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert session_of(call) == ("acme", "https://staging.example", "work")


def test_the_commands_a_listing_prints_name_no_option_the_run_was_not_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run given no server, profile or org prints one in the command that
    accepts a held retirement or in the call that records results: the server `connect`
    resolved, or the org of the token."""
    home = empty_home(monkeypatch, tmp_path)
    sign_in(home, default=("https://user:secret@loom.example", jwt({"org": "acme"})))
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: (200, _held_answer()))
    args = _parsed(["list", "--namespace", "docs"])
    assert args.func(args) == 0
    held, _, _, record = capsys.readouterr().err.splitlines()
    assert held.endswith(
        "accept the loss: loom knowledge source sync-now --namespace docs "
        "--name 'wiki notes' --accept-absent"
    )
    assert record == (
        "record passing results for a hash with: loom call knowledge.suites.submit_results "
        "--namespace docs --data @results.json (source_uri, content_sha256); the next sync "
        "writes the file"
    )


def test_a_signed_in_person_lists_sources_with_no_token_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command, run after `loom login` with no flag and no saved token,
    finds no token, or sends the session's token to another server than its own."""
    token = jwt({"org": "acme"})
    sign_in(empty_home(monkeypatch, tmp_path), default=("https://loom.example", token))
    sent: list[tuple[str, str, dict[str, Any], str]] = []

    def post_op(url: str, op: str, body: dict[str, Any], tok: str) -> tuple[int, dict[str, Any]]:
        sent.append((url, op, body, tok))
        return 200, {"sources": []}

    monkeypatch.setattr(cli, "post_op", post_op)
    args = _parsed(["list", "--namespace", "docs"])
    assert args.func(args) == 0
    assert sent == [
        (
            "https://loom.example",
            "knowledge.source.list",
            {"org": "acme", "namespace": "docs"},
            token,
        )
    ]
    assert capsys.readouterr().err == ""


def test_no_token_and_no_org_says_to_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_home(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: pytest.fail("a request was made"))
    args = _parsed(["list", "--namespace", "docs"])
    assert args.func(args) == 2
    assert capsys.readouterr().err == "not signed in; run `loom login`, or pass --org\n"
    # The sign-in it names is at the server the run was given.
    args = _parsed(["list", "--namespace", "docs", "--server-url", "https://staging.example"])
    assert args.func(args) == 2
    assert capsys.readouterr().err == (
        "not signed in; run `loom login --server https://staging.example`, or pass --org\n"
    )
    # A token that names no org keeps its own line.
    args = _parsed(["list", "--namespace", "docs", "--token", "opaque"])
    assert args.func(args) == 2
    assert capsys.readouterr().err == "Could not infer org from the token; pass --org.\n"


def test_a_tokenless_401_says_to_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server that requires a token leaves a person who has none with the
    refusal alone, or when a refused token is told to sign in."""
    empty_home(monkeypatch, tmp_path)
    refusal = {"detail": {"code": "AUTH_REQUIRED", "message": "a token is required"}}
    monkeypatch.setattr(cli, "post_op", lambda *a, **kw: (401, refusal))
    line = "knowledge.source.list → HTTP 401 AUTH_REQUIRED: a token is required"
    args = _parsed(["list", "--namespace", "docs", "--org", "acme"])
    assert args.func(args) == 1
    assert capsys.readouterr().err.splitlines() == [line, "not signed in; run `loom login`"]
    args = _parsed(["list", "--namespace", "docs", "--org", "acme", "--token", "refused"])
    assert args.func(args) == 1
    assert capsys.readouterr().err.splitlines() == [line]


def test_a_held_line_escapes_the_name_the_server_answered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a source name that holds a control character reaches the terminal as
    it is, in front of the command or inside it."""
    held = {"name": "wiki\x1b[31m", "sync": {"status": "ok", "absent_held": 5, "copies": 9}}
    _answers(monkeypatch, 200, {"sources": [held]})
    assert _run(["list", "--namespace", "docs", "--org", "acme"]) == 0
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith("HELD wiki [31m: 5 of 9 documents") and "\x1b" not in line


SLACK_LINK = "https://acme.slack.com/archives/C0123ABCD"
NOTICE = "Loom now reads the public messages of this channel."


def _slack_server(
    monkeypatch: pytest.MonkeyPatch, status: int, answer: dict[str, Any]
) -> list[dict[str, Any]]:
    """A server answering every call with `answer`; the bodies sent, in order."""
    sent: list[dict[str, Any]] = []

    def _post(url: str, op: str, body: dict[str, Any], token: str, *a: Any) -> Any:
        sent.append(body)
        return status, answer

    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", _post)
    return sent


def _slack_args(tmp_path: Path, **kw: Any) -> argparse.Namespace:
    key = tmp_path / "app.txt"
    key.write_text("xoxb-1111111111-2222222222-abc\n", encoding="utf-8")
    argv = ["knowledge", "source", "add", "--namespace", "eng docs", "--org", "acme"]
    argv += ["--name", "eng"]
    argv += ["--kind", "slack", "--link", SLACK_LINK, "--credential-file", str(key)]
    argv += kw.pop("extra", [])
    return _command(argv)


def _command(argv: list[str]) -> argparse.Namespace:
    """`argv` of a `loom knowledge source` command, parsed."""
    assert argv[:2] == ["knowledge", "source"], argv
    return _parsed(argv[2:])


def test_a_slack_add_sends_the_attestation_and_the_window(tmp_path: Path, calls: list[Any]) -> None:
    args = _slack_args(tmp_path, extra=["--members-notified", "--backfill-days", "7"])
    assert cli._cmd_add(args) == 0
    [(_, body)] = calls
    assert {k: body[k] for k in ("kind", "links", "members_notified", "backfill_days")} == {
        "kind": "slack",
        "links": [SLACK_LINK],
        "members_notified": True,
        "backfill_days": 7,
    }
    assert body["credential"] == "xoxb-1111111111-2222222222-abc" and body["dry_run"] is False


def test_a_slack_add_without_the_attestation_sends_a_dry_run_and_prints_the_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": 30})
    args = _slack_args(tmp_path)
    assert cli._cmd_add(args) == 2
    assert [b["dry_run"] for b in sent] == [True] and "members_notified" not in sent[0]
    printed = capsys.readouterr()
    assert printed.out == ""
    lines = printed.err.strip().split("\n")
    assert lines[0].startswith("Tell each channel's members") and NOTICE in lines
    command = shlex.split(lines[-1])
    assert command[:4] == ["loom", "knowledge", "source", "add"]
    again = _command(command[1:])
    assert (again.members_notified, again.backfill_days, again.dry_run) == (True, 30, False)
    assert (again.namespace, again.link, again.credential_file) == (
        "eng docs",
        [SLACK_LINK],
        args.credential_file,
    )


def test_a_slack_dry_run_prints_the_answer_the_notice_and_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": 30, "dry_run": True})
    assert cli._cmd_add(_slack_args(tmp_path, extra=["--dry-run"])) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["notice"] == NOTICE
    lines = printed.err.strip().split("\n")
    assert lines[0] == "Post this notice in each channel:" and lines[-2] == "Then add the source:"
    assert "--members-notified" in shlex.split(lines[-1]) and "--dry-run" not in lines[-1]


def test_the_slack_add_command_printed_again_keeps_the_retention_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": 30})
    extra = ["--retention-days", "30", "--retention-scope", "discussions"]
    assert cli._cmd_add(_slack_args(tmp_path, extra=extra)) == 2
    assert sent[0]["retention"] == {"retention_days": 30, "retention_scope": "discussions"}
    again = _command(shlex.split(capsys.readouterr().err.strip().split("\n")[-1])[1:])
    assert (again.retention_days, again.retention_scope) == (30, "discussions")


def test_an_attested_slack_dry_run_still_prints_the_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": 30})
    args = _slack_args(tmp_path, extra=["--dry-run", "--members-notified"])
    assert cli._cmd_add(args) == 0
    assert sent[0]["dry_run"] is True and sent[0]["members_notified"] is True
    lines = capsys.readouterr().err.strip().split("\n")
    assert lines[0] == "Post this notice in each channel:" and NOTICE in lines


def test_the_add_command_printed_again_escapes_the_window_the_server_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the window an answer names is printed in the command with its exact
    bytes: a control character in it reaches the terminal on the line the person
    copies. The words the run was given stay exact."""
    _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": "3 0\x1b[31m"})
    args = _slack_args(tmp_path, extra=["--no-mining"])
    assert cli._cmd_add(args) == 2
    line = capsys.readouterr().err.strip().split("\n")[-1]
    assert "\x1b" not in line
    command = shlex.split(line)
    assert command[-3:] == ["--backfill-days", "3 0\\x1b[31m", "--members-notified"]
    assert command[command.index("--credential-file") + 1] == args.credential_file
    assert "--no-mining" in command


def _resolving(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """`connect` setting `args.server_url` to `url`, as one resolved from the environment,
    and keeping the server the run was given, as the real one does."""

    def _connect(args: argparse.Namespace) -> tuple[str, str]:
        if not hasattr(args, "server_url_given"):
            args.server_url_given = args.server_url
        args.server_url = url
        return "tok", "env"

    monkeypatch.setattr(cli, "connect", _connect)


def test_the_add_command_printed_again_names_no_server_it_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _slack_server(monkeypatch, 200, {"notice": NOTICE, "backfill_days": 30})
    _resolving(monkeypatch, "https://user:secret@loom.example")
    assert cli._cmd_add(_slack_args(tmp_path)) == 2
    err = capsys.readouterr().err
    command = shlex.split(err.strip().split("\n")[-1])
    assert "secret" not in err and "--server-url" not in command
    assert command[-1] == "--members-notified"


def test_the_update_command_printed_again_keeps_a_typed_server_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"code": "BAD_CONFIG", "reason": "members_not_notified", "notice": NOTICE}
    _slack_server(monkeypatch, 422, {"detail": refusal | {"message": "members_notified: …"}})
    _resolving(monkeypatch, "https://user:secret@loom.example")
    argv = ["knowledge", "source", "update", "--namespace", "eng", "--org", "acme", "--name", "eng"]
    assert cli._cmd_update(_command([*argv, "--link", SLACK_LINK])) == 1
    err = capsys.readouterr().err
    assert "secret" not in err and "--server-url" not in err
    typed = [*argv, "--server-url", "https://loom.example", "--link", SLACK_LINK]
    assert cli._cmd_update(_command(typed)) == 1
    command = shlex.split(capsys.readouterr().err.strip().split("\n")[-1])
    assert _command(command[1:]).server_url == "https://loom.example"
    # A typed address is printed without its `user:password@`.
    typed = [*argv, "--server-url", "https://user:secret@loom.example", "--link", SLACK_LINK]
    assert cli._cmd_update(_command(typed)) == 1
    err = capsys.readouterr().err
    assert "secret" not in err
    command = shlex.split(err.strip().split("\n")[-1])
    assert _command(command[1:]).server_url == "https://loom.example"


def test_a_dry_run_without_a_notice_says_so_and_offers_no_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _slack_server(monkeypatch, 200, {"notice": "", "backfill_days": 30})
    assert cli._cmd_add(_slack_args(tmp_path)) == 1
    assert capsys.readouterr().err.strip() == "Loom could not build the notice. Check again."


def test_an_update_answered_with_the_notice_prints_it_and_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"code": "BAD_CONFIG", "reason": "members_not_notified", "notice": NOTICE}
    _slack_server(monkeypatch, 422, {"detail": refusal | {"message": "members_notified: …"}})
    argv = ["knowledge", "source", "update", "--namespace", "eng", "--org", "acme", "--name", "eng"]
    args = _command([*argv, "--link", SLACK_LINK, "--token", "secret-token"])
    assert cli._cmd_update(args) == 1
    lines = capsys.readouterr().err.strip().split("\n")
    assert lines[0].startswith("Tell each channel's members") and NOTICE in lines
    command = shlex.split(lines[-1])
    assert command[-1] == "--members-notified" and "secret-token" not in lines[-1]
    assert _command(command[1:]).link == [SLACK_LINK]


def test_an_update_sends_the_attestation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _slack_server(monkeypatch, 200, {"name": "eng"})
    argv = ["knowledge", "source", "update", "--namespace", "eng", "--org", "acme", "--name", "eng"]
    assert cli._cmd_update(_command([*argv, "--link", SLACK_LINK, "--members-notified"])) == 0
    assert sent[0]["members_notified"] is True and sent[0]["add_links"] == [SLACK_LINK]


def test_an_attestation_an_older_server_did_not_apply_ends_with_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _slack_server(monkeypatch, 200, {"name": "eng", "ignored_args": ["members_notified"]})
    argv = ["knowledge", "source", "update", "--namespace", "eng", "--org", "acme", "--name", "eng"]
    assert cli._cmd_update(_command([*argv, "--link", SLACK_LINK, "--members-notified"])) == 1
    assert capsys.readouterr().err.strip() == (
        "The server that answered did not apply members_notified: a Loom process runs an "
        "older build; retry once the rollout is done."
    )


UPDATE_ENG = ["knowledge", "source", "update", "--namespace", "eng", "--org", "acme"]
UPDATE_ENG += ["--name", "eng"]


def test_an_update_sends_each_channel_to_read_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _slack_server(monkeypatch, 200, {"name": "eng"})
    again = ["--read-again", "C0123ABCD", "--read-again", "C0456EFGH"]
    assert cli._cmd_update(_command([*UPDATE_ENG, *again, "--members-notified"])) == 0
    assert sent[0]["read_again"] == ["C0123ABCD", "C0456EFGH"]
    assert sent[0]["members_notified"] is True
    # Read again is a change of its own: --pause refuses it before any call.
    assert cli._cmd_update(_command([*UPDATE_ENG, *again[:2], "--pause"])) == 2
    assert len(sent) == 1


def test_a_read_again_without_the_attestation_prints_the_notice_and_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"code": "BAD_CONFIG", "reason": "members_not_notified", "notice": NOTICE}
    _slack_server(monkeypatch, 422, {"detail": refusal | {"message": "members_notified: …"}})
    again = ["--read-again", "C0123ABCD", "--read-again", "C0456EFGH"]
    assert cli._cmd_update(_command([*UPDATE_ENG, *again])) == 1
    lines = capsys.readouterr().err.strip().split("\n")
    assert lines[0].startswith("Tell each channel's members") and NOTICE in lines
    command = shlex.split(lines[-1])
    assert command[-1] == "--members-notified"
    assert _command(command[1:]).read_again == ["C0123ABCD", "C0456EFGH"]


def test_a_read_again_an_older_server_did_not_apply_ends_with_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _slack_server(monkeypatch, 200, {"name": "eng", "ignored_args": ["read_again"]})
    argv = [*UPDATE_ENG, "--read-again", "C0123ABCD", "--members-notified"]
    assert cli._cmd_update(_command(argv)) == 1
    assert capsys.readouterr().err.strip() == (
        "The server that answered did not apply read_again: a Loom process runs an "
        "older build; retry once the rollout is done."
    )


def _slack_source(sync: dict[str, Any], channels: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": "eng", "kind": "slack", "sync": sync, "channels": channels}


def _list_lines(monkeypatch: pytest.MonkeyPatch, capsys: Any, *sources: Any) -> list[str]:
    _slack_server(monkeypatch, 200, {"sources": list(sources)})
    argv = ["knowledge", "source", "list", "--namespace", "eng", "--org", "acme"]
    assert cli._cmd_list(_command(argv)) == 0
    return capsys.readouterr().err.strip().split("\n")


def test_list_says_how_far_a_slack_source_follows_slack(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    walked = (now - timedelta(hours=20)).isoformat()
    replies = (now - timedelta(hours=3)).isoformat()
    sync = {"slack_changes_reflected_at": walked, "slack_reply_edits_reflected_at": replies}
    lines = _list_lines(monkeypatch, capsys, _slack_source(sync, []))
    assert lines == [f"eng: Slack deletions and edits reflected up to {walked}"]
    old = (now - timedelta(hours=27)).isoformat()
    sync["slack_reply_edits_reflected_at"] = old
    lines = _list_lines(monkeypatch, capsys, _slack_source(sync, []))
    assert lines == [f"eng: Behind: Slack deletions and edits since {old} may still show in Loom"]
    # Before every channel was read again once, no line; nor for another kind.
    sync["slack_changes_reflected_at"] = ""
    other = {"name": "decks", "kind": "gdrive", "sync": {"status": "rate_limited"}}
    assert _list_lines(monkeypatch, capsys, _slack_source(sync, []), other) == [""]


def test_list_says_until_when_slack_limited_a_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    due = (datetime.now(UTC) + timedelta(minutes=12)).replace(microsecond=0)
    sync = {"status": "rate_limited", "next_due_at": due.isoformat()}
    lines = _list_lines(monkeypatch, capsys, _slack_source(sync, []))
    assert lines == [f"eng: Slack limited the requests; continues at {due.isoformat()}."]
    sync["next_due_at"] = "2020-01-01T00:00:00+00:00"  # past: the next pass tries
    assert _list_lines(monkeypatch, capsys, _slack_source(sync, [])) == [""]


def test_list_names_each_stopped_channel_with_its_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    channels = [
        {"id": "C0000OK01", "name": "general", "status": "ok"},
        {"id": "C0123ABCD", "name": "leadership", "status": "channel_private"},
        {"id": "C0000EXT1", "name": "partners", "status": "channel_external"},
        {"id": "C0000DES1", "name": "design", "status": "not_in_channel"},
        {"id": "C0000GON1", "name": "", "status": "channel_not_found"},
        {"id": "C0000OLD1", "name": "old-proj", "status": "archived"},
    ]
    lines = _list_lines(monkeypatch, capsys, _slack_source({}, channels))
    assert len(lines) == 5
    assert lines[0].startswith(
        "eng: #leadership became private. Loom removes the threads it read from it and "
        "reads it no more. Once it is public, post the notice (the same command without "
        "--members-notified prints it) and run: loom knowledge source update"
    )
    assert lines[1].startswith("eng: #partners is now shared with another organisation.")
    assert lines[2].startswith("eng: The app was removed from #design. Invite it back, then run:")
    assert lines[3].startswith("eng: C0000GON1 was deleted in Slack. Remove it: loom")
    assert lines[4] == "eng: #old-proj is archived; nothing new is read."
    for line, cid in zip(lines[:3], ("C0123ABCD", "C0000EXT1", "C0000DES1"), strict=True):
        again = _command(shlex.split(line.split("run: ")[1])[1:])
        assert (again.name, again.namespace, again.read_again) == ("eng", "eng", [cid])
        assert again.members_notified is True and again.org == "acme"
    remove = _command(shlex.split(lines[3].split("Remove it: ")[1])[1:])
    assert [json.loads(i) for i in remove.remove_item_json] == [
        {"type": "channel", "id": "C0000GON1"}
    ]


PRIVATE_TEXT = "This answer holds text from a private source.\n"


def _slack_add(tmp_path: Path) -> list[str]:
    """A Slack add with no `--members-notified`, as `_run` takes it."""
    key = tmp_path / "app.txt"
    key.write_text("xoxb-1111111111-2222222222-abc\n", encoding="utf-8")
    add = ["add", "--namespace", "eng docs", "--org", "acme", "--name", "eng", "--kind", "slack"]
    return [*add, "--link", SLACK_LINK, "--credential-file", str(key)]


def test_a_text_form_ends_with_the_answers_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command that words its answer drops a field the server did not apply
    or a part the answer is missing, prints either ahead of its own lines, or prints
    another standard output or exit code for an answer that carries them."""
    plain = None
    for argv, answer, code in (
        (SYNC_NOW, {"name": "decks", "enabled": True, "starts_after": START}, 0),
        ([*UPDATE, "--pause"], {"name": "handbook", "copies": "kept"}, 0),
        ([*ASSIGN, "--dry-run"], PREVIEWED, 0),
        # The add that wrote nothing: the notice, then the notes.
        (_slack_add(tmp_path), {"notice": NOTICE, "backfill_days": 30}, 2),
    ):
        _answers(monkeypatch, 200, answer)
        assert _run(argv) == code
        plain = capsys.readouterr()
        _answers(monkeypatch, 200, answer | NOTED)
        assert _run(argv) == code
        noted = capsys.readouterr()
        assert (noted.out, noted.err) == (plain.out, plain.err + NOTES), argv
    assert plain is not None and plain.err.startswith("Tell each channel's members")


def test_a_form_that_prints_the_answer_adds_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command whose standard output is the answer itself, which holds both
    keys, also prints them as lines, or loses a line it prints beside the JSON."""
    key = tmp_path / "key.json"
    key.write_text("k", encoding="utf-8")
    named = ["--namespace", "docs", "--org", "acme", "--name", "decks"]
    add = ["add", *named, "--kind", "gdrive", "--link", LINK, "--credential-file", str(key)]
    removed = {"name": "decks", "copies": "kept", "mirrored": True}
    for argv, answer in (
        (["list", "--namespace", "docs", "--org", "acme"], {"sources": []}),
        (add, {"name": "decks"}),
        (["update", *named, "--link", LINK], {"name": "decks"}),
        (["remove", *named, "--confirm", "decks"], removed),
        (["exclude", *named, "--id", "source-doc:1:" + "a" * 64], {"excluded": 1}),
        ([*_slack_add(tmp_path), "--dry-run"], {"notice": NOTICE, "backfill_days": 30}),
    ):
        _answers(monkeypatch, 200, answer)
        assert _run(argv) == 0
        plain = capsys.readouterr()
        _answers(monkeypatch, 200, answer | NOTED)
        assert _run(argv) == 0
        noted = capsys.readouterr()
        assert json.loads(noted.out) == answer | NOTED, argv
        assert noted.err == plain.err, argv
        if answer is removed:
            assert noted.err == "Stored copies are kept.\n" + PRIVATE_TEXT


def test_the_notes_come_before_the_private_text_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the line about private source text is printed ahead of the notes, or
    is lost to them."""
    _answers(monkeypatch, 200, {"name": "decks", "enabled": True, "mirrored": True} | NOTED)
    assert _run(SYNC_NOW) == 0
    assert capsys.readouterr().err == NOTES + PRIVATE_TEXT


def test_the_kind_help_names_every_kind() -> None:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    add = parser._subparsers._group_actions[0].choices["source"]  # type: ignore[union-attr]
    text = add._subparsers._group_actions[0].choices["add"].format_help()  # type: ignore[union-attr]
    assert "gdrive, linear, notion, recording or slack" in " ".join(text.split())


def _pending(confirmed_by: str | None = "human:ana@acme.com", **over: Any) -> dict[str, Any]:
    return {
        "id": "pc_31",
        "cause": "retention",
        "deletes_at": "2026-12-13T15:05:00Z",
        "documents": 214,
        "confirmed_by": confirmed_by,
        **over,
    }


def _governed_answer(*changes: dict[str, Any], deferred: dict[str, int] | None = None) -> Any:
    source: dict[str, Any] = {"name": "board calls", "kind": "recording", "sync": {"status": "ok"}}
    source["pending_changes"] = list(changes)
    if deferred is not None:
        source["deferred_deletions"] = deferred
    return {"sources": [source]}


def test_list_prints_each_pending_deletion_with_the_command_that_stops_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an admin's pending change prints no command, or one that names another
    namespace, source, change, org or server than the run read."""
    from tests.unit.cli_commands import parsed

    answer = _governed_answer(_pending(), deferred={"store_deleted": 2, "retention": 1})
    _answers(monkeypatch, 200, answer)
    assert _run(["list", "--namespace", "team docs", "--org", "acme"]) == 0
    pending, deferred = capsys.readouterr().err.splitlines()
    line, stop = pending.split(" To stop the deletion: ")
    assert line == "board calls: 214 documents will be deleted at 2026-12-13 15:05 UTC (pc_31)."
    again = parsed(stop)
    assert (again.namespace, again.name, again.cancel_pending) == (
        "team docs",
        "board calls",
        "pc_31",
    )
    assert (again.org, again.server) == ("acme", "http://x")
    assert deferred == (
        "board calls: 3 deletions deferred by legal holds (retention passed 1, deleted at Zoom 2)"
    )


@pytest.mark.parametrize(
    "change",
    [_pending(confirmed_by=None), _pending(cause="rule:r_4"), _pending(cause="rule")],
)
def test_a_viewer_s_or_a_rule_s_pending_deletion_prints_no_retention_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: dict[str, Any]
) -> None:
    _answers(monkeypatch, 200, _governed_answer(change))
    assert _run(["list", "--namespace", "legal", "--org", "acme"]) == 0
    [line] = capsys.readouterr().err.splitlines()
    assert line == "board calls: 214 documents will be deleted at 2026-12-13 15:05 UTC (pc_31)."


def test_inspect_prints_pending_rows_and_deferred_deletions_in_words(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    [source] = _governed_answer(_pending(), deferred={"store_deleted": 2})["sources"]
    _answers(monkeypatch, 200, source | {"retention_days": 30, "retention_unreadable": False})
    assert _run(["inspect", "--namespace", "legal", "--org", "acme", "--name", "board calls"]) == 0
    printed = capsys.readouterr()
    out = printed.out.splitlines()
    assert "retention_days: 30" in out and not any("retention_unreadable" in x for x in out)
    assert "deferred_deletions: 2" in out and "  deleted at Zoom\t2" in out
    assert any(x.startswith("pending_changes") for x in out)
    assert "--cancel-pending pc_31" in printed.err


# ------------------------------------------------------------------ a recording source

ADD_ZOOM = ["add", "--namespace", "calls", "--org", "acme", "--name", "weekly"]
ADD_ZOOM += ["--kind", "recording", "--meeting-id", "84512345678"]


def _zoom_key(tmp_path: Path) -> str:
    key = tmp_path / "zoom.json"
    key.write_text('{"account_id": "a", "client_id": "c", "client_secret": "s"}\n')
    return str(key)


def test_a_recording_add_sends_its_meetings_and_the_switch_only_when_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _answers(monkeypatch, 200, {"name": "weekly", "kind": "recording"})
    argv = [*ADD_ZOOM, "--meeting-id", "98765432101", "--credential-file", _zoom_key(tmp_path)]
    assert _run(argv) == 0
    assert sent == [
        {
            "op": "knowledge.source.add",
            "org": "acme",
            "namespace": "calls",
            "name": "weekly",
            "kind": "recording",
            "credential": '{"account_id": "a", "client_id": "c", "client_secret": "s"}',
            "dry_run": False,
            "config": {"provider": "zoom", "ids": ["84512345678", "98765432101"]},
        }
    ]
    assert _run([*argv, "--recording-links"]) == 0 and sent[-1]["recording_links"] is True
    assert _run([*argv, "--no-recording-links"]) == 0 and "recording_links" not in sent[-1]


def test_a_recording_add_takes_no_link_and_needs_a_meeting(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    key = ["--credential-file", _zoom_key(tmp_path)]
    assert _run([*ADD_ZOOM, *key, "--link", LINK]) == 2
    assert capsys.readouterr().err.strip() == cli._RECORDING_ITEMS
    bare = ["add", "--namespace", "calls", "--name", "weekly", "--kind", "recording", *key]
    assert _run(bare) == 2 and "--meeting-id" in capsys.readouterr().err
    drive = ["add", "--namespace", "docs", "--name", "decks", "--kind", "gdrive", *key]
    assert _run([*drive, "--link", LINK, "--recording-links"]) == 2
    assert _run([*drive, "--link", LINK, "--meeting-id", "84512345678"]) == 2
    assert capsys.readouterr().err.strip().endswith(cli._MEETING_ID_ALONE)
    assert calls == []


def test_a_recording_add_whose_links_were_not_applied_ends_with_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = {"name": "weekly", "kind": "recording", "ignored_args": ["recording_links"]}
    _answers(monkeypatch, 200, answer)
    argv = [*ADD_ZOOM, "--credential-file", _zoom_key(tmp_path), "--recording-links"]
    assert _run(argv) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert printed.err.strip() == cli._LINKS_NOT_ADDED
    # Without the flag, the same answer names a field the command did not send.
    assert _run(argv[:-1]) == 0


def test_an_add_sends_the_retention_keys_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _answers(monkeypatch, 200, {"name": "weekly", "kind": "recording"})
    argv = [*ADD_ZOOM, "--credential-file", _zoom_key(tmp_path)]
    assert _run(argv) == 0 and "retention" not in sent[-1]
    assert _run([*argv, "--retention-days", "30"]) == 0
    assert sent[-1]["retention"] == {"retention_days": 30}
    assert _run([*argv, "--retention-days", "30", "--retention-scope", "all"]) == 0
    assert sent[-1]["retention"] == {"retention_days": 30, "retention_scope": "all"}
    with pytest.raises(SystemExit) as refused:
        _run([*argv, "--retention-scope", "some"])
    assert refused.value.code == 2


def test_an_add_whose_retention_was_not_applied_ends_with_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A replica a release behind adds the source and drops the retention it does not read.
    answer = {"name": "weekly", "kind": "recording", "ignored_args": ["retention"]}
    _answers(monkeypatch, 200, answer)
    argv = [*ADD_ZOOM, "--credential-file", _zoom_key(tmp_path), "--retention-days", "30"]
    assert _run(argv) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    lead, command = printed.err.strip().split("\n")
    assert lead == "This server can't apply retention yet. Set it after the upgrade with:"
    # The SDK CLI's command, in the run's namespace and org, with the retention it asked for.
    words = shlex.split(command)
    assert words[:3] == ["loom", "sources", "retention"]
    assert {"--namespace", "calls", "--name", "weekly", "--org", "acme"} <= set(words)
    assert words[words.index("--retention-days") + 1] == "30"
    assert _run(argv[:-2]) == 0


def test_update_takes_no_recording_links_flag(
    calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    update = ["update", "--namespace", "calls", "--name", "weekly"]
    for extra in (["--recording-links"], ["--confirm", "weekly"]):
        with pytest.raises(SystemExit) as refused:
            _run([*update, *extra])
        assert refused.value.code == 2
    assert calls == [] and "unrecognized arguments" in capsys.readouterr().err


def test_rotate_sends_the_name_and_the_credential_read_from_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _answers(monkeypatch, 200, {"name": "weekly", "rotated_at": "2026-12-01T00:00:00Z"})
    argv = ["rotate", "--namespace", "calls", "--org", "acme", "--name", "weekly"]
    assert _run([*argv, "--credential-file", _zoom_key(tmp_path)]) == 0
    assert sent == [
        {
            "op": "knowledge.source.rotate",
            "org": "acme",
            "namespace": "calls",
            "name": "weekly",
            "credential": '{"account_id": "a", "client_id": "c", "client_secret": "s"}',
        }
    ]
    missing = str(tmp_path / "missing.json")
    assert _run([*argv, "--credential-file", missing]) == 2 and len(sent) == 1
