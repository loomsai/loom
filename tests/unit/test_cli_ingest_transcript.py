"""`loom ingest-transcript`: the default thread follows the file's path, each
turn's msg_id follows its content so a re-ingest adds only new turns, a dry
run prints sizes and never the text, and an HTTP error prints Loom's code and
message, never the raw body."""

from __future__ import annotations

import argparse
import io
import json
import os
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import _ingest_sessions, shell
from tests.unit.cli_notes import NOTED, run_notes_of
from tests.unit.transcript_fakes import Server as _ImportServer
from tests.unit.transcript_source_fixtures import clean_client_env


class _Resp:
    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return b"{}"


class _Server:
    """conversation.append's dedup: a (thread_id, msg_id) that landed is skipped."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    def urlopen(self, req: Any, timeout: float = 0) -> _Resp:
        body = json.loads(req.data)
        self.rows.setdefault((body["thread_id"], body["msg_id"]), body)
        return _Resp()


@pytest.fixture(autouse=True)
def _no_real_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test reads this machine's sessions, plugin records or Loom config. A session
    file a test writes changed a moment ago: none is left out as still being written."""
    clean_client_env(monkeypatch, tmp_path)
    monkeypatch.setattr(_ingest_sessions, "STILL_WRITTEN_FOR", timedelta(0))


def _args(src: Path, **kw: Any) -> argparse.Namespace:
    base = {
        "server_url": "http://x",
        "token": "t",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "thread_id": None,
        "file": str(src),
        "dry_run": False,
    }
    return argparse.Namespace(**{**base, **kw})


def _write(src: Path, turns: list[tuple[str, str]]) -> None:
    src.write_text(json.dumps([{"role": r, "content": c} for r, c in turns]))


def test_reingesting_an_edited_file_adds_only_the_new_turns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi"), ("assistant", "ok"), ("user", "bye"), ("assistant", "ok")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 4  # the two identical "ok" turns stay distinct

    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 4

    # Edited: a turn inserted mid-file, the mtime moved. Same thread, one new row.
    _write(
        src,
        [
            ("user", "hi"),
            ("user", "wait"),
            ("assistant", "ok"),
            ("user", "bye"),
            ("assistant", "ok"),
        ],
    )
    os.utime(src, ns=(1, 1))
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 5
    assert len({thread for thread, _ in server.rows}) == 1
    assert {b["content"] for b in server.rows.values()} == {"hi", "wait", "ok", "bye"}


def test_an_appended_file_names_the_turns_whose_embed_failed_as_found_by_words_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a JSON or markdown file's import hides the turns it stored without a
    search vector, counts a turn that is never embedded, or says a re-run embeds them: a
    re-sent conversation.append never does."""
    server = _ImportServer()
    server.not_indexed = {"assistant": "embed_failed", "user": "high_sensitivity"}
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi"), ("assistant", "ok")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("✓ ingested 2 turns into thread ")
    assert out[1] == (
        "1 turn(s) not searchable by meaning (embed failed), only by words: "
        "a re-run does not embed them"
    )
    assert out[2].startswith("undo: ")


def test_the_default_thread_is_the_resolved_path_and_the_flag_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(Path("chat.json"))) == 0
    assert shell._cmd_ingest_transcript(_args(src, thread_id="mine")) == 0
    assert {thread for thread, _ in server.rows} == {
        shell._default_thread_id(src.resolve()),
        "mine",
    }


def test_dry_run_prints_counts_and_sizes_never_the_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "chat.md"
    src.write_text("# user\nsecret-plan-alpha\n# assistant\nnoted é\n")
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "secret-plan-alpha" not in out and "noted" not in out
    assert "would ingest 2 turns" in out
    assert "[0] 17 bytes" in out and "[1] 8 bytes" in out


@pytest.mark.parametrize(
    ("body", "want"),
    [
        (
            {"detail": {"code": "forbidden", "message": "no writer grant on n"}},
            "HTTP 403 forbidden: no writer grant on n",
        ),
        ({"detail": [{"msg": "Field required", "input": "hi"}]}, "HTTP 403 validation_error"),
        ({"detail": "x" * 500}, "HTTP 403 Forbidden: " + "x" * 200),
    ],
)
def test_an_http_error_prints_the_loom_code_and_message_not_the_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: dict[str, Any],
    want: str,
) -> None:
    raw = json.dumps({**body, "echo": "secret-plan-alpha"}).encode()

    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError("http://x", 403, "Forbidden", {}, io.BytesIO(raw))  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(src)) == 6
    err = capsys.readouterr().err.strip()
    head = f"ERROR: thread {shell._default_thread_id(src.resolve())} turn 0 failed: "
    assert err.startswith(head + want)
    assert "secret-plan-alpha" not in err and len(err.splitlines()) == 1
    assert len(err) <= len(head + "HTTP 403 validation_error: ") + 200


def test_an_unparseable_error_body_prints_the_status_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError(
            "http://x",
            502,
            "Bad Gateway",
            {},  # type: ignore[arg-type]
            io.BytesIO(b"<html>upstream secret-plan-alpha</html>"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(src)) == 6
    thread = shell._default_thread_id(src.resolve())
    err = capsys.readouterr().err.strip()
    assert err == f"ERROR: thread {thread} turn 0 failed: HTTP 502 Bad Gateway"


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _private_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`tmp_path` as HOME, with no client or Loom variable set."""
    clean_client_env(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))


