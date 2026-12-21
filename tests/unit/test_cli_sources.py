"""`loom sources` over a scripted server: the body `retention` sends, the dry run's full
hash and the apply command the real parser reads back to the same body, the terminal flow
that asks for the source's name, the refusals and the commands they print, the flags that
do not go together, and `show`'s lines for an admin and a viewer."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_source_rules, cli_sources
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


def test_at_a_terminal_a_change_that_only_shortens_threads_shows_them_and_asks(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cutting older messages takes the confirm and the pending hour, as deleting does: the
    # terminal shows the threads, asks, and says when they go and how to stop it.
    would = _would(documents=0) | {"shortened": 3}
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[
                _answer(would_delete=would),
                _answer(
                    changed=True,
                    pending_change={
                        "id": "pc_32",
                        "cause": "retention",
                        "documents": 0,
                        "by_type": {},
                        "deletes_at": "2026-12-13T15:05:00Z",
                    },
                ),
            ],
            knowledge_source_inspect=[_inspect(kind="slack")],
        )
    )
    shown = terminal(monkeypatch, NAME)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    code, out, _ = _run(capsys, "retention", "--retention-days", "30")
    assert code == 0 and len(shown) == 1
    preview, applied = _sent(server)
    assert preview["dry_run"] is True
    assert applied == {"name": NAME, "retention_days": 30, "confirm": NAME, "preview_sha256": HASH}
    lines = out.splitlines()
    assert lines[:3] == [
        "Retention of board-calls: 30 days after the conversation (now: none).",
        "  3 threads lose older messages, from every earlier version too, 1 hour after you "
        "confirm.",
        "Retention change pc_32: older messages of chat threads past retention will be "
        "deleted at 2026-12-13 15:05 UTC.",
    ]
    assert lines[3] == "  3 threads lose older messages, from every earlier version too."
    assert "--cancel-pending pc_32" in lines[4]


def _thread_cut(**over: Any) -> dict[str, Any]:
    """A pending retention change of a chat source that deletes no document: it cuts
    older messages from threads."""
    change = {"id": "pc_32", "cause": "retention", "documents": 0, "by_type": {}}
    return change | {"deletes_at": "2026-12-13T15:05:00Z"} | over


def test_the_confirm_by_flags_of_a_change_that_only_shortens_threads_names_the_cut(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    # The command a dry run prints: an answer of "0 documents will be deleted" would tell
    # the admin nothing goes while a cut that cannot be undone waits.
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True, pending_change=_thread_cut())],
            knowledge_source_inspect=[_inspect(kind="slack")],
        )
    )
    code, out, _ = _run(
        capsys, "retention", "--retention-days", "30", "--confirm", NAME, "--preview-sha256", HASH
    )
    assert code == 0
    assert out.splitlines()[0] == (
        "Retention change pc_32: older messages of chat threads past retention will be "
        "deleted at 2026-12-13 15:05 UTC."
    )
    assert "0 documents" not in out


def test_a_dry_run_that_only_shortens_held_threads_says_so_and_prints_the_confirm(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    would = _would(documents=0) | {"shortened": 0, "shortened_on_hold": 2}
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(would_delete=would)],
            knowledge_source_inspect=[_inspect(kind="slack")],
        )
    )
    code, out, _ = _run(capsys, "retention", "--retention-days", "30", "--dry-run")
    assert code == 0
    assert "  2 threads on legal hold lose older messages when the hold is released." in out
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert _retention_body(apply)["preview_sha256"] == HASH


def test_a_dry_run_that_only_shortens_threads_prints_the_confirm_command(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    would = _would(documents=0) | {"shortened": 1}
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(would_delete=would)],
            knowledge_source_inspect=[_inspect(kind="slack")],
        )
    )
    code, out, _ = _run(capsys, "retention", "--retention-days", "30", "--dry-run")
    assert code == 0
    assert "  1 thread loses older messages, from every earlier version too, 1 hour after" in out
    assert "Would delete" not in out
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert _retention_body(apply) == {
        "name": NAME,
        "retention_days": 30,
        "confirm": NAME,
        "preview_sha256": HASH,
    }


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


def test_a_pending_rule_change_prints_the_rules_cancel_command(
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
    assert code == 1 and "loom sources retention" not in err
    assert "loom sources rules cancel" in err and "--cancel-pending pc_32" in err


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


@pytest.mark.parametrize(
    ("flag", "field"), [("--follow-store", "follow_store"), ("--check-store", "start_store_check")]
)
def test_a_retention_field_the_server_did_not_apply_ends_with_1(
    wired: Wire, capsys: pytest.CaptureFixture[str], flag: str, field: str
) -> None:
    """Fails when a setting a server a release behind names in `ignored_args` reads as made
    ("... nothing was changed.", "The server did not start a Zoom check.") or exits 0: the
    op has no `APPLIED_FIELDS` entry, so the transport raises nothing for it."""
    wired(ScriptedServer(knowledge_source_set_retention=[_answer(ignored_args=[field])]))
    code, out, err = _run(capsys, "retention", flag)
    assert code == 1 and out == ""
    assert err.strip() == (
        f"loom sources: not applied by this server: {field}; try again after the upgrade"
    )


def test_a_preview_without_the_setting_asks_for_no_name(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The preview at a terminal counted what goes without the setting: nothing to confirm.
    ignored = _answer(would_delete=_would(), ignored_args=["follow_store"])
    server = wired(ScriptedServer(knowledge_source_set_retention=[ignored]))
    shown = terminal(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    code, out, err = _run(capsys, "retention", "--follow-store")
    assert code == 1 and out == "" and shown == []
    assert [b.get("dry_run") for b in _sent(server)] == [True]
    assert err.strip() == (
        "loom sources: not applied by this server: follow_store; try again after the upgrade"
    )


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
    ("served", "line"),
    [
        ({"secret_policy": ""}, "Secrets: as the deployment's default policy says."),
        ({"secret_policy": "hold"}, "Secrets: held apart behind a placeholder."),
        (
            {"secret_policy": "refuse", "secret_allow_pattern_count": 2},
            "Secrets: the document is not stored; 2 allow patterns.",
        ),
    ],
)
def test_show_prints_the_secret_policy_when_served(
    wired: Wire, capsys: pytest.CaptureFixture[str], served: dict[str, Any], line: str
) -> None:
    wired(ScriptedServer(knowledge_source_inspect=[_inspect(**served)]))
    code, out, _ = _run(capsys, "show")
    assert code == 0 and line in out.splitlines()
    wired(ScriptedServer(knowledge_source_inspect=[_inspect()]))
    _, out, _ = _run(capsys, "show")
    assert "Secrets:" not in out


def test_show_names_a_pending_change_that_cuts_threads_as_the_cut(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    view = _inspect(kind="slack", retention_days=30, pending_changes=[_thread_cut()])
    wired(ScriptedServer(knowledge_source_inspect=[view]))
    code, out, _ = _run(capsys, "show")
    assert code == 0
    assert (
        "Pending pc_32 (retention): older messages of chat threads past retention will be "
        "deleted at 2026-12-13 15:05 UTC." in out.splitlines()
    )


def test_show_prints_the_follow_lines_after_retention_and_links_after_pending(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    view = _admin_view() | {"follow_store": False, "recording_links": True}
    wired(ScriptedServer(knowledge_source_inspect=[view | {"store_check": _check("done")}]))
    code, out, _ = _run(capsys, "show")
    lines = out.splitlines()
    assert code == 0
    assert lines[2] == "  2 documents have no date and are kept."
    assert lines[3] == "Delete transcripts Zoom has deleted: off."
    assert "Zoom check" in lines[4]
    assert lines[5].startswith("Pending pc_31 (retention)")
    assert lines[7] == "Recording links: on."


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
    # An answer that names the fields it ignored: the line both CLIs print, naming the
    # setting and not the confirm that guards it, and exit 1.
    ignored = _updated(ignored_args=["recording_links", "confirm"])
    wired(ScriptedServer(knowledge_source_update=[ignored]))
    code, out, err = _links(capsys, "--on", "--confirm", WEEKLY)
    assert code == 1 and out == ""
    assert err.strip() == (
        "loom sources: not applied by this server: recording_links; try again after the upgrade"
    )
    # A replica that refuses the update for the source's kind keeps its own words.
    unsupported = (
        "Not changed: the server that answered does not support recording links yet. Try again."
    )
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


# ---- rules ----

RULES = "knowledge.source.set_rules"


def _rules_sent(server: ScriptedServer) -> list[dict[str, Any]]:
    keep = {"name", "add", "remove", "dry_run", "confirm", "preview_sha256", "cancel_pending"}
    return [{k: v for k, v in b.items() if k in keep} for b in server.sent(RULES)]


def _rules_answer(**over: Any) -> dict[str, Any]:
    return {"name": NAME, "rules": [], "previews": [], "changed": False, **over}


def _sample(title: str) -> dict[str, Any]:
    return {"title": title, "matched_field": "topic", "matched_text": title}


def _rule_body(line: str) -> dict[str, Any]:
    """The body the printed command sends, read back through the real parser."""
    from loom import cli_source_rules

    args = parsed(line)
    body: dict[str, Any] = {"name": args.name, "add": [cli_source_rules.asked_rule(args)]}
    return body | {"confirm": args.confirm, "preview_sha256": args.preview_sha256}


def test_rules_add_dry_run_prints_the_full_hash_and_a_command_that_reads_back(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    preview = {
        "index": 0,
        "kind": "title_contains",
        "matches": 2,
        "sample": [_sample("Board prep [privileged]"), _sample("Legal sync [privileged]")],
        "unchecked": {"count": 3, "reason": "no_topic"},
    }
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect()],
            knowledge_source_set_rules=[_rules_answer(previews=[preview], would_delete=_would(2))],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", "--title-contains", "[privileged]", "--dry-run")
    assert code == 0
    assert _rules_sent(server) == [
        {
            "name": NAME,
            "add": [{"kind": "title_contains", "value": {"text": "[privileged]"}}],
            "dry_run": True,
        }
    ]
    assert "Exclusion rule for board-calls: Title contains '[privileged]'" in out
    assert "Matches 2 stored transcripts:" in out
    assert 'Board prep [privileged]     matched topic "Board prep [privileged]"' in out
    assert (
        "  Not checked: 3 stored transcripts have no meeting topic Loom can read; they stay "
        "in Loom." in out
    )
    assert (
        "  Would delete 2 transcripts and 12 decisions mined only from them, for good, 1 hour "
        "after you confirm." in out
    )
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert apply.startswith("loom sources rules add --namespace legal --name board-calls ")
    assert HASH in apply
    assert _rule_body(apply) == {
        "name": NAME,
        "add": [{"kind": "title_contains", "value": {"text": "[privileged]"}}],
        "confirm": NAME,
        "preview_sha256": HASH,
    }


def test_rules_add_dry_run_says_one_of_each_count_in_the_singular(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    preview = {
        "index": 0,
        "kind": "title_contains",
        "matches": 2,
        "sample": [],
        "unchecked": {"count": 1, "reason": "no_participant_data"},
    }
    would = _would(1) | {"decisions_deleted": 1, "decisions_kept": 1, "documents_on_hold": 1}
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect(kind="gdrive")],
            knowledge_source_set_rules=[_rules_answer(previews=[preview], would_delete=would)],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", "--title-contains", "it's", "--dry-run")
    assert code == 0
    assert "Exclusion rule for board-calls: Title contains 'it's'" in out
    assert (
        "  Would delete 1 document and 1 decision mined only from it, for good, 1 hour after "
        "you confirm." in out
    )
    assert "  1 document is on legal hold and is deleted when the hold is released." in out
    assert "  1 decision a person kept stays, marked 'Source gone'." in out
    assert (
        "  Not checked: 1 stored document has no attendee data, so this rule can't match it; "
        "it stays in Loom." in out
    )


@pytest.mark.parametrize(
    "flags",
    [
        ["--title-contains", "abc", "--email", "ana@acme.com"],
        ["--title-contains", "abc", "--on", "2026-12-20"],
        ["--occurrence", "84512345678", "--on", "2026-12-20"],
        ["--title-contains", "abc", "--cancel-pending", "pc_31"],
        [],
    ],
)
def test_rules_add_flags_that_do_not_go_together_exit_2_before_any_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    server = wired(ScriptedServer())
    with pytest.raises(SystemExit) as e:
        code = cli.main(["sources", "rules", "add", *flags, "--name", NAME, "--namespace", "legal"])
        raise SystemExit(code)
    assert e.value.code == 2 and server.sent(RULES) == []


@pytest.mark.parametrize(
    ("flags", "rule"),
    [
        (["--email", "ana@acme.com"], {"kind": "participant", "value": {"email": "ana@acme.com"}}),
        (
            ["--document", "https://drive.google.com/file/d/1AbC/view"],
            {
                "kind": "document",
                "value": {"address": "https://drive.google.com/file/d/1AbC/view"},
            },
        ),
        (
            ["--occurrence", "84512345678", "--on", "2026-12-20", "--tz", "Europe/Berlin"],
            {
                "kind": "occurrence",
                "value": {
                    "meeting_id": "84512345678",
                    "date": "2026-12-20",
                    "timezone": "Europe/Berlin",
                },
            },
        ),
    ],
)
def test_rules_add_sends_one_typed_rule(
    wired: Wire, capsys: pytest.CaptureFixture[str], flags: list[str], rule: dict[str, Any]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect()],
            knowledge_source_set_rules=[_rules_answer(previews=[{"index": 0, "matches": 0}])],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", *flags, "--dry-run")
    assert code == 0 and server.sent(RULES)[0]["add"] == [rule]
    if rule["kind"] == "document":
        (apply,) = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("loom ")]
        assert "https://drive.google.com/file/d/1AbC/view" in apply


@pytest.mark.parametrize(
    ("flags", "rule", "label"),
    [
        (
            ["--author", "U0123ABCD"],
            {"kind": "author", "value": {"author_id": "U0123ABCD"}},
            "Written by U0123ABCD",
        ),
        (
            ["--non-human"],
            {"kind": "author", "value": {"non_human": "true"}},
            "Written by a bot or integration",
        ),
        (
            ["--label", "security"],
            {"kind": "label", "value": {"label": "security"}},
            "Labelled 'security'",
        ),
        (
            ["--container", "C0123ABCD"],
            {"kind": "container", "value": {"container_id": "C0123ABCD"}},
            "In C0123ABCD",
        ),
        (
            ["--path-prefix", "/eng/runbooks"],
            {"kind": "path_prefix", "value": {"path": "/eng/runbooks"}},
            "Under /eng/runbooks",
        ),
        (
            ["--min-length", "500"],
            {"kind": "min_length", "value": {"chars": "500"}},
            "Shorter than 500 characters",
        ),
    ],
    ids=["author", "non_human", "label", "container", "path_prefix", "min_length"],
)
def test_rules_add_sends_a_field_rule_and_prints_a_command_that_reads_back(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    rule: dict[str, Any],
    label: str,
) -> None:
    preview = {"index": 0, "kind": rule["kind"], "matches": 2, "sample": []}
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect(kind="slack")],
            knowledge_source_set_rules=[_rules_answer(previews=[preview], would_delete=_would(2))],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", *flags, "--dry-run")
    assert code == 0 and server.sent(RULES)[0]["add"] == [rule]
    assert f"Exclusion rule for board-calls: {label}" in out
    (apply,) = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("loom ")]
    assert _rule_body(apply) == {
        "name": NAME,
        "add": [rule],
        "confirm": NAME,
        "preview_sha256": HASH,
    }


def test_the_author_flag_names_the_participant_flags_that_match_a_person_anywhere() -> None:
    helps = _rules_add_helps()
    assert (
        "--slack-user-id (chat)" in helps["--author"] and "--email (meetings)" in helps["--author"]
    )
    assert "--speaker-name" not in helps["--author"]
    assert (
        helps["--min-length"] == "items shorter than N characters, checked once Loom has read them"
    )
    # The participant flags keep their help.
    assert helps["--slack-user-id"] == "threads this Slack user wrote in"
    assert helps["--email"] == "meetings an attendee with this email joined"


def _rules_add_helps() -> dict[str, str]:
    """Each option of `loom sources rules add` with its help."""
    from loom.cli import build_parser

    parser = build_parser()
    for word in ("sources", "rules", "add"):
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        parser = subs[0].choices[word]
    return {o: str(a.help or "") for a in parser._actions for o in a.option_strings}


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        (
            "no_author",
            "2 stored threads have no author Loom can read, so this rule can't match them; they stay in Loom.",
        ),
        (
            "no_labels",
            "2 stored threads have no labels Loom recorded, so this rule can't match them; they stay in Loom.",
        ),
        (
            "no_container",
            "2 stored threads have no container Loom recorded, so this rule can't match them; they stay in Loom.",
        ),
        (
            "no_path",
            "2 stored threads have no path Loom recorded, so this rule can't match them; they stay in Loom.",
        ),
        ("no_chars", "2 stored threads have no length Loom can read; they stay in Loom."),
    ],
)
def test_each_field_rule_s_unchecked_reason_reads_as_a_sentence(
    wired: Wire, capsys: pytest.CaptureFixture[str], reason: str, words: str
) -> None:
    preview = {"index": 0, "matches": 0, "unchecked": {"count": 2, "reason": reason}}
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect(kind="slack")],
            knowledge_source_set_rules=[_rules_answer(previews=[preview])],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", "--container", "C0123ABCD", "--dry-run")
    assert code == 0 and f"  Not checked: {words}" in out


def test_an_added_length_rule_says_loom_never_stores_what_it_matches(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    preview = {"index": 0, "rule_id": "r_3", "kind": "min_length", "matches": 0}
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect()],
            knowledge_source_set_rules=[_rules_answer(previews=[preview], changed=True)],
        )
    )
    code, out, _ = _run(capsys, "rules", "add", "--min-length", "200", "--preview-sha256", HASH)
    assert code == 0
    assert (
        "Added rule r_3: Shorter than 200 characters. It matches no stored transcript; Loom never "
        "stores one it matches." in out
    )


def test_an_unknown_document_prints_the_servers_message(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    message = "add[0]: no document 'https://drive.google.com/file/d/1AbC/view' in 'legal'"
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect()],
            knowledge_source_set_rules=[
                (
                    422,
                    {
                        "detail": {
                            "code": "BAD_CONFIG",
                            "message": message,
                            "reason": "unknown_document",
                        }
                    },
                )
            ],
        )
    )
    code, _, err = _run(
        capsys,
        "rules",
        "add",
        "--document",
        "https://drive.google.com/file/d/1AbC/view",
        "--dry-run",
    )
    assert code == 1 and message in err


def test_rules_add_with_matches_prints_the_cancel_command(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    change = {"id": "pc_31", "documents": 2, "deletes_at": "2026-12-13T15:05:00Z", "cause": "rule"}
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect()],
            knowledge_source_set_rules=[
                _rules_answer(
                    previews=[{"index": 0, "rule_id": "r_14", "matches": 2}],
                    pending_changes=[change],
                    changed=True,
                )
            ],
        )
    )
    code, out, _ = _run(
        capsys,
        "rules",
        "add",
        "--title-contains",
        "[privileged]",
        "--confirm",
        NAME,
        "--preview-sha256",
        HASH,
    )
    assert code == 0 and "Added rule r_14." in out
    (stop,) = [ln for ln in out.splitlines() if "To stop the deletion:" in ln]
    assert (
        "loom sources rules cancel --namespace legal --name board-calls --cancel-pending pc_31"
        in stop
    )


def test_rules_remove_off_a_terminal_without_confirm_prints_the_refusal(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_rules=[_refused(422, "CONFIRM_REQUIRED")],
        )
    )
    code, _, err = _run(capsys, "rules", "remove", "--rule", "r_14")
    assert code == 1 and "CONFIRM_REQUIRED" in err and "--dry-run" in err
    assert _rules_sent(server) == [{"name": NAME, "remove": ["r_14"]}]


def test_rules_remove_at_a_terminal_asks_and_a_mismatch_sends_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect(), _inspect()],
            knowledge_source_set_rules=[
                _rules_answer(returns_now=3, returns_now_exact=True),
                _rules_answer(removed="The rule is removed.", changed=True),
                _rules_answer(returns_now=3, returns_now_exact=True),
            ],
        )
    )
    terminal(monkeypatch, NAME)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    code, out, _ = _run(capsys, "rules", "remove", "--rule", "r_14")
    assert code == 0 and "The rule is removed." in out
    assert "3 that Zoom still lists (last 30 days) come back" in out
    assert _rules_sent(server)[-1] == {"name": NAME, "remove": ["r_14"], "confirm": NAME}
    terminal(monkeypatch, "wrong-name")
    code, out, _ = _run(capsys, "rules", "remove", "--rule", "r_14")
    assert code == 1 and len(server.sent(RULES)) == 3  # the dry run alone


@pytest.mark.parametrize(
    ("n", "exact", "line"),
    [
        (1, True, "1 that Drive still has comes back at the next sync."),
        (3, False, "at least 3 that Drive still has come back at the next sync."),
    ],
)
def test_what_a_removal_brings_back_agrees_with_its_count(n: int, exact: bool, line: str) -> None:
    answer = {"returns_now": n, "returns_now_exact": exact}
    assert cli_source_rules.returns_line(answer, "gdrive") == line


def test_rules_cancel_sends_cancel_pending_alone(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_rules=[
                _rules_answer(removed="The rule is removed, and nothing is deleted.", changed=True),
                _refused(422, "VALIDATION_ERROR", reason="retention_change"),
            ]
        )
    )
    code, out, _ = _run(capsys, "rules", "cancel", "--cancel-pending", "pc_31")
    assert code == 0 and "nothing is deleted" in out
    assert _rules_sent(server) == [{"name": NAME, "cancel_pending": "pc_31"}]
    code, _, err = _run(capsys, "rules", "cancel", "--cancel-pending", "pc_7")
    assert code == 1
    (stop,) = [ln for ln in err.splitlines() if "To stop that deletion:" in ln]
    assert (
        "loom sources retention --namespace legal --name board-calls --cancel-pending pc_7" in stop
    )


def test_rules_list_prints_an_admins_rules_or_a_viewers_counts(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    rule = {
        "rule_id": "r_14",
        "kind": "title_contains",
        "value": {"text": "[privileged]"},
        "removed": 2,
        "pending_change": "pc_31",
    }
    wired(
        ScriptedServer(
            knowledge_source_inspect=[
                _inspect(rules=[rule]),
                _inspect(rule_counts={"title_contains": 2, "document": 1}),
            ]
        )
    )
    out = _run(capsys, "rules", "list")[1]
    assert (
        out.strip()
        == "r_14  title_contains  Title contains '[privileged]'  removed 2  pending pc_31"
    )
    out = _run(capsys, "rules", "list")[1]
    assert out.strip() == "3 exclusion rules (document 1, title_contains 2)"


def test_rules_on_a_server_without_the_op_say_it_is_not_supported(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(knowledge_source_inspect=[_inspect()]))
    code, _, err = _run(capsys, "rules", "add", "--title-contains", "abc", "--dry-run")
    assert code == 1 and RULES in err


def test_show_lists_every_exclusion_and_rule_with_its_undo(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    exclusion = {"source_uri": "https://zoom.us/rec/1", "document_id": "d1", "title": "Board prep"}
    rules = [
        {
            "rule_id": "r_14",
            "kind": "title_contains",
            "value": {"text": "[privileged]"},
            "removed": 2,
        },
        {"rule_id": "r_15", "kind": "document", "value": {"address": "zoom://x"}, "note": "Old"},
    ]
    wired(
        ScriptedServer(
            knowledge_source_inspect=[
                _inspect(exclusions=[exclusion], rules=rules),
                _inspect(exclusions=[exclusion], rule_counts={"title_contains": 2, "document": 1}),
                _inspect(),
            ]
        )
    )
    out = _run(capsys, "show")[1]
    block = out[out.index("Excluded (3):") :].splitlines()
    assert block[1] == "  Board prep · restorable"
    assert "loom knowledge source exclude --namespace legal --name board-calls" in block[2]
    assert "--remove" in block[2]
    assert block[3] == "  Rule r_14 · Title contains '[privileged]' · 2 deleted for good"
    assert "loom sources rules remove --namespace legal --name board-calls --rule r_14" in block[4]
    assert block[5] == "  Rule r_15 · Old · deleted for good"
    viewer = _run(capsys, "show")[1]
    assert "  3 exclusion rules" in viewer and "rules remove" not in viewer
    assert "Excluded: none" in _run(capsys, "show")[1]


# ---- the opt-out reaction ----

BOARD = "board"
NOTICE = "Loom now reads the public messages of this channel."
OPTOUT_APPLY = "loom sources optout-reaction --name board --reaction no_entry_sign --confirm board"


def _optout(
    capsys: pytest.CaptureFixture[str], *args: str, name: str = BOARD
) -> tuple[int, str, str]:
    code = cli.main(["sources", "optout-reaction", "--name", name, *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _slack(notice: str = NOTICE, **over: Any) -> dict[str, Any]:
    return {"name": BOARD, "kind": "slack", "notice": notice, **over}


def _optout_sent(server: ScriptedServer) -> list[dict[str, Any]]:
    keep = {"name", "optout_reaction", "confirm"}
    return [{k: v for k, v in b.items() if k in keep} for b in server.sent(UPDATE)]


def _optout_required() -> tuple[int, dict[str, Any]]:
    return (
        422,
        {
            "detail": {
                "code": "CONFIRM_REQUIRED",
                "message": "Setting an opt-out reaction removes … This source holds 1,234 documents.",
                "documents": 1234,
            }
        },
    )


def test_a_confirmed_reaction_reads_the_notice_first_and_prints_a_changed_one(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = NOTICE + " To exclude a thread from Loom, add the :no_entry_sign: reaction."
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_slack(), _slack()],
            knowledge_source_update=[_slack(changed), _slack()],
        )
    )
    code, out, _ = _optout(capsys, "--reaction", "no_entry_sign", "--confirm", BOARD)
    assert code == 0
    assert [b.get("details") for b in server.sent(INSPECT)] == [True]
    assert _optout_sent(server) == [
        {"name": BOARD, "optout_reaction": "no_entry_sign", "confirm": BOARD}
    ]
    assert out.splitlines() == [
        "Set the opt-out reaction of board.",
        "The notice changed. Post the new text in each channel:",
        changed,
    ]
    code, out, _ = _optout(capsys, "--reaction", "no_entry_sign")
    assert code == 0 and out.splitlines() == ["Set the opt-out reaction of board."]


def test_clearing_the_reaction_sends_no_confirm(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(knowledge_source_inspect=[_slack()], knowledge_source_update=[_slack()])
    )
    code, out, _ = _optout(capsys, "--clear")
    assert code == 0 and _optout_sent(server) == [{"name": BOARD, "optout_reaction": ""}]
    assert out.startswith("Cleared the opt-out reaction of board. Removals waiting on a legal")


@pytest.mark.parametrize(
    "args",
    [["--reaction", "x", "--clear"], [], ["--clear", "--confirm", BOARD]],
    ids=["both", "neither", "clear-confirm"],
)
def test_optout_flags_that_do_not_go_together_exit_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    server = wired(ScriptedServer())
    try:
        code = _optout(capsys, *args)[0]
    except SystemExit as e:
        code = int(e.code or 0)
    assert code == 2 and server.sent(UPDATE) == [] and server.sent(INSPECT) == []


def test_a_new_reaction_off_a_terminal_prints_the_message_and_the_command(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_slack(), _slack()],
            knowledge_source_update=[_optout_required(), _optout_required()],
        )
    )
    code, out, err = _optout(capsys, "--reaction", "no_entry_sign")
    assert code == 1 and out == ""
    assert "1,234 documents" in err.splitlines()[0]
    assert err.splitlines()[1:] == ["Nothing was changed. Set it with:", f"  {OPTOUT_APPLY}"]
    assert len(server.sent(UPDATE)) == 1
    code, _, err = _optout(capsys, "--reaction", "no_entry_sign", "--confirm", "wrong")
    assert code == 1 and err.splitlines()[-1] == f"  {OPTOUT_APPLY}" and "wrong" not in err


def test_a_new_reaction_at_a_terminal_asks_for_the_name(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_slack()],
            knowledge_source_update=[_optout_required(), _slack()],
        )
    )
    shown = _at_terminal(monkeypatch, " board ")
    code, out, _ = _optout(capsys, "--reaction", "no_entry_sign")
    assert code == 0 and shown == ["Type board to set it: "]
    assert _optout_sent(server)[-1] == {
        "name": BOARD,
        "optout_reaction": "no_entry_sign",
        "confirm": "board",
    }
    assert out.startswith("Set the opt-out reaction of board.")


@pytest.mark.parametrize("typed", ["other", "", None], ids=["other", "empty", "end-of-input"])
def test_a_name_typed_wrong_at_a_terminal_changes_nothing_with_one_request(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    typed: str | None,
) -> None:
    """Fails when a wrong, empty or missing answer is sent to the server, or is worded
    otherwise than the design's line."""
    server = wired(
        ScriptedServer(
            knowledge_source_inspect=[_slack()], knowledge_source_update=[_optout_required()]
        )
    )
    _at_terminal(monkeypatch, *([] if typed is None else [typed]))
    if typed is None:

        def end_of_input(prompt: str = "") -> str:
            raise EOFError

        monkeypatch.setattr("builtins.input", end_of_input)
    code, out, err = _optout(capsys, "--reaction", "no_entry_sign", "--confirm", "wrong")
    assert code == 1 and out == ""
    assert err.splitlines()[-1] == "Nothing was changed."
    assert len(server.sent(UPDATE)) == 1


