"""Tests for Claude and ChatGPT `.zip` export support in `loom ingest-transcript`."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import shell
from server.cli._transcript_exports import (
    read_export_zip,
    redact_head,
    redact_secrets,
    sanitize_display_title,
)
from tests.unit.cli_notes import NOTED, run_notes_of
from tests.unit.transcript_fakes import Server as _Server


def _args(src: Path, **kw: Any) -> argparse.Namespace:
    base = {
        "server_url": "http://x",
        "token": "tok_test_1234567890",
        "org": "o",
        "namespace": "n",
        "agent": "ingest-cli",
        "thread_id": None,
        "file": str(src),
        "list": False,
        "title": "",
        "since": "",
        "until": "",
        "select": "",
        "dry_run": False,
    }
    return argparse.Namespace(**{**base, **kw})


def _make_zip(path: Path, payload: Any, member: str = "conversations.json") -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, json.dumps(payload))


def _claude_export() -> list[dict[str, Any]]:
    return [
        {
            "uuid": "claude-conv-1",
            "name": "Auth design",
            "created_at": "2025-02-10T10:00:00Z",
            "chat_messages": [
                {
                    "uuid": "c1-m1",
                    "sender": "human",
                    "text": "How should we sign JWTs?",
                    "created_at": "2025-02-10T10:00:05Z",
                },
                {
                    "uuid": "c1-m2",
                    "sender": "assistant",
                    "text": "",
                    "content": [{"type": "text", "text": "Use EdDSA with short TTLs."}],
                    "created_at": "2025-02-10T10:00:12Z",
                },
            ],
        },
        {
            "uuid": "claude-conv-2",
            "name": "Lunch ideas",
            "created_at": "2025-01-05T12:00:00Z",
            "chat_messages": [
                {
                    "uuid": "c2-m1",
                    "sender": "human",
                    "text": "Tacos or ramen?",
                    "created_at": "2025-01-05T12:00:01Z",
                }
            ],
        },
    ]


def _chatgpt_export() -> list[dict[str, Any]]:
    return [
        {
            "id": "gpt-conv-1",
            "title": "ClickHouse TTL",
            "create_time": 1739181600.0,  # 2025-02-10T10:00:00Z
            "current_node": "n3",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["n1"], "message": None},
                "n1": {
                    "id": "n1",
                    "parent": "root",
                    "children": ["n2", "n_abandoned"],
                    "message": {
                        "id": "g-m1",
                        "author": {"role": "user"},
                        "create_time": 1739181605.0,
                        "content": {"content_type": "text", "parts": ["Explain MergeTree TTL."]},
                    },
                },
                "n_abandoned": {
                    "id": "n_abandoned",
                    "parent": "n1",
                    "children": [],
                    "message": {
                        "id": "g-old",
                        "author": {"role": "assistant"},
                        "create_time": 1739181606.0,
                        "content": {"content_type": "text", "parts": ["Abandoned draft."]},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": ["n3"],
                    "message": {
                        "id": "g-hidden",
                        "author": {"role": "assistant"},
                        "create_time": 1739181608.0,
                        "metadata": {"is_visually_hidden_from_conversation": True},
                        "content": {"content_type": "text", "parts": ["Hidden internal."]},
                    },
                },
                "n3": {
                    "id": "n3",
                    "parent": "n2",
                    "children": [],
                    "message": {
                        "id": "g-m2",
                        "author": {"role": "assistant"},
                        "create_time": 1739181610.0,
                        "content": {"content_type": "text", "parts": ["TTL expires old parts."]},
                    },
                },
            },
        }
    ]


def test_claude_list_filter_select_and_idempotent_reimport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "claude_export.zip"
    _make_zip(src, _claude_export())
    before_hash = hashlib.sha256(src.read_bytes()).hexdigest()

    # --list writes nothing and prints title, date, message count
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    assert shell._cmd_ingest_transcript(_args(src, list=True)) == 0
    listed = capsys.readouterr().out
    assert "Detected claude export: 2 conversation(s)" in listed
    assert "2025-02-10" in listed and "2 msg(s)" in listed and "Auth design" in listed
    assert "2025-01-05" in listed and "1 msg(s)" in listed and "Lunch ideas" in listed

    # Import only the filtered/selected conversation
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert (
        shell._cmd_ingest_transcript(_args(src, title="auth", since="2025-02-01", select="1")) == 0
    )
    out = capsys.readouterr().out
    assert "ingested 2 turns across 1 claude conversation(s)" in out
    assert set(server.rows) == {("claude-conv-1", "c1-m1"), ("claude-conv-1", "c1-m2")}
    first_row = server.rows[("claude-conv-1", "c1-m1")]
    assert first_row["source_class"] == "imported"
    assert first_row["ts"] == "2025-02-10T10:00:05+00:00"
    assert server.rows[("claude-conv-1", "c1-m2")]["content"] == "Use EdDSA with short TTLs."

    # Re-importing adds nothing
    assert shell._cmd_ingest_transcript(_args(src, title="auth", select="1")) == 0
    re_out = capsys.readouterr().out
    assert "ingested 0 turns" in re_out and "2 skipped" in re_out
    assert len(server.rows) == 2
    # Export archive is left unchanged
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before_hash


def test_an_export_import_names_the_turns_whose_embed_failed_and_the_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an export import hides the turns it stored without a search vector, or
    does not say that the same command embeds them."""
    src = tmp_path / "claude_export.zip"
    _make_zip(src, _claude_export())
    server = _Server()
    server.not_indexed = {"assistant": "embed_failed"}
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="all")) == 0
    out = capsys.readouterr().out.splitlines()
    done = next(i for i, x in enumerate(out) if x.startswith("✓ ingested 3 turns"))
    assert out[done + 1] == (
        "1 turn(s) not searchable by meaning (embed failed), only by words: "
        "run the same command again, within the namespace's retention, to embed them"
    )
    assert out[done + 2].startswith("undo: ")


def test_chatgpt_active_branch_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "chatgpt_export.zip"
    _make_zip(src, _chatgpt_export(), member="export/conversations.json")

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    dry_out = capsys.readouterr().out
    assert "would ingest 2 turns across 1 chatgpt conversation(s)" in dry_out
    assert "Explain MergeTree TTL." not in dry_out

    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="all")) == 0
    assert set(server.rows) == {("gpt-conv-1", "g-m1"), ("gpt-conv-1", "g-m2")}
    assert all(r["source_class"] == "imported" for r in server.rows.values())


def test_client_side_redaction_matches_live_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "tok_live_secret_987654"
    anthropic_dummy = "sk-ant-" + "api03-abcdefghijklmnopqrstuvwx"
    secret_text = (
        f"Here is {anthropic_dummy} and ghp_1234567890123456789012345 "
        f'and api_key="mysecretvalue" and https://alice:hunter2@example.com/db '
        f"and {token}"
    )
    redacted = redact_secrets(secret_text, token=token)
    assert "sk-ant-" not in redacted
    assert "ghp_" not in redacted
    assert "mysecretvalue" not in redacted
    assert "hunter2" not in redacted
    assert token not in redacted
    assert "https://[redacted]@example.com/db" in redacted
    assert len(redact_head("a" * 9000, max_chars=8000)) == 8000

    src = tmp_path / "secrets.zip"
    payload = _claude_export()[:1]
    payload[0]["chat_messages"][0]["text"] = secret_text
    _make_zip(src, payload)
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, token=token, select="1")) == 0
    sent = server.rows[("claude-conv-1", "c1-m1")]["content"]
    assert "sk-ant-" not in sent and "hunter2" not in sent and token not in sent


