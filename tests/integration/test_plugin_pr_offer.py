"""The coding plugin's offer of a PR's decisions block against a live Loom, with a `gh`
stub on PATH: after `gh pr create` the PostToolUse hook offers the decisions of the run
linked to the PR, the command it prints writes the block through `gh pr edit`, and after
a new decision an edit of the PR offers again and the command adds that decision alone.

Pins: one offer per change of the block's decisions, the first of a session naming the
off switch; the written description keeps its text, folds each decision with its
rejected alternatives and key, and names the run on a `Loom-Run:` line; the update
prints what it added.

Skips without LOOM_BASE_URL, or without node and git on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "integrations" / "claude-code-plugin" / "hooks" / "loom-pr-offer.mjs"
PR = 42
BRANCH = "feat/retry"
FILES = ["services/upload/retry.py"]
DESCRIPTION = "Retry failed uploads with backoff.\n"

# Records each call's words, one JSON list a line, and answers the calls the hook and the
# helper make: the login check, the PR and repository reads, and the edit, which copies
# the body file it is handed into the PR the next read returns.
_GH = """#!{python}
import json, os, shutil, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps(argv) + "\\n")
view = os.path.join(here, "view.json")
if argv[:2] == ["auth", "status"]:
    sys.exit(0)
if argv[:2] == ["repo", "view"]:
    sys.stdout.write(json.dumps({{"visibility": "PRIVATE"}}))
    sys.exit(0)
if argv[:2] == ["pr", "view"]:
    with open(view, encoding="utf-8") as f:
        sys.stdout.write(f.read())
    sys.exit(0)
if argv[:2] == ["pr", "edit"]:
    with open(argv[argv.index("--body-file") + 1], encoding="utf-8") as f:
        body = f.read()
    with open(view, encoding="utf-8") as f:
        pr = json.load(f)
    pr["body"] = body
    with open(view, "w", encoding="utf-8") as f:
        json.dump(pr, f)
    sys.exit(0)
