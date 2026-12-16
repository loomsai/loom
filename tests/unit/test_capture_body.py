"""bench/capture_body.mjs builds the body the plugin's SessionEnd hook would post for the
same session, client by client."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CAPTURE_BODY = ROOT / "bench" / "capture_body.mjs"
SESSION_MEMORY = ROOT / "integrations" / "claude-code-plugin" / "lib" / "session-memory.mjs"

FIXTURE = json.loads((ROOT / "bench" / "fixtures" / "capture_precision.json").read_text())
SCOPE = {"org": "dev", "namespace": "bench-capprec-t", "agent": "capprec"}
ENDED_AT = "2026-01-01T00:00:00Z"


def _node(args: list[str], stdin: str, home: Path, client: str = "") -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    # No LOOM_* settings and an empty HOME: the plugin must not read this machine's
    # token or config.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "CLAUDE_"))}
    env["HOME"] = str(home)
    if client:
        env["LOOM_CLIENT"] = client
    return subprocess.run(
        [node, *args],
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        check=True,
        env=env,
        timeout=60,
    ).stdout


def _transcript_row(turn: dict[str, str], uuid: str) -> dict[str, object]:
    """A turn as a Claude Code transcript row."""
    if turn["role"] == "user":
        return {
            "type": "user",
            "uuid": uuid,
            "message": {"role": "user", "content": turn["content"]},
        }
    content = [{"type": "text", "text": turn["content"]}]
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": content}}


def _plugin_body(turns: list[dict[str, str]], session_id: str, client: str, home: Path) -> object:
    # A fixture case without a `line` names none, so the test's own checkout is not read.
    script = (
        f"import({json.dumps(SESSION_MEMORY.as_uri())}).then((m) => {{"
        "const rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        f"const payload = {{ session_id: {json.dumps(session_id)}, ended_at: {json.dumps(ENDED_AT)} }};"
        f"const body = m.sessionMemoryBody({json.dumps(SCOPE)}, payload, m.transcriptTurns(rows), {{ before: [], line: {{}} }});"
        "process.stdout.write(JSON.stringify(body)); })"
    )
    rows = [_transcript_row(t, f"{session_id}-t{i}") for i, t in enumerate(turns)]
    return json.loads(_node(["-e", script], json.dumps(rows), home, client))


def test_body_equals_plugin(tmp_path: Path) -> None:
    # One process, two clients: the client of each capture names its own source tag.
    codex = next(c for c in FIXTURE["cases"] if c.get("client") == "codex")
    sessions = {
        "claude-code": FIXTURE["cases"][0]["sessions"][0]["turns"],
        "codex": codex["sessions"][0]["turns"],
    }
    captures = [
        {
            "scope": SCOPE,
            "session_id": f"s-{client}",
            "client": client,
            "turns": turns,
            "before": [],
            "ended_at": ENDED_AT,
        }
        for client, turns in sessions.items()
    ]
    bodies = json.loads(_node([str(CAPTURE_BODY)], json.dumps({"captures": captures}), tmp_path))[
        "bodies"
    ]
    assert len(bodies) == 2
    for capture, body in zip(captures, bodies, strict=True):
        expected = _plugin_body(
            capture["turns"], capture["session_id"], capture["client"], tmp_path
        )
        assert body == expected
        assert body["extra_tags"] == [f"source:{capture['client']}"]


def test_rows_carry_their_uuid_as_msg_id(tmp_path: Path) -> None:
    # Each window turn and context turn names its transcript row, as the plugin's capture
    # does, so the evidence of a captured turn opens that turn in Conversations.
    turns = FIXTURE["cases"][0]["sessions"][0]["turns"]
    before = [
        {"role": "user", "content": "Earlier turn the window refers back to."},
        {"role": "assistant", "content": "Its reply."},
    ]
    capture = {
        "scope": SCOPE,
        "session_id": "s-ids",
        "turns": turns,
        "before": before,
        "ended_at": ENDED_AT,
    }
    (body,) = json.loads(_node([str(CAPTURE_BODY)], json.dumps({"captures": [capture]}), tmp_path))[
        "bodies"
    ]
    ids = [m["msg_id"] for m in body["messages"]]
    assert ids == [f"s-ids-t{i}" for i in range(len(turns))][-len(ids) :]
    assert [m["msg_id"] for m in body["last_messages"]] == ["s-ids-b0", "s-ids-b1"]


def test_a_case_line_tags_the_capture_and_windows_keep_their_turn_ids(tmp_path: Path) -> None:
    # A case's line is the checkout the session ran on: its repository is the scope's tag
    # and the capture carries its branch. Two windows of one session never share a turn id.
    turns = FIXTURE["cases"][0]["sessions"][0]["turns"]
    line = {"repo": "repo:0a1b2c3d4e", "branch": "feat/model-split"}
    capture = {
        "scope": {**SCOPE, "tags": [line["repo"]]},
        "session_id": "s-line",
        "turns": turns,
        "before": [],
        "ended_at": ENDED_AT,
        "line": line,
    }
    first, second = json.loads(
        _node([str(CAPTURE_BODY)], json.dumps({"captures": [capture, capture]}), tmp_path)
    )["bodies"]
    tags = ["source:claude-code", "repo:0a1b2c3d4e", "branch:feat/model-split"]
    assert first["extra_tags"] == tags and second["extra_tags"] == tags
    assert first["messages"][-1]["msg_id"] == f"s-line-t{len(turns) - 1}"
    assert second["messages"][-1]["msg_id"] == f"s-line-w1-t{len(turns) - 1}"
