"""The off-the-record leak canary. One coding session of each plugin
(`integrations/claude-code-plugin/tests/e2e/off-record-canary.mjs`) says one
sentinel on the record, goes off the record and says another (a prompt, the
agent's Loom tool calls, a code search, a compaction, a reply), comes back on
and says a third. Once its requests have drained, the third has reached the
conversations and the extraction queue it filled has been replayed, the off
sentinel is in no ClickHouse table, every request of the off window is the
run's mark, and the mark reached the run.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*), with
node and git on PATH.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually, wait_until
from tests.integration._resources import ch_client_from_env, ch_target, unique_org

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/off-record-canary.mjs"
OFF_GOAL = "(off the record)"
HOLD_LEAD = "Off the record: not sent to Loom."
_IDENT = re.compile(r"^[A-Za-z0-9_]+$")


@dataclass(frozen=True)
class Leg:
    plugin: str
    org: str
    namespace: str
    on_a: str
    off: str
    on_b: str
    report: dict[str, Any]


def _count(ch: Any, sql: str, **params: Any) -> int:
    return int(ch.query(sql, parameters=params).result_rows[0][0])


def _in_conversations(ch: Any, org: str, text: str) -> bool:
    return (
        _count(
            ch,
            "SELECT count() FROM loom.conversations WHERE org = {org:String} "
            "AND positionCaseInsensitive(content, {s:String}) > 0",
            org=org,
            s=text,
        )
        > 0
    )


async def _replay_queue(org: str, namespace: str) -> None:
    """The extraction worker's pass over this namespace, in-process: the CI server
    runs with LOOM_BACKGROUND_WORKERS=off."""
    from server.core.ch import get_client
    from server.memory.app import extraction_queue as q

    ch = get_client()
    await ch.connect()  # the in-process client, on this test's event loop
    try:
        while rows := await q.claim_batch(
            limit=10, lease_seconds=120, org_filter=org, namespace_filter=namespace, exclude_orgs=()
        ):
            for row in rows:
                await q.mark_done(row, written=await q.replay_row(row))
    finally:
        await ch.disconnect()


def _run_driver(
    leg: str, base: str, org: str, namespace: str, token: str, sentinels: list[str], report: Path
) -> None:
    node = shutil.which("node") or pytest.fail("the canary needs node on PATH")
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": token}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", leg, "--server", base, "--org", org, "--namespace", namespace]
    args += ["--sentinels", ",".join(sentinels), "--report", str(report)]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]


_QUEUED = (
    "SELECT count() FROM loom.memory_extraction_queue FINAL WHERE org = {org:String} "
    "AND status IN ('pending', 'running')"
)


@pytest.fixture(scope="module", params=["claude-code", "codex"])
async def leg(request: pytest.FixtureRequest, control_plane_url: str, tmp_path_factory: Any) -> Leg:
    from server.auth.jwt import mint_token

    ch_target()  # skips without LOOM_CH_HOST, before the session runs
    plugin = request.param
    org = unique_org("offrec")
    namespace = "canary"
    # A service account's token, as `mint_test_token` mints it: a module-scoped
    # fixture cannot request that function-scoped one.
    token = mint_token(
        subject=f"canary-{plugin}",
        org=org,
        namespaces=[namespace],
        roles=["writer"],
        ttl_seconds=900,
    )
    on_a, off, on_b = (f"loom-canary-{kind}-{uuid.uuid4().hex}" for kind in ("on", "off", "on"))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c:
        r = await c.post(
            "/v1/conversation.set_logging",
            json={"org": org, "namespace": namespace, "enabled": True},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text
    report = tmp_path_factory.mktemp(f"canary-{plugin}") / "report.json"
    await asyncio.to_thread(
        _run_driver, plugin, control_plane_url, org, namespace, token, [on_a, off, on_b], report
    )
    # What the session sent after the off span has landed, so what it sent before
    # has too; then the extraction queue it filled is replayed and empty.
    ch = ch_client_from_env()
    try:
        await eventually(
            lambda: asyncio.to_thread(_in_conversations, ch, org, on_b),
            max_wait=60,
            interval=1,
            description=f"{plugin}: ON_B is recorded",
        )
        await _replay_queue(org, namespace)
        await eventually(
            lambda: asyncio.to_thread(lambda: _count(ch, _QUEUED, org=org) == 0),
            max_wait=60,
            interval=1,
            description=f"{plugin}: the extraction queue is drained",
        )
    finally:
        ch.close()
    return Leg(plugin, org, namespace, on_a, off, on_b, json.loads(report.read_text()))


def _text_columns(ch: Any) -> dict[str, list[str]]:
    """Every column of a MergeTree table in `loom` that can hold text, by table."""
    rows = ch.query(
        "SELECT c.table, c.name, c.type FROM system.columns AS c "
        "INNER JOIN system.tables AS t ON t.database = c.database AND t.name = c.table "
        "WHERE c.database = 'loom' AND t.engine LIKE '%MergeTree%' "
        "AND (c.type LIKE '%String%' OR c.type LIKE '%JSON%' OR c.type LIKE '%Array%' "
        "OR c.type LIKE '%Map%') ORDER BY c.table, c.name"
    ).result_rows
    out: dict[str, list[str]] = {}
    for table, name, kind in rows:
        # An aggregate state holds no text a reader gets back; a numeric array none at all.
        if str(kind).startswith("AggregateFunction") or not re.search(r"String|JSON", str(kind)):
            continue
        assert _IDENT.match(table) and _IDENT.match(name), (table, name)
        out.setdefault(str(table), []).append(str(name))
    return out


def test_off_record_sentinel_reaches_no_table(leg: Leg) -> None:
    ch = ch_client_from_env()
    try:
        found = {}
        for table, columns in _text_columns(ch).items():
            hit = " OR ".join(
                f"positionCaseInsensitive(toString(`{c}`), {{s:String}}) > 0" for c in columns
            )
            # No FINAL: a stale version that holds the sentinel is a leak too.
            n = _count(ch, f"SELECT count() FROM loom.`{table}` WHERE {hit}", s=leg.off)
            if n:
                found[table] = n
        assert found == {}, f"{leg.plugin}: the off sentinel reached {found}"
    finally:
        ch.close()


def test_on_record_sentinel_reaches_conversations(leg: Leg) -> None:
    ch = ch_client_from_env()
    try:
        assert _in_conversations(ch, leg.org, leg.on_a), f"{leg.plugin}: ON_A was not recorded"
        assert _in_conversations(ch, leg.org, leg.on_b), f"{leg.plugin}: ON_B was not recorded"
    finally:
        ch.close()


# What an off session's run.progress may carry: the run, its turn and its wait.
_OFF_PROGRESS_KEYS = {
    "org",
    "namespace",
    "session_id",
    "run_id",
    "turn_open",
    "waiting",
    "signal_seq",
}


def _is_mark(path: str, body: dict[str, Any]) -> bool:
    """The run's mark, the one request an off session may send (lib/off-record-gate.mjs)."""
    if path == "/v1/run.progress":
        return set(body) <= _OFF_PROGRESS_KEYS
    if (body.get("metadata") or {}).get("off_record") is not True:
        return False
    if path == "/v1/run.begin":
        return (
            body.get("goal") == OFF_GOAL
            and body.get("user_request") == ""
            and body.get("presence") != "on"
            and not {"branch", "head_sha", "base_commit"} & set(body)
        )
    if path == "/v1/run.complete":
        return body.get("final_response") == "" and not {"recalled_keys", "memories_used"} & set(
            body
        )
    return False