def test_recording_disabled_stops_without_storing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "claude.zip"
    _make_zip(src, _claude_export())
    server = _Server(logging_on=False)
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="all")) == 0
    assert len(server.rows) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Record conversations is off for n, so nothing is stored.")
    assert out[1:] == ["stopped after 0 turn(s)"]


@pytest.mark.asyncio
async def test_conversation_import_honors_ts_source_class_and_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from server.knowledge.api.models_conversations import ConversationImportInput
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    written_rows: list[Any] = []

    stored_ids: set[tuple[str, str]] = set()
    drop_once_ids: set[str] = {"m-dropped"}

    async def enabled(org: str, ns: str, **k: Any) -> bool:
        return True

    async def fake_exists(
        org: str, ns: str, agent: str, thread_id: str, msg_id: str, **k: Any
    ) -> bool:
        return (thread_id, msg_id) in stored_ids

    async def fake_append(msg: Any, *, once_per_identity: bool = False, **k: Any) -> None:
        if once_per_identity and msg.msg_id in drop_once_ids:
            return
        stored_ids.add((msg.thread_id, msg.msg_id))
        written_rows.append((msg, once_per_identity))

    async def fake_retention(org: str, ns: str) -> int:
        return 30

    @asynccontextmanager
    async def fake_lock(*a: Any, **k: Any) -> Any:
        yield

    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", fake_exists)
    monkeypatch.setattr(conversation_repo, "append", fake_append)
    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", fake_lock)
    monkeypatch.setattr(h, "_conversation_retention_days", fake_retention)

    recent = datetime.now(UTC) - timedelta(days=5)
    out_ok = await h.handle_conversation_import(
        ConversationImportInput(
            org="dev",
            namespace="x",
            agent="ingest-cli",
            thread_id="claude-conv-1",
            msg_id="m1",
            role="system",
            content="note",
            ts=recent,
            source_class="imported",
            metadata={"source_class": "observed"},
        )
    )
    assert out_ok.stored is True
    assert out_ok.ts == recent.replace(tzinfo=None)
    assert len(written_rows) == 1
    assert written_rows[0][0].ts == recent.replace(tzinfo=None)
    assert written_rows[0][1] is True
    assert json.loads(written_rows[0][0].metadata)["source_class"] == "imported"

    # Stale dedup window drop on once_per_identity=True falls back to once_per_identity=False.
    out_fb = await h.handle_conversation_import(
        ConversationImportInput(
            org="dev",
            namespace="x",
            agent="ingest-cli",
            thread_id="claude-conv-1",
            msg_id="m-dropped",
            role="system",
            content="reimported after erasure",
            ts=recent,
            source_class="imported",
        )
    )
    assert out_fb.stored is True
    assert len(written_rows) == 2
    assert written_rows[1][0].msg_id == "m-dropped"
    assert written_rows[1][1] is False

    expired = datetime.now(UTC) - timedelta(days=60)
    out_old = await h.handle_conversation_import(
        ConversationImportInput(
            org="dev",
            namespace="x",
            agent="ingest-cli",
            thread_id="claude-conv-1",
            msg_id="m2",
            role="system",
            content="old note",
            ts=expired,
            source_class="imported",
        )
    )
    assert out_old.stored is False
    assert out_old.reason == "deleted"
    assert len(written_rows) == 2


def test_noninteractive_import_requires_select_or_filter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "claude.zip"
    _make_zip(src, _claude_export())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    assert shell._cmd_ingest_transcript(_args(src)) == 4
    assert "require --select" in capsys.readouterr().err


def test_redaction_uses_ascii_word_boundaries_and_unicode_whitespace() -> None:
    cjk_prefixed = "密钥是ghp_1234567890123456789012345"
    assert redact_secrets(cjk_prefixed) == "密钥是[redacted]"

    nbsp_secrets = (
        'api_key\u00a0=\u00a0"mysecretvalue" '
        "Bearer\u00a0tok_bearer_123 "
        "Authorization:\u00a0Basic\u00a0dXNlcjpwYXNz"
    )
    redacted = redact_secrets(nbsp_secrets)
    assert "mysecretvalue" not in redacted
    assert "tok_bearer_123" not in redacted
    assert "dXNlcjpwYXNz" not in redacted

    bom_secrets = (
        'api_key\ufeff=\ufeff"bomsecretval" '
        "Bearer\ufeffbom-secret-token "
        "Authorization:\ufeffBasic\ufeffdXNlcjpib20="
    )
    bom_redacted = redact_secrets(bom_secrets)
    assert "bomsecretval" not in bom_redacted
    assert "bom-secret-token" not in bom_redacted
    assert "dXNlcjpib20=" not in bom_redacted


def test_missing_turn_timestamps_do_not_reorder_replies(tmp_path: Path) -> None:
    from server.cli._transcript_exports import read_export_zip

    export = _chatgpt_export()
    # Remove create_time on the assistant reply (n3) while user (n1) has create_time > conv_ts.
    export[0]["mapping"]["n3"]["message"]["create_time"] = None
    src = tmp_path / "chatgpt_null_ts.zip"
    _make_zip(src, export)

    _, convs = read_export_zip(src)
    t0, t1 = convs[0].turns
    assert t0.msg_id == "g-m1" and t1.msg_id == "g-m2"
    assert t0.ts is not None and t1.ts is not None
    assert t1.ts > t0.ts


def test_export_only_flags_rejected_for_non_zip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "chat.md"
    src.write_text("# user\nhi\n")
    assert shell._cmd_ingest_transcript(_args(src, list=True)) == 4
    assert "require a .zip export" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_retention_lookup_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:

    from server.identity.app import registration
    from server.knowledge.api.models_conversations import ConversationImportInput
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    async def enabled(org: str, ns: str, **k: Any) -> bool:
        return True

    async def broken_retention(org: str, ns: str, **k: Any) -> int:
        raise RuntimeError("ch unavailable")

    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(registration, "namespace_retention_days", broken_retention)

    with pytest.raises(RuntimeError, match="ch unavailable"):
        await h.handle_conversation_import(
            ConversationImportInput(
                org="dev",
                namespace="x",
                agent="ingest-cli",
                thread_id="claude-conv-1",
                msg_id="m3",
                role="system",
                content="note",
                ts=datetime.now(UTC) - timedelta(days=5),
                source_class="imported",
            )
        )


def test_chatgpt_missing_current_node_picks_latest_single_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    export = _chatgpt_export()
    del export[0]["current_node"]
    src = tmp_path / "chatgpt_no_current.zip"
    _make_zip(src, export)
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="all")) == 0
    assert set(server.rows) == {("gpt-conv-1", "g-m1"), ("gpt-conv-1", "g-m2")}