def test_claude_jsonl_parsing_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "sess.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:00Z",
                "isMeta": True,
                "message": {
                    "role": "user",
                    "content": "<local-command-caveat>Caveat: ...</local-command-caveat>",
                },
            },
            # Older Claude Code builds wrote the caveat with no tag around it.
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:00Z",
                "isMeta": True,
                "message": {
                    "role": "user",
                    "content": "Caveat: The messages below were generated by the user while "
                    "running local commands. DO NOT respond to these messages or otherwise "
                    "consider them in your response unless the user explicitly asks you to.",
                },
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:01Z",
                "message": {"role": "user", "content": "<command-name>/help</command-name>"},
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:02Z",
                "message": {"role": "user", "content": "how do we deploy?"},
            },
            {
                "type": "assistant",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:05Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                        {"type": "text", "text": "Run make deploy."},
                    ],
                },
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:06Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                },
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "isSidechain": True,
                "timestamp": "2026-11-01T10:00:07Z",
                "message": {"role": "user", "content": "subagent prompt"},
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out
    assert "how do we deploy?" not in out


def test_codex_jsonl_parsing_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "rollout-1.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-02T09:00:00Z",
                "payload": {"id": "codex-s1", "cwd": "/tmp/codex-proj"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<environment_context>...</environment_context>",
                        }
                    ],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:02Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "fix the parser"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:04Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Patched the parser."}],
                },
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out
    assert "fix the parser" not in out