def test_off_window_sends_only_the_ledger_mark(leg: Leg) -> None:
    report = leg.report
    assert 0 < report["off_ms"] < report["on_ms"]
    for r in report["requests"]:
        assert leg.off.lower() not in r["body"].lower(), (
            f"{leg.plugin}: {r['path']} sent the off sentinel"
        )
        if not report["off_ms"] <= r["at_ms"] < report["on_ms"] or r["path"].startswith(
            "/oauth/token"
        ):
            continue
        try:
            body = json.loads(r["body"] or "{}")
        except ValueError:
            body = {}
        assert _is_mark(r["path"], body), (
            f"{leg.plugin}: {r['method']} {r['path']} sent while off: {r['body'][:300]}"
        )


def test_ledger_mark_reaches_agent_runs(leg: Leg) -> None:
    completes = [
        json.loads(r["body"]) for r in leg.report["requests"] if r["path"] == "/v1/run.complete"
    ]
    assert completes, f"{leg.plugin}: the run was never completed"
    run_id = completes[-1]["run_id"]
    ch = ch_client_from_env()
    try:
        marked = wait_until(
            lambda: (
                ch.query(
                    "SELECT JSONExtractBool(metadata, 'off_record') FROM loom.agent_runs FINAL "
                    "WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {run_id:String}",
                    parameters={"org": leg.org, "ns": leg.namespace, "run_id": run_id},
                ).result_rows
            ),
            max_wait=30,
            interval=1,
            description=f"{leg.plugin}: the run {run_id} is stored",
        )
        assert marked == [(1,)], f"{leg.plugin}: {marked}"
    finally:
        ch.close()


def test_tool_hold_denies_loom_tools(leg: Leg) -> None:
    """Both plugins wire the hold on their Loom MCP tools; a call no hook denies is sent."""
    holds = leg.report["holds"]
    assert [h["tool"].rsplit("__", 1)[1] for h in holds] == ["loom_memory_set", "loom_search"]
    for h in holds:
        out = (h["answer"] or {}).get("hookSpecificOutput", {})
        assert out.get("permissionDecision") == "deny", h
        assert str(out.get("permissionDecisionReason", "")).startswith(HOLD_LEAD), h