def _import_server(monkeypatch: pytest.MonkeyPatch, written_rows: list[Any]) -> Any:
    from contextlib import asynccontextmanager

    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    async def enabled(org: str, ns: str, **k: Any) -> bool:
        return True

    async def not_exists(*a: Any, **k: Any) -> bool:
        return False

    async def fake_append(msg: Any, **k: Any) -> None:
        written_rows.append(msg)

    async def fake_retention(org: str, ns: str) -> int:
        return 30

    @asynccontextmanager
    async def fake_lock(*a: Any, **k: Any) -> Any:
        yield

    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", not_exists)
    monkeypatch.setattr(conversation_repo, "append", fake_append)
    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", fake_lock)
    monkeypatch.setattr(h, "_conversation_retention_days", fake_retention)
    return h


def _system_turn(msg_id: str, ts: datetime) -> Any:
    from server.knowledge.api.models_conversations import ConversationImportInput

    return ConversationImportInput(
        org="dev",
        namespace="x",
        agent="ingest-cli",
        thread_id="t1",
        msg_id=msg_id,
        role="system",
        content=msg_id,
        ts=ts,
        source_class="imported",
    )


@pytest.mark.asyncio
async def test_an_import_stamped_after_the_server_clock_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import ValidationError

    written_rows: list[Any] = []
    h = _import_server(monkeypatch, written_rows)
    monkeypatch.setattr(h, "naive_utc_now", lambda: datetime(2026, 7, 1, 12, 0, 0))

    with pytest.raises(ValidationError, match="later than the server's clock"):
        await h.handle_conversation_import(
            _system_turn("m_future", datetime(2026, 7, 1, 12, 5, 0, tzinfo=UTC))
        )
    assert written_rows == []


@pytest.mark.asyncio
async def test_imported_turns_keep_their_order_across_replica_clocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first turn reaches a replica whose clock is ahead, the next one a replica
    # 1.5 s behind; both stamps are kept, so the stored order is the transcript's.
    written_rows: list[Any] = []
    h = _import_server(monkeypatch, written_rows)
    first = datetime(2026, 7, 1, 11, 59, 59, 0, tzinfo=UTC)
    second = first + timedelta(milliseconds=1)
    for replica_now, msg_id, ts in (
        (datetime(2026, 7, 1, 12, 0, 0), "m1", first),
        (datetime(2026, 7, 1, 11, 59, 58, 500000), "m2", second),
    ):
        monkeypatch.setattr(h, "naive_utc_now", lambda now=replica_now: now)
        out = await h.handle_conversation_import(_system_turn(msg_id, ts))
        assert out.stored is True

    stored = {r.msg_id: r.ts for r in written_rows}
    assert stored == {"m1": first.replace(tzinfo=None), "m2": second.replace(tzinfo=None)}
    assert stored["m1"] < stored["m2"]


def test_listing_and_dry_run_sanitize_multiline_and_control_titles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _claude_export()[:1]
    payload[0]["name"] = "Line one\n  2. 2025-01-01\r\t fake row\x1b[31mred"
    src = tmp_path / "multiline_title.zip"
    _make_zip(src, payload)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )

    assert shell._cmd_ingest_transcript(_args(src, list=True)) == 0
    list_lines = capsys.readouterr().out.strip().splitlines()
    assert len(list_lines) == 2
    assert r"\n  2. 2025-01-01\r\t fake row\x1b[31mred" in list_lines[1]
    assert "\x1b" not in list_lines[1]

    assert shell._cmd_ingest_transcript(_args(src, select="1", dry_run=True)) == 0
    dry_lines = capsys.readouterr().out.strip().splitlines()
    assert len(dry_lines) == 2
    assert r"\n  2. 2025-01-01\r\t fake row\x1b[31mred" in dry_lines[1]
    assert "\x1b" not in dry_lines[1]


def test_titles_show_bidi_controls_escaped() -> None:
    """A bidi control reorders what follows it on a terminal, so a title could read as
    another; it is shown escaped, and right-to-left letters stay as they are."""
    title = "notes\u202egpj.exe \u2066שלום\u2069\u200e\u200f\u061c\u202a\u202d"
    assert sanitize_display_title(title) == (
        r"notes\u202egpj.exe \u2066" + "שלום" + r"\u2069\u200e\u200f\u061c\u202a\u202d"
    )


def test_listing_an_archive_needs_no_token_or_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "export.zip"
    _make_zip(src, _claude_export()[:1])
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    for var in ("LOOM_API_KEY", "LOOM_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert shell._cmd_ingest_transcript(_args(src, list=True, token=None, namespace=None)) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == 2
    # Importing still asks for the token first.
    assert shell._cmd_ingest_transcript(_args(src, select="1", token=None, namespace=None)) == 2
    hint = "not signed in; run `loom login --server http://x`, or pass --token"
    assert hint in capsys.readouterr().err


def test_chatgpt_one_ms_gap_missing_timestamp_preserves_branch_order(tmp_path: Path) -> None:
    t0 = 1_739_200_000.000
    t2 = 1_739_200_000.001
    export = [
        {
            "id": "gpt-1ms-gap",
            "title": "1ms gap",
            "create_time": t0,
            "current_node": "n3",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["n1"], "message": None},
                "n1": {
                    "id": "n1",
                    "parent": "root",
                    "children": ["n2"],
                    "message": {
                        "id": "msg-z1",
                        "author": {"role": "user"},
                        "create_time": t0,
                        "content": {"content_type": "text", "parts": ["First question"]},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": ["n3"],
                    "message": {
                        "id": "msg-z2",
                        "author": {"role": "assistant"},
                        "create_time": None,
                        "content": {"content_type": "text", "parts": ["Reply without ts"]},
                    },
                },
                "n3": {
                    "id": "n3",
                    "parent": "n2",
                    "children": [],
                    "message": {
                        "id": "msg-a3",
                        "author": {"role": "user"},
                        "create_time": t2,
                        "content": {"content_type": "text", "parts": ["Follow-up 1ms later"]},
                    },
                },
            },
        }
    ]
    src = tmp_path / "gpt_1ms_gap.zip"
    _make_zip(src, export)
    _, convs = read_export_zip(src)
    turns = convs[0].turns
    assert [t.msg_id for t in turns] == ["msg-z1", "msg-z2", "msg-a3"]
    assert turns[0].ts is not None and turns[1].ts is not None and turns[2].ts is not None
    assert turns[0].ts < turns[1].ts < turns[2].ts
    ordered_like_ch = sorted(turns, key=lambda t: (t.ts, t.msg_id))
    assert [t.msg_id for t in ordered_like_ch] == ["msg-z1", "msg-z2", "msg-a3"]