def test_discover_lists_claude_and_codex_sessions_by_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("discover must not call network")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    _private_home(monkeypatch, tmp_path)

    claude_file = tmp_path / ".claude" / "projects" / "proj-a" / "s1.jsonl"
    _write_jsonl(
        claude_file,
        [
            {
                "type": "user",
                "sessionId": "c1",
                "cwd": "/work/alpha",
                "timestamp": "2026-10-10T12:00:00Z",
                "message": {"role": "user", "content": "hello"},
            }
        ],
    )
    codex_file = tmp_path / ".codex" / "sessions" / "2026" / "11" / "05" / "rollout.jsonl"
    _write_jsonl(
        codex_file,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-05T08:00:00Z",
                "payload": {"id": "x1", "cwd": "/work/alpha"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-05T08:01:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "world"}],
                },
            },
        ],
    )
    claude_before = claude_file.read_bytes()
    codex_before = codex_file.read_bytes()

    ns = argparse.Namespace(
        discover=True,
        namespace=None,
        file=None,
        token=None,
        server_url="http://x",
        org="",
        agent="ingest-cli",
        thread_id=None,
        dry_run=None,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "target: none (--namespace chooses one)"
    assert out[1] == "/work/alpha  (2 sessions)"
    assert out[2].startswith("  codex  x1  2026-11-05  1 turns  ")
    assert out[3].startswith("  claude-code  c1  2026-10-10  1 turns  ")
    assert out[4] == (
        "would import 2 session(s) (2 turns; 0 kept off the record; 0 skipped; "
        "0 past retention); run ledger not checked without a token"
    )
    assert claude_file.read_bytes() == claude_before
    assert codex_file.read_bytes() == codex_before


def test_project_import_redacts_dedups_and_respects_retention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime, timedelta

    srv = _ImportServer(recording=True, retention_days=30)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    now = datetime.now(UTC)
    recent_ts = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_ts = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")

    recent_file = tmp_path / ".claude" / "projects" / "alpha" / "recent.jsonl"
    _write_jsonl(
        recent_file,
        [
            {
                "type": "user",
                "sessionId": "sess-recent",
                "cwd": "/work/alpha",
                "timestamp": recent_ts,
                "message": {
                    "role": "user",
                    "content": "use token ghp_12345678901234567890123456 and Bearer mysecret",
                },
            },
            {
                "type": "assistant",
                "sessionId": "sess-recent",
                "cwd": "/work/alpha",
                "timestamp": recent_ts,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            },
        ],
    )
    old_file = tmp_path / ".claude" / "projects" / "alpha" / "old.jsonl"
    _write_jsonl(
        old_file,
        [
            {
                "type": "user",
                "sessionId": "sess-old",
                "cwd": "/work/alpha",
                "timestamp": old_ts,
                "message": {"role": "user", "content": "ancient question"},
            }
        ],
    )

    ns = argparse.Namespace(
        discover=False,
        project=["/work/alpha"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    out1 = capsys.readouterr().out
    assert "importing 1 session(s) into my-ns (1 past retention)" in out1
    assert "imported 1 session(s) (2 new turns)" in out1
    assert len(srv.rows) == 2
    threads = {tid for tid, _ in srv.rows}
    assert threads == {"sess-recent"}
    contents = [row["content"] for row in srv.rows.values()]
    assert any("[redacted]" in c for c in contents)
    assert all("ghp_12345678901234567890123456" not in c for c in contents)
    assert all("mysecret" not in c for c in contents)
    assert all(row["source_class"] == "imported" for row in srv.rows.values())
    assert [row["ts"][:19] for row in srv.rows.values()] == [recent_ts[:19]] * 2
    assert all(set(row["metadata"]) == {"import_batch", "source"} for row in srv.rows.values())
    assert srv.posted("conversation.append") == []

    ns_dry = argparse.Namespace(**{**vars(ns), "dry_run": True})
    assert shell._cmd_ingest_transcript(ns_dry) == 0
    dry_out = capsys.readouterr().out
    assert (
        "would import 1 session(s) (2 turns; 0 kept off the record; 0 skipped; "
        "1 past retention) into my-ns"
    ) in dry_out

    # Second run: per-message dedup returns duplicate, so 0 new sessions/turns are stored.
    assert shell._cmd_ingest_transcript(ns) == 0
    out2 = capsys.readouterr().out
    assert "imported 0 session(s) (0 new turns)" in out2
    assert len(srv.rows) == 2


def test_project_import_aborts_when_policy_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = _ImportServer(fail_policy=True)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    f = tmp_path / ".claude" / "projects" / "gamma" / "s1.jsonl"
    _write_jsonl(
        f,
        [
            {
                "type": "user",
                "sessionId": "s1",
                "cwd": "/work/gamma",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "private prompt"},
            }
        ],
    )
    ns = argparse.Namespace(
        discover=False,
        project=["gamma"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 1
    assert "could not verify" in capsys.readouterr().err
    assert len(srv.rows) == 0


def test_project_import_cli_retention_cannot_widen_namespace_retention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime, timedelta

    srv = _ImportServer(recording=True, retention_days=30)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    old_ts = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "delta" / "s1.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-60d",
                "cwd": "/work/delta",
                "timestamp": old_ts,
                "message": {"role": "user", "content": "60 days old"},
            }
        ],
    )
    ns = argparse.Namespace(
        discover=False,
        project=["delta"],
        newest=0,
        retention_days=90,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    assert "1 past retention" in capsys.readouterr().out
    assert len(srv.rows) == 0


def test_project_import_after_rewind_skips_discarded_turns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    srv = _ImportServer(recording=True, retention_days=0)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    _write_jsonl(
        tmp_path / ".claude" / "projects" / "epsilon" / "s1.jsonl",
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-rw",
                "cwd": "/work/epsilon",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "keep me"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "s-rw",
                "timestamp": "2026-12-01T10:00:05Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "drop me"}]},
            },
            {"type": "last-prompt", "leafUuid": "u1", "sessionId": "s-rw"},
        ],
    )
    ns = argparse.Namespace(
        discover=False,
        project=["epsilon"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    assert [row["content"] for row in srv.rows.values()] == ["keep me"]


def test_project_import_skips_when_recording_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = _ImportServer(recording=False)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    f = tmp_path / ".claude" / "projects" / "beta" / "s1.jsonl"
    _write_jsonl(
        f,
        [
            {
                "type": "user",
                "sessionId": "s1",
                "cwd": "/work/beta",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "hi"},
            }
        ],
    )
    ns = argparse.Namespace(
        discover=False,
        project=["beta"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    assert "Record conversations is off for my-ns" in capsys.readouterr().out
    assert len(srv.rows) == 0


def test_injected_tags_stripped_without_dropping_real_prompts_or_xml_replies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "mixed.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-03T10:00:00Z",
                "payload": {"id": "mix-1", "cwd": "/tmp/p"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-03T10:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<environment_context>cwd=/tmp/p</environment_context>",
                        },
                        {"type": "input_text", "text": "render an HTML snippet"},
                    ],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-03T10:00:02Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "<div>hello</div>"}],
                },
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out


def _claude_user(content: Any, **extra: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "sessionId": "s-text",
        "timestamp": "2026-12-01T10:00:00Z",
        "message": {"role": "user", "content": content},
        **extra,
    }