def test_the_apply_command_quotes_a_value_with_a_space(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_slack()], knowledge_source_update=[_optout_required()]
        )
    )
    _, _, err = _optout(capsys, "--reaction", "no entry", "--namespace", "eng")
    assert err.splitlines()[-1] == (
        "  loom sources optout-reaction --namespace eng --name board --reaction 'no entry' "
        "--confirm board"
    )


def test_an_older_server_or_a_refusal_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    ignored = _slack(ignored_args=["optout_reaction", "confirm"])
    wired(ScriptedServer(knowledge_source_inspect=[_slack()], knowledge_source_update=[ignored]))
    code, out, err = _optout(capsys, "--reaction", "no_entry_sign", "--confirm", BOARD)
    assert code == 1 and out == ""
    assert err.strip() == (
        "loom sources: not applied by this server: optout_reaction; try again after the upgrade"
    )
    scope = _refused(422, "BAD_CONFIG", reason="scope_missing")
    scope[1]["detail"]["message"] = "optout_reaction: the token lacks reactions:read"
    wired(ScriptedServer(knowledge_source_inspect=[_slack()], knowledge_source_update=[scope]))
    code, _, err = _optout(capsys, "--reaction", "no_entry_sign", "--confirm", BOARD)
    assert code == 1
    assert (
        err.strip() == "loom sources: BAD_CONFIG: optout_reaction: the token lacks reactions:read"
    )