def test_leading_none_ts_without_conv_ts_and_guardrails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    t_known = 1_739_200_000.000
    export = [
        {
            "id": "gpt-no-conv-ts\x1b[31m",
            "title": "No conv ts",
            "create_time": None,
            "mapping": {
                "n1": {
                    "id": "n1",
                    "parent": None,
                    "children": "bad-children-type",
                    "message": {
                        "id": "m1",
                        "author": {"role": "user"},
                        "create_time": None,
                        "content": {"content_type": "text", "parts": ["Lead without ts"]},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": [],
                    "message": {
                        "id": "m2",
                        "author": {"role": "assistant"},
                        "create_time": t_known,
                        "content": {"content_type": "text", "parts": ["Known ts reply"]},
                    },
                },
            },
        }
    ]
    src = tmp_path / "no_conv_ts.zip"
    _make_zip(src, export)
    _, convs = read_export_zip(src)
    turns = convs[0].turns
    assert turns[0].ts is not None and turns[1].ts is not None
    assert turns[0].ts < turns[1].ts

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    assert shell._cmd_ingest_transcript(_args(src, select="1", dry_run=True)) == 0
    assert r"gpt-no-conv-ts\x1b[31m" in capsys.readouterr().out

    multi_src = tmp_path / "claude_multi.zip"
    _make_zip(multi_src, _claude_export())
    assert shell._cmd_ingest_transcript(_args(multi_src, select="all", thread_id="one")) == 4
    assert "--thread-id" in capsys.readouterr().err

    bad_claude = tmp_path / "bad_claude.zip"
    _make_zip(
        bad_claude,
        [
            _claude_export()[0],
            {
                "uuid": "c_bad",
                "name": "Bad",
                "created_at": "2025-02-10T00:00:00Z",
                "chat_messages": 123,
            },
        ],
    )
    _, bad_convs = read_export_zip(bad_claude)
    assert len(bad_convs) == 1


def test_normalize_timestamps_caps_at_now_without_tying(tmp_path: Path) -> None:
    now_epoch = datetime.now(UTC).timestamp()
    export = [
        {
            "id": "gpt-near-now",
            "title": "Near now",
            "create_time": now_epoch,
            "current_node": "n3",
            "mapping": {
                "n1": {
                    "id": "n1",
                    "parent": None,
                    "children": ["n2"],
                    "message": {
                        "id": "m-z1",
                        "author": {"role": "user"},
                        "create_time": now_epoch,
                        "content": {"content_type": "text", "parts": ["Q1"]},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": ["n3"],
                    "message": {
                        "id": "m-y2",
                        "author": {"role": "assistant"},
                        "create_time": None,
                        "content": {"content_type": "text", "parts": ["A1"]},
                    },
                },
                "n3": {
                    "id": "n3",
                    "parent": "n2",
                    "children": [],
                    "message": {
                        "id": "m-a3",
                        "author": {"role": "user"},
                        "create_time": now_epoch,
                        "content": {"content_type": "text", "parts": ["Q2"]},
                    },
                },
            },
        }
    ]
    src = tmp_path / "near_now.zip"
    _make_zip(src, export)
    _, convs = read_export_zip(src)
    turns = convs[0].turns
    ceiling = datetime.now(UTC)
    assert all(t.ts is not None and t.ts <= ceiling for t in turns)
    assert turns[0].ts < turns[1].ts < turns[2].ts  # type: ignore[operator]


def test_old_server_without_conversation_import_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "claude.zip"
    _make_zip(src, _claude_export())

    old_server = _Server(advertise_import_op=False, has_import_op=False)
    monkeypatch.setattr(urllib.request, "urlopen", old_server.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="all")) == 4
    assert old_server.calls == []
    assert old_server.rows == {}
    assert "does not support conversation.import" in capsys.readouterr().err

    # Rolling deployment: new replica answers ops.capabilities, old replica receives the POST.
    rolling_old_replica = _Server(advertise_import_op=True, has_import_op=False)
    monkeypatch.setattr(urllib.request, "urlopen", rolling_old_replica.urlopen)
    assert shell._cmd_ingest_transcript(_args(src, select="1")) == 6
    assert rolling_old_replica.calls == []
    assert rolling_old_replica.rows == {}
    assert "404" in capsys.readouterr().err


def test_claude_prefers_content_blocks_over_placeholder_text(tmp_path: Path) -> None:
    payload = [
        {
            "uuid": "claude-thinking",
            "name": "Thinking block export",
            "created_at": "2025-02-10T10:00:00Z",
            "chat_messages": [
                {
                    "uuid": "m1",
                    "sender": "human",
                    "text": "Why did it fail?",
                    "created_at": "2025-02-10T10:00:01Z",
                },
                {
                    "uuid": "m2",
                    "sender": "assistant",
                    "text": "This block is not supported on your current device yet.",
                    "content": [
                        {"type": "thinking", "thinking": "Internal reasoning"},
                        {"type": "text", "text": "Because the token expired."},
                    ],
                    "created_at": "2025-02-10T10:00:02Z",
                },
            ],
        }
    ]
    src = tmp_path / "claude_thinking.zip"
    _make_zip(src, payload)
    _, convs = read_export_zip(src)
    assert [t.content for t in convs[0].turns] == [
        "Why did it fail?",
        "Because the token expired.",
    ]


def test_transcript_export_max_content_chars_setting_bounds_redact_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "transcript_export_max_content_chars", 42)
    assert len(redact_head("x" * 100)) == 42