def test_claude_turn_text_of_each_row_shape(tmp_path: Path) -> None:
    """Trimmed blocks with an image placeholder, one `tool` turn for the images tool
    results hold, and a slash command's or skill's body or a goal check-in the client wrote
    (`isMeta`). Hook feedback, the caveat, an older build's rows for an @-mentioned file, a
    client row that opens with any tag, a subagent's turns, the compaction summary and
    bash-mode rows are not what the person said. A client row that reads as a `loom:` switch
    is dropped whole (the plugin's `keptObjs`): only the person's prompt sets a switch. A
    prompt's switch is read from its text blocks alone."""
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    user = _claude_user
    src = tmp_path / "s-text.jsonl"
    _write_jsonl(
        src,
        [
            user(
                [
                    {"type": "text", "text": "  look at this  "},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png"}},
                ]
            ),
            user([{"type": "image", "source": {"type": "url", "url": "https://x/a.png"}}]),
            user(
                [
                    {"type": "tool_result", "content": [{"type": "image"}, {"type": "image"}]},
                    {"type": "tool_result", "content": [{"type": "image"}]},
                ]
            ),
            user([{"type": "tool_result", "content": [{"type": "image"}]}]),
            user([{"type": "tool_result", "content": [{"type": "text", "text": "ok"}]}]),
            user("Stop hook feedback: fix lint", isMeta=True),
            user("Stop hook feedback: is what my hook prints, why?"),
            user("Caveat: the messages below were generated by the user", isMeta=True),
            user(
                'Called the Read tool with the following input: {"file_path":"/tmp/p/a.py"}',
                isMeta=True,
            ),
            user('Result of calling the Read tool: "     1\u2192import os"', isMeta=True),
            user("<pasted_content>notes</pasted_content>", isMeta=True),
            user("loom: on the record\nRun the review.", isMeta=True),
            user("loom: off", isMeta=True),
            user("Goal check-in: «ship the fix»", isMeta=True),
            user(
                [{"type": "text", "text": "# Review\n\nReview the diff for regressions."}],
                isMeta=True,
            ),
            user(
                "<command-message>review</command-message>\n<command-name>review</command-name>"
                "\n<skill-format>true</skill-format>",
                isMeta=True,
            ),
            user("<bash-input>git status</bash-input>"),
            user("<bash-stdout>nothing to commit</bash-stdout><bash-stderr></bash-stderr>"),
            user("subagent prompt", isSidechain=True),
            user("This session is being continued...", isCompactSummary=True),
        ],
    )
    parsed = parse_claude_jsonl(src)
    assert parsed is not None
    assert [t.switch_text for t in parsed[1][:2]] == ["look at this", ""]
    assert [(t.role, t.content) for t in parsed[1]] == [
        ("user", "look at this\n[image: image/png]"),
        ("user", "[image: image https://x/a.png]"),
        ("tool", "[image: 3 image results returned by a tool]"),
        ("tool", "[image: 1 image result returned by a tool]"),
        ("user", "Stop hook feedback: is what my hook prints, why?"),
        ("user", "Goal check-in: «ship the fix»"),
        ("user", "# Review\n\nReview the diff for regressions."),
    ]


def test_a_claude_prompt_that_opens_with_a_bracket_is_kept(tmp_path: Path) -> None:
    """Only the tag blocks the client wraps around a prompt are stripped: a prompt that
    opens with `<` stays, where the plugin's `transcriptTurns` drops it."""
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    prompts = ["< 10ms p99 target", "<div>hi</div> why is this blank?"]
    src = tmp_path / "s-text.jsonl"
    _write_jsonl(src, [_claude_user(p) for p in prompts])
    parsed = parse_claude_jsonl(src)
    assert parsed is not None
    assert [(t.role, t.content) for t in parsed[1]] == [("user", p) for p in prompts]


def test_codex_agents_md_message_is_not_a_user_turn(tmp_path: Path) -> None:
    from server.cli._transcripts.codex import parse_codex_jsonl

    def user(*texts: str) -> dict[str, Any]:
        return {
            "type": "response_item",
            "timestamp": "2026-12-02T09:00:01Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": t} for t in texts],
            },
        }

    src = tmp_path / "rollout-agents.jsonl"
    _write_jsonl(
        src,
        [
            {"type": "session_meta", "payload": {"id": "cx-agents", "cwd": "/tmp/p"}},
            user(
                "<environment_context>cwd=/tmp/p</environment_context>",
                "# AGENTS.md instructions for /tmp/p\n\n<INSTRUCTIONS>Run make test.</INSTRUCTIONS>",
            ),
            user("Where are the AGENTS.md instructions for this repo?"),
        ],
    )
    parsed = parse_codex_jsonl(src)
    assert parsed is not None
    assert [t.content for t in parsed[1]] == ["Where are the AGENTS.md instructions for this repo?"]


