"""`loom sources` over a scripted server: the body `retention` sends, the dry run's full
hash and the apply command the real parser reads back to the same body, the terminal flow
that asks for the source's name, the refusals and the commands they print, the flags that
do not go together, and `show`'s lines for an admin and a viewer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_sources
from loom.cli_sources import _body
from loom.ops import OPS

from server.cli.login import SDK_COMMANDS
from tests.unit.cli_commands import parsed
from tests.unit.docs_cli import ScriptedServer, Wire, terminal, token, wiring

HASH = "a" * 64
NAME = "board-calls"
SET = "knowledge.source.set_retention"
INSPECT = "knowledge.source.inspect"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    return wiring(monkeypatch, tmp_path)


def _run(capsys: pytest.CaptureFixture[str], *args: str, ns: bool = True) -> tuple[int, str, str]:
    words = ["sources", *args, "--name", NAME, "--org", "acme"]
    if ns:
        words += ["--namespace", "legal"]
    code = cli.main(words)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _sent(server: ScriptedServer, op: str = SET) -> list[dict[str, Any]]:
    keep = {"name", "retention_days", "retention_scope", "dry_run", "confirm", "preview_sha256"}
    return [{k: v for k, v in b.items() if k in keep | {"cancel_pending"}} for b in server.sent(op)]


def _would(documents: int = 214) -> dict[str, Any]:
    return {
        "documents": documents,
        "by_type": {"meeting_transcript": documents, "other_document": 0},
        "decisions_deleted": 12,
        "decisions_exact": True,
        "decisions_kept": 0,
        "documents_on_hold": 0,
        "unknown_time": 0,
        "preview_sha256": HASH,
        "expires_at": "2026-12-13T14:00:00Z",
    }


def _answer(**over: Any) -> dict[str, Any]:
    return {
        "name": NAME,
        "retention_days": 0,
        "retention_scope": "all",
        "changed": False,
        "pending_change": None,
        "retention_unreadable": False,
        **over,
    }


def _inspect(**over: Any) -> dict[str, Any]:
    return {"name": NAME, "kind": "recording", **over}


def _refused(status: int, code: str, **detail: Any) -> tuple[int, dict[str, Any]]:
    return (status, {"detail": {"code": code, "message": "refused", **detail}})


def _retention_body(line: str) -> dict[str, Any]:
    args = parsed(line)
    return {"name": args.name} | {k: v for k, v in _body(args).items() if k != "name"}


# ---- retention ----


def test_a_dry_run_prints_the_full_hash_and_a_command_that_reads_back(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(would_delete=_would())],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--retention-days", "30", "--dry-run")
    assert code == 0
    assert _sent(server) == [{"name": NAME, "retention_days": 30, "dry_run": True}]
    assert "Would delete 214 meeting transcripts and 12 decisions" in out
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert apply.startswith("loom sources retention --namespace legal --name board-calls ")
    assert HASH in apply
    assert _retention_body(apply) == {
        "name": NAME,
        "retention_days": 30,
        "confirm": NAME,
        "preview_sha256": HASH,
    }


def test_at_a_terminal_it_previews_asks_and_sends_the_confirm(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[
                _answer(would_delete=_would()),
                _answer(
                    changed=True,
                    pending_change={
                        "id": "pc_31",
                        "cause": "retention",
                        "by_type": {"meeting_transcript": 214},
                        "deletes_at": "2026-12-13T15:05:00Z",
                    },
                ),
            ],
            knowledge_source_inspect=[_inspect()],
        )
    )
    shown = terminal(monkeypatch, NAME)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    code, out, _ = _run(capsys, "retention", "--retention-days", "30")
    assert code == 0 and len(shown) == 1
    preview, confirmed = _sent(server)
    assert preview["dry_run"] is True
    assert confirmed == {
        "name": NAME,
        "retention_days": 30,
        "confirm": NAME,
        "preview_sha256": HASH,
    }
    assert (
        "Retention change pc_31: 214 meeting transcripts will be deleted at 2026-12-13 15:05" in out
    )
    assert "--cancel-pending pc_31" in out


def test_a_mismatched_name_at_the_terminal_sends_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(would_delete=_would())],
            knowledge_source_inspect=[_inspect()],
        )
    )
    terminal(monkeypatch, "board")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    code, out, _ = _run(capsys, "retention", "--retention-days", "30")
    assert code == 1 and "Nothing was changed." in out
    assert [b.get("dry_run") for b in _sent(server)] == [True]


def test_no_retention_sends_zero(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--no-retention")
    assert code == 0 and _sent(server) == [{"name": NAME, "retention_days": 0}]
    assert "Retention of board-calls: none." in out


def test_cancel_pending_prints_what_it_restored(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    restored = "Retention goes back to none."
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True, restored=restored)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--cancel-pending", "pc_31")
    assert code == 0 and restored in out
    assert _sent(server) == [{"name": NAME, "cancel_pending": "pc_31"}]


@pytest.mark.parametrize(
    "flags",
    [
        ("--cancel-pending", "pc_31", "--retention-days", "30"),
        ("--cancel-pending", "pc_31", "--dry-run"),
        ("--retention-days", "0"),
    ],
)
def test_flags_that_do_not_go_together_exit_2_with_no_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    server = wired(ScriptedServer())
    code, _, err = _run(capsys, "retention", *flags)
    assert code == 2 and err and not server.bodies


def test_retention_days_with_no_retention_is_refused_by_the_parser(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer())
    with pytest.raises(SystemExit) as e:
        _run(capsys, "retention", "--retention-days", "30", "--no-retention")
    assert e.value.code == 2 and not server.bodies


def test_confirm_required_prints_the_counts(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    would = _would() | {"preview_sha256": ""}
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_refused(422, "CONFIRM_REQUIRED", would_delete=would)]
        )
    )
    code, _, err = _run(capsys, "retention", "--retention-days", "30")
    assert code == 1
    assert "CONFIRM_REQUIRED" in err and "214 meeting transcripts" in err
    assert "Preview with --dry-run" in err


def test_a_pending_rule_change_prints_no_retention_command(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    pending = {"id": "pc_32", "cause": "rule", "by_type": {}, "deletes_at": "2026-12-13T15:05:00Z"}
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[
                _refused(
                    409, "PRECONDITION_FAILED", reason="change_pending", pending_change=pending
                )
            ]
        )
    )
    code, _, err = _run(capsys, "retention", "--retention-days", "30")
    assert code == 1 and "--cancel-pending" not in err


def test_unreadable_changes_print_one_cancel_command_each_naming_the_tokens_namespace(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", token("legal", roles=("admin",)))
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[
                _refused(
                    412,
                    "PRECONDITION_FAILED",
                    reason="change_unreadable",
                    change_ids=["pc_7", "pc_8"],
                )
            ]
        )
    )
    code, _, err = _run(capsys, "retention", "--retention-days", "30", ns=False)
    assert code == 1
    commands = [
        line.strip()
        for line in err.splitlines()
        if line.strip().startswith("loom sources retention")
    ]
    assert [_retention_body(c) for c in commands] == [
        {"name": NAME, "cancel_pending": "pc_7"},
        {"name": NAME, "cancel_pending": "pc_8"},
    ]
    assert all(parsed(c).namespace == "legal" for c in commands)


def test_a_server_without_the_op_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer())
    code, _, err = _run(capsys, "retention", "--retention-days", "30")
    assert code == 1
    assert "does not support knowledge.source.set_retention" in err
    assert "nothing was changed" in err


# ---- show ----


def _admin_view() -> dict[str, Any]:
    return _inspect(
        retention_days=30,
        retention_scope="all",
        retention_unknown_time=2,
        pending_changes=[
            {
                "id": "pc_31",
                "cause": "retention",
                "by_type": {"meeting_transcript": 214},
                "deletes_at": "2026-12-13T15:05:00Z",
                "confirmed_by": "human:ana@acme.com",
            }
        ],
        hold_ids=["H-3"],
        deferred_deletions={"store_deleted": 2},
    )


def test_show_prints_an_admins_view_with_a_cancel_command_that_reads_back(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(knowledge_source_inspect=[_admin_view()]))
    code, out, _ = _run(capsys, "show")
    assert code == 0 and len(server.sent(INSPECT)) == 1
    lines = out.splitlines()
    assert lines[0] == "board-calls (Zoom transcripts) in legal"
    assert lines[1] == "Retention: 30 days after the meeting."
    assert lines[2] == "  2 documents have no date and are kept."
    assert lines[3].startswith("Pending pc_31 (retention): 214 meeting transcripts")
    stop = lines[4].strip().removeprefix("To stop the deletion: ")
    assert _retention_body(stop) == {"name": NAME, "cancel_pending": "pc_31"}
    assert lines[5] == "On legal holds: H-3."
    assert lines[6].startswith("Deferred by legal holds: 2 (")


@pytest.mark.parametrize(
    ("kind", "scope", "clause"),
    [
        ("recording", "all", "30 days after the meeting"),
        (
            "gdrive",
            "discussions",
            "30 days after each document's last change, for meeting transcripts",
        ),
        ("gdrive", "all", "30 days after each document's last change"),
        ("notion", "all", "30 days after each document's last change"),
    ],
)
def test_the_retention_clause_counts_from_the_kinds_item_time(
    kind: str, scope: str, clause: str
) -> None:
    # a Meet transcript in Drive is counted from the file's last change, not the meeting
    assert cli_sources.retention_clause(30, scope, kind) == clause


def test_show_prints_no_command_hold_or_deferred_line_to_a_viewer(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    view = _admin_view()
    view["pending_changes"][0].pop("confirmed_by")
    for key in ("hold_ids", "deferred_deletions"):
        view.pop(key)
    wired(ScriptedServer(knowledge_source_inspect=[view]))
    code, out, _ = _run(capsys, "show")
    assert code == 0
    assert "--cancel-pending" not in out and "legal holds" not in out


def test_show_with_no_retention_or_an_unreadable_one(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(
        ScriptedServer(
            knowledge_source_inspect=[
                _inspect(retention_days=0, retention_scope="all"),
                _inspect(kind="gdrive", retention_days=0, retention_scope="discussions"),
                _inspect(retention_days=0, retention_scope="all", retention_unreadable=True),
                # A source whose copies live elsewhere takes no retention.
                _inspect(kind="gdrive", retention_days=0, retention_scope=""),
                # Going from none to a retention: the pending deletion alone, as on the
                # dashboard.
                _inspect(
                    retention_days=0,
                    retention_scope="all",
                    pending_changes=_admin_view()["pending_changes"],
                ),
            ]
        )
    )
    out = _run(capsys, "show")[1]
    assert "No retention: kept until someone deletes them in Loom." in out
    assert "Retention: none." not in out
    assert "No retention: kept while Drive has them." in _run(capsys, "show")[1]
    out = _run(capsys, "show")[1]
    assert "couldn't read this source's retention settings" in out and "Retention:" not in out
    assert "No retention" not in out
    assert "retention" not in _run(capsys, "show")[1].lower()
    out = _run(capsys, "show")[1]
    assert "No retention" not in out and "Pending pc_31 (retention): 214 meeting transcripts" in out


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        ("recording", "No retention: kept until someone deletes them in Loom"),
        ("gdrive", "No retention: kept while Drive has them"),
        ("slack", "No retention: kept while Slack has them"),
        ("notion", "No retention: kept while Notion has them"),
        ("linear", "No retention: kept while Linear has them"),
        ("mcp", "No retention"),
    ],
)
def test_the_no_retention_label_says_what_keeps_the_documents(kind: str, label: str) -> None:
    assert cli_sources.no_retention_label(kind) == label


def test_show_json_prints_the_answer(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    wired(ScriptedServer(knowledge_source_inspect=[_admin_view()]))
    code, out, _ = _run(capsys, "show", "--json")
    assert code == 0 and json.loads(out)["pending_changes"][0]["id"] == "pc_31"


def test_show_of_a_missing_source_exits_1(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    wired(ScriptedServer(knowledge_source_inspect=[_refused(404, "SOURCE_NOT_FOUND")]))
    code, _, err = _run(capsys, "show")
    assert code == 1 and "SOURCE_NOT_FOUND" in err


def test_the_server_cli_points_at_the_sdk_command() -> None:
    assert SDK_COMMANDS["sources"].startswith("Read and change one source's retention")
    assert cli_sources.SET_RETENTION in OPS


# ---- links ----

WEEKLY = "weekly-planning"
UPDATE = "knowledge.source.update"
LEAD = (
    "Turn on recording links for weekly-planning? Citations of 1,030 transcripts will carry "
    "a Zoom link that agents may paste."
)
APPLY = "loom sources links --name weekly-planning --on --confirm weekly-planning"


def _links(
    capsys: pytest.CaptureFixture[str], *args: str, name: str = WEEKLY
) -> tuple[int, str, str]:
    code = cli.main(["sources", "links", "--name", name, *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _updated(**over: Any) -> dict[str, Any]:
    return {"name": WEEKLY, "items": [], "recording_links": True, **over}


def _confirm_required() -> tuple[int, dict[str, Any]]:
    return _refused(422, "CONFIRM_REQUIRED", transcripts=1030)


def _links_sent(server: ScriptedServer) -> list[dict[str, Any]]:
    keep = {"name", "recording_links", "confirm"}
    return [{k: v for k, v in b.items() if k in keep} for b in server.sent(UPDATE)]


def _at_terminal(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    shown = terminal(monkeypatch, *answers)
    monkeypatch.setattr("loom.cli_sources.on_terminal", lambda: True)
    return shown


def test_links_off_sends_no_confirm(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_updated(recording_links=False)]))
    code, out, _ = _links(capsys, "--off")
    assert code == 0
    assert _links_sent(server) == [{"name": WEEKLY, "recording_links": False}]
    assert out.strip() == (
        "Recording links are off for weekly-planning. Citations stop carrying them now, and "
        "the next sync pass removes them from storage."
    )


def test_links_on_with_the_name_sends_it(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_updated()]))
    code, out, _ = _links(capsys, "--on", "--confirm", WEEKLY)
    assert code == 0
    assert _links_sent(server) == [{"name": WEEKLY, "recording_links": True, "confirm": WEEKLY}]
    assert out.startswith("Recording links are on for weekly-planning.")


def test_links_on_off_a_terminal_prints_the_command_that_applies_it(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_confirm_required()]))
    code, out, err = _links(capsys, "--on")
    assert code == 1 and out == ""
    assert err.splitlines() == [LEAD, APPLY]
    assert "preview-sha256" not in err
    assert _links_sent(server) == [{"name": WEEKLY, "recording_links": True}]


def test_the_command_carries_the_namespace_and_quotes_the_name(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(knowledge_source_update=[_confirm_required(), _confirm_required()]))
    _, _, err = _links(capsys, "--on", "--namespace", "team-a")
    assert err.splitlines()[-1] == (
        "loom sources links --namespace team-a --name weekly-planning --on --confirm "
        "weekly-planning"
    )
    _, _, err = _links(capsys, "--on", name="weekly planning")
    assert err.splitlines()[-1] == (
        "loom sources links --name 'weekly planning' --on --confirm 'weekly planning'"
    )


def test_links_on_at_a_terminal_asks_for_the_name_and_sends_it(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_confirm_required(), _updated()]))
    shown = _at_terminal(monkeypatch, "Weekly-Planning")
    code, out, err = _links(capsys, "--on")
    assert code == 0 and shown == ["Type weekly-planning to confirm: "]
    assert err.splitlines()[0] == LEAD
    assert _links_sent(server) == [
        {"name": WEEKLY, "recording_links": True},
        {"name": WEEKLY, "recording_links": True, "confirm": "Weekly-Planning"},
    ]
    assert out.startswith("Recording links are on for weekly-planning.")


@pytest.mark.parametrize("typed", ["", None], ids=["empty", "eof"])
def test_an_empty_answer_at_the_terminal_changes_nothing(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    typed: str | None,
) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_confirm_required()]))
    _at_terminal(monkeypatch)
    if typed is None:

        def _eof(prompt: str = "") -> str:
            raise EOFError

        monkeypatch.setattr("builtins.input", _eof)
    else:
        monkeypatch.setattr("builtins.input", lambda prompt="": typed)
    code, _, err = _links(capsys, "--on")
    assert code == 1 and err.splitlines()[-1] == "Not changed."
    assert len(server.sent(UPDATE)) == 1


def test_a_typed_name_the_server_refuses_is_not_asked_for_again(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = [_confirm_required(), _confirm_required(), _updated()]
    server = wired(ScriptedServer(knowledge_source_update=replies))
    _at_terminal(monkeypatch, "weekly")
    code, _, err = _links(capsys, "--on")
    assert code == 1
    assert err.splitlines()[-1] == WRONG_NAME
    assert len(server.sent(UPDATE)) == 2


WRONG_NAME = "Not changed: the name to type is weekly-planning."


def test_a_wrong_confirm_off_a_terminal_prints_the_name_and_the_command(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_confirm_required()]))
    code, _, err = _links(capsys, "--on", "--confirm", "wrong")
    assert code == 1 and err.splitlines() == [WRONG_NAME, APPLY]
    assert len(server.sent(UPDATE)) == 1


def test_a_wrong_confirm_at_a_terminal_prints_the_name_and_asks_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(ScriptedServer(knowledge_source_update=[_confirm_required()]))
    shown = _at_terminal(monkeypatch, "weekly-planning")
    code, _, err = _links(capsys, "--on", "--confirm", "wrong")
    assert code == 1 and err.splitlines() == [WRONG_NAME] and shown == []
    assert len(server.sent(UPDATE)) == 1


@pytest.mark.parametrize("args", [["--off", "--confirm", "x"], []], ids=["off-confirm", "neither"])
def test_links_flags_that_do_not_go_together_exit_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    server = wired(ScriptedServer())
    try:
        code = _links(capsys, *args)[0]
    except SystemExit as e:
        code = int(e.code or 0)
    assert code == 2 and server.sent(UPDATE) == []


def test_a_server_without_recording_links_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    unsupported = (
        "Not changed: the server that answered does not support recording links yet. Try again."
    )
    ignored = _updated(ignored_args=["recording_links", "confirm"])
    wired(ScriptedServer(knowledge_source_update=[ignored]))
    code, out, err = _links(capsys, "--on", "--confirm", WEEKLY)
    assert code == 2 and out == "" and err.strip() == unsupported
    wired(ScriptedServer(knowledge_source_update=[_refused(422, "BAD_KIND")]))
    code, _, err = _links(capsys, "--off")
    assert code == 2 and err.strip() == unsupported
    wired(ScriptedServer(knowledge_source_update=[_refused(422, "BAD_CONFIG")]))
    code, _, err = _links(capsys, "--off")
    assert code == 1 and err.strip() == "loom sources: BAD_CONFIG: refused"


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        ({"kind": "recording", "recording_links": True}, "Recording links: on."),
        ({"kind": "recording", "recording_links": False}, "Recording links: off."),
        ({"kind": "gdrive", "recording_links": False}, None),
        ({"kind": "recording"}, None),
    ],
    ids=["on", "off", "gdrive", "n-1"],
)
def test_show_prints_a_recording_source_s_links(
    wired: Wire, capsys: pytest.CaptureFixture[str], answer: dict[str, Any], line: str | None
) -> None:
    view = _admin_view() | answer
    wired(ScriptedServer(knowledge_source_inspect=[view]))
    code, out, _ = _run(capsys, "show")
    lines = out.splitlines()
    assert code == 0
    if line is None:
        assert not any(x.startswith("Recording links") for x in lines)
        return
    at = lines.index(line)
    assert lines[at - 1].strip().startswith("To stop the deletion: ")
    assert lines[at + 1] == "On legal holds: H-3."