@pytest.mark.asyncio
async def test_conversation_import_replay_finishes_missing_embedding_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.knowledge.api.models_conversations import ConversationImportInput
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store.conversations import StoredEmbedding, StoredMessage

    stored_msgs: dict[str, dict[str, Any]] = {}
    stored_embs: dict[str, tuple[str, h.EmbeddedTurn, datetime]] = {}
    cancel_next_embed = True

    @asynccontextmanager
    async def fake_lock(*a: Any, **k: Any) -> Any:
        yield

    async def enabled(*a: Any, **k: Any) -> bool:
        return True

    async def fake_exists(
        org: str, ns: str, agent: str, tid: str, msg_id: str, *, live_only: bool = False, **k: Any
    ) -> bool:
        rec = stored_msgs.get(msg_id)
        if rec is None:
            return False
        return not (live_only and rec["tombstoned"])

    async def fake_append(msg: Any, *, once_per_identity: bool = False, **k: Any) -> None:
        stored_msgs[msg.msg_id] = {
            "role": msg.role,
            "content": msg.content,
            "user_id": msg.user_id,
            "run_id": msg.run_id,
            "ts": msg.ts,
            "tombstoned": False,
        }

    async def fake_state(
        org: str, ns: str, agent: str, tid: str, msg_id: str, *, user_id: str, **k: Any
    ) -> StoredMessage | None:
        rec = stored_msgs.get(msg_id)
        if rec is None:
            return None
        return StoredMessage(
            role=rec["role"],
            content=rec["content"],
            user_id=rec["user_id"],
            run_id=rec["run_id"],
            ts=rec["ts"],
            owners=(rec["user_id"],),
            tombstoned=rec["tombstoned"],
            unsaved=0,
        )

    async def fake_emb_state(*a: Any, **k: Any) -> StoredEmbedding:
        msg_id = a[4]
        entry = stored_embs.get(msg_id)
        return StoredEmbedding(
            current=1 if (entry is not None and entry[1].dim > 0) else 0,
            unsaved=0,
            foreign=0,
            version_ts=entry[2] if entry is not None else None,
        )

    async def fake_embed(
        content: str, *, org: str, namespace: str, thread_id: str, msg_id: str
    ) -> h.EmbeddedTurn:
        if cancel_next_embed:
            raise asyncio.CancelledError
        return h.EmbeddedTurn(content[:50], [0.1, 0.2], 2, "fake-model", "")

    async def fake_store_emb(msg: Any, embedded: h.EmbeddedTurn) -> None:
        stored_embs[msg.msg_id] = (msg.user_id, embedded, msg.ts)

    async def no_owner(*a: Any, **k: Any) -> None:
        return None

    async def noop_tombstone(*a: Any, **k: Any) -> None:
        return None

    async def fake_retention(*a: Any, **k: Any) -> int:
        return 40

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", fake_lock)
    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", fake_exists)
    monkeypatch.setattr(conversation_repo, "append", fake_append)
    monkeypatch.setattr(conversation_repo, "message_state", fake_state)
    monkeypatch.setattr(conversation_repo, "embedding_state", fake_emb_state)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", no_owner)
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", noop_tombstone)
    monkeypatch.setattr(h, "_conversation_retention_days", fake_retention)
    monkeypatch.setattr(h, "_embed_turn", fake_embed)
    monkeypatch.setattr(h, "_store_embedding", fake_store_emb)
    monkeypatch.setattr(h, "get_embedder", lambda: SimpleNamespace(model_name="fake-model"))
    monkeypatch.setattr(h, "reads_high", lambda text: "TOPSECRET" in text)

    recent = datetime.now(UTC) - timedelta(days=2)
    req = ConversationImportInput(
        org="dev",
        namespace="x",
        agent="ingest-cli",
        thread_id="thr-cancel",
        msg_id="m-cancel",
        role="user",
        content="stored historical prose",
        user_id="alice",
        ts=recent,
        source_class="imported",
    )
    with pytest.raises(asyncio.CancelledError):
        await h.handle_conversation_import(req)
    assert "m-cancel" in stored_msgs and "m-cancel" not in stored_embs

    # Replay finishes the missing embedding using stored content & stored user_id
    # even if the retry arrives from a different caller/text.
    cancel_next_embed = False
    out = await h.handle_conversation_import(
        req.model_copy(update={"user_id": "bob", "content": "benign replay"})
    )
    assert out.stored is True and out.reason == "duplicate"
    assert stored_embs["m-cancel"][0] == "alice"
    assert stored_embs["m-cancel"][1].excerpt == "stored historical prose"

    # A late failed embed (dim=0) never overwrites an existing live vector (dim>0).
    from server.knowledge.store.conversations import MessageInsert

    await h._store_turn_embedding(
        conversation_repo,
        MessageInsert(
            org="dev",
            namespace="x",
            agent="ingest-cli",
            thread_id="thr-cancel",
            msg_id="m-cancel",
            role="user",
            content="stored historical prose",
            user_id="alice",
            run_id="-",
            ts=recent.replace(tzinfo=None),
        ),
        req,
        "m-cancel",
        recent.replace(tzinfo=None),
        h.EmbeddedTurn("stored historical prose", [], 0, "fake-model", "timeout"),
        guard_existing_vector=True,
    )
    assert stored_embs["m-cancel"][1].dim == 2

    # Replay repairing a dim=0 failure placeholder keeps ts >= version_ts
    # without crossing a toYYYYMM(ts) partition boundary at month-end.
    month_end_ts = datetime.now(UTC).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    ) - timedelta(milliseconds=1)
    for mid, p_ts in (
        ("m-fail", recent.replace(tzinfo=None, microsecond=123000)),
        ("m-month", month_end_ts),
    ):
        stored_msgs[mid] = {
            "role": "user",
            "content": f"failed earlier embed {mid}",
            "user_id": "alice",
            "run_id": "-",
            "ts": p_ts,
            "tombstoned": False,
        }
        stored_embs[mid] = (
            "alice",
            h.EmbeddedTurn(f"failed earlier embed {mid}", [], 0, "fake-model", "timeout"),
            p_ts,
        )
        out_fail = await h.handle_conversation_import(req.model_copy(update={"msg_id": mid}))
        assert out_fail.stored is True and out_fail.reason == "duplicate"
        assert stored_embs[mid][1].dim == 2
        assert stored_embs[mid][2] >= p_ts
    assert (stored_embs["m-month"][2].year, stored_embs["m-month"][2].month) == (
        month_end_ts.year,
        month_end_ts.month,
    )

    # A concurrent dim=0 placeholder written while _embed_turn is in flight still loses
    # to the subsequent _store_turn_embedding write because version_ts is checked inside the lock.
    late_ts = recent.replace(tzinfo=None, microsecond=456000)
    stored_msgs["m-race"] = {
        "role": "user",
        "content": "raced turn",
        "user_id": "alice",
        "run_id": "-",
        "ts": late_ts,
        "tombstoned": False,
    }
    stored_embs["m-race"] = (
        "alice",
        h.EmbeddedTurn("raced turn", [], 0, "fake-model", "transient"),
        late_ts,
    )
    await h._store_turn_embedding(
        conversation_repo,
        MessageInsert(
            org="dev",
            namespace="x",
            agent="ingest-cli",
            thread_id="thr-cancel",
            msg_id="m-race",
            role="user",
            content="raced turn",
            user_id="alice",
            run_id="-",
            ts=late_ts,
        ),
        req,
        "m-race",
        late_ts,
        h.EmbeddedTurn("raced turn", [0.3, 0.4], 2, "fake-model", ""),
        guard_existing_vector=True,
    )
    assert stored_embs["m-race"][1].dim == 2
    assert stored_embs["m-race"][2] >= late_ts

    # Sensitivity check on stored content blocks embedding on replay.
    stored_msgs["m-sens"] = {
        "role": "user",
        "content": "contains TOPSECRET",
        "user_id": "alice",
        "run_id": "-",
        "ts": recent.replace(tzinfo=None),
        "tombstoned": False,
    }
    out_sens = await h.handle_conversation_import(
        req.model_copy(update={"msg_id": "m-sens", "content": "benign text"})
    )
    assert out_sens.stored is True and out_sens.reason == "duplicate"
    assert "m-sens" not in stored_embs

    # Deletion check prevents embedding tombstoned turns on replay.
    stored_msgs["m-del"] = {
        "role": "user",
        "content": "normal deleted turn",
        "user_id": "alice",
        "run_id": "-",
        "ts": recent.replace(tzinfo=None),
        "tombstoned": True,
    }
    out_del = await h.handle_conversation_import(req.model_copy(update={"msg_id": "m-del"}))
    assert out_del.stored is False and out_del.reason == "deleted"
    assert "m-del" not in stored_embs

    # Retention still blocks unstored expired turns, while a stored live turn whose
    # stored ts is past the current retention cutoff keeps stored=True, reason="duplicate"
    # without writing an un-TTL'd embedding excerpt (even if replayed with ts=None).
    expired_ts = datetime.now(UTC) - timedelta(days=45)
    out_new_expired = await h.handle_conversation_import(
        req.model_copy(update={"msg_id": "m-new-exp", "ts": expired_ts})
    )
    assert out_new_expired.stored is False and out_new_expired.reason == "deleted"
    assert "m-new-exp" not in stored_msgs and "m-new-exp" not in stored_embs

    stored_msgs["m-stored-exp"] = {
        "role": "user",
        "content": "stored before retention tightened",
        "user_id": "alice",
        "run_id": "-",
        "ts": expired_ts.replace(tzinfo=None),
        "tombstoned": False,
    }
    for replay_ts in (expired_ts, None):
        out_stored_exp = await h.handle_conversation_import(
            req.model_copy(update={"msg_id": "m-stored-exp", "ts": replay_ts})
        )
        assert out_stored_exp.stored is True and out_stored_exp.reason == "duplicate"
        assert "m-stored-exp" not in stored_embs

    stored_msgs["m-tomb-exp"] = {
        "role": "user",
        "content": "deleted expired turn",
        "user_id": "alice",
        "run_id": "-",
        "ts": expired_ts.replace(tzinfo=None),
        "tombstoned": True,
    }
    out_tomb_exp = await h.handle_conversation_import(
        req.model_copy(update={"msg_id": "m-tomb-exp", "ts": expired_ts})
    )
    assert out_tomb_exp.stored is False and out_tomb_exp.reason == "deleted"
    assert "m-tomb-exp" not in stored_embs

    # Pre-1900 timestamps are rejected at validation instead of hitting ClickHouse DateTime64 range errors.
    from pydantic import ValidationError

    for bad_ts in (
        datetime(1899, 12, 31, tzinfo=UTC),
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
    ):
        with pytest.raises(ValidationError, match="1900"):
            ConversationImportInput(
                org="dev",
                namespace="x",
                agent="ingest-cli",
                thread_id="thr-old",
                msg_id="m-old",
                role="user",
                content="ancient",
                ts=bad_ts,  # type: ignore[arg-type]
            )