def test_empty_jsonl_reports_jsonl_specific_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "empty.jsonl"
    src.write_text('{"type": "unknown"}\n', encoding="utf-8")
    assert shell._cmd_ingest_transcript(_args(src)) == 5
    err = capsys.readouterr().err
    assert "Claude Code or Codex JSONL session file" in err


def test_jsonl_file_ingest_redacts_secrets_in_outgoing_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    srv = _ImportServer()
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    src = tmp_path / "secret.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "s-sec",
                "cwd": "/tmp/p",
                "timestamp": "2026-11-03T10:00:00Z",
                "message": {
                    "role": "user",
                    "content": (
                        "use éghp_12345678901234567890123456é, éBearer supersecret, "
                        "Bearer\u00a0nbspsecret, Authorization: Basic\u00a0dXNlcjpwYXNz, "
                        'token=\u00a0assignsecret, password="abc\\"tail_secret", '
                        "secret='xyz\\'tail_single', and passwd=abc\\tail_backslash"
                    ),
                },
            }
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    assert len(srv.rows) == 1
    sent = next(iter(srv.rows.values()))["content"]
    assert "[redacted]" in sent
    assert "ghp_12345678901234567890123456" not in sent
    assert "supersecret" not in sent
    assert "nbspsecret" not in sent
    assert "dXNlcjpwYXNz" not in sent
    assert "assignsecret" not in sent
    assert "tail_secret" not in sent
    assert "tail_single" not in sent
    assert "tail_backslash" not in sent


@pytest.mark.parametrize(
    "content",
    [
        '{\n  "password":\n    "json_next_line_secret",\n  "ok": 1\n}',
        '{\n  "password":\n\n    "json_blank_line_secret",\n  "ok": 1\n}',
        '{\r  "password":\r    "json_lone_cr_secret",\r  "ok": 1\r}',
        'password="lone_backslash_eol_secret\\\nnext line',
        'password="lone_backslash_eof_secret\\',
    ],
    ids=[
        "value-on-next-line",
        "value-after-blank-line",
        "value-after-lone-cr",
        "backslash-at-eol",
        "backslash-at-eof",
    ],
)
def test_jsonl_upload_omits_values_split_from_their_key_or_cut_at_a_backslash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
) -> None:
    srv = _ImportServer()
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    src = tmp_path / "secret.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "s-sec2",
                "cwd": "/tmp/p",
                "timestamp": "2026-11-03T10:00:00Z",
                "message": {"role": "user", "content": content},
            }
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    sent = next(iter(srv.rows.values()))["content"]
    assert "_secret" not in sent
    assert "[redacted]" in sent


def test_claude_jsonl_follows_active_branch_and_dedups_replayed_uuids(tmp_path: Path) -> None:
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    src = tmp_path / "rewound.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-rew",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "uuid": "a1-rewound",
                "parentUuid": "u1",
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "abandoned"}],
                },
            },
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "uuid": "a2-live",
                "parentUuid": "u1",
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:02Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "kept"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess[1]] == ["start", "kept"]


def _scan(home: Path) -> list[Any]:
    from server.cli._transcripts import scan_sessions
    from server.cli._transcripts.model import ScanContext

    ctx = ScanContext(home, dict(os.environ), "linux", [], say=lambda _t: None)
    return scan_sessions(ctx)


def test_discover_dates_an_undated_session_by_its_file_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    from server.cli._transcripts import summarize

    _private_home(monkeypatch, tmp_path)
    undated = tmp_path / ".claude" / "projects" / "undated" / "s1.jsonl"
    _write_jsonl(
        undated,
        [{"type": "user", "cwd": "/work/undated", "message": {"role": "user", "content": "hi"}}],
    )
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "dated" / "s2.jsonl",
        [
            {
                "type": "user",
                "cwd": "/work/dated",
                "timestamp": "2026-11-01T10:00:00Z",
                "message": {"role": "user", "content": "hello"},
            }
        ],
    )
    older = datetime(2026, 10, 1, tzinfo=UTC).timestamp()
    os.utime(undated, (older, older))
    assert [s.project for s in summarize(_scan(tmp_path))] == ["/work/dated", "/work/undated"]
    newer = datetime(2026, 11, 2, tzinfo=UTC).timestamp()
    os.utime(undated, (newer, newer))
    assert [s.project for s in summarize(_scan(tmp_path))] == ["/work/undated", "/work/dated"]


def test_claude_jsonl_follows_logical_parent_uuid_across_compaction(tmp_path: Path) -> None:
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    src = tmp_path / "compacted.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-cmp",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "before compaction"},
            },
            {
                "type": "system",
                "uuid": "compact-1",
                "parentUuid": None,
                "logicalParentUuid": "u1",
                "sessionId": "s-cmp",
                "timestamp": "2026-12-01T10:01:00Z",
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "compact-1",
                "sessionId": "s-cmp",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "after"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess[1]] == ["before compaction", "after"]


