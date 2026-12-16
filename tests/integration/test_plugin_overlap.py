"""The coding plugins warn before an edit that another active run is changing the same file.

Two people in one namespace work in two checkouts of one origin, each through one plugin
session (`integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs`): alice's run
(scenario `overlap-a`, branch feat/a) edits src/billing.py and stays active; then bob's
run (scenario `overlap-b`, branch feat/b) edits src/billing.py and src/notes.py. Before
bob's first edit of src/billing.py the hooks print one warning that names alice, her
client and her branch; before the edit of src/notes.py, which no other run changes, they
print nothing. With `run_intent_hook_enabled` off, a new session sends no `run.intent`
before the edit and records the file after it.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*), with node and
git on PATH. The switch is set through `/v1/admin/settings.set` and cleared after; the
override is deployment-wide, so the file runs without `-n`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import ch_target, unique_org

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs"
NAMESPACE = "overlap"
CLIENTS = {"claude-code": "claude-code", "codex": "codex"}


def _session(
    node: str,
    base: str,
    plugin: str,
    org: str,
    token: str,
    scenario: str,
    branch: str,
    report: Path,
) -> dict[str, Any]:
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": token}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", plugin, "--server", base, "--org", org, "--namespace", NAMESPACE]
    args += ["--scenario", scenario, "--branch", branch, "--report", str(report)]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return dict(json.loads(report.read_text()))


def _intents(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The session's run.intent requests, each with its arrival time and body."""
    return [
        {"at_ms": r["at_ms"], **json.loads(r["body"])}
        for r in report["requests"]
        if r["path"] == "/v1/run.intent"
    ]


def _said(stdout: str) -> list[str]:
    """The lines a hook's answer hands the agent: each JSON answer's context and system
    message, and any other line as it is."""
    out: list[str] = []
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        try:
            answer = json.loads(raw)
        except ValueError:
            out.append(raw)
            continue
        context = (answer.get("hookSpecificOutput") or {}).get("additionalContext") or ""
        for text in (context, answer.get("systemMessage") or ""):
            out += [line for line in str(text).splitlines() if line.strip()]
    return out


def _set_hook(base: str, mint: Callable[..., str], body: dict[str, Any]) -> None:
    operator = mint(org="*", namespaces=["*"], roles=["platform_admin"], subject="overlap-operator")
    with httpx.Client(timeout=30.0) as c:
        r = c.post(
            f"{base}/v1/admin/settings.set",
            json={"name": "run_intent_hook_enabled", **body},
            headers={"Authorization": f"Bearer {operator}"},
        )
    assert r.status_code == 200, r.text
    overrides_adopted_sync()


@pytest.fixture(scope="module", params=["claude-code", "codex"])
def plugin(request: pytest.FixtureRequest) -> str:
    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin sessions need node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    return str(request.param)


@pytest.fixture(scope="module")
def people(plugin: str) -> dict[str, str]:
    """An org, and a person's token for alice and bob, both writers of NAMESPACE."""
    from server.auth.jwt import mint_token

    org = unique_org("overlap")

    def token(subject: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=[NAMESPACE],
            roles=["writer"],
            ttl_seconds=900,
            is_service_account=False,
        )

    return {"org": org, "alice": token("alice"), "bob": token("bob")}


@pytest.fixture(scope="module")
def sessions(
    plugin: str, people: dict[str, str], control_plane_url: str, tmp_path_factory: Any
) -> dict[str, dict[str, Any]]:
    """Alice's session, whose run stays active, then bob's."""
    node = shutil.which("node") or "node"
    out = tmp_path_factory.mktemp(f"overlap-{plugin}")
    org = people["org"]
    a = _session(
        node, control_plane_url, plugin, org, people["alice"], "overlap-a", "feat/a",
        out / "a.json",
    )  # fmt: skip
    b = _session(
        node, control_plane_url, plugin, org, people["bob"], "overlap-b", "feat/b",
        out / "b.json",
    )  # fmt: skip
    return {"a": a, "b": b}


def test_the_first_edit_of_a_file_another_run_edits_warns_once_and_names_that_run(
    plugin: str, sessions: dict[str, dict[str, Any]]
) -> None:
    a, b = sessions["a"], sessions["b"]
    # Alice's run recorded the file before her edit, so its state holds her branch.
    assert a["states"]["billing"]["branch"] == "feat/a", plugin
    assert any(i["paths"] == ["src/billing.py"] for i in _intents(a)), plugin
    printed = b["edits"]["billing"]
    lines = [line for line in _said(printed) if "is editing `src/billing.py`" in line]
    assert len(lines) == 1, f"{plugin}: {printed[-2000:]}"
    line = lines[0]
    assert "alice's" in line, line
    assert f"{CLIENTS[plugin]} run on branch feat/a" in line, line
    assert "Keep going if your change is separate from theirs" in line, line
    # The warning came from the call before the edit, which recorded the file.
    first = [i for i in _intents(b) if "src/billing.py" in i["paths"]]
    assert first and first[0]["at_ms"] < b["marks"]["billing_after"], plugin
    assert first[0]["source"] == "edited" and "branch" not in first[0]


def test_an_edit_no_other_run_touches_prints_nothing(
    plugin: str, sessions: dict[str, dict[str, Any]]
) -> None:
    b = sessions["b"]
    assert b["edits"]["notes"] == "", f"{plugin}: {b['edits']['notes'][-2000:]}"
    noted = [i for i in _intents(b) if "src/notes.py" in i["paths"]]
    assert len(noted) == 1, plugin
    # The second file is asked about once, before its edit; the first is not asked again.
    assert noted[0]["at_ms"] < b["marks"]["notes_after"]
    assert sum("src/billing.py" in i["paths"] for i in _intents(b)) == 1, plugin


def test_with_the_switch_off_the_file_is_recorded_after_the_edit(
    plugin: str,
    people: dict[str, str],
    sessions: dict[str, dict[str, Any]],
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    tmp_path: Path,
) -> None:
    node = shutil.which("node") or "node"
    _set_hook(control_plane_url, mint_test_token, {"value": False})
    try:
        c = _session(
            node, control_plane_url, plugin, people["org"], people["bob"], "overlap-b",
            "feat/c", tmp_path / "c.json",
        )  # fmt: skip
    finally:
        _set_hook(control_plane_url, mint_test_token, {"clear": True})
    intents = _intents(c)
    edited = c["marks"]["billing_after"]
    assert [i for i in intents if i["at_ms"] < edited] == [], plugin
    assert any("src/billing.py" in i["paths"] for i in intents if i["at_ms"] >= edited), plugin
    # The record after the edit reads no answer: nothing is printed before either edit.
    assert c["edits"] == {"billing": "", "notes": ""}, plugin