def test_read_export_zip_handles_utf8_bom_and_pre_1900_timestamps(tmp_path: Path) -> None:
    payload = [
        {
            "uuid": "conv-bom",
            "name": "BOM test",
            "created_at": "0001-01-01T00:00:00+01:00",
            "chat_messages": [
                {
                    "uuid": "m1",
                    "sender": "human",
                    "text": "hello",
                    "created_at": "1899-12-31T23:59:59Z",
                },
                {
                    "uuid": "m2",
                    "sender": "assistant",
                    "text": "hi",
                    "created_at": "9999-12-31T23:59:59-01:00",
                },
            ],
        }
    ]
    src = tmp_path / "bom.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("conversations.json", b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))
    fmt, convs = read_export_zip(src)
    assert fmt == "claude"
    assert len(convs) == 1
    assert convs[0].created_at is None
    assert [t.ts for t in convs[0].turns] == [None, None]


def test_damaged_zip_member_reports_invalid_export_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A zip whose central directory opens cleanly but whose conversations.json member
    fails CRC raises ValueError and exits cleanly via the CLI invalid-export handler."""
    src = tmp_path / "damaged_member.zip"
    payload = b'[{"uuid": "c1", "chat_messages": []}]'
    with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("conversations.json", payload)

    # Flip one byte inside the stored member payload (past the 30-byte local header)
    # so the zip directory opens normally and zf.read() fails its CRC check.
    raw = bytearray(src.read_bytes())
    raw[40] ^= 0xFF
    src.write_bytes(bytes(raw))

    with pytest.raises(ValueError, match="invalid zip archive"):
        read_export_zip(src)

    monkeypatch.setenv("LOOM_TOKEN", "test-tok")
    code = shell._cmd_ingest_transcript(_args(src, list=True))
    err = capsys.readouterr().err
    assert code == 4
    assert "invalid zip archive" in err


def test_chatgpt_missing_current_node_ranks_undated_leaf_by_ancestry() -> None:
    """When current_node is missing, an undated leaf on a newer branch beats an older
    abandoned branch whose leaf has an earlier timestamp."""
    from server.cli import _transcript_exports as _exports

    conv = {
        "id": "conv-undated-leaf",
        "title": "Branch test",
        "create_time": 1700000000,
        "mapping": {
            "root": {"id": "root", "parent": None, "children": ["old_u", "new_u"], "message": None},
            "old_u": {
                "id": "old_u",
                "parent": "root",
                "children": ["old_a"],
                "message": {
                    "id": "old_u",
                    "author": {"role": "user"},
                    "create_time": 1700000010,
                    "content": {"parts": ["old prompt"]},
                },
            },
            "old_a": {
                "id": "old_a",
                "parent": "old_u",
                "children": [],
                "message": {
                    "id": "old_a",
                    "author": {"role": "assistant"},
                    "create_time": 1700000020,
                    "content": {"parts": ["old reply"]},
                },
            },
            "new_u": {
                "id": "new_u",
                "parent": "root",
                "children": ["new_a"],
                "message": {
                    "id": "new_u",
                    "author": {"role": "user"},
                    "create_time": 1700000500,
                    "content": {"parts": ["new prompt"]},
                },
            },
            "new_a": {
                "id": "new_a",
                "parent": "new_u",
                "children": ["new_end"],
                "message": {
                    "id": "new_a",
                    "author": {"role": "assistant"},
                    "create_time": 1700000600,
                    "content": {"parts": ["new reply"]},
                },
            },
            "new_end": {
                "id": "new_end",
                "parent": "new_a",
                "children": [],
                "message": None,
            },
        },
    }
    parsed = _exports._parse_chatgpt_conversation(conv, 0)
    assert parsed is not None
    assert [t.content for t in parsed.turns] == ["new prompt", "new reply"]


def test_normalize_turn_timestamps_floors_at_1900_and_zip_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leading undated turns before 1900-01-01 never underflow into 1899, and
    oversized or unsupported-compression zips raise ValueError."""
    from server.cli import _transcript_exports as _exports

    t0 = _exports.ExportTurn(role="user", content="first", msg_id="m0", ts=None)
    t1 = _exports.ExportTurn(
        role="assistant",
        content="second",
        msg_id="m1",
        ts=datetime(1900, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    norm = _exports.normalize_turn_timestamps([t0, t1], conv_ts=None)
    assert norm[0].ts == datetime(1900, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert norm[1].ts == datetime(1900, 1, 1, 0, 0, 0, 1000, tzinfo=UTC)

    src = tmp_path / "big.zip"
    with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", b'[{"uuid": "c1", "chat_messages": []}]')
    monkeypatch.setattr(_exports, "_MAX_EXPORT_JSON_BYTES", 8)
    with pytest.raises(ValueError, match="exceeds maximum supported size"):
        read_export_zip(src)


@pytest.mark.asyncio
async def test_cross_agent_import_does_not_overwrite_foreign_saved_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Importing the same (org, namespace, thread_id, msg_id) under another agent must
    not overwrite another user's live saved embedding on the shared replacement key."""
    from contextlib import asynccontextmanager

    from server.knowledge.api.models_conversations import ConversationImportInput
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store.conversations import StoredEmbedding

    stored_embs: list[tuple[str, str]] = []

    @asynccontextmanager
    async def noop_lock(*_a: Any, **_kw: Any) -> Any:
        yield

    async def fake_exists(*_a: Any, **_kw: Any) -> bool:
        return bool(_kw.get("live_only"))

    async def fake_emb_state(*_a: Any, **k: Any) -> StoredEmbedding:
        uid = k.get("user_id")
        return StoredEmbedding(
            current=0,
            unsaved=0,
            foreign=0,
            key_current=1,
            key_foreign=1 if uid != "alice" else 0,
            key_other_agent=1,
            version_ts=datetime.now(UTC).replace(tzinfo=None),
        )

    async def fake_store_emb(msg_row: Any, embedded: Any) -> None:
        stored_embs.append((msg_row.agent, msg_row.user_id))

    async def fake_saved_owner(*_a: Any, **_kw: Any) -> str | None:
        return None

    async def fake_retention(*_a: Any, **_kw: Any) -> int:
        return 0

    async def fake_enabled(*_a: Any, **_kw: Any) -> bool:
        return True

    async def fake_append(*_a: Any, **_kw: Any) -> None:
        return None

    async def fake_embed(*_a: Any, **_kw: Any) -> Any:
        return h.EmbeddedTurn("hello", [0.1, 0.2], 2, "fake-model", "")

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", noop_lock)
    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", fake_enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", fake_exists)
    monkeypatch.setattr(conversation_repo, "embedding_state", fake_emb_state)
    monkeypatch.setattr(conversation_repo, "append", fake_append)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", fake_saved_owner)
    monkeypatch.setattr(h, "_conversation_retention_days", fake_retention)
    monkeypatch.setattr(h, "reads_high", lambda _t: False)
    monkeypatch.setattr(h, "_embed_turn", fake_embed)
    monkeypatch.setattr(h, "_store_embedding", fake_store_emb)

    req = ConversationImportInput(
        org="dev",
        namespace="x",
        agent="other-agent",
        thread_id="t1",
        msg_id="m1",
        role="user",
        content="hello",
        user_id="bob",
        ts=datetime.now(UTC) - timedelta(minutes=1),
    )
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await h.handle_conversation_import(req)
    assert exc_info.value.status_code == 409
    assert stored_embs == []


def test_redact_secrets_handles_escaped_quotes_in_quoted_values() -> None:
    """Quoted secret assignments containing escaped quotes or trailing escaped
    backslashes must be redacted in full without leaking the suffix."""
    from server.cli._transcript_exports import redact_secrets

    s1 = redact_secrets('{"password": "prefix\\"remaining-secret", "ok": "yes"}')
    assert "remaining-secret" not in s1
    assert '"ok": "yes"' in s1

    s2 = redact_secrets("{'token': 'pre\\'suf', 'safe': '1'}")
    assert "suf" not in s2
    assert "'safe': '1'" in s2

    s3 = redact_secrets('{"secret": "abc\\\\", "next": "keep"}')
    assert "abc" not in s3
    assert '"next": "keep"' in s3

    s4 = redact_secrets('password="secret\\"')
    assert "secret" not in s4

    s5 = redact_secrets("token='secret\\'")
    assert "secret" not in s5

    s6 = redact_secrets('password="prefix remaining-secret')
    assert "remaining-secret" not in s6

    s7 = redact_secrets('password="secret\\" trailing-secret')
    assert "trailing-secret" not in s7

    s8 = redact_secrets("password=abc Bearer tok_1234567890")
    assert "abc" not in s8
    assert "tok_1234567890" not in s8

    s9 = redact_secrets('password="unclosed\nnormal text\nmore text')
    assert "unclosed" not in s9
    assert "normal text\nmore text" in s9

    s10 = redact_secrets("API_KEY=\nPUBLIC_URL=https://example.com")
    assert "PUBLIC_URL=https://example.com" in s10

    s11 = redact_secrets("Bearer\nsafe-line")
    assert "safe-line" in s11

    s12 = redact_secrets('api_key="first-line\nsecond-line-secret", ok=1')
    assert "first-line" not in s12
    assert "second-line-secret" not in s12
    assert "ok=1" in s12

    s13 = redact_secrets("password=prefix\\remaining-secret next=ok")
    assert "remaining-secret" not in s13
    assert "next=ok" in s13

    s14 = redact_secrets('password="unclosed\nHere is normal prose with "a quote" inside')
    assert "unclosed" not in s14
    assert 'Here is normal prose with "a quote" inside' in s14

    s15 = redact_secrets("password='unclosed\ndon't swallow this line")
    assert "unclosed" not in s15
    assert "don't swallow this line" in s15
    # A plural possessive on the next line is prose, not the closing quote.
    s16 = redact_secrets("password='unclosed\nthe dogs' bowls are full")
    assert "unclosed" not in s16
    assert "the dogs' bowls are full" in s16
    # A value closed before sentence punctuation is redacted through its close.
    s17 = redact_secrets('Set password="abc\ndef". Then restart.')
    assert "abc" not in s17 and "def" not in s17
    assert "Then restart." in s17
    # A single-quoted value wrapped onto an indented line (YAML) is redacted whole.
    s18 = redact_secrets("password: 'abc\n  def'\nnext: ok")
    assert "abc" not in s18 and "def" not in s18
    assert "next: ok" in s18
    # Prose on the next line that ends in an unrelated quote is not the value's close.
    for q in ('"', "'"):
        s19 = redact_secrets(f"password={q}<your password>\nThen it printed done{q}")
        assert "<your password>" not in s19
        assert f"Then it printed done{q}" in s19
        s20 = redact_secrets(f'token={q}unclosed\nthe tool said "ok"{q}')
        assert f'the tool said "ok"{q}' in s20
    # A value on the line after its key, as pretty-printed JSON writes it; a key
    # followed by prose on the next line keeps the prose.
    s21 = redact_secrets('{\n  "password":\n    "hunter2-secret"\n}')
    assert "hunter2" not in s21
    for brk in ("\n\n", "\r\n\r\n", "\r", "\n  \n"):
        assert "hunter2" not in redact_secrets(f'{{"password":{brk}  "hunter2-secret"}}')
    assert redact_secrets("password:\nOpen the settings page") == (
        "password:\nOpen the settings page"
    )
    # An unfinished quoted value that ends in a lone backslash.
    for tail in ("", "\nnext line"):
        s22 = redact_secrets(f'password="abc-secret\\{tail}')
        assert "abc-secret" not in s22 and s22.endswith(tail)
    # A value continued on the next line that ends there in a lone backslash or
    # an escaped closing quote; a prose line after it is kept.
    for q in ('"', "'"):
        for cont in ("tail-secret\\", f"tail-secret\\{q}"):
            s23 = redact_secrets(f"password={q}head-secret\n  {cont}\nThe build passed.")
            assert "head-secret" not in s23 and "tail-secret" not in s23
            assert s23.endswith("\nThe build passed.")


def test_max_timestamp_followed_by_undated_reply_in_zip_and_large_tree_perf(
    tmp_path: Path,
) -> None:
    """9999-12-31T23:59:59.999Z followed by an undated reply must not raise OverflowError,
    and a 400-node regenerated ChatGPT tree without current_node completes quickly."""
    payload = [
        {
            "uuid": "conv-max-ts",
            "name": "Max TS",
            "created_at": "2026-01-01T00:00:00Z",
            "chat_messages": [
                {
                    "uuid": "m1",
                    "sender": "human",
                    "text": "first",
                    "created_at": "9999-12-31T23:59:59.999Z",
                },
                {"uuid": "m2", "sender": "assistant", "text": "reply"},
            ],
        }
    ]
    src = tmp_path / "max_ts.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("conversations.json", json.dumps(payload))
    fmt, convs = read_export_zip(src)
    assert fmt == "claude"
    assert len(convs) == 1
    assert convs[0].turns[0].ts is not None
    assert convs[0].turns[1].ts is not None
    assert convs[0].turns[0].ts < convs[0].turns[1].ts <= datetime.now(UTC)

    # 400-node tree with one side branch per exchange and missing current_node.
    mapping: dict[str, Any] = {
        "root": {"id": "root", "parent": None, "children": ["n0"], "message": None}
    }
    prev = "root"
    for i in range(200):
        main_id = f"n{i}"
        side_id = f"s{i}"
        mapping[main_id] = {
            "id": main_id,
            "parent": prev,
            "children": [side_id],
            "message": {
                "id": main_id,
                "author": {"role": "user" if i % 2 == 0 else "assistant"},
                "create_time": 1700000000 + i,
                "content": {"parts": [f"msg {i}"]},
            },
        }
        mapping[side_id] = {
            "id": side_id,
            "parent": main_id,
            "children": [],
            "message": None,
        }
        prev = main_id
    from server.cli import _transcript_exports as _exports

    chain = _exports._chatgpt_active_nodes(mapping, None)
    assert len(chain) == 202  # root + n0..n199 + s199


@pytest.mark.asyncio
async def test_replay_does_not_resurrect_unsaved_and_save_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1. A concurrent unsave_message during _replay_import_turn prevents _store_turn_embedding
    from writing is_saved=True onto loom.conversation_embeddings.
    2. _save_message refuses on emb.key_foreign before writing/marking loom.conversations."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.knowledge.api.models_conversations import (
        ConversationImportInput,
        ConversationSaveMessageInput,
    )
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store.conversations import StoredEmbedding, StoredMessage

    @asynccontextmanager
    async def noop_lock(*_a: Any, **_kw: Any) -> Any:
        yield

    written_embs: list[Any] = []
    conv_writes: list[str] = []

    async def fake_state(*_a: Any, **_kw: Any) -> StoredMessage:
        return StoredMessage(
            role="user",
            content="saved turn",
            user_id="alice",
            run_id="-",
            ts=datetime.now(UTC).replace(tzinfo=None),
            owners=("alice",),
            tombstoned=False,
            unsaved=0,
            saved_at=datetime.now(UTC).replace(tzinfo=None),
        )

    async def fake_emb_state(*_a: Any, **_kw: Any) -> StoredEmbedding:
        return StoredEmbedding(current=0, unsaved=0, foreign=0, key_current=0, key_foreign=0)

    async def fake_exists(*_a: Any, **_kw: Any) -> bool:
        return True

    async def fake_retention(*_a: Any, **_kw: Any) -> int:
        return 0

    async def fake_enabled(*_a: Any, **_kw: Any) -> bool:
        return True

    async def fake_embed(*_a: Any, **_kw: Any) -> Any:
        return h.EmbeddedTurn("saved turn", [0.1, 0.2], 2, "fake-model", "")

    async def fake_store_emb(msg_row: Any, _emb: Any) -> None:
        written_embs.append(msg_row)

    async def no_owner(*_a: Any, **_kw: Any) -> str | None:
        return None

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", noop_lock)
    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", fake_enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", fake_exists)
    monkeypatch.setattr(conversation_repo, "message_state", fake_state)
    monkeypatch.setattr(conversation_repo, "embedding_state", fake_emb_state)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", no_owner)
    monkeypatch.setattr(h, "_conversation_retention_days", fake_retention)
    monkeypatch.setattr(h, "_embed_turn", fake_embed)
    monkeypatch.setattr(h, "_store_embedding", fake_store_emb)
    monkeypatch.setattr(h, "get_embedder", lambda: SimpleNamespace(model_name="fake-model"))
    monkeypatch.setattr(h, "reads_high", lambda _t: False)

    req = ConversationImportInput(
        org="dev",
        namespace="x",
        agent="a1",
        thread_id="t1",
        msg_id="m1",
        role="user",
        content="saved turn",
        user_id="alice",
        ts=datetime.now(UTC) - timedelta(minutes=1),
    )
    await h.handle_conversation_import(req)
    assert len(written_embs) == 1
    assert written_embs[0].is_saved is False
    assert written_embs[0].saved_at is None

    # Now verify _save_message refuses on emb.key_foreign before writing loom.conversations.
    async def no_stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def foreign_emb(*_a: Any, **_kw: Any) -> StoredEmbedding:
        return StoredEmbedding(current=0, unsaved=0, foreign=0, key_current=1, key_foreign=1)

    async def track_write(*_a: Any, **_kw: Any) -> None:
        conv_writes.append("write")

    monkeypatch.setattr(h, "_stored_turn", no_stored)
    monkeypatch.setattr(conversation_repo, "embedding_state", foreign_emb)
    monkeypatch.setattr(h, "_write_saved_turn", track_write)
    monkeypatch.setattr(h, "_mark_saved", track_write)

    save_req = ConversationSaveMessageInput(
        org="dev",
        namespace="x",
        agent="a2",
        conversation_id="t1",
        message_id="m1",
        role="user",
        content="saved turn",
        user_id="bob",
    )
    save_out = await h.handle_conversation_save_message(save_req)
    assert save_out.indexed is False
    assert save_out.reason == "owner_mismatch"
    assert conv_writes == []

    # _save_message also refuses with 409 EMBEDDING_KEY_CONFLICT when another agent
    # already indexes a different turn under the shared replacement key (even for
    # the same user_id).
    from fastapi import HTTPException

    async def other_agent_emb(*_a: Any, **_kw: Any) -> StoredEmbedding:
        return StoredEmbedding(
            current=0, unsaved=0, foreign=0, key_current=1, key_foreign=0, key_other_agent=1
        )

    monkeypatch.setattr(conversation_repo, "embedding_state", other_agent_emb)
    with pytest.raises(HTTPException) as save_exc:
        await h.handle_conversation_save_message(save_req.model_copy(update={"user_id": "alice"}))
    assert save_exc.value.status_code == 409
    assert conv_writes == []