def test_claude_jsonl_follows_leaf_uuid_after_rewind(tmp_path: Path) -> None:
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    src = tmp_path / "rewound-tip.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-leaf",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "s-leaf",
                "timestamp": "2026-12-01T10:00:05Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "discarded"}],
                },
            },
            {
                "type": "last-prompt",
                "leafUuid": "u1",
                "sessionId": "s-leaf",
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess[1]] == ["first"]


def test_claude_jsonl_does_not_truncate_turns_appended_after_leaf_uuid(tmp_path: Path) -> None:
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    src = tmp_path / "post-summary.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-post",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "first"},
            },
            {"type": "summary", "leafUuid": "u1", "sessionId": "s-post"},
            {
                "type": "user",
                "uuid": "u2",
                "parentUuid": "u1",
                "sessionId": "s-post",
                "timestamp": "2026-12-01T10:01:00Z",
                "message": {"role": "user", "content": "second"},
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "u2",
                "sessionId": "s-post",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess[1]] == ["first", "second", "reply"]


def test_claude_jsonl_falls_back_to_logical_parent_when_physical_parent_missing(
    tmp_path: Path,
) -> None:
    from server.cli._transcripts.claude_code import parse_claude_jsonl

    src = tmp_path / "missing-phys-parent.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-mp",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "recovered"},
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "missing-uuid",
                "logicalParentUuid": "u1",
                "sessionId": "s-mp",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "after"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess[1]] == ["recovered", "after"]


def test_project_import_newest_sorts_chronologically_and_applies_after_retention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    from datetime import UTC, datetime, timedelta, timezone

    srv = _ImportServer(recording=True, retention_days=7)
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    now = datetime.now(UTC)
    proj = tmp_path / ".claude" / "projects" / "chron"

    # Session 1: no timestamp on records, but recent mtime (1 hour ago) — must rank newest.
    f_no_ts = proj / "no-ts.jsonl"
    _write_jsonl(
        f_no_ts,
        [
            {
                "type": "user",
                "sessionId": "s-no-ts",
                "cwd": "/work/chron",
                "message": {"role": "user", "content": "newest by mtime"},
            }
        ],
    )
    mtime_recent = (now - timedelta(hours=1)).timestamp()
    os.utime(f_no_ts, (mtime_recent, mtime_recent))

    # Session 2: positive UTC offset whose wall-clock string looks later than UTC,
    # yet represents an older instant (3 days ago vs 2 days ago).
    t_3d_utc = now - timedelta(days=3)
    t_3d_offset = t_3d_utc.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    _write_jsonl(
        proj / "offset.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-offset",
                "cwd": "/work/chron",
                "timestamp": t_3d_offset,
                "message": {"role": "user", "content": "older offset"},
            }
        ],
    )

    t_2d = (now - timedelta(days=2)).isoformat()
    _write_jsonl(
        proj / "recent.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-recent",
                "cwd": "/work/chron",
                "timestamp": t_2d,
                "message": {"role": "user", "content": "second newest"},
            }
        ],
    )

    # Session 4: outside 7-day retention.
    t_old = (now - timedelta(days=20)).isoformat()
    _write_jsonl(
        proj / "expired.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-expired",
                "cwd": "/work/chron",
                "timestamp": t_old,
                "message": {"role": "user", "content": "expired"},
            }
        ],
    )

    ns = argparse.Namespace(
        discover=False,
        project=["chron"],
        newest=2,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    imported = sorted(row["content"] for row in srv.rows.values())
    assert imported == ["newest by mtime", "second newest"]


def test_claude_jsonl_mixed_offsets_picks_latest_instant_for_retention(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from server.cli._transcripts.claude_code import parse_claude_jsonl
    from server.cli._transcripts.model import filter_by_retention

    src = tmp_path / "mixed-offsets.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-off",
                "cwd": "/work/off",
                "timestamp": "2026-12-01T16:30:00+05:30",  # 11:00 UTC
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "s-off",
                "cwd": "/work/off",
                "timestamp": "2026-12-01T12:00:00Z",  # 12:00 UTC
                "message": {"role": "assistant", "content": [{"type": "text", "text": "later"}]},
            },
        ],
    )
    parsed = parse_claude_jsonl(src)
    assert parsed is not None
    sess = parsed[0]
    assert sess.first_ts == "2026-12-01T16:30:00+05:30"
    assert sess.last_ts == "2026-12-01T12:00:00Z"

    # Cutoff at 11:30 UTC (now = 12:30 UTC on day+1 with retention_days=1):
    # session's last turn is 12:00 UTC, so it must be kept.
    kept, skipped = filter_by_retention(
        [sess],
        retention_days=1,
        now=datetime(2026, 12, 2, 11, 30, 0, tzinfo=UTC),
    )
    assert kept == [sess]
    assert skipped == 0


