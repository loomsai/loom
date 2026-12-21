"""`loom ingest-transcript` over the sessions on this machine: a dry run unless --apply,
the lines a person reads, source times, the batch id and `--undo`, the turns a person
kept off the record (by the plugin's span record, its switch lines and the run ledgers
of both namespaces), the status line, and that no tool's store changes."""

from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from server.cli import _client, _ingest_http, _ingest_sessions, shell
from server.cli._apply import APPLY_HINT
from server.cli._ingest_http import ledger_mark, ledger_reader
from server.cli._ingest_off_record import (
    LEDGER_ONLY,
    LEDGER_UNNAMED,
    NOT_DURABLE,
    LedgerMark,
    LedgerUnread,
    ledger_scope,
)
from server.cli._ingest_sessions import (
    BATCH_RE,
    StatusLine,
    import_target,
    ingest_mode,
    prepare_args,
    recording_off_line,
    undo_line,
)
from server.cli._transcript_exports import ExportTurn
from server.cli._transcripts import opencode
from server.cli._transcripts.model import SessionInfo, format_bytes
from server.cli._transcripts.sqlite_read import StoreTooLarge, read_store
from server.cli.client_state import offhold_path, rest_key
from server.cli.dispatch import dry_run_hint
from tests.unit.cli_commands import session_of
from tests.unit.cli_notes import NOTED, carrying, in_calls, run_notes_of
from tests.unit.login_session import bearer_server, empty_home, jwt, refreshes, sign_in
from tests.unit.transcript_fakes import Resp, Server, http_error
from tests.unit.transcript_source_fixtures import (
    clean_client_env,
    copilot_events,
    cursor_agent_messages,
    cursor_composer,
    gemini_messages,
    ms,
    oc_session,
    times,
    vscode_requests,
    vscode_state,
    vscode_user,
    write_claude_session,
    write_codex_session,
    write_copilot_cli_events,
    write_cursor_agent_store,
    write_cursor_state_db,
    write_gemini_json,
    write_gemini_registry,
    write_opencode_db,
    write_session_record,
    write_vscode_json,
    write_vscode_jsonl,
    write_vscode_workspace,
)

TOKEN = "tok-12345678"
APPLY = ("--namespace", "n", "--token", TOKEN, "--apply")
LISTED = ("--namespace", "n", "--token", TOKEN)
# The same, with the memory extraction of the turns written.
EXTRACT = ("--extract", *APPLY)
EXTRACT_LISTED = ("--extract", *LISTED)
TURNS = [("user", "hello"), ("assistant", "hi there")]
UNDO = "imp_0123456789abcdef"
# What a run ends with on standard error when one extraction answer named `source_class`
# as not applied.
CLASS_NOT_APPLIED = in_calls("not applied by the server: source_class", 1).strip()


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # A session file a test writes changed a moment ago: none is left out as still being
    # written unless a test says so.
    monkeypatch.setattr(_ingest_sessions, "STILL_WRITTEN_FOR", timedelta(0))
    return clean_client_env(monkeypatch, tmp_path)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch, home: Path, sleeps: list[float]) -> Server:
    server = Server()
    monkeypatch.setattr(_client, "open_request", server.urlopen)
    return server


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    shell._add_shell_client_parsers(sub)
    return parser.parse_args(["ingest-transcript", *argv])


def _args(*argv: str) -> argparse.Namespace:
    return _parse("--server-url", "http://x", "--org", "o", *argv)


def _printed(line: str, *more: str) -> argparse.Namespace:
    """The command an `undo:` line prints, as a shell parses it: none of `_args`' flags."""
    return _parse(*shlex.split(line)[3:], *more)


def _run(*argv: str) -> int:
    args = _args(*argv)
    return int(args.func(args))


def _out(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return capsys.readouterr().out.splitlines()


def _summary(out: list[str]) -> str:
    """A dry run's `would import` line."""
    [line] = [x for x in out if x.startswith("would import ")]
    return line


def _imported(srv: Server) -> list[tuple[str, str]]:
    return [(b["role"], b["content"]) for b in srv.posted("conversation.import")]


def _day(dt: datetime) -> str:
    return dt.astimezone(UTC).date().isoformat()


def _no_network(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("nothing is sent")


# ---- modes and dry runs ------------------------------------------------------------------


def test_session_modes_are_dry_runs_without_apply(
    monkeypatch: pytest.MonkeyPatch, home: Path, tmp_path: Path, srv: Server
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    write_claude_session(home, "c1", TURNS, cwd=str(app))
    for argv in (
        ("--project", str(app)),
        ("--discover",),
        ("--client", "claude-code"),
        (),
    ):
        args = _args(*LISTED, *argv)
        assert args.dry_run is None
        assert args.func(args) == 0
        assert args.dry_run is True and args.apply_gated is True
        assert dry_run_hint(args, 0) == APPLY_HINT
    assert srv.posted("conversation.import") == srv.posted("conversation.append") == []


def test_file_mode_still_writes_without_apply(home: Path, tmp_path: Path, srv: Server) -> None:
    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))
    args = _args("--file", str(src), "--namespace", "n", "--token", TOKEN)
    assert args.func(args) == 0
    assert args.dry_run is False and dry_run_hint(args, 0) is None
    assert len(srv.posted("conversation.append")) == 1


def test_file_dry_run_prints_no_apply_hint(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_client, "open_request", _no_network)
    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))
    args = _args("--file", str(src), "--namespace", "n", "--dry-run")
    assert args.func(args) == 0
    assert args.dry_run is True and dry_run_hint(args, 0) is None


def test_no_apply_hint_when_apply_would_write_nothing(home: Path, srv: Server) -> None:
    """Fails when a dry run tells the person to re-run with --apply although --apply
    would write nothing either."""

    def hint(*argv: str) -> str | None:
        args = _args(*argv)
        assert args.func(args) == 0
        return dry_run_hint(args, 0)

    assert hint("--discover", *LISTED) is None  # no sessions found
    write_claude_session(home, "s1", TURNS, start=datetime.now(UTC) - timedelta(days=40))
    assert hint("--discover", "--retention-days", "30", *LISTED) is None  # 0 turns listed
    assert hint("--discover", *LISTED) == APPLY_HINT
    srv.recording = False
    assert hint("--discover", *LISTED) is None
    srv.undo_answers = [(200, {}, {"turns_removed": 0, "threads": 0, "more": False})]
    assert hint("--undo", UNDO, *LISTED) is None
    assert srv.posted("conversation.import") == []


def test_apply_help_names_the_file_default() -> None:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    shell._add_shell_client_parsers(sub)
    ingest = sub.choices["ingest-transcript"]
    helps = {a.option_strings[0]: a.help or "" for a in ingest._actions if a.option_strings}
    assert "--file" in helps["--apply"] and "default: a dry run" in helps["--apply"]
    assert "--file" in helps["--dry-run"] and "the default" in helps["--dry-run"]


def test_client_flag_narrows_discovery(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "c1", TURNS)
    write_codex_session(home, "x1", TURNS)
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(TURNS))
    assert _run("--discover", "--client", "gemini", "--client", "codex") == 0
    listed = [line.split()[0] for line in _out(capsys) if line.startswith("  ")]
    assert sorted(listed) == ["codex", "gemini"]