def test_show_prints_the_opt_out_row_and_its_undo_to_an_admin(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = [{"rule_id": "r_1", "kind": "title_contains", "value": {"text": "salary"}}]
    wired(
        ScriptedServer(
            knowledge_source_inspect=[
                _inspect(kind="slack", optout_reaction="no_entry_sign", rules=rules),
                _inspect(kind="slack", optout_reaction="no_entry_sign"),
                _inspect(kind="slack", optout_reaction=""),
            ]
        )
    )
    out = _run(capsys, "show")[1]
    block = out[out.index("Excluded (2):") :].splitlines()
    assert block[3] == "  Threads with the :no_entry_sign: reaction"
    assert block[4] == (
        "    undo: loom sources optout-reaction --namespace legal --name board-calls --clear "
        "--org acme"
    )
    viewer = _run(capsys, "show")[1]
    assert "  Threads with the :no_entry_sign: reaction" in viewer and "--clear" not in viewer
    assert "Excluded: none" in _run(capsys, "show")[1]


def test_json_prints_the_update_answer_on_stdout(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(knowledge_source_inspect=[_slack()], knowledge_source_update=[_slack()]))
    code, out, err = _optout(capsys, "--clear", "--json")
    assert code == 0 and json.loads(out)["name"] == BOARD
    assert err.startswith("Cleared the opt-out reaction of board.")


def test_an_email_rule_the_token_cannot_check_prints_the_missing_scope(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    message = (
        "This source cannot check people by email address: its Slack app lacks the "
        "users:read.email scope. Add the scope, reinstall the app, then rotate the credential."
    )
    refused = _refused(422, "RULE_UNCHECKABLE", missing_scope="users:read.email")
    refused[1]["detail"]["message"] = message
    wired(
        ScriptedServer(
            knowledge_source_inspect=[_inspect(kind="slack")],
            knowledge_source_set_rules=[refused],
        )
    )
    code, _, err = _run(capsys, "rules", "add", "--email", "ana@acme.com", "--dry-run")
    assert code == 1 and "users:read.email" in err


# ---- the Zoom check and follow-the-store ----


def _body_keys(sent: dict[str, Any]) -> set[str]:
    """The keys of a body the command chose: not the identity every call carries."""
    return set(sent) - {"org", "namespace", "agent", "user_id", "session_id", "run_id"}


def _check(state: str, **over: Any) -> dict[str, Any]:
    return {
        "state": state,
        "checked": 512,
        "total": 1030,
        "missing_at_store": 412,
        "started_at": "2026-12-12T10:00:00Z",
        "finished_at": "2026-12-13T09:00:00Z" if state in ("done", "stale") else None,
        "usable_until": "2026-12-20T09:00:00Z" if state in ("done", "stale") else None,
        "error": "",
        **over,
    }


@pytest.mark.parametrize(
    "flags",
    [
        ("--check-store", "--retention-days", "30"),
        ("--check-store", "--follow-store"),
        ("--check-store", "--dry-run"),
        ("--cancel-pending", "pc_31", "--check-store"),
        ("--cancel-pending", "pc_31", "--no-follow-store"),
    ],
)
def test_the_store_flags_that_do_not_go_together_exit_2_with_no_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    server = wired(ScriptedServer())
    code, _, err = _run(capsys, "retention", *flags)
    assert code == 2 and err and not server.bodies


def test_follow_store_and_no_follow_store_are_refused_by_the_parser(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer())
    with pytest.raises(SystemExit) as e:
        _run(capsys, "retention", "--follow-store", "--no-follow-store")
    assert e.value.code == 2 and not server.bodies


def test_check_store_sends_the_start_alone_and_prints_the_state(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    running = _check("running", checked=0)
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True, store_check=running)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--check-store")
    assert code == 0
    (sent,) = server.sent(SET)
    assert {k: v for k, v in sent.items() if k in _body_keys(sent)} == {
        "name": NAME,
        "start_store_check": True,
    }
    assert "Checking Zoom: 0 of 1,030 transcripts." in out


def test_a_follow_store_dry_run_prints_the_apply_command_with_the_switch(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    done = _check("done")
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[
                _answer(store_check=done, would_delete=_would(412) | {"store_check": done})
            ],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--follow-store", "--dry-run")
    assert code == 0 and server.sent(SET)[0]["follow_store"] is True
    assert "Zoom no longer has 412 of 1,030 transcripts." in out
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert _retention_body(apply) == {
        "name": NAME,
        "follow_store": True,
        "confirm": NAME,
        "preview_sha256": HASH,
    }


def test_a_follow_store_confirm_that_opens_a_change_names_what_it_deletes(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    change = {
        "id": "pc_32",
        "cause": "store_check",
        "by_type": {"meeting_transcript": 1},
        "deletes_at": "2026-12-13T15:05:00Z",
    }
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True, pending_change=change)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(
        capsys, "retention", "--follow-store", "--confirm", NAME, "--preview-sha256", HASH
    )
    assert code == 0 and "Retention change" not in out
    assert out.splitlines()[0] == (
        "Change pc_32 turns on deleting transcripts Zoom deleted: "
        "1 meeting transcript will be deleted at 2026-12-13 15:05 UTC."
    )
    assert "--cancel-pending pc_32" in out


def test_a_follow_store_dry_run_with_no_check_prints_the_command_that_starts_one(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(store_check=_check("none", checked=0))],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--follow-store", "--dry-run")
    assert code == 0
    start = out.splitlines()[-1].removeprefix("Start one with: ")
    assert _retention_body(start) == {"name": NAME, "start_store_check": True}


def test_store_check_required_prints_the_command_that_starts_one(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = _refused(
        409,
        "PRECONDITION_FAILED",
        reason="store_check_required",
        store_check=_check("none", checked=0),
    )
    wired(ScriptedServer(knowledge_source_set_retention=[refused]))
    code, _, err = _run(capsys, "retention", "--follow-store", "--confirm", NAME)
    assert code == 1
    assert err.strip() == (
        "Loom needs a finished Zoom check first. Start one with: "
        "loom sources retention --namespace legal --name board-calls --check-store --org acme"
    )


def test_no_follow_store_prints_what_it_keeps(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(changed=True, follow_store=False)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--no-follow-store")
    assert code == 0 and server.sent(SET)[0]["follow_store"] is False
    assert "board-calls keeps transcripts Zoom deleted." in out


@pytest.mark.parametrize("following", [True, False], ids=["following", "not-following"])
def test_a_no_follow_store_dry_run_says_what_it_keeps_and_deletes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], following: bool
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_source_set_retention=[_answer(follow_store=following)],
            knowledge_source_inspect=[_inspect()],
        )
    )
    code, out, _ = _run(capsys, "retention", "--no-follow-store", "--dry-run")
    sent = server.sent(SET)[0]
    assert code == 0 and sent["follow_store"] is False and sent["dry_run"] is True
    assert "Retention of" not in out
    if not following:
        assert (
            out.strip() == "board-calls keeps transcripts Zoom deleted already; nothing to change."
        )
        return
    assert out.splitlines()[0] == (
        "board-calls would keep transcripts Zoom deleted; turning this off deletes nothing."
    )
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    assert _retention_body(apply) == {"name": NAME, "follow_store": False}


@pytest.mark.parametrize(
    ("following", "check", "line"),
    [
        (False, _check("running"), "Checking Zoom: 512 of 1,030 transcripts."),
        (
            False,
            _check("done"),
            "Zoom check finished: Zoom no longer has 412 of 1,030 transcripts. Turn on "
            "deletion from this check until 2026-12-20: loom sources retention --namespace "
            "legal --name board-calls --follow-store --dry-run --org acme",
        ),
        (
            False,
            _check("failed", error="Zoom refused the credential: rotate it."),
            "Zoom check stopped: Zoom refused the credential: rotate it. Check again: loom "
            "sources retention --namespace legal --name board-calls --check-store --org acme",
        ),
        (
            False,
            _check("stale"),
            "The Zoom check is older than 7 days. Check again: loom sources retention "
            "--namespace legal --name board-calls --check-store --org acme",
        ),
        (True, _check("done"), None),
        (True, _check("failed", error="Zoom refused the credential: rotate it."), None),
        (True, _check("stale"), None),
    ],
    ids=["running", "done", "failed", "stale", "following", "following-failed", "following-stale"],
)
def test_show_prints_the_switch_and_the_store_check(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    following: bool,
    check: dict[str, Any],
    line: str | None,
) -> None:
    view = _inspect(retention_days=0, retention_scope="all", follow_store=following)
    wired(ScriptedServer(knowledge_source_inspect=[view | {"store_check": check}]))
    code, out, _ = _run(capsys, "show")
    lines = out.splitlines()
    assert code == 0
    assert f"Delete transcripts Zoom has deleted: {'on' if following else 'off'}." in lines
    kept = "while Zoom has them" if following else "until someone deletes them in Loom"
    assert any(kept in x for x in lines), lines
    if line is None:
        assert not any("Zoom check" in x or "--check-store" in x for x in lines)
    else:
        assert line in lines
