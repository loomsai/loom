"""`loom: save` hands a Claude Code session's recent turns to Loom at once, moves its
brief, and the next prompt says what the save kept. One session per scenario
(`integrations/claude-code-plugin/tests/e2e/save-session.mjs`) types the switch in a
checkout on `feat/save` whose transcript holds three prompts and three replies, waits for
the save's outcome, searches for what it kept as another session would, then types
another prompt. `loom: save "<sentence>"` keeps that sentence as a memory the person
said, and a resend names the same key.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*), with node and
git on PATH for the plugin session.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

import httpx
import pytest

from tests.integration._resources import ch_target, unique_org
from tests.integration.test_proposals_own import needs_own

DRIVER = "integrations/claude-code-plugin/tests/e2e/save-session.mjs"
NAMESPACE = "save"
STARTED = re.compile(r"Loom: saving this session's last (\d+) turns now\.")
KEPT = re.compile(r"Loom kept (?:1 memory|\d+ memories) from your save: ")
REVIEW = re.compile(r"Loom: (?:1 memory|\d+ memories) from your save waits? for your review")
NONE = "Loom: nothing new to keep from your save."
STILL_OFF = "Loom: still off the record; nothing was saved."
# The driver's SAID, which scenario `verbatim` keeps as written.
SAID = "Use FINAL only in the admin path"
# A saved fact is findable from another session within this long of the switch.
FINDABLE_MS = 60_000


def _call(base: str, token: str, op: str, body: dict[str, Any], **headers: str) -> dict[str, Any]:
    r = httpx.post(
        f"{base}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}", **headers},
        timeout=60,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    out: dict[str, Any] = r.json()
    return out


def _run(base: str, scenario: str, *, user: str | None, tmp: Any) -> dict[str, Any]:
    """One driver session in a fresh org: its report, the org, and the session's token."""
    from server.auth.jwt import mint_token

    node = shutil.which("node")
    if not node or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    org = unique_org(f"save-{scenario}")
    token = mint_token(
        f"save-{scenario}", org, [NAMESPACE], ["writer"], read_user_id=user, ttl_seconds=900
    )
    admin = mint_token(
        "save-admin", org, [NAMESPACE], ["admin"], is_service_account=False, ttl_seconds=900
    )
    # A fresh namespace records no conversations, and an automatic brief would store nothing.
    scope = {"org": org, "namespace": NAMESPACE}
    _call(base, admin, "conversation.set_logging", {**scope, "enabled": True})
    report = tmp / f"{scenario}.json"
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": token}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--server", base, "--org", org, "--namespace", NAMESPACE, "--scenario", scenario]
    done = subprocess.run(
        [node, DRIVER, *args, "--report", str(report)],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return {"org": org, "token": token, "scope": scope, **json.loads(report.read_text())}


def _posts(session: dict[str, Any], path: str) -> list[dict[str, Any]]:
    return [r for r in session["requests"] if r["path"] == path]


def _save_post(session: dict[str, Any]) -> dict[str, Any]:
    [post] = _posts(session, "/v1/memory.set_from_messages")
    return post


def _next_line(session: dict[str, Any]) -> str:
    return str(session["outputs"]["next"].get("systemMessage", ""))


@pytest.fixture(scope="module")
def saved(control_plane_url: str, tmp_path_factory: Any) -> dict[str, Any]:
    return _run(control_plane_url, "save", user=None, tmp=tmp_path_factory.mktemp("save"))


def test_a_bare_save_is_blocked_and_names_the_turns(saved: dict[str, Any]) -> None:
    out = saved["outputs"]["save"]
    assert out.get("decision") == "block", out
    started = STARTED.search(out.get("reason", ""))
    assert started and started[1] == "6", out
    body = _save_post(saved)["body"]
    assert body["defer"] is False
    assert f"save:{saved['save_id']}" in body["extra_tags"]
    assert _save_post(saved)["headers"].get("x-loom-hook-name") == "loom-save"


def test_the_next_prompt_reports_the_save(control_plane_url: str, saved: dict[str, Any]) -> None:
    line = _next_line(saved)
    assert KEPT.search(line), line
    assert NONE not in line
    body = _save_post(saved)["body"]
    listed = _call(
        control_plane_url,
        saved["token"],
        "memory.list",
        {
            **saved["scope"],
            "agent": body["agent"],
            "session_id": saved["session_id"],
            "tags": [f"save:{saved['save_id']}"],
            "include_proposed": True,
        },
    )
    rows = listed["entries"]
    assert rows, listed
    assert all(r.get("session_id") == saved["session_id"] for r in rows), rows
    # The driver searched from no session on the save's repository and branch, from the
    # save's outcome until FINDABLE_MS after the switch, before anything else ran.
    found = saved["found_ms"]
    assert found is not None, "no search found the save within 60 s of the switch"
    assert found - saved["switch_ms"] <= FINDABLE_MS, found - saved["switch_ms"]


def test_the_brief_moved_with_trigger_stop(control_plane_url: str, saved: dict[str, Any]) -> None:
    # The driver returns once the server answered the brief's post, so one read sees it.
    [post] = _posts(saved, "/v1/session.brief_save")
    assert post.get("answered_ms"), post
    body = post["body"]
    assert body["trigger"] == "stop"
    assert body["brief_key"].endswith("/feat-save"), body["brief_key"]
    got = _call(
        control_plane_url,
        saved["token"],
        "session.brief_get",
        {**saved["scope"], "agent": body["agent"], "brief_key": body["brief_key"]},
    )
    assert got["found"] and got["brief_key"] == body["brief_key"], got
    assert got["trigger"] == "stop", got
    assert saved["session_id"] in got["source_sessions"], got


def test_a_user_pinned_token_reports_the_save(
    control_plane_url: str, tmp_path_factory: Any
) -> None:
    session = _run(control_plane_url, "save", user="dev-1", tmp=tmp_path_factory.mktemp("user"))
    line = _next_line(session)
    assert KEPT.search(line), line


@needs_own
def test_capture_review_holds_the_save(control_plane_url: str, tmp_path_factory: Any) -> None:
    session = _run(control_plane_url, "review", user=None, tmp=tmp_path_factory.mktemp("review"))
    assert _save_post(session)["body"].get("proposed") is True
    line = _next_line(session)
    assert REVIEW.search(line), line


def test_an_off_record_save_sends_nothing(control_plane_url: str, tmp_path_factory: Any) -> None:
    session = _run(control_plane_url, "off", user=None, tmp=tmp_path_factory.mktemp("off"))
    assert STILL_OFF in session["outputs"]["save"].get("reason", ""), session["outputs"]
    assert not session["save_id"]
    assert not _posts(session, "/v1/memory.set_from_messages")
    listed = _call(
        control_plane_url,
        session["token"],
        "memory.list",
        {**session["scope"], "agent": "claude-code", "session_id": session["session_id"]},
    )
    rows = listed["entries"]
    assert not [r for r in rows if any(t.startswith("save:") for t in r.get("tags", []))], rows


def test_a_verbatim_save_reads_back_as_said_by_the_person(
    control_plane_url: str, tmp_path_factory: Any
) -> None:
    session = _run(control_plane_url, "verbatim", user=None, tmp=tmp_path_factory.mktemp("said"))
    out = session["outputs"]["save"]
    assert out.get("decision") == "block", out
    assert out.get("reason", "").startswith(f'Loom kept: "{SAID}" ('), out
    first, again = _posts(session, "/v1/memory.set")
    body = first["body"]
    key = body["memory_key"]
    assert key in out["reason"], out
    assert first["headers"].get("x-loom-hook-name") == "loom-save"
    assert not _posts(session, "/v1/memory.set_from_messages")
    sid = session["session_id"]
    assert body["session_id"] == sid and body["run_id"], body
    read = {**session["scope"], "agent": body["agent"], "memory_key": key}
    got = _call(control_plane_url, session["token"], "memory.get", read)
    assert got["found"], got
    assert (got["value"], got["memory_type"], got["said_by"], got["stage"]) == (
        SAID,
        "semantic",
        "user",
        "decided",
    ), got
    assert (got["agent"], got["session_id"], got["status"], got["pinned"]) == (
        body["agent"],
        sid,
        "active",
        False,
    ), got
    # The server stamps the writer from the token and the class from the op.
    assert (got["actor"], got["source_class"]) == ("process:save-verbatim", "asserted"), got
    # The resend restates the same key with its own save id, and its answer names the key.
    resent = again["body"]
    assert {**resent, "tags": []} == {**body, "tags": []}, (body, resent)
    assert key in session["outputs"]["again"].get("reason", ""), session["outputs"]
    assert sorted(got["tags"]) == sorted(t.lower() for t in resent["tags"]), got
    assert "source_role:user" in got["tags"] and "source:claude-code" in got["tags"], got
    prov = _call(
        control_plane_url, session["token"], "memory.provenance", {**read, "session_id": sid}
    )
    assert (prov["session_id"], prov["run_id"]) == (sid, body["run_id"]), prov