def test_a_skipped_file_name_is_shown_with_bidi_controls_escaped(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file a scan cannot read is named on standard error, and a bidi control in its
    name could make that line read as another path."""
    bad = home / ".gemini" / "tmp" / "app" / "chats" / "session-x\u202enosj.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{")
    assert _run("--discover", "--client", "gemini", *LISTED) == 0
    shown = str(bad).replace("\u202e", r"\u202e")
    assert f"skipped {shown}: cannot read: JSONDecodeError" in capsys.readouterr().err


def test_a_store_path_in_a_copying_or_session_skipped_line_has_bidi_controls_escaped(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The `copying <path>` line for a store the app holds, and the reason a session is
    skipped when its store cannot be copied, name the store's path."""
    db = home / ".local" / "share" / "opencode" / "opencode-\u202ebd.db"
    write_opencode_db(db, v2=[oc_session("s1", TURNS)])
    (db.parent / f"{db.name}-journal").write_bytes(b"")  # the app holds it: a copy is read

    def too_large_for_turns(path: Path, read: Any, **kw: Any) -> Any:
        if read is opencode._read_sessions:
            return read_store(path, read, **kw)
        raise StoreTooLarge(path, 5 << 30)

    monkeypatch.setattr(opencode, "read_store", too_large_for_turns)
    shown = str(db).replace("\u202e", r"\u202e")
    assert _run("--discover", "--client", "opencode", *LISTED) == 0
    got = capsys.readouterr()
    assert f"copying {shown} (" in got.err
    assert f"(skipped: opencode holds {shown} and it is " in got.out
    assert _run("--discover", "--client", "opencode", *APPLY) == 0
    assert f"opencode s1: skipped: opencode holds {shown} and it is " in capsys.readouterr().out
    assert srv.posted("conversation.import") == []


def test_client_flag_with_file_is_refused(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_client, "open_request", _no_network)
    src = tmp_path / "chat.json"
    src.write_text("[]")
    assert _run("--file", str(src), "--client", "gemini", "--namespace", "n") == 2
    err = capsys.readouterr().err
    assert "--file names one file; --project, --client and --discover find sessions" in err


def test_dry_run_lists_sessions_per_project_with_size_date_and_target(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    c1 = write_claude_session(home, "c1", TURNS, start=now - timedelta(hours=3))
    root = home / ".gemini"
    write_gemini_registry(root, "app", "/work/app")
    g1 = write_gemini_json(root, "app", "g1", gemini_messages(TURNS, now - timedelta(hours=2)))
    x1 = write_codex_session(home, "x1", TURNS, cwd="/work/lib", start=now - timedelta(hours=1))
    assert _run("--discover", *LISTED) == 0
    # Each line is dated by its session's last turn: the codex session's third record.
    x1_day = _day(now - timedelta(hours=1, seconds=-2))
    g1_day = _day(now - timedelta(hours=2, seconds=-1))
    c1_day = _day(now - timedelta(hours=3, seconds=-1))
    assert _out(capsys) == [
        "target: namespace n: your own namespace: only you read these sessions",
        "off-the-record marks: run ledgers of n and coding (where the coding-agent plugin records)",
        "/work/lib  (1 sessions)",
        f"  codex  x1  {x1_day}  2 turns  {format_bytes(x1.stat().st_size)}",
        "/work/app  (2 sessions)",
        f"  gemini  g1  {g1_day}  2 turns  {format_bytes(g1.stat().st_size)}",
        f"  claude-code  c1  {c1_day}  2 turns  {format_bytes(c1.stat().st_size)}",
        "would import 3 session(s) (6 turns; 0 kept off the record; 0 skipped; 0 past "
        "retention) into n",
        "would queue no extraction: --extract has the server extract memories from the 2 "
        "claude-code, codex session(s) (memory.set_from_messages, which calls the server's "
        "model); a later run does not extract the turns this one stores",
    ]


def test_who_reads_own_namespace(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "c1", TURNS)
    assert _run("--discover", *LISTED) == 0
    assert (
        _out(capsys)[0] == "target: namespace n: your own namespace: only you read these sessions"
    )
    assert srv.posted("grants.list") == []


@pytest.mark.parametrize("truncated", [False, True])
def test_who_reads_shared_namespace_counts_grants(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], truncated: bool
) -> None:
    srv.own = False
    srv.grants = [
        {"subject": "a@x", "role": "admin"},
        {"subject": "b@x", "role": "writer"},
        {"subject": "c@x", "role": "reader", "status": "revoked"},
    ]
    srv.grants_truncated = truncated
    write_claude_session(home, "c1", TURNS)
    assert _run("--discover", *LISTED) == 0
    count = "500 or more" if truncated else "2"
    assert _out(capsys)[0] == (
        f"target: namespace n: {count} people and agents with access read every imported session"
    )
    assert srv.posted("grants.list") == [{"org": "o", "namespace": "n", "limit": 500}]


def test_who_reads_failure_is_reported(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    srv.own = False
    srv.grants = None
    write_claude_session(home, "c1", TURNS)
    assert _run("--discover", *LISTED) == 0
    assert _out(capsys)[0] == "target: namespace n: who reads n could not be read"
    monkeypatch.setattr(_client, "open_request", _no_network)
    assert _run("--discover", "--namespace", "n") == 0
    assert _out(capsys)[0] == "target: namespace n: who reads n is not checked without a token"


def test_default_project_is_the_checkout_root_and_matches_subdirectories(
    home: Path,
    tmp_path: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    write_claude_session(home, "root", TURNS, cwd=str(repo))
    write_codex_session(home, "sub", TURNS, cwd=str(repo / "sub"))
    write_claude_session(home, "sibling", TURNS, cwd=str(tmp_path / "repo-2"))
    monkeypatch.chdir(repo / "sub")
    assert _run() == 0
    out = _out(capsys)
    assert out[0] == (
        f"importing sessions of {repo} (--project chooses another, --discover lists every project)"
    )
    listed = sorted(line.split()[1] for line in out if line.startswith("  "))
    assert listed == ["root", "sub"]


def test_default_project_leaves_out_a_remote_window(
    home: Path,
    tmp_path: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A VS Code session of a Remote-SSH window is no session of the local checkout."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    user = vscode_user(home)
    write_vscode_workspace(user, "local", folder=repo.as_uri())
    write_vscode_json(user, "local", "here", vscode_requests(TURNS))
    write_vscode_workspace(user, "remote", folder="vscode-remote://ssh-remote%2Bbox/srv/app")
    write_vscode_json(user, "remote", "there", vscode_requests(TURNS))
    monkeypatch.chdir(repo)
    assert _run(*LISTED) == 0
    assert [line.split()[1] for line in _out(capsys) if line.startswith("  ")] == ["here"]
    assert _run(*APPLY) == 0
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"here"}


def test_default_project_without_git_is_cwd(
    home: Path,
    tmp_path: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = tmp_path / "plain"
    (plain / "deeper").mkdir(parents=True)
    write_claude_session(home, "here", TURNS, cwd=str(plain / "deeper"))
    write_claude_session(home, "above", TURNS, cwd=str(tmp_path))
    monkeypatch.chdir(plain)
    assert _run() == 0
    out = _out(capsys)
    assert out[0].startswith(f"importing sessions of {plain} (")
    assert [line.split()[1] for line in out if line.startswith("  ")] == ["here"]
    monkeypatch.chdir(tmp_path / "home")
    assert _run() == 3
    err = capsys.readouterr().err
    assert f"ERROR: no sessions matched {tmp_path / 'home'} (clients: claude-code, codex" in err


def test_since_and_until_filter_sessions(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for sid, day in (("early", 1), ("middle", 5), ("late", 9)):
        write_claude_session(home, sid, TURNS, start=datetime(2026, 11, day, 10, tzinfo=UTC))

    def listed(*argv: str) -> list[str]:
        assert _run("--discover", *argv) == 0
        return [line.split()[1] for line in _out(capsys) if line.startswith("  ")]

    assert listed("--since", "2026-11-05") == ["late", "middle"]
    assert listed("--until", "2026-11-05") == ["middle", "early"]
    assert listed("--since", "2026-11-02", "--until", "2026-11-08") == ["middle"]


def test_apply_prints_progress_per_session(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session's progress line is missing or when --apply takes the newest
    session first: the extraction queue replays calls in the order they were queued, so
    an older statement extracted after a newer one would be taken for the later one."""
    now = datetime.now(UTC)
    write_claude_session(home, "c1", TURNS, start=now - timedelta(hours=2))
    messages = gemini_messages([*TURNS, ("user", "more")], now - timedelta(hours=1))
    write_gemini_json(home / ".gemini", "app", "g1", messages)
    assert _run("--discover", *APPLY) == 0
    out = _out(capsys)
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert out[-5:] == [
        "importing 2 session(s) into n (0 past retention)",
        "[1/2] claude-code c1: 2 new, 0 already stored, 0 skipped",
        "[2/2] gemini g1: 3 new, 0 already stored, 0 skipped",
        "✓ imported 2 session(s) (5 new turns) into n",
        f"undo: loom ingest-transcript --undo {batch} --namespace n --server-url http://x --org o",
    ]


def test_every_written_turn_carries_the_batch_id(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "c1", TURNS)
    write_codex_session(home, "x1", TURNS)
    assert _run("--discover", *APPLY) == 0
    undo = _out(capsys)[-1]
    batch = undo.split()[4]
    assert BATCH_RE.match(batch)
    bodies = srv.posted("conversation.import")
    assert len(bodies) == 4
    assert {b["metadata"]["import_batch"] for b in bodies} == {batch}
    assert {b["metadata"]["source"] for b in bodies} == {"claude-code", "codex"}
    assert all(b["source_class"] == "imported" for b in bodies)
    assert _run("--discover", *APPLY) == 0  # a second run is a second batch
    assert _out(capsys)[-1].startswith("✓ imported 0 session(s)")
    second = {b["metadata"]["import_batch"] for b in srv.posted("conversation.import")[4:]}
    assert len(second) == 1 and second != {batch}


def test_discover_apply_imports_every_listed_project(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "a", TURNS, cwd="/work/a")
    write_claude_session(home, "b", TURNS, cwd="/work/b")
    write_opencode_db(
        home / ".local" / "share" / "opencode" / "opencode.db",
        v2=[oc_session("o", TURNS, directory="/work/c")],
    )
    assert _run("--discover", *APPLY) == 0
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"a", "b", "o"}
    assert "✓ imported 3 session(s) (6 new turns) into n" in _out(capsys)


def _interrupt(monkeypatch: pytest.MonkeyPatch, srv: Server, op: str, nth: int) -> None:
    """Ctrl-C while the `nth` request to `op` is being sent."""
    answer, sent = srv.urlopen, itertools.count(1)

    def urlopen(req: Any, timeout: float = 0) -> Any:
        if req.full_url.endswith(f"/{op}") and next(sent) == nth:
            raise KeyboardInterrupt
        return answer(req, timeout)

    monkeypatch.setattr(_client, "open_request", urlopen)


UNDO_LINE = re.compile(
    r"^undo: loom ingest-transcript --undo imp_[0-9a-f]{16} --namespace n "
    r"--server-url http://x --org o$"
)


@pytest.mark.parametrize(
    ("op", "nth", "written"),
    [
        ("conversation.import", 3, 2),  # the first post of the second session
        ("conversation.import", 2, 1),  # mid-session: what that session stored counts
        ("conversation.import", 1, 0),  # the post in flight may have been stored
        ("run.list", 1, None),  # no post sent yet: nothing to undo
    ],
)
def test_interrupt_prints_the_undo_line(
    home: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    op: str,
    nth: int,
    written: int | None,
) -> None:
    write_claude_session(home, "c1", TURNS, start=datetime.now(UTC) - timedelta(hours=2))
    write_claude_session(home, "c2", TURNS, start=datetime.now(UTC) - timedelta(hours=1))
    _interrupt(monkeypatch, srv, op, nth)
    assert _run("--discover", *APPLY) == 130
    out = _out(capsys)
    if written is None:
        assert out[-1] == "interrupted after 0 new turn(s)"
        assert not any(UNDO_LINE.match(line) for line in out)
        return
    assert out[-2] == f"interrupted after {written} new turn(s)" and UNDO_LINE.match(out[-1])
    batches = {b["metadata"]["import_batch"] for b in srv.posted("conversation.import")}
    assert batches <= {out[-1].split()[4]}


def _claude_zip(path: Path, conversations: int) -> Path:
    """A Claude account export of `conversations` two-turn conversations."""
    convs = [
        {
            "uuid": f"conv-{c}",
            "name": f"chat {c}",
            "created_at": "2025-02-10T10:00:00Z",
            "chat_messages": [
                {"uuid": f"c{c}-m{m}", "sender": sender, "text": f"{sender} {c}"}
                for m, sender in enumerate(("human", "assistant"))
            ],
        }
        for c in range(conversations)
    ]
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("conversations.json", json.dumps(convs))
    return path


def _md(home: Path, tmp_path: Path) -> tuple[Path, str]:
    src = tmp_path / "chat.md"
    src.write_text("# user\nhello\n# assistant\nhi there\n")
    return src, "conversation.append"


def _jsonl(home: Path, tmp_path: Path) -> tuple[Path, str]:
    return write_claude_session(home, "c1", TURNS), "conversation.import"


def _zip(home: Path, tmp_path: Path) -> tuple[Path, str]:
    return _claude_zip(tmp_path / "export.zip", 1), "conversation.import"


FILE = ("--namespace", "n", "--token", TOKEN, "--select", "all")


@pytest.mark.parametrize("write", [_md, _jsonl, _zip], ids=["md", "jsonl", "zip"])
def test_interrupting_a_file_import_prints_the_undo_line(
    home: Path,
    tmp_path: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write: Callable[[Path, Path], tuple[Path, str]],
) -> None:
    """Fails when Ctrl-C during a file import ends in a traceback: the turns it stored
    carry a batch id nobody was shown, so `--undo` cannot remove them."""
    src, op = write(home, tmp_path)
    _interrupt(monkeypatch, srv, op, 2)
    argv = FILE if src.suffix == ".zip" else FILE[:4]
    assert _run("--file", str(src), *argv) == 130
    out = _out(capsys)
    batch = srv.calls[0]["metadata"]["import_batch"]
    assert out[-2:] == [
        "interrupted after 1 new turn(s)",
        f"undo: loom ingest-transcript --undo {batch} --namespace n --server-url http://x --org o",
    ]


@pytest.mark.parametrize("mode", ["zip", "sessions"])
def test_the_throttle_counts_posts_across_threads(
    home: Path, tmp_path: Path, srv: Server, sleeps: list[float], mode: str
) -> None:
    """Fails when the pause after every 30th post restarts with each thread: an import of
    many short conversations would never pause and drain the namespace's write bucket."""
    if mode == "zip":
        assert _run("--file", str(_claude_zip(tmp_path / "export.zip", 16)), *FILE) == 0
    else:
        for i in range(16):
            write_codex_session(home, f"x{i}", TURNS)
        assert _run("--discover", *APPLY) == 0
    assert len(srv.calls) == 32 and sleeps == [0.5]


# ---- source times and duplicates --------------------------------------------------------


def _claude(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_claude_session(home, "s1", turns, start=start)
    return times(len(turns), start)


def _codex(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_codex_session(home, "s1", turns, start=start)
    return times(len(turns) + 1, start)[1:]


def _gemini(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_gemini_json(home / ".gemini", "app", "s1", gemini_messages(turns, start))
    return times(len(turns), start)


def _opencode(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    db = home / ".local" / "share" / "opencode" / "opencode.db"
    write_opencode_db(db, v2=[oc_session("s1", turns, start=start)])
    return times(len(turns), start)


def _vscode(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_vscode_json(vscode_user(home), "ws1", "s1", vscode_requests(turns, start))
    return times(len(turns), start)


def _copilot(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_copilot_cli_events(home, "s1", copilot_events("s1", turns, start=start))
    return times(len(turns) + 1, start)[1:]


def _cursor(home: Path, turns: Sequence[tuple[str, str]], start: datetime) -> list[datetime]:
    write_cursor_state_db(vscode_user(home, "Cursor"), [cursor_composer("s1", turns, start=start)])
    return times(len(turns), start)


WRITERS: dict[str, Callable[[Path, Sequence[tuple[str, str]], datetime], list[datetime]]] = {
    "claude-code": _claude,
    "codex": _codex,
    "gemini": _gemini,
    "opencode": _opencode,
    "vscode": _vscode,
    "copilot-cli": _copilot,
    "cursor": _cursor,
}
THREE = [("user", "plan the change"), ("assistant", "here is a plan"), ("user", "go ahead")]


@pytest.mark.parametrize("client_id", list(WRITERS))
def test_every_client_keeps_roles_and_timestamps(home: Path, srv: Server, client_id: str) -> None:
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    at = WRITERS[client_id](home, THREE, start)
    assert _run("--discover", "--client", client_id, *APPLY) == 0
    bodies = srv.posted("conversation.import")
    assert [(b["role"], b["content"]) for b in bodies] == THREE
    assert [datetime.fromisoformat(b["ts"]) for b in bodies] == at
    assert {b["metadata"]["source"] for b in bodies} == {client_id}


@pytest.mark.parametrize("client_id", list(WRITERS))
def test_second_import_is_all_duplicate(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], client_id: str
) -> None:
    WRITERS[client_id](home, THREE, datetime.now(UTC) - timedelta(days=1))
    assert _run("--discover", *APPLY) == 0
    assert f"[1/1] {client_id} s1: 3 new, 0 already stored, 0 skipped" in _out(capsys)
    assert _run("--discover", *APPLY) == 0
    out = _out(capsys)
    assert f"[1/1] {client_id} s1: 0 new, 3 already stored, 0 skipped" in out
    assert "✓ imported 0 session(s) (0 new turns) into n" in out
    assert len(srv.rows) == 3


# What an import prints for the turns it stored whose embed failed.
REIMPORT_EMBEDS = (
    "1 turn(s) not searchable by meaning (embed failed), only by words: "
    "run the same command again, within the namespace's retention, to embed them"
)


def test_an_import_names_the_turns_whose_embed_failed_and_the_rerun_that_embeds_them(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session import hides the turns it stored without a search vector,
    counts a turn that is never embedded (a high-sensitivity one), leaves out a duplicate
    whose embed failed again, or does not say that the same command embeds them."""
    srv.not_indexed = {"assistant": "embed_failed", "user": "high_sensitivity"}
    _claude(home, THREE, datetime.now(UTC) - timedelta(days=1))
    for stored in ("3 new, 0 already stored", "0 new, 3 already stored"):
        assert _run("--discover", *APPLY) == 0
        out = _out(capsys)
        line = f"[1/1] claude-code s1: {stored}, 0 skipped, 1 not searchable by meaning"
        assert f"{line} (embed failed)" in out
        done = next(i for i, x in enumerate(out) if x.startswith("✓ imported"))
        assert out[done + 1] == REIMPORT_EMBEDS


def test_jsonl_file_import_sends_source_timestamps(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=3)
    src = write_claude_session(home, "s1", THREE, start=start)
    assert _run("--file", str(src), "--namespace", "n", "--token", TOKEN) == 0
    bodies = srv.posted("conversation.import")
    assert [datetime.fromisoformat(b["ts"]) for b in bodies] == times(3, start)
    assert all(b["source_class"] == "imported" for b in bodies)
    assert {b["metadata"]["source"] for b in bodies} == {"claude-code"}
    thread = shell._default_thread_id(src)
    out = _out(capsys)
    assert out[0] == f"✓ ingested 3 turns into thread {thread} on n"
    batch = bodies[0]["metadata"]["import_batch"]
    assert (
        out[1]
        == f"undo: loom ingest-transcript --undo {batch} --namespace n --server-url http://x --org o"
    )


def test_cursor_thread_is_the_composer_id(home: Path, srv: Server) -> None:
    """Not the Cursor hook's `cursor-<id>` thread: an import never collides with what the
    hook captured under another agent."""
    write_cursor_state_db(vscode_user(home, "Cursor"), [cursor_composer("c-7f3a", THREE)])
    assert _run("--discover", "--client", "cursor", *APPLY) == 0
    bodies = srv.posted("conversation.import")
    assert [b["thread_id"] for b in bodies] == ["c-7f3a"] * 3
    assert {b["agent"] for b in bodies} == {"ingest-cli"}


def test_cursor_agent_turns_keep_order_from_the_session_start(home: Path, srv: Server) -> None:
    [start] = times(1, datetime.now(UTC) - timedelta(days=2))
    write_cursor_agent_store(home, "agent-1", cursor_agent_messages(THREE), created_ms=ms(start))
    assert _run("--discover", "--client", "cursor", *APPLY) == 0
    bodies = srv.posted("conversation.import")
    assert [(b["role"], b["content"]) for b in bodies] == THREE
    step = timedelta(milliseconds=1)
    assert [datetime.fromisoformat(b["ts"]) for b in bodies] == [start + i * step for i in range(3)]


# ---- off the record ---------------------------------------------------------------------

FOUR = [
    ("user", "public q"),
    ("assistant", "public a"),
    ("user", "secret q"),
    ("assistant", "secret a"),
]


def test_off_span_turns_are_skipped_and_counted(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    at = times(6)
    turns = [*FOUR, ("user", "back"), ("assistant", "welcome")]
    write_claude_session(home, "s1", turns, start=at[0])
    write_session_record(home, "s1", spans=[(ms(at[2]), ms(at[4]))])
    srv.runs = {"n": {"s1": [{"metadata": {"off_record": True, "off_record_spans": 1}}]}}
    assert _run("--discover", *LISTED) == 0
    out = _out(capsys)
    [line] = [x for x in out if x.startswith("  claude-code  s1  ")]
    assert "  4 turns  " in line and line.endswith("  (2 kept off the record)")
    assert _summary(out).startswith("would import 1 session(s) (4 turns; 2 kept off the record;")
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [*FOUR[:2], ("user", "back"), ("assistant", "welcome")]
    assert "[1/1] claude-code s1: 4 new, 0 already stored, 0 skipped, 2 kept off the record" in (
        _out(capsys)
    )


def test_switch_turn_is_dropped_and_switch_lines_stripped(home: Path, srv: Server) -> None:
    at = times(6)
    turns = [
        ("user", "loom: off-record"),
        ("assistant", "noted, off"),
        ("user", "/loom-switch on\nwhat next?"),
        ("assistant", "this"),
        ("user", "loom: no-recall\nfind it without memories"),
        ("assistant", "found"),
    ]
    write_claude_session(home, "s1", turns, start=at[0])
    write_session_record(home, "s1", spans=[(ms(at[0]), ms(at[2]))])
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [
        ("user", "what next?"),
        ("assistant", "this"),
        ("user", "find it without memories"),
        ("assistant", "found"),
    ]


def test_switch_line_without_a_record_starts_an_off_span(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    turns = [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "loom: off"),
        ("assistant", "ok"),
        ("user", "secret"),
        ("assistant", "noted"),
        ("user", "loom: on the record\nback"),
        ("assistant", "welcome"),
    ]
    write_claude_session(home, "s1", turns)
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "back"),
        ("assistant", "welcome"),
    ]
    assert _out(capsys)[-3].endswith(", 4 kept off the record")


# A user row of tool results holding one image: the import's `tool` turn.
_TOOL_IMAGES = [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "image"}]}]


def _set_content(path: Path, content: dict[int, Any]) -> None:
    """Replace the message content of the session file's rows at the given indexes."""
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for i, blocks in content.items():
        rows[i]["message"]["content"] = blocks
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_a_client_row_sets_no_switch_and_the_switch_skill_body_is_dropped(
    home: Path, srv: Server
) -> None:
    """Rows Claude Code writes itself (`isMeta`): a slash command's body that opens with
    `loom: on the record` ends no `loom: off` the person typed, as in the plugin's
    `keptObjs`, and the loom-switch skill's body is never imported. A slash command's body
    and a tool's images inside the stretch stay off like the person's turns."""
    skill_body = (
        "Base directory for this skill: /x/loom-switch\n\n"
        "<!-- loom-switch skill body -->\nThe person typed a Loom switch."
    )
    turns = [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "loom: off"),
        ("assistant", "ok"),
        ("user", "loom: on the record\nRun the review."),
        ("assistant", "reviewed the secret"),
        ("user", "# Review\n\nReview the diff."),
        ("user", "tool images"),
        ("assistant", "reviewed"),
        ("user", "loom: on the record\nback"),
        ("assistant", "welcome"),
        ("user", skill_body),
        ("assistant", "switch noted"),
    ]
    path = write_claude_session(home, "s1", turns, meta={4, 6, 11})
    _set_content(path, {7: _TOOL_IMAGES})
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "back"),
        ("assistant", "welcome"),
        ("assistant", "switch noted"),
    ]


def test_an_image_pasted_before_a_switch_line_does_not_hide_it(home: Path, srv: Server) -> None:
    """A switch is read from a prompt's text blocks, as the plugin's `keptObjs` reads it, so
    the `[image: …]` line of an image pasted before `loom: off-record` is not the line read:
    the prompt is off whether its hook did not run or recorded the span a moment after it.
    A slash command's body and a tool's images inside the stretch stay off too."""
    at = times(8)
    turns = [
        ("user", "loom: off-record\nthe secret"),
        ("assistant", "noted"),
        ("user", "more secret"),
        ("user", "# Review\n\nReview the diff."),
        ("user", "tool images"),
        ("assistant", "kept"),
        ("user", "loom: on-record\nback"),
        ("assistant", "welcome"),
    ]
    path = write_claude_session(home, "s1", turns, start=at[0], meta={3})
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png"}}
    _set_content(
        path,
        {
            0: [image, {"type": "text", "text": turns[0][1]}],
            4: _TOOL_IMAGES,
            6: [image, {"type": "text", "text": turns[6][1]}],
        },
    )
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [("user", "back"), ("assistant", "welcome")]
    write_session_record(home, "s1", spans=[(ms(at[0]) + 500, ms(at[6]))])
    srv.requests.clear()
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [("user", "back"), ("assistant", "welcome")]


def test_a_recorded_switch_line_is_off_as_far_as_its_span(home: Path, srv: Server) -> None:
    """An `off-record` line a span accounts for (the span starts within the plugin's skew
    after it) is off as far as the span reaches: the bare `on-record` that ended the span
    was held back by its hook and left no turn."""
    at = times(6)
    turns = [
        ("user", "loom: off-record, this part is private"),
        ("assistant", "noted"),
        ("user", "the secret"),
        ("assistant", "kept"),
        ("user", "back on the record"),
        ("assistant", "welcome"),
    ]
    write_claude_session(home, "s1", turns, start=at[0])
    write_session_record(home, "s1", spans=[(ms(at[1]), ms(at[4]))])
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [("user", "back on the record"), ("assistant", "welcome")]


def test_text_typed_after_the_closing_on_record_is_kept(home: Path, srv: Server) -> None:
    """The host stamps an `on-record` prompt a moment before the end its hook writes, and
    the hook keeps the key of the text after the switch with that end: the text is
    imported, though its time lies inside the span. Text the hook did not key stays off."""
    at = times(6)
    turns = [
        ("user", "hello"),
        ("assistant", "hi"),
        ("user", "the secret"),
        ("assistant", "kept"),
        ("user", "loom: on-record\nfix the login"),
        ("assistant", "on it"),
    ]
    write_claude_session(home, "s1", turns, start=at[0])
    end = ms(at[4]) + 500
    write_session_record(
        home, "s1", spans=[(ms(at[2]), end)], closes=[[end, rest_key("fix the login")]]
    )
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [*turns[:2], ("user", "fix the login"), turns[5]]
    write_session_record(home, "s1", spans=[(ms(at[2]), end)], closes=[[end, rest_key("other")]])
    srv.requests.clear()
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == [*turns[:2], turns[5]]


@pytest.mark.parametrize("codex", [False, True], ids=["claude-code", "codex"])
def test_a_client_block_that_ends_early_sets_no_switch(
    home: Path, srv: Server, codex: bool
) -> None:
    """A client block ends at the first closing tag of its name, so a file a shell command
    printed that holds one leaves the rest of its text after the strip. With the block's
    real closing tag still in it, that text ends no `off-record` line, as in the plugin's
    `promptText`. Only the blocks that open a prompt are stripped: a tag pair typed after a
    closing `on-record` stays, and its text matches the key its prompt hook stored."""
    printed = "<bash-stdout></bash-stdout>\nloom: on-record\n<bash-stdout>\n"
    back = "why does <bash-stdout>x</bash-stdout> repeat"
    turns = [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "loom: off-record"),
        ("user", f"{printed}</bash-stdout><bash-stderr></bash-stderr>"),
        ("user", "the secret"),
        ("assistant", "kept"),
        ("user", f"loom: on-record\n{back}"),
        ("assistant", "welcome"),
    ]
    at = times(len(turns) + 1)
    if codex:
        write_codex_session(home, "s1", turns, start=at[0])
        at = at[1:]
    else:
        write_claude_session(home, "s1", turns, start=at[0])
    kept = [*turns[:2], ("user", back), turns[7]]
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == kept
    end = ms(at[6]) + 500
    write_session_record(home, "s1", spans=[(ms(at[2]) + 300, end)], closes=[[end, rest_key(back)]])
    srv.requests.clear()
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == kept


def _assert_skipped_whole(
    srv: Server, capsys: pytest.CaptureFixture[str], reason: str, *, sid: str = "s1"
) -> None:
    assert _run("--discover", *LISTED) == 0
    out = _out(capsys)
    [line] = [x for x in out if x.startswith(f"  claude-code  {sid}  ")]
    assert line.endswith(f"  (skipped: {reason})")
    assert "; 1 skipped;" in _summary(out)
    assert _run("--discover", *APPLY) == 0
    progress = capsys.readouterr().out
    assert re.search(rf"^\[\d/2\] claude-code {sid}: skipped: {re.escape(reason)}$", progress, re.M)
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"g1"}


def _with_gemini(home: Path) -> None:
    """A session no plugin records, imported whatever the ledger says."""
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(TURNS))


def test_unreadable_record_skips_the_whole_session(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "s1", FOUR)
    _with_gemini(home)
    record = write_session_record(home, "s1")
    record.write_text("{not json", encoding="utf-8")
    reason = "its off-the-record record under ~/.loom/state cannot be read (not JSON)"
    _assert_skipped_whole(srv, capsys, reason)


def test_offhold_skips_the_whole_session(
    home: Path, tmp_path: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The plugin writes an offhold file when it could not record an off switch durably:
    the session is skipped whole, whatever its record says."""
    write_claude_session(home, "s1", FOUR)
    _with_gemini(home)
    write_session_record(home, "s1")
    offhold_path("s1", tmp=tmp_path / "tmp").write_text("{}", encoding="utf-8")
    _assert_skipped_whole(srv, capsys, NOT_DURABLE)


def test_ledger_off_without_local_spans_skips_the_whole_session(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    at = times(4)
    write_claude_session(home, "s1", FOUR, start=at[0])
    _with_gemini(home)
    srv.runs = {"n": {"s1": [{"metadata": {"off_record": True, "off_record_spans": 2}}]}}
    _assert_skipped_whole(srv, capsys, LEDGER_ONLY)  # no record
    write_session_record(home, "s1", spans=[(ms(at[2]), None)])
    srv.requests.clear()
    _assert_skipped_whole(srv, capsys, LEDGER_ONLY)  # fewer spans than the ledger counts


def test_ledger_unreadable_skips_plugin_sessions(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "s1", FOUR)
    _with_gemini(home)
    srv.run_list_refused = {"n"}
    unread = "the run ledger of namespace 'n' could not be read to check for off-the-record marks"
    _assert_skipped_whole(srv, capsys, unread)


def test_ledger_waits_out_a_429(
    home: Path, srv: Server, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_NAMESPACE", "n")  # the plugin records to the target
    waits: list[str] = []
    monkeypatch.setattr(StatusLine, "show_now", lambda self, text: waits.append(text))
    write_claude_session(home, "s1", TURNS)
    srv.run_list_answers = [(429, {"Retry-After": "1"})]
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == TURNS
    assert len(srv.posted("run.list")) == 2
    assert sleeps == [1.0]
    assert waits == ["waiting 1 s: the server limits run.list to 10 a second by default"]


def test_ledger_reads_the_plugin_namespace_when_it_differs(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".loom").mkdir()
    (home / ".loom" / "config.json").write_text(json.dumps({"namespace": "coding"}))
    write_claude_session(home, "s1", FOUR)
    srv.runs = {"coding": {"s1": [{"metadata": {"off_record": True, "off_record_spans": 1}}]}}
    assert _run("--discover", "--namespace", "history", "--token", TOKEN, "--apply") == 0
    assert f"[1/1] claude-code s1: skipped: {LEDGER_ONLY}" in _out(capsys)
    assert srv.posted("conversation.import") == []
    want = {"org": "o", "session_id": "s1", "limit": 200, "fields": ["metadata"]}
    assert srv.posted("run.list") == [
        {**want, "namespace": "history"},
        {**want, "namespace": "coding"},
    ]


@pytest.mark.parametrize("cause", ["refused", "project_scope_unknown"])
def test_plugin_namespace_unreadable_skips_plugin_sessions(
    home: Path,
    srv: Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    """Fails when a session whose plugin ledger cannot be read is imported, or its skip
    does not name the namespace it could not read, or why no namespace was read."""
    src = write_claude_session(home, "s1", FOUR)
    _with_gemini(home)
    if cause == "refused":
        srv.run_list_refused = {"coding"}
    else:
        monkeypatch.setenv("LOOM_PROJECT_SCOPE", "namespace")
        records = [json.loads(line) for line in src.read_text().splitlines()]
        src.write_text(
            "".join(json.dumps({k: v for k, v in r.items() if k != "cwd"}) + "\n" for r in records)
        )
    assert _run("--discover", *APPLY) == 0
    out = capsys.readouterr().out
    why = {
        "refused": "the run ledger of namespace 'coding' could not be read to check for "
        "off-the-record marks",
        "project_scope_unknown": LEDGER_UNNAMED,
    }[cause]
    assert f"claude-code s1: skipped: {why}" in out
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"g1"}


@pytest.mark.parametrize(
    ("env", "config", "claims", "project", "want"),
    [
        (
            {"LOOM_NAMESPACE": "mine"},
            {"namespace": "cfg"},
            {"namespaces": ["c"]},
            "",
            ("t", "mine"),
        ),
        ({}, {"namespace": "cfg"}, {"namespaces": ["c"]}, "", ("t", "cfg")),
        ({}, {}, {"namespaces": ["*", "c"]}, "", ("t", "c")),
        ({}, {}, {}, "", ("t", "coding")),
        ({"LOOM_PROJECT_SCOPE": "namespace"}, {}, {}, "/work/app/sub", ("t", "sub")),
        ({"LOOM_PROJECT_SCOPE": "namespace"}, {}, {}, "/work/My_Sub", ("t", "my-sub", "My_Sub")),
        ({"LOOM_PROJECT_SCOPE": "namespace"}, {}, {}, "", None),
        ({"LOOM_NAMESPACE": "t"}, {}, {}, "", ("t",)),
    ],
    ids=[
        "env",
        "config",
        "claim",
        "coding",
        "project_scope",
        "project_scope_slug",
        "project_scope_unknown",
        "same_as_target",
    ],
)
def test_ledger_namespaces_follow_the_plugin_resolution(
    home: Path,
    env: dict[str, str],
    config: dict[str, str],
    claims: dict[str, Any],
    project: str,
    want: tuple[str, ...] | None,
) -> None:
    if config:
        (home / ".loom").mkdir()
        (home / ".loom" / "config.json").write_text(json.dumps(config))
    got = ledger_scope("t", home=home, env=env, claims=claims).namespaces(project)
    assert got == want
    named = {**env, "LOOM_PROJECT_NAME": "named"}
    if env.get("LOOM_PROJECT_SCOPE"):
        scope = ledger_scope("t", home=home, env=named, claims=claims)
        assert scope.namespaces(project) == ("t", "named")
        # The plugin writes to a name it is given as given.
        spaced = {**env, "LOOM_PROJECT_NAME": "My App"}
        scope = ledger_scope("t", home=home, env=spaced, claims=claims)
        assert scope.namespaces(project) == ("t", "My App")


@pytest.mark.parametrize(
    ("folder", "want"),
    [("My_App", "my-app"), ("app", "app"), ("日本", "p-cf2abf0c5b"), ("--", "p-d8156bae0c")]
    # The cut comes after the trim, so it may end on a hyphen, as the plugin's does.
    + [("a" * 127 + "_x", "a" * 127 + "-")],
)
def test_a_project_folder_names_a_namespace_of_the_rule(folder: str, want: str) -> None:
    """The plugin's `projectNamespace` gives the same: a folder name with no ASCII letter or
    digit takes a hash of itself, so two of them do not share one namespace."""
    from server.cli._ingest_off_record import project_namespace

    assert project_namespace(folder) == want


def test_a_session_recorded_under_the_folders_own_name_is_still_checked(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session the plugin recorded under the folder's name as given, before it slugged
    the name, is still checked against that ledger."""
    monkeypatch.setenv("LOOM_PROJECT_SCOPE", "namespace")
    write_claude_session(home, "s1", FOUR, cwd="/work/My_App")
    srv.runs = {"My_App": {"s1": [{"metadata": {"off_record": True, "off_record_spans": 1}}]}}
    assert _run("--discover", "--namespace", "history", "--token", TOKEN, "--apply") == 0
    assert f"[1/1] claude-code s1: skipped: {LEDGER_ONLY}" in _out(capsys)
    assert srv.posted("conversation.import") == []
    assert [b["namespace"] for b in srv.posted("run.list")] == ["history", "my-app", "My_App"]


def test_ledger_scope_is_resolved_once_and_named_as_checked(
    home: Path,
    srv: Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token's claims and the plugin's namespace are read once per command, and the
    ledger line names the ledgers each session is checked against."""
    from server.cli import _ingest_sessions

    monkeypatch.setenv("LOOM_PROJECT_SCOPE", "namespace")
    monkeypatch.setenv("LOOM_PROJECT_NAME", "named")
    write_claude_session(home, "c1", TURNS, cwd="/work/app")
    write_claude_session(home, "c2", TURNS, cwd="/work/lib")
    read: list[str] = []
    real = _ingest_sessions.jwt_claims

    def claims(token: str) -> dict[str, Any]:
        read.append(token)
        return real(token)

    monkeypatch.setattr(_ingest_sessions, "jwt_claims", claims)
    assert _run("--discover", *LISTED) == 0
    assert _out(capsys)[1] == (
        "off-the-record marks: run ledgers of n and named (where the coding-agent plugin records)"
    )
    assert read == [TOKEN]
    checked = sorted((b["session_id"], b["namespace"]) for b in srv.posted("run.list"))
    assert checked == [("c1", "n"), ("c1", "named"), ("c2", "n"), ("c2", "named")]


def _mark(srv: Server, session_id: str = "s1", **kw: Any) -> LedgerMark | None:
    return ledger_mark("http://x", "o", "n", {}, session_id, **kw)


def test_ledger_with_no_runs_is_not_off(srv: Server) -> None:
    assert _mark(srv) == LedgerMark(off=False, spans=0)
    srv.runs = {"n": {"s1": [{"metadata": {}}, {"metadata": {"off_record_spans": None}}]}}
    assert _mark(srv) == LedgerMark(off=False, spans=0)
    srv.runs = {
        "n": {
            "s1": [
                {"metadata": {"off_record": True, "off_record_spans": 3}},
                {"metadata": {"off_record_spans": 1}},
            ]
        }
    }
    assert _mark(srv) == LedgerMark(off=True, spans=3)
    read = ledger_reader("http://x", "o", ("n", "m"), {})
    srv.runs["m"] = {"s1": [{"metadata": {"off_record_spans": 5}}]}
    assert read("s1") == LedgerMark(off=True, spans=5)
    assert ledger_reader("http://x", "o", None, {})("s1") == LedgerUnread("")


def test_the_ledger_reader_names_the_namespace_it_could_not_read(srv: Server) -> None:
    """Fails when an unread ledger reads as a mark, or names another namespace than the
    first one that could not be read."""
    srv.runs = {"n": {"s1": [{"metadata": {"off_record_spans": 1}}]}}
    srv.run_list_refused = {"My App", "m"}
    read = ledger_reader("http://x", "o", ("n", "My App", "m"), {})
    assert read("s1") == LedgerUnread("My App")


def test_ledger_full_page_bad_value_or_wildcard_session_is_unreadable(srv: Server) -> None:
    srv.runs = {"n": {"s1": [{"metadata": {}}] * 200}}
    assert _mark(srv) is None
    for bad in ("not a dict", None, {"off_record_spans": "2"}, {"off_record_spans": True}):
        srv.runs = {"n": {"s1": [{"metadata": bad}]}}
        assert _mark(srv) is None, bad
    srv.runs = {"n": {"s1": ["not a run"]}}
    assert _mark(srv) is None
    srv.requests.clear()
    for sid in ("", "*", "-", " * "):
        assert _mark(srv, sid) is None
    assert srv.requests == []


def test_jsonl_file_skips_off_span_turns(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    at = times(4)
    src = write_claude_session(home, "s1", FOUR, start=at[0])
    write_session_record(home, "s1", spans=[(ms(at[2]), None)])
    assert _run("--file", str(src), "--namespace", "n", "--token", TOKEN) == 0
    assert _imported(srv) == FOUR[:2]
    thread = shell._default_thread_id(src)
    assert (
        _out(capsys)[0] == f"✓ ingested 2 turns into thread {thread} on n (2 kept off the record)"
    )


def test_jsonl_file_skips_a_session_the_ledger_marks_off(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    src = write_claude_session(home, "s1", FOUR)
    srv.runs = {"n": {"s1": [{"metadata": {"off_record": True, "off_record_spans": 1}}]}}
    assert _run("--file", str(src), "--namespace", "n", "--token", TOKEN) == 0
    assert _out(capsys) == [f"skipped {src}: {LEDGER_ONLY}"]
    assert srv.posted("conversation.import") == [] and srv.posted("ops.capabilities") == []


def test_inherited_history_before_fork_is_skipped(home: Path, srv: Server) -> None:
    at = times(4)
    write_claude_session(home, "s1", FOUR, start=at[0])
    write_session_record(home, "s1", inherited_before_ms=ms(at[2]))
    assert _run("--discover", *APPLY) == 0
    assert _imported(srv) == FOUR[2:]


def test_dry_run_without_token_checks_local_records_only(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_client, "open_request", _no_network)
    at = times(4)
    write_claude_session(home, "s1", FOUR, start=at[0])
    write_session_record(home, "s1", spans=[(ms(at[2]), None)])
    assert _run("--discover", "--namespace", "n") == 0
    out = _out(capsys)
    assert out[0] == "target: namespace n: who reads n is not checked without a token"
    assert _summary(out) == (
        "would import 1 session(s) (2 turns; 2 kept off the record; 0 skipped; 0 past "
        "retention) into n; run ledger not checked without a token"
    )


def test_agent_lists_sessions_but_cannot_import_them(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An agent gets no token: its dry run checks the local records only, as a run
    without one does, and its --apply is refused before anything is read or sent."""
    monkeypatch.setattr(_client, "open_request", _no_network)
    monkeypatch.setenv("LOOM_CLIENT_ID", "ci-review")
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "workload-token")
    write_claude_session(home, "s1", TURNS)
    assert _run("--discover", "--namespace", "n") == 0
    listed = capsys.readouterr()
    assert listed.err == ""
    assert _summary(listed.out.splitlines()) == (
        "would import 1 session(s) (2 turns; 0 kept off the record; 0 skipped; 0 past "
        "retention) into n; run ledger not checked without a token"
    )
    assert _run("--discover", "--namespace", "n", "--apply") == 2
    refused = capsys.readouterr()
    assert refused.out == "" and refused.err.startswith("ERROR: agent mode (LOOM_CLIENT_ID")


# ---- extraction ------------------------------------------------------------------------


def _said(n: int, start: int = 0) -> list[tuple[str, str]]:
    """`n` turns from turn `start`, a user's and an assistant's in turn, each worth
    extracting."""
    return [
        ("user" if i % 2 == 0 else "assistant", f"turn {i}: the cache key hashes org and namespace")
        for i in range(start, start + n)
    ]


# What a session to extract is skipped with once the server refused the declared class.
OFF_HELD = "not imported: extraction is off on this server"
# A dry run reads no call that says whether the server has the setting on.
ASSUMES = "; the count assumes the server has LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS on"


def _queued(srv: Server) -> list[dict[str, Any]]:
    return srv.posted("memory.set_from_messages")


def _ids(messages: list[dict[str, Any]]) -> list[str]:
    return [m["msg_id"] for m in messages]


def _sequence(srv: Server) -> list[str]:
    """The writes in the order sent: `queue` for an extraction call, else the turn's id."""
    ops = ("conversation.import", "memory.set_from_messages")
    return [str(b.get("msg_id") or "queue") for op, b in srv.requests if op in ops]


def test_a_long_session_is_extracted_in_windows_queued_before_their_turns(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session longer than one window goes in one call or loses turns, when
    a window's turns are written before its extraction is queued (a run stopped between
    the two would never extract them), or when a body is not the plugins' capture: the
    turns' msg ids, the turns before it as context, the client's and the batch's tags,
    and the imported class."""
    write_claude_session(home, "s1", _said(450))
    assert _run("--discover", *EXTRACT) == 0
    out = _out(capsys)
    line = "[1/1] claude-code s1: 450 new, 0 already stored, 0 skipped, 3 queued for extraction"
    assert line in out
    imported = [b["msg_id"] for b in srv.posted("conversation.import")]
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert (
        "queued 3 extraction call(s): the server extracts memories from them in the "
        f"background, tagged import-batch:{batch}"
    ) in out
    bodies = _queued(srv)
    assert len(srv.posted("ops.capabilities")) == 1  # the op and the field, in one read
    assert [len(b["messages"]) for b in bodies] == [200, 200, 50]
    assert _sequence(srv) == [x for b in bodies for x in ("queue", *_ids(b["messages"]))]
    assert [i for b in bodies for i in _ids(b["messages"])] == imported
    assert "last_messages" not in bodies[0]
    assert _ids(bodies[1]["last_messages"]) == imported[180:200]
    for b in bodies:
        assert (b["session_id"], b["agent"], b["source_class"]) == ("s1", "ingest-cli", "imported")
        assert b["defer"] is True and "proposed" not in b
        assert b["extra_tags"] == ["source:claude-code", f"import-batch:{batch}"]
        assert b["observation_date"] == b["messages"][-1]["timestamp"][:10]


def test_an_import_never_holds_its_memories_for_capture_review(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a window is sent `proposed` (or with an offer) while the person's
    capture review switch is on: before a held batch writes, the server rejects the
    writer's oldest waiting captures past its ceiling, so an import of many windows
    would reject the plugin's captures still waiting for review. Without either field
    the server runs no expiry pass
    (`test_capture_review_expiry.py::test_the_bulk_write_runs_the_expiry_pass_first`)."""
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    monkeypatch.setenv("LOOM_CAPTURE_REVIEW", "on")
    write_claude_session(home, "s1", _said(450))
    write_codex_session(home, "x1", _said(450))
    assert _run("--discover", *EXTRACT) == 0
    bodies = _queued(srv)
    assert len(bodies) == 6
    for b in bodies:
        request = MemorySetFromMessagesInput.model_validate(b)
        assert (request.proposed, request.expire_offered_before) == (False, None)


def test_the_end_of_a_long_session_is_extracted(home: Path, srv: Server) -> None:
    """Fails when the turns after a session's last full window are written without being
    extracted: the 201st turn alone, or the turns after the last prompt, would make a
    window the plugins do not send, and a rerun finds them stored. The last boundary
    moves back so the final window is one the plugins send."""
    write_claude_session(home, "s1", _said(201))
    done = [("assistant", f"step {i}: ran the whole test suite and it passes") for i in range(5)]
    write_codex_session(home, "x1", _said(200) + done)
    assert _run("--discover", *EXTRACT) == 0
    by_session: dict[str, list[dict[str, Any]]] = {}
    for b in _queued(srv):
        by_session.setdefault(b["session_id"], []).append(b)
    assert [len(b["messages"]) for b in by_session["s1"]] == [199, 2]
    assert [len(b["messages"]) for b in by_session["x1"]] == [198, 7]
    for sid, bodies in by_session.items():
        written = [b["msg_id"] for b in srv.posted("conversation.import") if b["thread_id"] == sid]
        assert [i for b in bodies for i in _ids(b["messages"])] == written


def test_a_window_carries_the_plugins_project_and_repo_tags(
    home: Path, srv: Server, tmp_path: Path
) -> None:
    """Fails when an imported window lacks a tag the plugins' default scope stamps on a
    capture from the same folder: `project:<checkout name>` (the tag the plugin's file
    lookup asks by for a checkout with no remote, and the server's repository scope
    when no `repo:` tag is there), and `repo:<id>` from the checkout's remote (without
    it the facts are tied to no repository, and the kept turns carry no
    `metadata.repo` for session search to keep to). A folder that is gone gets
    neither."""
    from server.code.domain.index.remote import reference_tag

    checkout, local, plain = tmp_path / "app", tmp_path / "local", tmp_path / "notes"
    (checkout / "src").mkdir(parents=True)
    plain.mkdir()
    remote = "git@github.com:acme/app.git"
    for argv in (["init", "-q"], ["remote", "add", "origin", remote]):
        subprocess.run(["git", *argv], cwd=checkout, check=True, capture_output=True)
    local.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=local, check=True, capture_output=True)
    write_claude_session(home, "s1", _said(4), cwd=str(checkout / "src"))
    write_claude_session(home, "s2", _said(4), cwd=str(local))
    write_claude_session(home, "s3", _said(4), cwd=str(plain))
    write_codex_session(home, "x1", _said(4))  # /work/app: no such folder here
    assert _run("--discover", *EXTRACT) == 0
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    tags = {b["session_id"]: b["extra_tags"] for b in _queued(srv)}
    assert tags == {
        "s1": ["source:claude-code", "project:app", reference_tag(remote), f"import-batch:{batch}"],
        "s2": ["source:claude-code", "project:local", f"import-batch:{batch}"],
        "s3": ["source:claude-code", "project:notes", f"import-batch:{batch}"],
        "x1": ["source:codex", f"import-batch:{batch}"],
    }


@pytest.mark.parametrize(
    "remote", ["ci:made/up/more@git.example/acme/api", "/srv/git/acme/api.git"]
)
def test_a_window_from_a_checkout_whose_remote_names_no_repository_carries_its_project_tag_alone(
    home: Path, srv: Server, tmp_path: Path, remote: str
) -> None:
    """Fails when an imported window carries a `repo:<id>` for a checkout whose remote
    reduces with an `@` in a part, or is a path on the machine: such a remote names no
    host/owner/name, so the window is tagged as one from a checkout with no remote."""
    checkout = tmp_path / "api"
    checkout.mkdir()
    for argv in (["init", "-q"], ["remote", "add", "origin", remote]):
        subprocess.run(["git", *argv], cwd=checkout, check=True, capture_output=True)
    write_claude_session(home, "s1", _said(4), cwd=str(checkout))
    assert _run("--discover", *EXTRACT) == 0
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    tags = {b["session_id"]: b["extra_tags"] for b in _queued(srv)}
    assert tags == {"s1": ["source:claude-code", "project:api", f"import-batch:{batch}"]}


def test_the_import_reads_a_checkouts_remote_without_the_user_info_of_its_url(
    tmp_path: Path,
) -> None:
    """Fails when the URL the import takes a checkout's `repo:<id>` from holds the user
    info of a URL with a scheme (a user name that holds `@`, a URL behind a remote-helper
    prefix), read from `LOOM_REPO_REMOTE` or from the checkout's remote, or when a remote
    with none is not returned as git prints it."""
    from server.cli import native_memory

    named = "https://git.example/acme/api.git"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    for url, read in (
        ("https://ci@corp.example:made-up@git.example/acme/api.git", named),
        (
            "helper::https://ci:made-up@git.example/acme/api",
            "helper::https://git.example/acme/api",
        ),
        (named, named),
        ("git@git.example:acme/api.git", "git@git.example:acme/api.git"),
    ):
        assert native_memory.checkout_remote(tmp_path, {"LOOM_REPO_REMOTE": url}) == read
        for argv in (["remote", "remove", "origin"], ["remote", "add", "origin", url]):
            subprocess.run(["git", *argv], cwd=tmp_path, check=False, capture_output=True)
        assert native_memory.checkout_remote(tmp_path, {}) == read


def test_a_window_from_a_checkout_whose_remote_holds_user_info_carries_the_repositorys_tag(
    home: Path, srv: Server, tmp_path: Path
) -> None:
    """Fails when an imported window's `repo:<id>` is derived from the checkout's remote
    with its user info: for a user name that holds `@` that is another id than the one
    the plugins stamp on a capture from the same checkout
    (integrations/claude-code-plugin/tests/repo-identity.test.mjs holds the same id)."""
    from server.code.domain.index.remote import reference_tag

    checkout = tmp_path / "api"
    checkout.mkdir()
    remote = "https://ci@corp.example:made-up@git.example/acme/api.git"
    for argv in (["init", "-q"], ["remote", "add", "origin", remote]):
        subprocess.run(["git", *argv], cwd=checkout, check=True, capture_output=True)
    write_claude_session(home, "s1", _said(4), cwd=str(checkout))
    assert _run("--discover", *EXTRACT) == 0
    tags = {b["session_id"]: b["extra_tags"][1:3] for b in _queued(srv)}
    assert reference_tag("https://git.example/acme/api.git") == "repo:f838eeb29e"
    assert tags == {"s1": ["project:api", "repo:f838eeb29e"]}


def test_the_shells_project_name_and_repo_remote_name_the_checkout_the_run_started_in_alone(
    home: Path, srv: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when LOOM_PROJECT_NAME or LOOM_REPO_REMOTE, which a shell sets for the
    checkout it is in (direnv), tags the windows of every project a `--discover` run
    takes, or of a repository nested inside that checkout: their memories would be tied
    to that one project and repository. A subfolder of the checkout takes them."""
    from server.code.domain.index.remote import reference_tag

    remotes = {
        "here": "git@github.com:acme/here.git",
        "there": "git@github.com:acme/there.git",
        "here/vendor/lib": "git@github.com:acme/lib.git",
    }
    for name, remote in remotes.items():
        (tmp_path / name).mkdir(parents=True)
        for argv in (["init", "-q"], ["remote", "add", "origin", remote]):
            subprocess.run(["git", *argv], cwd=tmp_path / name, check=True, capture_output=True)
        write_claude_session(home, name.split("/")[-1], _said(4), cwd=str(tmp_path / name))
    (tmp_path / "here" / "src").mkdir()
    write_claude_session(home, "src", _said(4), cwd=str(tmp_path / "here" / "src"))
    override = "git@github.com:acme/override.git"
    monkeypatch.setenv("LOOM_REPO_REMOTE", override)
    monkeypatch.setenv("LOOM_PROJECT_NAME", "renamed")
    monkeypatch.chdir(tmp_path / "here")
    assert _run("--discover", *EXTRACT) == 0
    tags = {b["session_id"]: b["extra_tags"][1:3] for b in _queued(srv)}
    assert tags == {
        "here": ["project:renamed", reference_tag(override)],
        "src": ["project:renamed", reference_tag(override)],
        "there": ["project:there", reference_tag(remotes["there"])],
        "lib": ["project:lib", reference_tag(remotes["here/vendor/lib"])],
    }


def test_windows_stay_within_the_ops_limits(home: Path, srv: Server) -> None:
    """Fails when a window holds more text than the plugins send in one call (each turn
    cut to 6,000 characters, 120,000 in all), or when memory.set_from_messages' own
    model refuses a body."""
    from server.cli._ingest_extract import MAX_MESSAGE_CHARS, MAX_TOTAL_CHARS
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    long = [(role, f"{text} " + "detail " * 1500) for role, text in _said(50)]
    write_codex_session(home, "x1", long)
    assert _run("--discover", *EXTRACT) == 0
    bodies = _queued(srv)
    assert [len(b["messages"]) for b in bodies] == [20, 20, 10]
    for b in bodies:
        assert all(len(m["content"]) <= MAX_MESSAGE_CHARS for m in b["messages"])
        assert sum(len(m["content"]) for m in b["messages"]) <= MAX_TOTAL_CHARS
        assert b["messages"][0]["content"].endswith("\n…[truncated]")
        MemorySetFromMessagesInput.model_validate(b)


def test_windows_are_sized_on_the_redacted_text(home: Path, srv: Server) -> None:
    """Fails when a window is cut by the size of text the import never sends: 25 turns
    each holding a private key of 5,000 characters fit one window once redacted."""
    # Split so the repository's secret scan does not read it as a key.
    key = "-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 5000 + "\n-----END " + "PRIVATE KEY-----"
    write_claude_session(home, "s1", [(r, f"{t} {key}") for r, t in _said(25)])
    assert _run("--discover", *EXTRACT) == 0
    [body] = _queued(srv)
    assert len(body["messages"]) == 25
    assert all("AAAA" not in m["content"] for m in body["messages"])


def test_a_rerun_extracts_only_the_turns_the_session_gained(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rerun queues turns the thread already holds, or misses those the
    session gained since: the import reads every turn the thread holds, page by page."""
    monkeypatch.setattr(_ingest_http, "_THREAD_PAGE", 3)
    write_claude_session(home, "s1", _said(10))
    assert _run("--discover", *EXTRACT) == 0
    first = _ids(_queued(srv)[0]["messages"])
    assert _run("--discover", *EXTRACT) == 0
    assert len(_queued(srv)) == 1  # the same session again queues nothing
    write_claude_session(home, "s1", _said(14))
    capsys.readouterr()
    assert _run("--discover", *EXTRACT_LISTED) == 0
    assert "would queue 1 extraction call(s) for 1 session(s)" in "\n".join(_out(capsys))
    assert _run("--discover", *EXTRACT) == 0
    assert (
        "[1/1] claude-code s1: 4 new, 10 already stored, 0 skipped, 1 queued for extraction"
        in _out(capsys)
    )
    gained = _queued(srv)[1]
    assert len(gained["messages"]) == 4
    assert _ids(gained["last_messages"]) == first


def test_a_rerun_extracts_a_gain_too_small_for_a_window_of_its_own(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the turns a session gained after an import, a prompt alone and later its
    reply alone, are written without being extracted: a later run finds them stored, so
    they would never be, where one run over the same turns extracts them. Each goes in a
    window of its own, the stored turns riding as its context and not extracted again; a
    gain with too little text to extract is still left out."""
    write_claude_session(home, "s1", _said(8))
    assert _run("--discover", *EXTRACT) == 0
    stored = _ids(_queued(srv)[0]["messages"])
    write_claude_session(home, "s1", _said(9))
    assert _run("--discover", *EXTRACT) == 0
    write_claude_session(home, "s1", _said(10))
    capsys.readouterr()
    assert _run("--discover", *EXTRACT) == 0
    line = "[1/1] claude-code s1: 1 new, 9 already stored, 0 skipped, 1 queued for extraction"
    assert line in _out(capsys)
    prompt, reply = _queued(srv)[1:]
    assert [m["content"] for m in prompt["messages"]] == [_said(1, start=8)[0][1]]
    assert [m["content"] for m in reply["messages"]] == [_said(1, start=9)[0][1]]
    assert _ids(prompt["last_messages"]) == stored
    assert _ids(reply["last_messages"]) == [*stored, *_ids(prompt["messages"])]
    write_claude_session(home, "s1", [*_said(10), ("user", "thanks")])
    assert _run("--discover", *EXTRACT) == 0
    assert len(_queued(srv)) == 3 and len(srv.rows) == 11


def test_a_rerun_after_a_failed_queue_queues_the_window_again(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a window whose extraction could not be queued has its turns written
    anyway: the rerun would find them stored and never extract them."""
    write_claude_session(home, "s1", _said(4))
    write_codex_session(home, "x1", _said(4))
    srv.queue_failures = 1
    assert _run("--discover", "--client", "claude-code", *EXTRACT) == 6
    assert "ERROR: queueing extraction of s1 failed: HTTP 503" in capsys.readouterr().err
    assert srv.posted("conversation.import") == []
    assert _run("--discover", *EXTRACT) == 0
    assert sorted(b["session_id"] for b in _queued(srv)) == ["s1", "s1", "x1"]
    assert len(srv.rows) == 8


def test_turns_past_retention_are_not_extracted(home: Path, srv: Server) -> None:
    """Fails when the import extracts turns the namespace's retention keeps it from
    writing, or sends them as context: a session past it, and the turns of a session
    older than it."""
    srv.retention_days = srv.effective = 30
    now = datetime.now(UTC)
    write_claude_session(home, "old", _said(4), start=now - timedelta(days=40))
    spans = _said(4) + _said(4, start=4)
    path = write_claude_session(home, "spans", spans, start=now - timedelta(days=31))
    records = [json.loads(x) for x in path.read_text().splitlines()]
    for i, r in enumerate(records[4:]):
        r["timestamp"] = (now - timedelta(hours=1, seconds=-i)).isoformat()
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    assert _run("--discover", *EXTRACT) == 0
    [body] = _queued(srv)
    assert body["session_id"] == "spans"
    assert [m["content"] for m in body["messages"]] == [t for _, t in _said(4, start=4)]
    assert "last_messages" not in body


def test_extraction_off_on_the_server_holds_back_the_sessions_it_would_extract(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when, on a server whose build takes the declared class but has the setting
    off, `--apply` writes turns it cannot extract (a later run finds them stored and
    never extracts them), or stops importing the sessions that import their turns only.
    The refused session and every later session to extract are held back and named,
    the Gemini CLI sessions before and after them are imported, and the run exits 4
    with the line that names the setting and the run without `--extract`."""
    srv.extraction_on = False
    now = datetime.now(UTC)
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(_said(4)))
    write_claude_session(home, "s1", _said(450), start=now - timedelta(hours=3))
    write_codex_session(home, "x1", _said(4), start=now - timedelta(hours=2))
    later = gemini_messages(_said(4), start=now - timedelta(hours=1))
    write_gemini_json(home / ".gemini", "app2", "g2", later)
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert f"[2/4] claude-code s1: skipped: {OFF_HELD}" in out
    assert f"[3/4] codex x1: skipped: {OFF_HELD}" in out
    assert _ingest_sessions.held_line(_ingest_sessions.OFF, 2) in captured.err
    for named in ("LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS", "without --extract"):
        assert named in _ingest_sessions.held_line(_ingest_sessions.OFF, 2)
    assert len(_queued(srv)) == 1  # the first window of s1 only
    assert {tid for tid, _ in srv.rows} == {"g1", "g2"}
    assert UNDO_LINE.match(out[-1])
    assert _run("--discover", *APPLY) == 0
    assert len(_queued(srv)) == 1 and len(srv.rows) == 462


def test_a_refusal_mid_session_holds_back_the_rest_of_it(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the setting, turned off while a run imports a session, lets the run
    write that session's turns after the refused window: they would never be extracted.
    The windows queued before it are written, and a rerun with the setting on extracts
    the rest."""
    write_claude_session(home, "s1", _said(450))
    answered = srv.urlopen

    def setting_off_after_one(req: Any, *a: Any, **k: Any) -> Any:
        if req.full_url.endswith("/memory.set_from_messages") and _queued(srv):
            srv.extraction_on = False
        return answered(req, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_client, "open_request", setting_off_after_one)
        assert _run("--discover", *EXTRACT) == 4
    assert len(srv.rows) == 200
    assert (
        "[1/1] claude-code s1: 200 new, 0 already stored, 0 skipped, 1 queued for "
        f"extraction; the rest {OFF_HELD}"
    ) in _out(capsys)
    srv.extraction_on = True
    assert _run("--discover", *EXTRACT) == 0
    assert len(srv.rows) == 450
    assert [len(b["messages"]) for b in _queued(srv)] == [200, 200, 200, 50]


def test_the_dry_run_count_assumes_the_setting_is_on(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the dry run, against a server whose build lists the field whatever its
    setting says, promises extraction without saying it needs the setting on."""
    srv.extraction_on = False
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", *EXTRACT_LISTED) == 0
    assert _out(capsys)[-1] == (
        "would queue 1 extraction call(s) for 1 session(s) (memory.set_from_messages, which "
        f"calls the server's model{ASSUMES})"
    )
    assert "LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS on" in ASSUMES
    assert _queued(srv) == [] and srv.rows == {}


def test_turns_an_undo_removed_are_not_extracted_again(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a later run counts as queued an extraction call of turns `--undo`
    removed. The import reads them as turns not stored and sends them again; the server
    extracts none of them (`_without_removed_turns`) and answers without a queue id, so
    no run queues them, however many follow."""
    write_claude_session(home, "s1", _said(450))
    assert _run("--discover", *EXTRACT) == 0
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert srv.remove_batch(batch) == 450
    capsys.readouterr()
    for _ in range(2):
        assert _run("--discover", *EXTRACT) == 0
        out = _out(capsys)
        assert "[1/1] claude-code s1: 0 new, 0 already stored, 450 skipped" in out
        assert not any(line.startswith("queued ") for line in out)
    assert srv.rows == {}


def test_a_stopped_run_names_the_extraction_it_queued(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run stopped after it queued a window (a Ctrl-C before the window's
    first turn, or an error) does not say the server will extract it, and by which tag
    its memories are found: the undo removes turns, not those memories."""
    write_claude_session(home, "s1", _said(4))
    _interrupt(monkeypatch, srv, "conversation.import", 1)
    assert _run("--discover", *EXTRACT) == 130
    out = _out(capsys)
    [queued] = [line for line in out if line.startswith("queued ")]
    assert re.fullmatch(
        r"queued 1 extraction call\(s\): the server extracts memories from them in the "
        r"background, tagged import-batch:imp_[0-9a-f]{16}",
        queued,
    )
    monkeypatch.setattr(_client, "open_request", srv.urlopen)
    srv.conflict = True
    assert _run("--discover", *EXTRACT) == 6
    assert any(line.startswith("queued 1 extraction call(s)") for line in _out(capsys))


def test_a_server_without_the_field_gets_no_extraction(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the import sends `source_class` to a server that does not take it (the
    memories would be stored `extracted`), or writes the turns of a session it would
    extract (a later run finds them stored and never extracts them). The sessions to
    extract are held back, the Gemini CLI session is imported, and the run exits 4 with
    the line that names the cause and the run without `--extract`, which then imports
    the rest."""
    srv.takes_source_class = False
    now = datetime.now(UTC)
    write_claude_session(home, "s1", _said(4), start=now - timedelta(hours=3))
    write_codex_session(home, "x1", _said(4), start=now - timedelta(hours=2))
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(_said(4)))
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    unsupported = _ingest_sessions.UNSUPPORTED
    held = f"skipped: not imported: {unsupported.cause}"
    assert f"[2/3] claude-code s1: {held}" in out and f"[3/3] codex x1: {held}" in out
    assert _ingest_sessions.held_line(unsupported, 2) in captured.err
    assert "would be stored as extracted, not imported" in unsupported.fix
    assert _queued(srv) == [] and {tid for tid, _ in srv.rows} == {"g1"}
    assert _run("--discover", *APPLY) == 0
    assert _queued(srv) == [] and len(srv.rows) == 12


def test_a_replica_that_ignores_the_field_is_named_with_its_queued_call(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when, in a fleet where ops.capabilities lists `source_class` but the replica
    that takes a call ignores it, the import says nothing of the call it queued (that
    replica stores its memories `extracted`), or goes on to write turns it can no longer
    extract as `imported`: the rest of that session and every later session to extract
    are held back as on a refusal, the Gemini CLI session is imported, and the run exits
    4. The queued window's turns are written, so a rerun does not queue it again."""
    srv.takes_source_class, srv.mixed_fleet = False, True
    now = datetime.now(UTC)
    write_claude_session(home, "s1", _said(450), start=now - timedelta(hours=3))
    write_codex_session(home, "x1", _said(4), start=now - timedelta(hours=2))
    later = gemini_messages(_said(4), start=now - timedelta(hours=1))
    write_gemini_json(home / ".gemini", "app", "g1", later)
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    mixed = _ingest_sessions.mixed_call_line("q", "s1", batch)
    assert "queued extraction call q for s1: its memories are stored as extracted" in mixed
    ignored = _ingest_sessions.IGNORED
    held = f"not imported: {ignored.cause}"
    assert out[out.index(mixed) + 1] == (
        "[1/3] claude-code s1: 200 new, 0 already stored, 0 skipped, 1 queued for "
        f"extraction; the rest {held}"
    )
    assert f"[2/3] codex x1: skipped: {held}" in out
    assert _ingest_sessions.held_line(ignored, 2) in captured.err
    assert _ingest_sessions.mixed_line(["q"], batch) in captured.err
    assert len(_queued(srv)) == 1
    assert sorted({tid for tid, _ in srv.rows}) == ["g1", "s1"] and len(srv.rows) == 204


def test_a_replica_that_ignores_the_last_windows_field_holds_nothing_and_exits_4(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session whose last window an older replica queued is reported held
    back, or its turns after that window are left unwritten (no window of it is left to
    extract), or when the run exits 0: that call's memories are stored `extracted`, and
    a script that reads the exit status alone would take the import for a clean one.
    The closing line names the call's queue id and the batch's tag."""
    srv.takes_source_class, srv.mixed_fleet = False, True
    done = [("assistant", "ok")] * 3  # after the last window: too little to extract alone
    write_claude_session(home, "s1", _said(4) + done)
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert any(line.startswith("a server replica that does not take source_class") for line in out)
    assert (
        "[1/1] claude-code s1: 7 new, 0 already stored, 0 skipped, 1 queued for extraction" in out
    )
    assert len(_queued(srv)) == 1 and len(srv.rows) == 7
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    closing = _ingest_sessions.mixed_line(["q"], batch)
    assert captured.err.strip() == f"{closing}\n{CLASS_NOT_APPLIED}"  # no session held back
    assert "call(s) q: " in closing and f"tag import-batch:{batch}" in closing


def test_a_stop_after_a_replica_ignored_the_field_names_the_call_and_exits_4(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run whose window an older replica queued (it stores that call's
    memories `extracted`) exits 0 because recording was found off at the window's first
    turn, or stops without the closing line that names the call's queue id and the
    batch's tag. A stop on an error, and Ctrl-C, keep their own exit code and name the
    call too."""
    srv.takes_source_class, srv.mixed_fleet = False, True
    srv.logging_on = False  # turned off after the import read the policy
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert _ingest_sessions.mixed_call_line("q", "s1", batch) in out
    assert out[-3:] == [
        "Record conversations is off for n, so nothing is stored. Turn it on: loom call "
        "conversation.set_logging org=o namespace=n enabled=true --server http://x",
        "stopped after 0 turn(s)",
        _ingest_sessions.queued_line(1, batch),
    ]
    assert captured.err.strip() == (
        f"{_ingest_sessions.mixed_line(['q'], batch)}\n{CLASS_NOT_APPLIED}"
    )
    assert srv.rows == {}

    srv.logging_on, srv.conflict = True, True
    assert _run("--discover", *EXTRACT) == 6
    batch = srv.posted("conversation.import")[-1]["metadata"]["import_batch"]
    assert _ingest_sessions.mixed_line(["q"], batch) in capsys.readouterr().err

    _interrupt(monkeypatch, srv, "conversation.import", 1)
    assert _run("--discover", *EXTRACT) == 130
    captured = capsys.readouterr()
    [queued] = [line for line in captured.out.splitlines() if line.startswith("queued ")]
    batch = queued.rsplit("import-batch:", 1)[1]
    assert captured.err.strip() == (
        f"{_ingest_sessions.mixed_line(['q'], batch)}\n{CLASS_NOT_APPLIED}"
    )


def test_a_namespace_that_stops_recording_mid_run_has_no_window_queued_or_written(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the run writes a window's turns after the server refused its
    extraction because the namespace stopped recording (a turn the switch, back on,
    then stores is never extracted: a later run reads it as done), or goes on past the
    refusal. The run stops with the recording-off line, no `queued` line and exit 0;
    once recording is on, the rerun queues the window once and writes its turns."""
    srv.logging_on = False  # turned off after the import read the policy
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", *EXTRACT) == 0
    out = _out(capsys)
    assert out[-1] == "stopped after 0 turn(s)"
    assert out[-2].startswith("Record conversations is off for n, so nothing is stored.")
    assert not any(line.startswith("queued ") for line in out)
    assert len(_queued(srv)) == 1  # posted once, and refused
    assert srv.posted("conversation.import") == []

    srv.logging_on = True
    assert _run("--discover", *EXTRACT) == 0
    out = _out(capsys)
    assert (
        "[1/1] claude-code s1: 4 new, 0 already stored, 0 skipped, 1 queued for extraction" in out
    )
    assert len(_queued(srv)) == 2 and len(srv.rows) == 4


def test_the_dry_run_names_the_sessions_a_server_without_the_field_holds_back(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.takes_source_class = False
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", *EXTRACT_LISTED) == 0
    out = _out(capsys)
    cause = _ingest_sessions.UNSUPPORTED.cause
    [line] = [x for x in out if x.startswith("  claude-code  s1  ")]
    assert line.endswith(f"(skipped: not imported: {cause})")
    assert out[-1] == (
        f"would queue no extraction: {cause}, so --apply --extract holds back 1 session(s) to "
        "extract; --apply without --extract imports their turns only"
    )


def test_a_hold_leaves_out_only_the_sessions_with_a_window_to_extract(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server without the field holds back a session that has nothing to
    extract: one whose turns the thread holds already, or one the plugin recorded, which
    is skipped as recorded. Either is counted in the closing line and named `not
    imported`, though a rerun with the setting on, or without --extract, changes
    nothing for it."""
    now = datetime.now(UTC)
    write_claude_session(home, "stored", _said(4), start=now - timedelta(hours=3))
    assert _run("--discover", *APPLY) == 0
    write_claude_session(home, "captured", _said(4), start=now - timedelta(hours=2))
    srv.rows[("captured", "p1")] = {"agent": "claude-code", "msg_id": "p1"}
    write_claude_session(home, "new", _said(4), start=now - timedelta(hours=1))
    srv.takes_source_class = False
    capsys.readouterr()
    assert _run("--discover", *EXTRACT_LISTED) == 0
    listed = _out(capsys)
    cause = _ingest_sessions.UNSUPPORTED.cause
    assert [x for x in listed if "not imported" in x] == [
        x for x in listed if x.startswith("  claude-code  new  ")
    ]
    assert "so --apply --extract holds back 1 session(s) to extract" in listed[-1]
    assert _run("--discover", *EXTRACT) == 4
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert "[1/3] claude-code stored: 0 new, 4 already stored, 0 skipped" in out
    assert "[2/3] claude-code captured: skipped: already recorded in n by another agent, " in (
        "\n".join(out)
    )
    assert f"[3/3] claude-code new: skipped: not imported: {cause}" in out
    assert captured.err.strip() == _ingest_sessions.held_line(_ingest_sessions.UNSUPPORTED, 1)
    assert _queued(srv) == []


def test_a_thread_that_cannot_be_read_stops_the_run_with_what_it_queued(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a failed read of a session's thread in the target is not reported with
    its exit code, or when `--apply` stops without naming the extraction calls it
    queued for the sessions before it (the server runs them anyway) and the undo line
    of the turns they wrote."""
    now = datetime.now(UTC)
    write_claude_session(home, "s1", _said(4), start=now - timedelta(hours=2))
    write_claude_session(home, "s2", _said(4), start=now - timedelta(hours=1))
    srv.unreadable = {"s2"}
    assert _run("--discover", *EXTRACT_LISTED) == 6
    assert "ERROR: could not read thread s2: HTTP 500" in capsys.readouterr().err
    assert _queued(srv) == [] and srv.rows == {}
    assert _run("--discover", *EXTRACT) == 6
    applied = capsys.readouterr()
    assert "ERROR: could not read thread s2: HTTP 500" in applied.err
    out = applied.out.splitlines()
    first = "[1/2] claude-code s1: 4 new, 0 already stored, 0 skipped, 1 queued for extraction"
    assert first in out
    assert re.fullmatch(
        r"queued 1 extraction call\(s\): .* tagged import-batch:imp_[0-9a-f]{16}", out[-2]
    )
    assert UNDO_LINE.match(out[-1])
    assert {tid for tid, _ in srv.rows} == {"s1"}


def test_an_error_names_the_turn_by_its_place_in_the_session(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a turn after the first window is named by its place in its window."""
    srv.conflict_after = 250
    write_claude_session(home, "s1", _said(450))
    assert _run("--discover", *EXTRACT) == 6
    assert "ERROR: thread s1 turn 250 failed: HTTP 409" in capsys.readouterr().err


def test_without_extract_the_import_writes_the_turns_only(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Fails when an import without --extract queues extraction, or reads whether the
    server takes the declared class: its outcome is the turns alone, whatever the
    server's setting. The dry run says what --extract would add, and that a later run
    does not extract the turns this one stores. --extract with --undo or --file is
    refused."""
    srv.takes_source_class = False
    write_claude_session(home, "s1", _said(4))
    write_codex_session(home, "x1", _said(4))
    assert _run("--discover", *LISTED) == 0
    assert _out(capsys)[-1] == (
        "would queue no extraction: --extract has the server extract memories from the 2 "
        "claude-code, codex session(s) (memory.set_from_messages, which calls the server's "
        "model); a later run does not extract the turns this one stores"
    )
    assert _run("--discover", *APPLY) == 0
    assert _queued(srv) == [] and len(srv.rows) == 8
    assert not [x for x in _out(capsys) if "extract" in x]
    assert _run("--undo", UNDO, "--extract", *LISTED) == 2
    assert capsys.readouterr().err.strip() == "ERROR: --undo takes only --namespace and --apply"
    src = tmp_path / "t.md"
    src.write_text("# user\nhi\n# assistant\nhello\n")
    assert _run("--file", str(src), "--extract", "--namespace", "n", "--token", TOKEN) == 2
    refused = capsys.readouterr().err.strip()
    assert refused == "ERROR: --extract applies to session imports, not to --file"


def test_only_the_clients_the_server_reads_as_coding_captures_are_extracted(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the import queues a capture the server does not read as a coding
    session's (a `source:` tag outside `memory_stage.CODING_SOURCES`): its rules, and
    LOOM_MEMORY_EXTRACT_SESSION_CAPTURES=false, would not apply to it."""
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(_said(4)))
    write_cursor_state_db(vscode_user(home, "Cursor"), [cursor_composer("cu1", _said(4))])
    assert _run("--discover", *EXTRACT_LISTED) == 0
    assert (
        "would queue 1 extraction call(s) for 1 session(s) (memory.set_from_messages, which "
        f"calls the server's model{ASSUMES}); gemini sessions import their turns only"
    ) in _out(capsys)
    assert _run("--discover", *EXTRACT) == 0
    assert [b["extra_tags"][0] for b in _queued(srv)] == ["source:cursor"]


def test_the_dry_run_states_the_extraction_count(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_claude_session(home, "s1", _said(450))
    write_codex_session(home, "x1", _said(1))  # too little to extract
    assert _run("--discover", *EXTRACT_LISTED) == 0
    out = _out(capsys)
    assert out[-1] == (
        "would queue 3 extraction call(s) for 1 session(s) (memory.set_from_messages, which "
        f"calls the server's model{ASSUMES})"
    )
    monkeypatch.setattr(_client, "open_request", _no_network)
    assert _run("--discover", "--extract", "--namespace", "n") == 0
    assert _out(capsys)[-1].endswith(
        "; turns already stored not checked without a token and --namespace"
    )


# ---- sessions a plugin captured, the agent, and sessions still being written ------------


@pytest.mark.parametrize("client_id", ["claude-code", "codex"])
def test_a_session_the_plugin_captured_is_skipped(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], client_id: str
) -> None:
    """Fails when the import writes a session the coding-agent plugin recorded in the
    target a second time, under its own agent, and extracts it again."""
    WRITERS[client_id](home, _said(4), datetime.now(UTC) - timedelta(days=1))
    srv.rows[("s1", "p1")] = {"agent": client_id, "msg_id": "p1"}
    srv.rows[("s1", "p2")] = {"agent": client_id, "msg_id": "p2"}
    reason = "skipped: already recorded in n by another agent, such as the coding-agent plugin"
    assert _run("--discover", *LISTED) == 0
    [line] = [x for x in _out(capsys) if x.startswith(f"  {client_id}  s1  ")]
    assert line.endswith(f"({reason})")
    assert _run("--discover", *APPLY) == 0
    assert f"[1/1] {client_id} s1: {reason}" in _out(capsys)
    assert srv.posted("conversation.import") == [] and _queued(srv) == []


def test_a_session_imported_before_is_not_taken_for_a_capture(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", *EXTRACT) == 0
    write_claude_session(home, "s1", _said(6))
    assert _run("--discover", *EXTRACT) == 0
    line = "[1/1] claude-code s1: 2 new, 4 already stored, 0 skipped, 1 queued for extraction"
    assert line in _out(capsys)


@pytest.mark.parametrize("agent", ["*", "-"])
def test_a_wildcard_agent_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    """Fails when the import writes as '*' or '-', which read every agent's turns: it
    could not tell its own turns from the plugin's."""
    monkeypatch.setattr(_client, "open_request", _no_network)
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", "--agent", agent, *APPLY) == 2
    assert capsys.readouterr().err.strip() == (
        "ERROR: --agent names the one agent the import writes as, not '*' or '-'"
    )


@pytest.mark.parametrize(
    ("agent", "env", "clients", "refused"),
    [
        ("claude-code", {}, [], "claude-code"),
        ("codex", {}, ["codex"], "codex"),
        ("me", {"LOOM_AGENT": "me"}, [], "claude-code"),
        ("claude-code", {"LOOM_AGENT": "me"}, [], ""),
        ("claude-code", {}, ["gemini"], ""),
    ],
)
def test_the_plugins_own_agent_is_refused(
    home: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    env: dict[str, str],
    clients: list[str],
    refused: str,
) -> None:
    """Fails when the import writes as the agent the coding-agent plugin records a
    client's sessions as (LOOM_AGENT, ~/.loom/config.json `agent`, else the client id):
    the thread would hold no turn of another agent, so a session the plugin recorded
    would be stored a second time under new msg ids and extracted again."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    write_claude_session(home, "s1", _said(4))
    write_gemini_json(home / ".gemini", "app", "g1", gemini_messages(_said(4)))
    picked = [x for c in clients for x in ("--client", c)]
    rc = _run("--discover", *picked, "--agent", agent, *APPLY)
    err = capsys.readouterr().err
    if refused:
        assert rc == 2 and srv.requests == []
        assert err.strip() == (
            f"ERROR: --agent {agent} is the agent the coding-agent plugin records {refused} "
            "sessions as, so the import could not tell the sessions it recorded; choose "
            "another, such as the default ingest-cli"
        )
    else:
        assert rc == 0 and srv.posted("conversation.import")


def test_the_plugins_agent_comes_from_the_config_file(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".loom").mkdir(exist_ok=True)
    (home / ".loom" / "config.json").write_text(json.dumps({"agent": "laptop"}))
    write_claude_session(home, "s1", _said(4))
    assert _run("--discover", "--agent", "laptop", *APPLY) == 2
    assert "--agent laptop is the agent the coding-agent plugin records" in (
        capsys.readouterr().err
    )


def test_a_session_still_being_written_is_left_out(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the import takes a session its tool may still be writing (the answer
    would be stored cut short): a session whose file, a SQLite store of that one chat
    included (cursor-agent's), changed in the last five minutes, or a session of a store
    of many sessions whose last turn is that recent. Such a store changes with every
    session its tool writes, so its file's time leaves no session out."""
    monkeypatch.setattr(_ingest_sessions, "STILL_WRITTEN_FOR", timedelta(minutes=5))
    now = datetime.now(UTC)
    old = (now - timedelta(days=1)).timestamp()
    write_claude_session(home, "live", _said(4), start=now - timedelta(days=1))
    done = write_claude_session(home, "done", _said(4), start=now - timedelta(days=1))
    os.utime(done, (old, old))
    day_ago = ms(now - timedelta(days=1))
    write_cursor_agent_store(home, "ca-live", cursor_agent_messages(_said(4)), created_ms=day_ago)
    write_opencode_db(
        home / ".local" / "share" / "opencode" / "opencode.db",
        v2=[
            oc_session("o-live", _said(4), start=now - timedelta(seconds=30)),
            oc_session("o-done", _said(4), start=now - timedelta(hours=2)),
        ],
    )
    assert _run("--discover", "--newest", "1", *APPLY) == 0
    out = _out(capsys)
    assert (
        "left out 3 session(s) still being written (changed in the last 5 minutes): "
        "opencode o-live, cursor ca-live, claude-code live"
    ) in out
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"o-done"}


def test_a_session_files_write_ahead_log_counts_and_a_shared_stores_time_does_not(
    tmp_path: Path,
) -> None:
    """Fails when a SQLite file of one session in WAL mode, whose writes land in
    `<file>-wal` first, reads as done while that log changes, or when a store of many
    sessions leaves one out by its file's time."""
    from dataclasses import replace

    now = datetime.now(UTC)
    store = tmp_path / "store.db"
    store.write_bytes(b"")
    old = (now - timedelta(days=1)).timestamp()
    os.utime(store, (old, old))
    day_ago = (now - timedelta(days=1)).isoformat()
    info = SessionInfo("cursor", "c1", "/work/app", store, 0, day_ago, day_ago)
    assert not _ingest_sessions.still_written(info, now)
    (tmp_path / "store.db-wal").write_bytes(b"")
    assert _ingest_sessions.still_written(info, now)
    assert not _ingest_sessions.still_written(replace(info, shared_store=True), now)


def test_a_session_the_dates_leave_out_is_not_named_as_still_being_written(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_ingest_sessions, "STILL_WRITTEN_FOR", timedelta(minutes=5))
    now = datetime.now(UTC)
    write_claude_session(home, "live", _said(4), start=now - timedelta(seconds=30))
    done = write_claude_session(home, "done", _said(4), start=now - timedelta(days=3))
    old = (now - timedelta(days=3)).timestamp()
    os.utime(done, (old, old))
    until = (now - timedelta(days=2)).date().isoformat()
    assert _run("--discover", "--until", until, *APPLY) == 0
    assert not [x for x in _out(capsys) if x.startswith("left out ")]
    assert {b["thread_id"] for b in srv.posted("conversation.import")} == {"done"}


# ---- the status line ----------------------------------------------------------------------


class _Term(io.StringIO):
    """A stream that answers isatty() as told and logs each write with its name."""

    def __init__(self, log: list[tuple[str, str]], name: str, tty: bool) -> None:
        super().__init__()
        self.log, self.name, self.tty = log, name, tty

    def isatty(self) -> bool:
        return self.tty

    def write(self, s: str) -> int:
        self.log.append((self.name, s))
        return super().write(s)


def _status_run(
    monkeypatch: pytest.MonkeyPatch, home: Path, tty: bool
) -> tuple[list[tuple[str, str]], str, str]:
    server = Server()
    server.run_list_answers = [(429, {"Retry-After": "1"})]
    log: list[tuple[str, str]] = []
    out, err = _Term(log, "out", False), _Term(log, "err", tty)
    clock = itertools.count(0.0, 1.0)  # each reading one second after the last
    with monkeypatch.context() as m:
        m.setattr(_client, "open_request", server.urlopen)
        m.setattr(time, "monotonic", lambda: next(clock))
        m.setattr(sys, "stdout", out)
        m.setattr(sys, "stderr", err)
        m.setenv("COLUMNS", "200")
        assert _run("--project", "/work/app", *LISTED) == 0
    return log, out.getvalue(), err.getvalue()


def _sessions(home: Path) -> None:
    start = datetime.now(UTC) - timedelta(days=1)
    for i in range(3):
        write_claude_session(home, f"c{i}", TURNS, start=start + timedelta(minutes=i))


def test_status_line_on_a_terminal_after_two_seconds(
    home: Path, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions(home)
    log, _out_text, err = _status_run(monkeypatch, home, tty=True)
    assert "scanning Claude Code sessions… 1 found" not in err  # within the first 2 s
    assert "\rscanning Claude Code sessions… 2 found" in err
    assert "\rchecking off-the-record marks: 1/3 sessions" in err
    assert "\rwaiting 1 s: the server limits run.list to 10 a second by default" in err
    assert sleeps == [1.0]
    up = False
    for name, text in log:
        if name == "err":
            up = bool(text.replace("\r", "").strip())
        else:
            assert not up, f"stdout written below the status line: {text!r}"
    last = [text for name, text in log if name == "err"][-1]
    assert last.startswith("\r") and not last.strip()


def test_no_status_line_without_a_terminal(
    home: Path, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions(home)
    _, tty_out, _ = _status_run(monkeypatch, home, tty=True)
    _, plain_out, plain_err = _status_run(monkeypatch, home, tty=False)
    assert "\r" not in plain_err and plain_err == ""
    assert plain_out == tty_out
    assert _summary(plain_out.splitlines()).startswith("would import 3 session(s)")


# ---- the undo line ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "token", "named"),
    [
        pytest.param((), jwt({"org": "o"}), "--namespace n --server-url http://x", id="token_org"),
        pytest.param((), TOKEN, "--namespace n --server-url http://x --org o", id="other_org"),
        pytest.param(
            ("--org", "dev"), TOKEN, "--namespace n --server-url http://x", id="default_org"
        ),
        pytest.param(
            ("--server-url", "https://loom.example.com/", "--profile", "staging"),
            jwt({"org": "o"}),
            "--namespace n --server-url https://loom.example.com --profile staging",
            id="profile",
        ),
        pytest.param(
            (
                "--namespace",
                "team docs",
                "--server-url",
                "http://[::1]:7777",
                "--profile",
                "my staging",
            ),
            TOKEN,
            "--namespace 'team docs' --server-url 'http://[::1]:7777' --profile 'my staging' "
            "--org o",
            id="quoted",
        ),
    ],
)
def test_the_undo_line_names_where_the_batch_is(
    argv: tuple[str, ...], token: str, named: str
) -> None:
    """Fails when the line leaves out the server, the `--profile` the import was given or
    an org that is not the token's, names an org the token alone gives, or prints a value
    a shell would split."""
    target = import_target(_args("--namespace", "n", *argv), token, UNDO)
    line = undo_line(target)
    assert line == f"undo: loom ingest-transcript --undo {UNDO} {named}"
    later = _printed(line)
    assert (later.undo, later.namespace, later.server_url, later.profile or "") == (
        target.batch,
        target.namespace,
        target.base,
        target.profile,
    )
    assert prepare_args(later) is None and ingest_mode(later) == "undo"


@pytest.mark.parametrize(
    ("token", "org"), [(jwt({"org": "acme"}), "acme"), (TOKEN, "")], ids=["token_org", "no_org"]
)
def test_the_undo_line_of_an_import_given_a_token_names_the_org_it_signs_for(
    token: str, org: str
) -> None:
    """Fails when the undo of an import given `--token` and no `--org` leaves out the
    org that token signs for (run from a shell that resolves another token, it counts
    the batch of that name in another org), or names an org for a token that names
    none."""
    args = _parse("--server-url", "http://x", "--namespace", "n", "--token", token)
    line = undo_line(import_target(args, token, UNDO))
    named = f" --org {org}" if org else ""
    assert (
        line
        == f"undo: loom ingest-transcript --undo {UNDO} --namespace n --server-url http://x{named}"
    )
    assert _printed(line).org == org


def test_the_undo_line_names_its_server_without_a_credential() -> None:
    """Fails when the line prints the `user:password@` of the server the import wrote
    to, or names another server than that one."""
    args = _parse("--server-url", "https://ci:s3cret@staging.example", "--namespace", "n")
    line = undo_line(import_target(args, TOKEN, UNDO))
    assert "s3cret" not in line
    assert _printed(line).server_url == "https://staging.example"


def test_the_undo_line_joins_a_namespace_that_begins_with_a_dash_to_its_option() -> None:
    """Fails when a namespace that begins with `-` is printed as a word of its own,
    which the parser of the undo reads as an option."""
    line = undo_line(import_target(_parse("--namespace=-team"), TOKEN, UNDO))
    assert "--namespace=-team" in shlex.split(line)
    assert _printed(line).namespace == "-team"


def _turn_on(*argv: str) -> str:
    """The call a run given `argv` prints for a namespace whose recording is off."""
    target = import_target(_parse("--org", "o", *argv), TOKEN, UNDO)
    line = recording_off_line(target.org, target.namespace, None, None, target.session)
    return line.split(", or with ")[1].removesuffix(" and an admin token.")


def test_the_call_that_turns_recording_on_names_the_server_the_run_was_given() -> None:
    """Fails when the printed call leaves out the server or the profile the import was
    given, so it turns recording on at the server the shell resolves; when it carries
    `--org`, which its `org` field already names; when a run given neither prints an
    option; or when a namespace with a space is more than one word."""
    call = _turn_on("--namespace", "n", "--server-url", "http://x")
    assert (
        call
        == "loom call conversation.set_logging org=o namespace=n enabled=true --server http://x"
    )
    assert session_of(call) == (None, "http://x", None)
    assert _turn_on("--namespace", "n") == (
        "loom call conversation.set_logging org=o namespace=n enabled=true"
    )
    spaced = _turn_on("--namespace", "team docs", "--server-url", "http://x", "--profile", "work")
    assert spaced == (
        "loom call conversation.set_logging org=o 'namespace=team docs' enabled=true "
        "--server http://x --profile work"
    )
    assert session_of(spaced) == (None, "http://x", "work")
    assert shlex.split(spaced)[4] == "namespace=team docs"


@pytest.mark.parametrize("profile", ["default", "staging"])
def test_the_undo_line_names_the_server_a_session_chose(
    home: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    profile: str,
) -> None:
    """Fails when an import no flag gave a server prints a line without the server its
    `loom login` session chose, or names a profile or an org no flag named."""
    sign_in(empty_home(monkeypatch, home), **{profile: ("http://s.example", "T1")})
    if profile != "default":
        monkeypatch.setenv("LOOM_PROFILE", profile)
    write_claude_session(home, "c1", TURNS)
    args = _parse("--discover", "--namespace", "n", "--apply")
    assert args.func(args) == 0
    assert srv.headers[-1]["Authorization"] == "Bearer T1"
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert _out(capsys)[-1] == (
        f"undo: loom ingest-transcript --undo {batch} --namespace n --server-url http://s.example"
    )


def test_an_import_stopped_by_an_error_prints_the_undo_line(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session import a server error stops after it stored a turn ends
    without the line that removes that turn."""
    write_claude_session(home, "c1", TURNS)
    answer, sent = srv.urlopen, itertools.count(1)

    def urlopen(req: Any, timeout: float = 0) -> Any:
        if req.full_url.endswith("/conversation.import") and next(sent) == 2:
            raise http_error(req.full_url, 500)
        return answer(req, timeout)

    monkeypatch.setattr(_client, "open_request", urlopen)
    assert _run("--discover", *APPLY) == 6
    assert UNDO_LINE.match(_out(capsys)[-1])


def _stored_then(srv: Server, monkeypatch: pytest.MonkeyPatch, stop: str) -> None:
    """Every turn post is stored and then answered as `stop` says: no answer, a proxy's
    504, or an answer that ignored `ts`."""
    if stop == "ignored":
        srv.ignored_args = ["ts"]
        return
    answer = srv.urlopen

    def urlopen(req: Any, timeout: float = 0) -> Any:
        stored = answer(req, timeout)
        if req.full_url.endswith(("/conversation.import", "/conversation.append")):
            raise TimeoutError("timed out") if stop == "timeout" else http_error(req.full_url, 504)
        return stored

    monkeypatch.setattr(_client, "open_request", urlopen)


@pytest.mark.parametrize(("stop", "rc"), [("timeout", 1), ("gateway", 6), ("ignored", 4)])
def test_an_import_stopped_on_its_first_turn_prints_the_undo_line(
    home: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stop: str,
    rc: int,
) -> None:
    """Fails when an import that stops on its first post, which may have stored the turn,
    ends without the undo line: a rerun finds the turn stored and `--undo` of its own
    batch never removes it."""
    write_claude_session(home, "c1", TURNS)
    _stored_then(srv, monkeypatch, stop)
    assert _run("--discover", *APPLY) == rc
    [undo] = [line for line in _out(capsys) if UNDO_LINE.match(line)]
    assert [r["metadata"]["import_batch"] for r in srv.rows.values()] == [undo.split()[4]]


@pytest.mark.parametrize(("write", "stop", "rc"), [(_md, "timeout", 1), (_jsonl, "ignored", 4)])
def test_a_file_import_stopped_on_its_first_turn_prints_the_undo_line(
    home: Path,
    tmp_path: Path,
    srv: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write: Callable[[Path, Path], tuple[Path, str]],
    stop: str,
    rc: int,
) -> None:
    src, _ = write(home, tmp_path)
    _stored_then(srv, monkeypatch, stop)
    assert _run("--file", str(src), *FILE[:4]) == rc
    [undo] = [line for line in _out(capsys) if UNDO_LINE.match(line)]
    assert [r["metadata"]["import_batch"] for r in srv.rows.values()] == [undo.split()[4]]


def test_an_import_that_stored_nothing_prints_no_undo_line(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A first turn the server answers as not stored leaves nothing to undo."""
    write_claude_session(home, "c1", TURNS)
    srv.logging_on = False
    assert _run("--discover", *APPLY) == 0
    assert not any(UNDO_LINE.match(line) for line in _out(capsys))


def test_the_printed_undo_asks_the_server_the_import_wrote_to(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the printed command, run in a shell whose `LOOM_BASE_URL` and session
    name other servers, asks one of them, or sends another org than the import wrote
    under: a server without the batch answers that it holds no turns, exit 0."""
    empty_home(monkeypatch, home)
    write_claude_session(home, "c1", TURNS)
    assert _run("--discover", *APPLY) == 0
    line = _out(capsys)[-1]
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    sign_in(home, default=("https://other.example", "T9"))
    monkeypatch.setenv("LOOM_BASE_URL", "https://env.example")
    srv.undo_answers = [(200, {}, {"turns_removed": 2, "threads": 1, "more": False})]
    later = _printed(line, "--token", TOKEN)
    assert later.func(later) == 0 and dry_run_hint(later, 0) == APPLY_HINT
    assert later.server_url == "http://x"
    assert srv.posted("conversation.undo_import") == [
        {"org": "o", "namespace": "n", "batch_id": batch, "dry_run": True}
    ]


def test_the_printed_undo_signs_with_the_profile_the_import_was_given(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import signed by `--profile` prints a command the shell's default
    session signs: another principal's undo removes nothing and exits 0."""
    sign_in(
        empty_home(monkeypatch, home),
        default=("https://other.example", "T9"),
        staging=("http://x", "T1"),
    )
    write_claude_session(home, "c1", TURNS)
    assert _run("--discover", "--namespace", "n", "--profile", "staging", "--apply") == 0
    line = _out(capsys)[-1]
    batch = srv.posted("conversation.import")[0]["metadata"]["import_batch"]
    assert line == (
        f"undo: loom ingest-transcript --undo {batch} --namespace n --server-url http://x "
        "--profile staging --org o"
    )
    srv.undo_answers = [(200, {}, {"turns_removed": 2, "threads": 1, "more": False})]
    later = _printed(line)
    assert later.func(later) == 0
    assert later.server_url == "http://x"
    assert srv.headers[-1]["Authorization"] == "Bearer T1"
    assert srv.posted("conversation.undo_import")[-1]["org"] == "o"


# ---- undo -------------------------------------------------------------------------------


def _undo(*extra: str) -> int:
    return _run("--undo", UNDO, "--namespace", "n", "--token", TOKEN, *extra)


def test_undo_dry_run_counts_and_apply_loops_until_done(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.undo_answers = [(200, {}, {"turns_removed": 5, "threads": 2, "more": False})]
    args = _args("--undo", UNDO, "--namespace", "n", "--token", TOKEN)
    assert args.func(args) == 0 and dry_run_hint(args, 0) == APPLY_HINT
    assert _out(capsys) == [
        f"would remove 5 turns of batch {UNDO} from n and change 2 threads (turns or titles); "
        "turns removed this way are not imported again by a later run"
    ]
    assert srv.posted("conversation.undo_import") == [
        {"org": "o", "namespace": "n", "batch_id": UNDO, "dry_run": True}
    ]
    srv.requests.clear()
    srv.undo_answers = [
        (200, {}, {"turns_removed": 1000, "threads": 3, "more": True}),
        (200, {}, {"turns_removed": 2, "threads": 1, "more": False}),
    ]
    assert _undo("--apply") == 0
    assert _out(capsys) == [
        "removed 1000 turns…",
        "removed 1002 turns…",
        f"✓ removed 1002 turns of batch {UNDO} from n",
    ]
    assert (
        srv.posted("conversation.undo_import")
        == [{"org": "o", "namespace": "n", "batch_id": UNDO}] * 2
    )
    srv.undo_answers = [(200, {}, {"turns_removed": 0, "threads": 0, "more": False})]
    assert _undo("--apply") == 0
    assert _out(capsys) == [f"batch {UNDO} holds no live turns you wrote in n"]


def test_undo_dry_run_names_the_titles_a_stopped_apply_left(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the dry run after an `--apply` that stopped before it blanked the titles
    of the threads it emptied says the batch is gone and drops the `--apply` hint."""
    srv.undo_answers = [(200, {}, {"turns_removed": 0, "threads": 2, "more": False})]
    args = _args("--undo", UNDO, "--namespace", "n", "--token", TOKEN)
    assert args.func(args) == 0 and dry_run_hint(args, 0) == APPLY_HINT
    assert _out(capsys) == [
        f"would blank the titles of 2 threads a stopped --apply of batch {UNDO} emptied in n; "
        "the batch holds no live turns you wrote"
    ]


def test_undo_follows_a_call_that_only_blanks_titles(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A call that blanks the titles an earlier call left removes no turn and may ask for
    more, and an apply that only blanks titles says so rather than that the batch holds
    nothing; a call that changed nothing and asks for more is an error."""
    srv.undo_answers = [
        (200, {}, {"turns_removed": 0, "threads": 10, "more": True}),
        (200, {}, {"turns_removed": 0, "threads": 2, "more": False}),
    ]
    assert _undo("--apply") == 0
    assert _out(capsys) == [
        f"✓ blanked the titles of 12 threads a stopped --apply of batch {UNDO} emptied in n"
    ]
    assert len(srv.posted("conversation.undo_import")) == 2
    srv.undo_answers = [
        (200, {}, {"turns_removed": 4, "threads": 1, "more": True}),
        (200, {}, {"turns_removed": 0, "threads": 0, "more": True}),
    ]
    assert _undo("--apply") == 6
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["removed 4 turns…"]
    assert captured.err.splitlines() == [
        "removed 4 turns before the error",
        "ERROR: undo failed: the server removed nothing this call; run the same command "
        "again to remove what is left",
    ]


def test_undo_refuses_without_the_op(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.ops = ["conversation.append"]
    assert _undo("--apply") == 4
    assert capsys.readouterr().err.strip() == (
        "ERROR: server at http://x does not support conversation.undo_import; upgrade the "
        "server before undoing an import"
    )
    assert srv.posted("conversation.undo_import") == []


def test_undo_404_after_capability_says_run_again(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.undo_answers = [(404, {}, {})]
    assert _undo("--apply") == 6
    assert capsys.readouterr().err.strip() == (
        "ERROR: a server replica does not serve conversation.undo_import yet; run the same "
        "command again"
    )


def test_undo_retries_a_busy_503_then_succeeds(
    home: Path, srv: Server, sleeps: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    srv.undo_answers = [(503, {}, {}), (200, {}, {"turns_removed": 4, "more": False})]
    assert _undo("--apply") == 0
    assert sleeps == [2.0]
    captured = capsys.readouterr()
    assert captured.err.splitlines() == ["the server is busy (503); retrying in 2 s"]
    assert captured.out.splitlines()[-1] == f"✓ removed 4 turns of batch {UNDO} from n"


def test_undo_503_after_three_retries_exits_6(
    home: Path, srv: Server, sleeps: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    srv.undo_answers = [(200, {}, {"turns_removed": 10, "more": True})]
    srv.undo_answers += [(503, {"Retry-After": "1"}, {})] * 4
    assert _undo("--apply") == 6
    assert sleeps == [1.0, 1.0, 1.0]
    assert capsys.readouterr().err.splitlines() == [
        *["the server is busy (503); retrying in 1 s"] * 3,
        "removed 10 turns before the error",
        "ERROR: undo failed: HTTP 503 E503: no; run the same command again to remove what is left",
    ]


def test_undo_other_http_error_prints_the_error_line(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.undo_answers = [(500, {}, {})]
    assert _undo("--apply") == 6
    assert capsys.readouterr().err.strip() == (
        "ERROR: undo failed: HTTP 500 E500: no; run the same command again to remove what is left"
    )


def test_undo_timeout_says_run_again(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = srv.urlopen

    def urlopen(req: Any, timeout: float = 0) -> Any:
        if req.full_url.endswith("/conversation.undo_import"):
            assert timeout == 120.0
            raise TimeoutError("timed out")
        return answer(req, timeout)

    monkeypatch.setattr(_client, "open_request", urlopen)
    assert _undo("--apply") == 1
    assert capsys.readouterr().err.strip() == (
        "ERROR: undo failed: no answer from http://x within 120 s (TimeoutError); run the "
        "same command again to remove what is left"
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("--undo", "imp_0123", "--namespace", "n"), "--undo needs an imp_… batch id"),
        (("--undo", UNDO, "--project", "x"), "--undo takes only --namespace and --apply"),
        (("--undo", UNDO, "--retention-days", "3"), "--undo takes only --namespace and --apply"),
    ],
)
def test_undo_takes_only_a_batch_and_a_namespace(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    message: str,
) -> None:
    monkeypatch.setattr(_client, "open_request", _no_network)
    assert _run(*argv) == 2
    assert capsys.readouterr().err.strip() == f"ERROR: {message}"


# ---- the target's switch, conflicts, and the tools' stores --------------------------------


def test_logging_off_names_the_owner_action(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.recording = False
    write_claude_session(home, "s1", TURNS)
    assert _run("--discover", *APPLY) == 0
    assert _out(capsys)[-1] == (
        "Record conversations is off for n, so nothing is stored. Turn it on: loom call "
        "conversation.set_logging org=o namespace=n enabled=true --server http://x"
    )
    assert srv.posted("conversation.import") == []


def test_logging_off_names_admins_on_a_shared_namespace(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.recording, srv.own, srv.owner_email = False, False, "owner@x"
    srv.grants = [{"subject": f"a{i}@x", "role": "admin"} for i in range(3)]
    srv.grants.append({"subject": "w@x", "role": "writer"})
    write_claude_session(home, "s1", TURNS)
    assert _run("--discover", *APPLY) == 0
    assert _out(capsys)[-1] == (
        "Record conversations is off for n, so nothing is stored. A namespace admin (owner@x, "
        "a0@x, a1@x) turns it on on the dashboard's Conversations page, or with loom call "
        "conversation.set_logging org=o namespace=n enabled=true --server http://x and an "
        "admin token."
    )
    srv.grants, srv.owner_email = [], ""
    assert _run("--discover", *APPLY) == 0
    assert "A namespace admin turns it on on the dashboard's" in _out(capsys)[-1]
    assert srv.posted("conversation.import") == []


def test_embedding_conflict_names_the_thread(
    home: Path, srv: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.conflict = True
    write_claude_session(home, "s1", TURNS)
    assert _run("--discover", *APPLY) == 6
    assert capsys.readouterr().err.strip() == (
        "ERROR: thread s1 turn 0 failed: HTTP 409 EMBEDDING_KEY_CONFLICT: x"
    )


def _state(home: Path) -> dict[str, str]:
    return {
        str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
        if p.is_file()
        else "dir"
        for p in sorted(home.rglob("*"))
    }


def test_nothing_in_a_tool_directory_changes(home: Path, srv: Server) -> None:
    write_claude_session(home, "c1", FOUR)
    write_codex_session(home, "x1", FOUR)
    root = home / ".gemini"
    write_gemini_registry(root, "app", "/work/app")
    write_gemini_json(root, "app", "g1", gemini_messages(FOUR))
    data = home / ".local" / "share" / "opencode"
    write_opencode_db(
        data / "opencode.db", v2=[oc_session("o2", FOUR)], v1=[oc_session("o1", FOUR)]
    )
    code = vscode_user(home)
    write_vscode_json(code, "ws1", "v1", vscode_requests(FOUR))
    write_vscode_jsonl(
        code, "ws2", "v2", [{"kind": 0, "v": vscode_state("v2", vscode_requests(FOUR))}]
    )
    write_copilot_cli_events(home, "p1", copilot_events("p1", FOUR))
    write_cursor_state_db(vscode_user(home, "Cursor"), [cursor_composer("k1", FOUR)])
    write_cursor_agent_store(home, "a1", cursor_agent_messages(FOUR))
    before = _state(home)
    assert _run("--discover", *LISTED) == 0
    assert _run("--discover", *APPLY) == 0
    assert len(srv.posted("conversation.import")) == 10 * 4
    assert _state(home) == before


# What `post_turn` answers after its exit code and the answer, for a request it built.
_BUILT: dict[str, tuple[bool, ...]] = {"post_op": (), "post_turn": (True,)}


def _session_send(sender: str, base: str, headers: dict[str, str]) -> tuple[Any, ...]:
    """Send one call through `post_op` or `post_turn`: (its exit code, the answer), and
    for `post_turn` whether a request was built."""
    if sender == "post_op":
        reply = _ingest_http.post_op(base, headers, "run.list", {}, timeout=1)
        return reply.rc, reply.body
    return _ingest_http.post_turn(
        base, headers, {"content": "hi"}, use_import=True, thread_id="t", index=0, written=0
    )


def test_a_call_that_fails_names_the_server_without_a_credential(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the line of a call that got no answer, or of a server that lacks an
    op, holds the query or the fragment of the server's address."""
    base = "https://loom.example/base?key=word#frag"
    headers = {"Content-Type": "application/json"}

    def urlopen(req: Any, timeout: float = 0) -> Any:
        if not req.full_url.endswith("/ops.capabilities"):
            raise TimeoutError("timed out")
        reply = io.BytesIO(b'{"ops": []}')
        reply.status = 200  # type: ignore[attr-defined]
        return reply

    monkeypatch.setattr(_client, "open_request", urlopen)
    reply = _ingest_http.post_op(base, headers, "run.list", {}, timeout=1)
    assert reply.error == "no answer from https://loom.example/base within 1 s (TimeoutError)"
    assert _session_send("post_turn", base, headers) == (1, {}, True)
    assert _ingest_http.checked_ops(base, headers, "run.list", "listing runs") == (4, {})
    assert capsys.readouterr().err.splitlines() == [
        "ERROR: thread t turn 0: no answer from https://loom.example/base "
        "(TimeoutError: timed out); 0 turn(s) were written before it",
        "ERROR: server at https://loom.example/base does not support run.list; upgrade the "
        "server before listing runs",
    ]


def test_a_call_no_request_is_built_for_names_its_reason_by_class_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a call to an address the standard library builds no request from ends
    in its exception, or in a line that holds the exception's text, which quotes part
    of the address. The call goes through the real transport, which opens no
    connection for such an address."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the call opened a connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    base = "http://loom.example/a b"
    headers = {"Content-Type": "application/json"}
    reason = "no request can be sent to this address (InvalidURL)"
    reply = _ingest_http.post_op(base, headers, "run.list", {}, timeout=1)
    assert (reply.status, reply.body, reply.error, reply.rc) == (0, {}, reason, 7)
    assert _session_send("post_turn", base, headers) == (7, {}, False)
    assert capsys.readouterr().err == f"ERROR: thread t turn 0: {reason}\n"


def test_a_call_to_an_address_with_a_credential_is_refused_before_a_request_is_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a call to an address that holds a `user:password@` reaches the
    opener, or ends other than with the refusal, which holds no part of the credential."""

    def opened(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the call reached the opener")

    monkeypatch.setattr(_client, "open_request", opened)
    base = "https://robot:s3cret@loom.example/base"
    headers = {"Content-Type": "application/json"}
    refusal = "https://loom.example/base: give the server's address alone, without user:password@"
    reply = _ingest_http.post_op(base, headers, "run.list", {}, timeout=1)
    assert (reply.status, reply.body, reply.error, reply.rc) == (0, {}, refusal, 7)
    assert _session_send("post_turn", base, headers) == (7, {}, False)
    assert capsys.readouterr().err == f"ERROR: thread t turn 0: {refusal}\n"


def test_an_import_stopped_by_a_network_error_prints_the_undo_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import whose post was built and then met a network error ends
    without the undo line: a connection can break after the server stored the turn."""

    def broken(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(_client, "open_request", broken)
    target = _ingest_sessions.ImportTarget(
        "https://loom.example", {}, "acme", "docs", "bot", "imp_0123456789abcdef"
    )
    tally = _ingest_sessions.Tally()
    turn = ExportTurn("user", "hello", "m1", None)
    _ingest_sessions.import_turns(
        target, thread_id="t", turns=[turn], source="", use_import=True, tally=tally
    )
    assert (tally.rc, tally.maybe_stored, tally.written) == (7, True, 0)
    assert _ingest_sessions.finish_import(target, tally, "done", use_import=True) == 7
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and out[0].startswith("undo: loom ingest-transcript --undo imp_")


@pytest.mark.parametrize("sender", ["post_op", "post_turn"])
def test_a_sessions_401_is_refreshed_once_and_the_headers_keep_the_new_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: str
) -> None:
    """Fails when an import signed by a `loom login` session stops at the first call
    after its access token expired, or leaves the expired token for the calls after it."""
    sign_in(empty_home(monkeypatch, tmp_path), default=("https://loom.example", "T1"))
    args = argparse.Namespace()
    token, _source = _client.connect(args)
    asked = refreshes(monkeypatch)
    seen = bearer_server(monkeypatch, {"T2"}, b'{"stored": 1}')
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    assert _session_send(sender, args.server_url, headers) == (0, {"stored": 1}, *_BUILT[sender])
    assert headers["Authorization"] == "Bearer T2"
    assert _session_send(sender, args.server_url, headers) == (0, {"stored": 1}, *_BUILT[sender])
    assert [bearer for _url, bearer in seen] == ["T1", "T2", "T2"] and len(asked) == 1


@pytest.mark.parametrize("sender", ["post_op", "post_turn"])
def test_a_second_401_after_the_refresh_is_exit_code_six(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sender: str,
) -> None:
    sign_in(empty_home(monkeypatch, tmp_path), default=("https://loom.example", "T1"))
    args = argparse.Namespace()
    token, _source = _client.connect(args)
    asked = refreshes(monkeypatch)
    seen = bearer_server(monkeypatch, set())
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    assert _session_send(sender, args.server_url, headers) == (6, {}, *_BUILT[sender])
    assert [bearer for _url, bearer in seen] == ["T1", "T2"] and len(asked) == 1
    # A token that is no session's is sent once, as it was.
    minted = {"Content-Type": "application/json", "Authorization": "Bearer minted"}
    assert _session_send(sender, args.server_url, minted) == (6, {}, *_BUILT[sender])
    assert minted["Authorization"] == "Bearer minted" and len(seen) == 3 and len(asked) == 1
    capsys.readouterr()


def _refused(code: str, **detail: Any) -> urllib.error.HTTPError:
    """A 429 that names its `code` and `detail` in Loom's error envelope."""
    body = json.dumps({"detail": {"code": code, "message": "retry shortly", **detail}})
    return urllib.error.HTTPError(
        "https://loom.example", 429, "Too Many Requests", Message(), io.BytesIO(body.encode())
    )


def _answering(monkeypatch: pytest.MonkeyPatch, *answers: Any) -> list[str]:
    """Answer each call with the next of `answers`, raising an exception; the URLs sent."""
    queue, sent = list(answers), []

    def urlopen(req: Any, timeout: float = 0) -> Any:
        sent.append(req.full_url)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(_client, "open_request", urlopen)
    return sent


# A request pool's refusal of a batch call before the pool is full.
_SHED = {"reason": "requests", "criticality": "batch", "retry_after_s": 3}


@pytest.mark.parametrize("sender", ["post_op", "post_turn"])
def test_a_call_the_request_pool_refused_is_sent_once_more_after_its_wait(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float], sender: str
) -> None:
    """Fails when a turn the server's request pool refused before it ran (a 429
    `SERVER_BUSY` that names its `criticality`, which `conversation.import` meets once
    the pool holds the batch share) stops the import, or is sent again before the wait
    the refusal names."""
    sent = _answering(monkeypatch, _refused("SERVER_BUSY", **_SHED), Resp({"stored": 1}))
    headers = {"Content-Type": "application/json"}
    reply = _session_send(sender, "https://loom.example", headers)
    assert reply == (0, {"stored": 1}, *_BUILT[sender])
    assert sleeps == [3.0] and len(sent) == 2


def test_a_second_refusal_and_a_rate_limit_are_the_callers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sleeps: list[float]
) -> None:
    """Fails when a turn the request pool refuses twice is sent a third time, or when a
    429 that names no `criticality` (a rate limit, which `ledger_mark` waits out on its
    own) is sent again by the opener, or reaches its caller without its envelope."""
    base, headers = "https://loom.example", {"Content-Type": "application/json"}
    sent = _answering(
        monkeypatch,
        _refused("SERVER_BUSY", **_SHED),
        _refused("SERVER_BUSY", **_SHED),
        _refused("RATE_LIMITED", retry_after_s=3),
    )
    assert _session_send("post_turn", base, headers) == (6, {}, True)
    limited = _ingest_http.post_op(base, headers, "run.list", {}, timeout=1)
    assert (limited.status, limited.error) == (429, "HTTP 429 RATE_LIMITED: retry shortly")
    assert sleeps == [3.0] and len(sent) == 3
    assert capsys.readouterr().err == (
        "ERROR: thread t turn 0 failed: HTTP 429 SERVER_BUSY: retry shortly\n"
    )


# ---- the notes of a run's answers ---------------------------------------------------------


def _noted_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
    noted: bool,
    knobs: Callable[[Server], None] = lambda server: None,
    interrupt: int = 0,
) -> tuple[int, str, str, list[dict[str, Any]]]:
    """One run against a fresh stand-in, under one batch id so two runs print the same
    standard output: (exit code, standard output, standard error, the answers given).
    `noted` puts `NOTED`'s keys on every turn write's answer, and `interrupt` is the turn
    write a Ctrl-C arrives in."""
    server = Server()
    if noted:
        server.ignored_args, server.degraded = NOTED["ignored_args"], NOTED["degraded"]
    knobs(server)
    monkeypatch.setattr(_client, "open_request", server.urlopen)
    if interrupt:
        _interrupt(monkeypatch, server, "conversation.import", interrupt)
    for module in (_ingest_sessions, shell):
        monkeypatch.setattr(module, "new_batch_id", lambda: UNDO)
    rc = _run(*argv)
    printed = capsys.readouterr()
    return rc, printed.out, printed.err, [answer for _op, answer in server.answered]


def _two_sessions(home: Path) -> None:
    now = datetime.now(UTC)
    write_claude_session(home, "c1", TURNS, start=now - timedelta(hours=2))
    write_claude_session(home, "c2", TURNS, start=now - timedelta(hours=1))


def test_a_session_import_ends_with_the_notes_of_its_answers(
    home: Path,
    sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a session import whose turn answers name a field the server did not
    apply and a part it could not read prints its counts and names neither, prints a line
    a call, or leaves the number of calls out; and when a note changes standard output
    or the exit code, or a run without one prints a line more than its counts."""
    _two_sessions(home)
    rc, out, err, _ = _noted_run(monkeypatch, capsys, "--discover", *APPLY, noted=False)
    assert (rc, err) == (0, "")
    noted = _noted_run(monkeypatch, capsys, "--discover", *APPLY, noted=True)
    assert noted[:2] == (rc, out)
    assert carrying(noted[3], "degraded", "zz_part") >= 2
    assert noted[2] == run_notes_of(noted[3])


def test_an_import_in_a_mixed_fleet_orders_its_notes_by_their_calls(
    home: Path,
    sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the notes of an import are not ordered by the number of answers that
    carried each, or come ahead of the line that closes the run: seven turn answers that
    could not read a part come before the one extraction answer that did not apply
    `source_class`, both after the closing line, and the run still exits 4."""

    def mixed(server: Server) -> None:
        server.takes_source_class, server.mixed_fleet = False, True

    def degraded(server: Server) -> None:
        mixed(server)
        server.degraded = ["zz_part"]

    write_claude_session(home, "s1", _said(4) + [("assistant", "ok")] * 3)
    rc, out, err, _ = _noted_run(
        monkeypatch, capsys, "--discover", *EXTRACT, noted=False, knobs=mixed
    )
    assert rc == 4 and err == f"{_ingest_sessions.mixed_line(['q'], UNDO)}\n{CLASS_NOT_APPLIED}\n"
    noted = _noted_run(monkeypatch, capsys, "--discover", *EXTRACT, noted=False, knobs=degraded)
    assert noted[:2] == (rc, out)
    turns = carrying(noted[3], "degraded", "zz_part")
    assert turns > carrying(noted[3], "ignored_args", "source_class") == 1
    assert noted[2] == (
        f"{_ingest_sessions.mixed_line(['q'], UNDO)}\n"
        + in_calls("degraded: zz_part", turns)
        + f"{CLASS_NOT_APPLIED}\n"
    )


def test_an_import_stopped_on_an_ignored_ts_names_the_field_after_its_error(
    home: Path, srv: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the stop on an ignored `ts` loses its error line or its exit code 4 to
    the run's notes, or when the answer that stopped the run is not counted."""
    write_claude_session(home, "c1", TURNS)
    _stored_then(srv, monkeypatch, "ignored")
    assert _run("--discover", *APPLY) == 4
    assert capsys.readouterr().err.splitlines()[-2:] == [
        "ERROR: server ignored ts/source_class on conversation.import; aborting import",
        "not applied by the server: ts (in 1 call)",
    ]


def test_an_interrupted_import_ends_with_the_notes_of_the_turns_it_sent(
    home: Path,
    sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when Ctrl-C during an import drops the notes of the turns answered before
    it, counts the turn in flight, or changes exit code 130 or standard output."""
    _two_sessions(home)
    rc, out, err, _ = _noted_run(
        monkeypatch, capsys, "--discover", *APPLY, noted=False, interrupt=4
    )
    assert (rc, err) == (130, "")
    noted = _noted_run(monkeypatch, capsys, "--discover", *APPLY, noted=True, interrupt=4)
    assert noted[:2] == (rc, out)
    assert carrying(noted[3], "degraded", "zz_part") == 3
    assert noted[2] == run_notes_of(noted[3])


def test_capabilities_follow_a_cut_catalogue_to_its_last_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the ops a catalogue cut to its budget left out are not read through its
    `next_cursor`, or when a page whose cursor does not read on is followed."""
    pages = {
        None: {"ops": [{"name": "a.one", "request_fields": ["x"]}], "next_cursor": "a.one"},
        "a.one": {"ops": [{"name": "b.two", "request_fields": ["y"]}], "next_cursor": "a.one"},
    }
    sent: list[str | None] = []

    def post_op(
        base: str, headers: dict[str, str], op: str, body: dict[str, Any], *, timeout: float
    ) -> _ingest_http.OpReply:
        sent.append(body.get("cursor"))
        return _ingest_http.OpReply(200, pages[body.get("cursor")], "", 0)

    monkeypatch.setattr(_ingest_http, "post_op", post_op)
    fields, r = _ingest_http.capabilities("http://loom.example.com", {})
    assert fields == {"a.one": {"x"}, "b.two": {"y"}} and r.rc == 0
    assert sent == [None, "a.one"]