@pytest.mark.parametrize("sep", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "cr"])
def test_plain_text_after_many_blank_lines_redacts_in_linear_time(sep: str) -> None:
    # Each break has one way to match, so a failed quote check after a long run
    # of blank lines backtracks once per line instead of once per partition.
    text = "password:" + sep * 5000 + "plain prose follows"
    assert redact_secrets(text) == text
    quoted = "password:" + sep * 5000 + '"far_value_secret"'
    assert "far_value_secret" not in redact_secrets(quoted)


def test_an_export_import_ends_with_the_notes_of_its_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an export archive's import ends with its counts alone while its turn
    answers name a field the server did not apply and a part it could not read, or when
    the notes change standard output or the exit code."""
    monkeypatch.setattr(shell, "new_batch_id", lambda: "imp_0123456789abcdef")
    src = tmp_path / "claude_export.zip"
    _make_zip(src, _claude_export())
    printed = []
    for noted in (False, True):
        server = _Server()
        if noted:
            server.ignored_args, server.degraded = NOTED["ignored_args"], NOTED["degraded"]
        monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
        assert shell._cmd_ingest_transcript(_args(src, select="all")) == 0
        printed.append(capsys.readouterr())
    assert printed[0].err == "" and printed[1].out == printed[0].out
    assert printed[1].err == run_notes_of(answer for _op, answer in server.answered)