def test_project_import_inherits_deployment_retention_when_namespace_retention_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime, timedelta

    # Namespace has retention_days=0 (inheriting deployment retention_conversations_days=30).
    srv = _ImportServer(
        recording=True,
        retention_days=0,
        effective_retention_conversations_days=30,
    )
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    now = datetime.now(UTC)
    proj = tmp_path / ".claude" / "projects" / "inherit"
    _write_jsonl(
        proj / "old.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-old",
                "cwd": "/work/inherit",
                "timestamp": (now - timedelta(days=60)).isoformat(),
                "message": {"role": "user", "content": "too old"},
            }
        ],
    )
    _write_jsonl(
        proj / "fresh.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s-fresh",
                "cwd": "/work/inherit",
                "timestamp": (now - timedelta(days=5)).isoformat(),
                "message": {"role": "user", "content": "fresh"},
            }
        ],
    )

    ns = argparse.Namespace(
        discover=False,
        project=["inherit"],
        newest=0,
        retention_days=90,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    assert "1 past retention" in capsys.readouterr().out
    assert [row["content"] for row in srv.rows.values()] == ["fresh"]


def test_discover_uses_utc_dates_when_session_crosses_midnight_in_offset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c_dir = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(c_dir))
    _write_jsonl(
        c_dir / "projects" / "proj" / "s1.jsonl",
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s1",
                "cwd": "/work/utc-span",
                "timestamp": "2026-12-01T16:30:00+05:30",  # 2026-12-01 11:00 UTC
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "s1",
                "cwd": "/work/utc-span",
                "timestamp": "2026-12-01T18:30:00-08:00",  # 2026-12-02 02:30 UTC
                "message": {"role": "assistant", "content": [{"type": "text", "text": "end"}]},
            },
        ],
    )
    [info] = _scan(tmp_path / "home")
    assert (info.first_ts, info.last_ts) == (
        "2026-12-01T16:30:00+05:30",
        "2026-12-01T18:30:00-08:00",
    )
    ns = argparse.Namespace(discover=True, server_url="http://x", token=None, dry_run=None)
    assert shell._cmd_ingest_transcript(ns) == 0
    assert "  claude-code  s1  2026-12-02  2 turns  " in capsys.readouterr().out


def test_project_import_aborts_when_effective_retention_missing_on_older_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Older server omits effective_retention_conversations_days (None) while retention_days=0.
    srv = _ImportServer(
        recording=True,
        retention_days=0,
        effective_retention_conversations_days=None,
    )
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    _private_home(monkeypatch, tmp_path)

    _write_jsonl(
        tmp_path / ".claude" / "projects" / "old-srv" / "s1.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s1",
                "cwd": "/work/old-srv",
                "timestamp": "2026-10-01T10:00:00Z",
                "message": {"role": "user", "content": "should not upload"},
            }
        ],
    )
    ns = argparse.Namespace(
        discover=False,
        project=["old-srv"],
        newest=0,
        retention_days=90,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 1
    assert "could not verify recording/retention policy" in capsys.readouterr().err
    assert len(srv.rows) == 0


def test_discover_rejects_out_of_range_utc_offset_without_crashing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.cli._transcripts.model import session_sort_key

    c_dir = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(c_dir))
    _write_jsonl(
        c_dir / "projects" / "overflow" / "s1.jsonl",
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-ovf",
                "cwd": "/work/ovf",
                "timestamp": "9999-12-31T23:59:59-05:00",
                "message": {"role": "user", "content": "edge"},
            }
        ],
    )
    _write_jsonl(
        c_dir / "projects" / "valid" / "s2.jsonl",
        [
            {
                "type": "user",
                "uuid": "u2",
                "parentUuid": None,
                "sessionId": "s-ok",
                "cwd": "/work/valid",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "ok"},
            }
        ],
    )
    by_proj = {s.project: s for s in _scan(tmp_path / "home")}
    assert set(by_proj) == {"/work/ovf", "/work/valid"}
    assert session_sort_key(by_proj["/work/valid"]).date().isoformat() == "2026-12-01"
    session_sort_key(by_proj["/work/ovf"])  # the file's time, not an overflow


def test_ingest_transcript_cli_rejects_out_of_range_retention_days(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    shell._add_shell_client_parsers(sub)

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            [
                "ingest-transcript",
                "--project",
                "sample",
                "--retention-days",
                "1000000",
                "--dry-run",
            ]
        )
    assert exc_info.value.code == 2
    assert "between 0 and 36500" in capsys.readouterr().err