sys.stderr.write("gh stub: no answer for " + " ".join(argv) + "\\n")
sys.exit(1)
"""


class _Space:
    """One org and namespace, a checkout of a repository in them, and the environment the
    plugin's scripts run in."""

    def __init__(self, url: str, org: str, ns: str, token: str, tmp: Path) -> None:
        self.url, self.org, self.ns, self.token = url, org, ns, token
        self.repo = f"github.com/acme/shop-{uuid.uuid4().hex[:8]}"
        self.checkout = tmp / "checkout"
        self.gh = tmp / "gh"
        home = tmp / "home"
        for folder in (self.checkout, self.gh, home, tmp / "tmp"):
            folder.mkdir()
        self.env = {
            "PATH": f"{self.gh}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TMPDIR": str(tmp / "tmp"),
            "LOOM_API_KEY": token,
            "LOOM_BASE_URL": url,
        }
        if "SystemRoot" in os.environ:
            self.env["SystemRoot"] = os.environ["SystemRoot"]

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(base_url=self.url, timeout=60.0, trust_env=False) as c:
            r = await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={"org": self.org, "namespace": self.ns, "agent": "claude", **body},
                    headers=headers,
                )
            )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        return dict(r.json())

    def offer(self, command: str, session_id: str) -> str:
        """The context the hook adds after the shell call `command` printed the PR's URL;
        '' for none."""
        payload = {
            "session_id": session_id,
            "cwd": str(self.checkout),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {
                "stdout": f"https://{self.repo}/pull/{PR}\n",
                "stderr": "",
                "interrupted": False,
            },
        }
        done = subprocess.run(
            ["node", str(HOOK), "PostToolUse"],
            input=json.dumps(payload),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert (done.returncode, done.stderr) == (0, ""), done
        if not done.stdout.strip():
            return ""
        return str(json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"])

    def run(self, offer: str) -> subprocess.CompletedProcess[str]:
        """The command `offer` prints, run in the checkout as the agent runs it."""
        [command] = [line.strip() for line in offer.splitlines() if line.startswith("  sh ")]
        return subprocess.run(
            ["sh", "-c", command],
            cwd=self.checkout,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def body(self) -> str:
        return str(json.loads((self.gh / "view.json").read_text(encoding="utf-8"))["body"])


@pytest.fixture
def space(control_plane_url: str, mint_test_token: Any, tmp_path: Path) -> _Space:
    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin's scripts need node and git on PATH")
    org = unique_org("plugin-pr-offer")
    ns = f"coding-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="plugin-pr")
    space = _Space(control_plane_url, org, ns, token, tmp_path)
    git = ["git", "-C", str(space.checkout)]
    subprocess.run([*git, "init", "-q", "-b", BRANCH], check=True)
    subprocess.run([*git, "remote", "add", "origin", f"https://{space.repo}.git"], check=True)
    stub = space.gh / "gh"
    stub.write_text(_GH.format(python=sys.executable), encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    view = {
        "number": PR,
        "body": DESCRIPTION,
        "url": f"https://{space.repo}/pull/{PR}",
        "headRefName": BRANCH,
        "files": [{"path": p} for p in FILES],
        "changedFiles": len(FILES),
    }
    (space.gh / "view.json").write_text(json.dumps(view), encoding="utf-8")
    return space


async def _decide(space: _Space, run_id: str, outcome: str, alternatives: list[str]) -> str:
    recorded = await space.call(
        "decision.record",
        run_id=run_id,
        category="design",
        scenario=f"{outcome} {uuid.uuid4().hex[:6]}",
        reasoning="Uploads fail on transient network errors",
        outcome=outcome,
        alternatives=alternatives,
        files=FILES,
    )
    return str(recorded["memory_key"])


async def test_offer_and_apply_against_a_stub_gh(space: _Space) -> None:
    run_id = f"retry-{uuid.uuid4().hex[:8]}"
    await space.call(
        "run.begin",
        run_id=run_id,
        goal="Retry failed uploads",
        repo=f"https://{space.repo}.git",
        branch=BRANCH,
    )
    progressed = await space.call("run.progress", run_id=run_id, pr_number=PR)
    assert progressed.get("skipped", []) == [], progressed
    d1, d2 = "Retry three times with exponential backoff.", "Keep part size at 8 MiB."
    rejected = ["Retry forever", "Do nothing", "Use 64 MiB parts", "Use 1 MiB parts"]
    k1 = await _decide(space, run_id, d1, rejected[:2])
    k2 = await _decide(space, run_id, d2, rejected[2:])
    session = str(uuid.uuid4())

    offer = space.offer("gh pr create --fill", session)
    assert f"Loom has 2 decisions to show for {space.repo.split('/', 1)[1]}#{PR}" in offer, offer
    assert "(private repository)" in offer and d1 in offer and d2 in offer, offer
    assert f"--repo {space.repo} {PR} --apply" in offer, offer
    assert offer.endswith("Also tell the user that LOOM_PR_DECISIONS=off stops these offers.")
    assert space.offer("gh pr create --fill", session) == "", "one offer per block"

    done = space.run(offer)
    assert done.returncode == 0, done
    assert "decisions block added (2 decisions):" in done.stdout, done.stdout
    body = space.body()
    assert body.startswith(DESCRIPTION), body
    assert body.count("<details>") == 2, body
    for text in (d1, d2, k1, k2, *rejected, f"Loom-Run: {run_id}"):
        assert text in body, (text, body)

    d3 = "Cap the retry delay at 60 s."
    await _decide(space, run_id, d3, ["No cap"])
    offer = space.offer(f'gh pr edit {PR} --title "Retry failed uploads"', session)
    assert "Loom has 3 decisions" in offer and d3 in offer, offer
    assert "LOOM_PR_DECISIONS=off" not in offer, "only a session's first offer names it"
    assert space.offer(f"gh pr edit {PR} --add-label upload", session) == ""

    done = space.run(offer)
    assert done.returncode == 0, done
    lines = done.stdout.splitlines()
    assert any("decisions block updated (3 shown): added 1, removed 0" in x for x in lines), lines
    assert any(x.startswith("+ ") and d3 in x for x in lines), lines
    assert d3 in space.body() and space.body().count("<details>") == 3
    calls = [
        json.loads(line)
        for line in (space.gh / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert all(c[c.index("--repo") + 1] == space.repo for c in calls if "--repo" in c), calls