def test_ingest_transcript_rejects_conflicting_file_and_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fail(*a: Any, **k: Any) -> Any:
        raise AssertionError("should exit before reading sessions or uploading")

    monkeypatch.setattr(_ingest_sessions, "scan_sessions", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    src = tmp_path / "chat.md"
    src.write_text("# user\nhi\n", encoding="utf-8")
    ns = argparse.Namespace(
        discover=False,
        project=["sample"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=str(src),
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=True,
    )
    assert shell._cmd_ingest_transcript(ns) == 2
    assert (
        "--file names one file; --project, --client and --discover find sessions"
        in capsys.readouterr().err
    )


def test_ingest_transcript_cli_rejects_negative_newest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fail(*a: Any, **k: Any) -> Any:
        raise AssertionError("should exit at argument parsing before discovery or upload")

    monkeypatch.setattr(_ingest_sessions, "scan_sessions", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    shell._add_shell_client_parsers(sub)

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            [
                "ingest-transcript",
                "--project",
                "sample",
                "--newest",
                "-1",
                "--dry-run",
            ]
        )
    assert exc_info.value.code == 2
    assert "must be >= 0" in capsys.readouterr().err


def test_ingest_transcript_rejects_thread_id_with_project(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fail(*a: Any, **k: Any) -> Any:
        raise AssertionError("should exit before reading sessions or making append requests")

    monkeypatch.setattr(_ingest_sessions, "scan_sessions", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    ns = argparse.Namespace(
        discover=False,
        project=["example"],
        newest=0,
        retention_days=0,
        namespace="my-ns",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id="requested-id",
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 2
    assert "--thread-id names the thread of one --file" in capsys.readouterr().err


@pytest.mark.parametrize("retention_days", [0, 1])
def test_ingest_transcript_rejects_retention_days_outside_project_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    retention_days: int,
) -> None:
    def _fail(*a: Any, **k: Any) -> Any:
        raise AssertionError("should exit before making append requests")

    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    src = tmp_path / "archive.json"
    src.write_text('[{"role": "user", "content": "old"}]', encoding="utf-8")
    ns = argparse.Namespace(
        discover=False,
        project=[],
        newest=0,
        retention_days=retention_days,
        namespace="example",
        file=str(src),
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 2
    assert "--retention-days applies to session imports, not to --file" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [{"list": True}, {"title": "x"}, {"select": "1"}])
def test_ingest_transcript_rejects_export_only_flags_with_project(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
) -> None:
    def _fail(*a: Any, **k: Any) -> Any:
        raise AssertionError("should exit before discovery or network requests")

    monkeypatch.setattr(_ingest_sessions, "scan_sessions", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    ns = argparse.Namespace(
        discover=False,
        project=["example"],
        newest=0,
        retention_days=None,
        namespace="facts",
        file=None,
        token="tok-12345678",
        server_url="http://x",
        org="o",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
        **extra,
    )
    assert shell._cmd_ingest_transcript(ns) == 4
    assert "require a .zip export" in capsys.readouterr().err


def test_a_file_import_ends_with_the_notes_of_its_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a file import whose answers name a field the server did not apply and
    a part it could not read ends with its counts alone, or when the notes change
    standard output or the exit code, or a run without one prints a line more."""
    monkeypatch.setattr(shell, "new_batch_id", lambda: "imp_0123456789abcdef")
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi"), ("assistant", "ok"), ("user", "bye")])
    printed = []
    for noted in (False, True):
        server = _ImportServer()
        if noted:
            server.ignored_args, server.degraded = NOTED["ignored_args"], NOTED["degraded"]
        monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
        assert shell._cmd_ingest_transcript(_args(src)) == 0
        printed.append(capsys.readouterr())
    assert printed[0].err == "" and printed[1].out == printed[0].out
    assert printed[1].err == run_notes_of(answer for _op, answer in server.answered)


def test_an_undo_ends_with_the_notes_of_its_answers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--undo` drops what its answers say the server did not apply or could
    not read: each of its two calls carried both, and standard output is the same as
    without them."""
    parser = argparse.ArgumentParser(prog="loom")
    shell._add_shell_client_parsers(parser.add_subparsers(dest="cmd", required=True))
    undo = ["--undo", "imp_0123456789abcdef", "--namespace", "n", "--token", "t", "--apply"]
    args = parser.parse_args(["ingest-transcript", "--server-url", "http://x", "--org", "o", *undo])
    printed = []
    for keys in ({}, NOTED):
        server = _ImportServer()
        server.undo_answers = [
            (200, {}, {"turns_removed": 1000, "threads": 3, "more": True, **keys}),
            (200, {}, {"turns_removed": 2, "threads": 1, "more": False, **keys}),
        ]
        monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
        assert args.func(args) == 0
        printed.append(capsys.readouterr())
    assert printed[0].err == "" and printed[1].out == printed[0].out
    assert printed[1].err == run_notes_of(answer for _op, answer in server.answered)
